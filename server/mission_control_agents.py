from __future__ import annotations

import json
import logging
import re
import threading
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from chat_runtime_presence import active_runtime_presences
from chat_handoff_store import list_all_handoffs
from chat_title_store import get_chat_title

_log = logging.getLogger(__name__)

_TRACE_MODE_NATIVE = "native"
_TRACE_MODE_TRANSCRIPT = "transcript"
_TRACE_MODE_UNAVAILABLE = "unavailable"
_SKILL_TOOL_NAMES = {"skill_view", "skills_list", "skill_manage"}
_SCHEMA_VERSION = "2"

_CONVERSATION_ORIGINS = {"tui", "desktop", "discord", "telegram", "mission-control"}
_AUTOMATION_ORIGINS = {"cron", "kanban"}
_SYSTEM_ORIGINS = {"cli", "system", "test", "smoke"}
_RESUMABLE_ORIGINS = _CONVERSATION_ORIGINS | {"cli", "bot_room", "acp", "api_server"}
_ORIGIN_LABELS = {
    "tui": "TUI",
    "desktop": "Desktop",
    "discord": "Discord",
    "telegram": "Telegram",
    "mission-control": "Mission Control",
    "cron": "Cron",
    "kanban": "Kanban",
    "cli": "CLI",
    "system": "System",
}


def _profile_home(profile: str) -> Path | None:
    name = str(profile or "").strip()
    if not name or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
        return None
    from hermes_paths import hermes_root
    root = hermes_root()
    return root if name == "default" else root / "profiles" / name


def _available_profile_names() -> list[str]:
    """Return local profile names that have a SessionDB or session artifacts."""
    root = _profile_home("default")
    if root is None:
        return []
    profiles_dir = root / "profiles"
    try:
        entries = sorted(profiles_dir.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return []
    return [
        entry.name
        for entry in entries
        if entry.is_dir()
        and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", entry.name)
        and ((entry / "state.db").is_file() or (entry / "sessions").is_dir())
    ]


def _sessions_dir(profile: str | None = None) -> Path:
    if profile is not None:
        home = _profile_home(profile)
        if home is None:
            return Path("/__mission_control_invalid_profile__") / "sessions"
        return (home / "sessions").resolve()
    from hermes_paths import hermes_sessions_dir

    return hermes_sessions_dir().resolve()


def _safe_read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.exists() or not path.is_file():
            return None
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except Exception:
        _log.debug("Failed to read JSON file %s", path, exc_info=True)
        return None


def _safe_read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        if not path.exists() or not path.is_file():
            return rows
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            if isinstance(item, dict):
                rows.append(item)
    except Exception:
        _log.debug("Failed to read JSONL file %s", path, exc_info=True)
    return rows


def _parse_timestamp(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if parsed > 1e12 else parsed
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            numeric = float(stripped)
            return numeric / 1000.0 if numeric > 1e12 else numeric
        except Exception:
            pass
        try:
            return datetime.fromisoformat(stripped.replace("Z", "+00:00")).timestamp()
        except Exception:
            return None
    return None


def _redact_home_path(value: str | None) -> str:
    if not value:
        return ""
    # ``display_home_path`` resolves relative strings before redacting them.
    # Applying it to arbitrary titles/prompts turns plain text into a fake
    # path rooted at Mission Control's cwd. Only redact actual path-shaped
    # values; preserve normal human-readable text verbatim.
    if not _is_path_like_title(value):
        return value
    from hermes_paths import display_home_path

    return display_home_path(value)


def _normalize_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _redact_home_path(value)
    try:
        return _redact_home_path(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except Exception:
        return _redact_home_path(str(value))


def _compact_text(value: str, limit: int = 800) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "\n\n… [compact trace clipped]"


def _single_line_preview(value: str, limit: int = 180) -> str:
    text = " ".join(value.split()).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _is_path_like_title(value: str) -> bool:
    """Return whether *value* is a filesystem path, not a session title."""
    text = value.strip()
    if not text:
        return False
    if text.startswith(("~/", "/", "\\")):
        return True
    if len(text) >= 3 and text[1] == ":" and text[2] in {"/", "\\"}:
        return True
    try:
        return Path(text).expanduser().is_absolute()
    except (OSError, RuntimeError):
        return False


def _build_agent_key(source: str, model: str) -> str:
    return f"{source or 'unknown'}::{model or 'unknown'}"


def _bot_profiles_by_session() -> dict[str, list[str]]:
    """Index durable Bot handoffs once for a Sessions snapshot, never per row."""
    grouped: dict[str, set[str]] = {}
    try:
        rows = list_all_handoffs()
    except Exception:
        _log.debug("Failed to read Bot handoff evidence", exc_info=True)
        return {}
    for row in rows:
        session_id = _normalize_text(row.get("sessionId"))
        handoff = row.get("handoff")
        if not session_id or not isinstance(handoff, dict):
            continue
        profile = _normalize_text(handoff.get("handle"))
        if profile:
            grouped.setdefault(session_id, set()).add(profile)
    return {session_id: sorted(profiles) for session_id, profiles in grouped.items()}


def _is_live(last_active_ts: float | None, ended_at: float | None, live_window_seconds: int) -> bool:
    if ended_at is not None or last_active_ts is None:
        return False
    return (time.time() - last_active_ts) < max(30, live_window_seconds)


def _read_gateway_sessions_index(profile: str | None = None) -> dict[str, dict[str, Any]]:
    path = _sessions_dir(profile) / "sessions.json";
    raw = _safe_read_json(path) or {}
    result: dict[str, dict[str, Any]] = {}
    for entry in raw.values():
        if not isinstance(entry, dict):
            continue
        session_id = str(entry.get("session_id") or "").strip()
        if not session_id:
            continue
        current = result.get(session_id)
        if current is None:
            result[session_id] = dict(entry)
            continue
        current_updated = _parse_timestamp(current.get("updated_at")) or 0
        next_updated = _parse_timestamp(entry.get("updated_at")) or 0
        if next_updated >= current_updated:
            result[session_id] = dict(entry)
    return result


def _read_session_jsonl(session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
    return _safe_read_jsonl(_sessions_dir(profile) / f"{session_id}.jsonl")


def _sessions_artifact_exists(session_id: str, profile: str | None = None) -> bool:
    directory = _sessions_dir(profile)
    if (directory / f"{session_id}.jsonl").is_file():
        return True
    try:
        return next(directory.glob(f"request_dump_{session_id}_*.json"), None) is not None
    except OSError:
        return False


def _read_session_request_dump(session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
    """Read only the provider request messages needed for a TODO fallback.

    A gateway request can fail before the normal JSONL writer flushes a session.
    Keep this fallback private to the extractor; never return the dump itself.
    """
    try:
        paths = sorted(
            _sessions_dir(profile).glob(f"request_dump_{session_id}_*.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []
    for path in paths:
        dump = _safe_read_json(path) or {}
        request = dump.get("request")
        body = request.get("body") if isinstance(request, dict) else None
        messages = body.get("messages") if isinstance(body, dict) else None
        if isinstance(messages, list):
            return [message for message in messages if isinstance(message, dict)]
    return []


def _session_messages(db: Any, session_id: str, profile: str | None = None) -> list[dict[str, Any]]:
    return _read_session_jsonl(session_id, profile) or _get_db_messages(db, session_id) or _read_session_request_dump(session_id, profile)


def _read_session_jsonl_tail(session_id: str, profile: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    """Read at most the newest JSONL rows without scanning a whole transcript."""
    path = _sessions_dir(profile) / f"{session_id}.jsonl"
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            position = handle.tell()
            chunks: list[bytes] = []
            newline_count = 0
            while position > 0 and newline_count <= limit:
                size = min(8192, position)
                position -= size
                handle.seek(position)
                chunk = handle.read(size)
                chunks.append(chunk)
                newline_count += chunk.count(b"\n")
        lines = b"".join(reversed(chunks)).splitlines()[-limit:]
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            item = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _session_preview_messages(
    db: Any, session_id: str, profile: str | None = None, limit: int = 100,
) -> list[dict[str, Any]]:
    """Load a bounded newest window for list/detail previews."""
    if db is not None:
        try:
            rows = db.get_messages(session_id, limit=limit, latest=True)
            return rows if isinstance(rows, list) else []
        except Exception:
            pass
    rows = _read_session_jsonl_tail(session_id, profile, limit)
    if rows:
        return rows
    return _read_session_request_dump(session_id, profile)[-limit:]


def _iter_db_session_ids(
    profile: str | None = None,
    db: Any = None,
    rows_out: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Discover session IDs and optionally retain the already-rich list rows."""
    owns_db = db is None
    if owns_db:
        db = _try_get_session_db(profile)
    try:
        if db is None:
            return []
        rows = db.list_sessions_rich(
            limit=10000,
            order_by_last_active=True,
            compact_rows=True,
            include_hidden=profile is not None,
        )
        if rows_out is not None:
            rows_out.extend(row for row in rows if isinstance(row, dict))
        return [str(row.get("id", "")) for row in rows if row.get("id")]
    except Exception:
        return []
    finally:
        if owns_db:
            _close_session_db(db)


def _try_get_session_db(profile: str | None = None):
    """Open the Hermes session store strictly read-only for telemetry.

    Mission Control only observes sessions.  A writable ``SessionDB()`` runs
    schema/FTS initialization on every request and competes with the gateway's
    writer, which is precisely the wrong thing for a polling sidecar to do.
    When a Bot profile is supplied, use that profile's DB explicitly instead of
    following the sidecar process's active-profile environment.
    """
    try:
        from hermes_state import SessionDB

        db_path = None
        if profile is not None:
            home = _profile_home(profile)
            if home is None:
                return None
            db_path = home / "state.db"
            if not db_path.is_file():
                return None
        return SessionDB(db_path=db_path, read_only=True) if db_path is not None else SessionDB(read_only=True)
    except Exception:
        return None


def _close_session_db(db: Any) -> None:
    try:
        if db is not None:
            db.close()
    except Exception:
        pass


def _get_db_rich_row(db: Any, session_id: str) -> dict[str, Any] | None:
    if db is None:
        return None
    try:
        rows = db.list_sessions_rich(
            limit=10000,
            offset=0,
            id_query=session_id,
            include_children=True,
            include_archived=True,
            include_hidden=True,
            compact_rows=True,
        )
        if isinstance(rows, list):
            row = next(
                (candidate for candidate in rows
                 if isinstance(candidate, dict) and str(candidate.get("id") or "") == session_id),
                None,
            )
            if row is not None:
                return row
    except Exception:
        pass
    try:
        row = db.get_session(session_id)
        return row if isinstance(row, dict) else None
    except Exception:
        return None


def _get_db_messages(db: Any, session_id: str) -> list[dict[str, Any]] | None:
    if db is None:
        return None
    try:
        rows = db.get_messages(session_id)
        return rows if isinstance(rows, list) and rows else None
    except Exception:
        return None


def _resolve_chat_session(db: Any, session_ref: str) -> tuple[str, str]:
    """Resolve a gateway session id/key to the SessionDB row holding its messages."""
    reference = str(session_ref or "").strip()
    if not reference or db is None:
        return reference, reference

    candidates: list[dict[str, Any]] = []
    for kwargs in (
        {"session_key": reference},
        {"id_query": reference},
    ):
        try:
            rows = db.list_sessions_rich(
                limit=1,
                offset=0,
                include_children=True,
                include_archived=True,
                order_by_last_active=True,
                compact_rows=True,
                **kwargs,
            )
            if isinstance(rows, list):
                candidates = [row for row in rows if isinstance(row, dict)]
            if candidates:
                break
        except Exception:
            continue

    candidate = candidates[0] if candidates else {}
    candidate_id = str(candidate.get("id") or reference).strip()
    try:
        resolved_id = str(db.resolve_resume_session_id(candidate_id) or candidate_id).strip()
    except Exception:
        resolved_id = candidate_id
    return resolved_id, str(candidate.get("session_key") or reference).strip()


def _open_transcript_reader(profile: str | None = None):
    """Open the profile's existing state store through Hermes' read-only storage API."""
    from persistence_assembly import open_persistence_reader

    home = _profile_home(profile or "default")
    if home is None:
        raise ValueError(f"Invalid Hermes profile for transcript read: {profile!r}")
    return open_persistence_reader(home)


def _resume_display_rows(db: Any, session_id: str, profile: str | None) -> list[dict[str, Any]]:
    """Read display-history rows across both the legacy and current Hermes storage interfaces."""
    legacy_reader = getattr(db, "get_resume_conversations", None)
    if callable(legacy_reader):
        legacy_result = legacy_reader(session_id)
        if not isinstance(legacy_result, tuple) or len(legacy_result) < 2:
            raise TypeError("Legacy SessionDB resume reader returned an unexpected value")
        rows = legacy_result[1]
        return rows if isinstance(rows, list) else []

    with _open_transcript_reader(profile) as persistence:
        display = persistence.messages.read_resume_conversations(session_id).display
        rows: list[dict[str, Any]] = []
        for message in display:
            row = message.as_openai_message()
            if message.row_id is not None:
                row["_row_id"] = int(message.row_id)
            if message.timestamp is not None:
                row["timestamp"] = message.timestamp
            rows.append(row)
        return rows


def _resolve_chat_reference(
    db: Any,
    session_id: str | None = None,
    session_key: str | None = None,
) -> tuple[str, str]:
    reference = str(session_key or session_id or "").strip()
    if not reference:
        return "", ""
    return _resolve_chat_session(db, reference)


def load_chat_transcript(
    session_id: str | None = None,
    session_key: str | None = None,
    profile: str | None = None,
    limit: int | None = None,
    before_id: str | None = None,
) -> dict[str, Any]:
    """Return a canonical Mission Control transcript page (or the full transcript).

    This deliberately uses Hermes' own SessionDB display projection rather than
    the gateway's bounded resume payload. ``_row_id`` is the durable identity;
    clients must never infer identity from repeated content. ``limit`` and
    ``before_id`` page by that stable identity and preserve absolute display order.
    """
    reference = str(session_key or session_id or "").strip()
    if not reference:
        return {
            "sessionId": "", "sessionKey": "", "messages": [], "complete": True,
            "count": 0, "totalCount": 0, "hasMore": False, "nextCursor": None,
        }

    db = _try_get_session_db(profile)
    try:
        resolved_id, resolved_key = _resolve_chat_reference(db, session_id, session_key)
        session_title = None
        try:
            rich_row = _get_db_rich_row(db, resolved_id) if db is not None else None
            if isinstance(rich_row, dict):
                raw_title = rich_row.get("title")
                if isinstance(raw_title, str) and raw_title.strip():
                    session_title = raw_title.strip()
        except Exception:
            session_title = None
        display_rows = _resume_display_rows(db, resolved_id, profile) if db is not None else []
        tool_args = _collect_tool_call_arguments(display_rows)
        messages: list[dict[str, Any]] = []
        for row in display_rows:
            if not isinstance(row, dict):
                continue
            row_id = row.get("_row_id")
            if row_id is None:
                # A display row without a DB id cannot satisfy the canonical
                # identity contract, so do not expose it as a durable message.
                continue
            row_role = str(row.get("role") or "").strip().lower()
            raw_content = row.get("content")
            message: dict[str, Any] = {
                "id": f"db:{row_id}",
                "canonical_id": f"db:{row_id}",
                "session_id": resolved_id,
                "role": row.get("role"),
                "content": raw_content,
                "timestamp": _parse_timestamp(row.get("timestamp")),
            }
            if row_role == "tool":
                # A tool row's `content` is the tool RESULT, not the arguments. The client
                # treats `content` as the input fallback and reads the result from
                # `result_text`, so emitting the result as `content` showed the output
                # labelled "Input" while "Output" stayed empty. Split the two here: the
                # result rides `result_text`, the arguments come from the assistant row's
                # matching tool_call.
                message["result_text"] = raw_content
                message["content"] = tool_args.get(str(row.get("tool_call_id") or ""), "")
            for key in (
                "tool_call_id",
                "tool_name",
                "tool_calls",
                "reasoning",
                "reasoning_content",
                "reasoning_details",
                "codex_reasoning_items",
                "codex_message_items",
                "display_kind",
                "display_metadata",
                "message_id",
                "effect_disposition",
            ):
                if row.get(key) is not None:
                    message[key] = row[key]
            messages.append(message)
        total_count = len(messages)
        page_limit = max(1, min(int(limit), 500)) if limit is not None else None
        cursor = str(before_id or "").strip()
        if cursor and page_limit is None:
            page_limit = 120
        start_index = 0
        page_messages = messages
        if page_limit is not None:
            end_index = total_count
            if cursor:
                cursor_index = next((index for index, message in enumerate(messages) if message["id"] == cursor), -1)
                if cursor_index < 0:
                    return {
                        "sessionId": resolved_id,
                        "sessionKey": resolved_key,
                        "sessionTitle": session_title,
                        "messages": [],
                        "complete": False,
                        "count": 0,
                        "totalCount": total_count,
                        "hasMore": False,
                        "nextCursor": None,
                        "error": "cursor_not_found",
                    }
                end_index = cursor_index
            start_index = max(0, end_index - page_limit)
            page_messages = messages[start_index:end_index]
        for display_index, message in enumerate(page_messages, start=start_index):
            message["canonical_order"] = display_index
        has_more = start_index > 0
        next_cursor = page_messages[0]["id"] if has_more and page_messages else None
        return {
            "sessionId": resolved_id,
            "sessionKey": resolved_key,
            "sessionTitle": session_title,
            "messages": page_messages,
            "complete": True,
            "count": len(page_messages),
            "totalCount": total_count,
            "hasMore": has_more,
            "nextCursor": next_cursor,
        }
    except Exception:
        _log.debug("Failed to load canonical chat transcript for %s", reference, exc_info=True)
        return {
            "sessionId": reference,
            "sessionKey": reference,
            "messages": [],
            "complete": False,
            "count": 0,
            "totalCount": 0,
            "hasMore": False,
            "nextCursor": None,
        }
    finally:
        _close_session_db(db)


def _collect_tool_call_arguments(display_rows: list[Any]) -> dict[str, str]:
    """Map ``tool_call_id`` -> serialized arguments, from the assistant rows.

    A tool row stores only its RESULT; the arguments live on the assistant row that
    requested the call. The client renders the two separately (input vs output), so the
    transcript projection has to carry both.
    """
    arguments: dict[str, str] = {}
    for row in display_rows or []:
        if not isinstance(row, dict):
            continue
        calls = row.get("tool_calls")
        if isinstance(calls, str):
            try:
                calls = json.loads(calls)
            except (ValueError, TypeError):
                continue
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id") or call.get("call_id") or "").strip()
            if not call_id:
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else call
            raw_arguments = function.get("arguments") if isinstance(function, dict) else None
            if raw_arguments is None:
                continue
            text = raw_arguments if isinstance(raw_arguments, str) else json.dumps(raw_arguments, ensure_ascii=False)
            if text:
                arguments.setdefault(call_id, text)
    return arguments


def load_chat_message_timestamps(
    session_id: str | None = None,
    session_key: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Return canonical SessionDB message metadata for legacy resume repair."""
    reference = str(session_key or session_id or "").strip()
    if not reference:
        return {"sessionId": "", "sessionKey": "", "messages": []}

    db = _try_get_session_db(profile)
    try:
        resolved_id, resolved_key = _resolve_chat_reference(db, session_id, session_key)
        rows = _get_db_messages(db, resolved_id) or []
        metadata: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            timestamp = _parse_timestamp(row.get("timestamp"))
            if timestamp is None:
                continue
            metadata.append({
                "role": row.get("role"),
                "content": row.get("content"),
                "tool_name": row.get("tool_name"),
                "tool_call_id": row.get("tool_call_id"),
                "tool_calls": row.get("tool_calls"),
                "timestamp": timestamp,
                "display_kind": row.get("display_kind"),
            })
        return {
            "sessionId": resolved_id,
            "sessionKey": resolved_key,
            "messages": metadata,
        }
    except Exception:
        _log.debug("Failed to load chat timestamps for %s", reference, exc_info=True)
        return {"sessionId": reference, "sessionKey": reference, "messages": []}
    finally:
        _close_session_db(db)


def _first_user_content(messages: list[dict[str, Any]] | None) -> str:
    if not messages:
        return ""
    for message in messages:
        if message.get("role") != "user":
            continue
        content = _normalize_text(message.get("content"))
        if content.strip():
            return content
    return ""


def _derive_title(messages: list[dict[str, Any]] | None, *fallbacks: str) -> str:
    preview = _first_user_content(messages)
    candidates = ([preview] if preview else []) + list(fallbacks)
    for candidate in candidates:
        if not candidate or _is_path_like_title(candidate):
            continue
        title = _single_line_preview(candidate, limit=72)
        if title:
            return title
    return "Untitled session"


def _derive_preview(messages: list[dict[str, Any]] | None, fallback: str = "") -> str:
    preview = _first_user_content(messages)
    if preview:
        return _single_line_preview(preview, limit=180)
    return _single_line_preview(fallback, limit=180)


_TODO_STATUSES = {"pending", "in_progress", "completed", "cancelled"}


def _normalize_todo_items(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    items: list[dict[str, Any]] = []
    for candidate in value:
        if not isinstance(candidate, dict):
            return None
        item_id = str(candidate.get("id") or "").strip()
        content = str(candidate.get("content") or "").strip()
        status = str(candidate.get("status") or "").strip().lower()
        # A merge call may intentionally send only id/status. It is not a
        # complete snapshot and must never erase the last known plan.
        if not item_id or not content or status not in _TODO_STATUSES:
            return None
        item: dict[str, Any] = {"id": item_id, "content": _redact_home_path(content), "status": status}
        parent = str(candidate.get("parent") or "").strip()
        if parent and parent != item_id:
            item["parent"] = parent
        items.append(item)
    return items


def _parse_todo_payload(value: Any) -> tuple[list[dict[str, Any]], int | None] | None:
    candidates: list[Any] = [value]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        fenced = text
        if text.startswith("```") and text.endswith("```"):
            fenced = text.split("\n", 1)[1].rsplit("```", 1)[0].strip() if "\n" in text else ""
        for raw in (fenced, text):
            try:
                candidates.append(json.loads(raw))
            except Exception:
                start, end = raw.find("{"), raw.rfind("}")
                if start >= 0 and end > start:
                    try:
                        candidates.append(json.loads(raw[start:end + 1]))
                    except Exception:
                        pass
    for candidate in candidates:
        if isinstance(candidate, list):
            items = _normalize_todo_items(candidate)
            if items is not None:
                return items, None
        if not isinstance(candidate, dict) or "todos" not in candidate:
            continue
        items = _normalize_todo_items(candidate.get("todos"))
        if items is None:
            continue
        revision = candidate.get("revision")
        try:
            normalized_revision = max(0, int(revision)) if revision is not None else None
        except (TypeError, ValueError):
            normalized_revision = None
        return items, normalized_revision
    return None


def _derive_todo_plan(messages: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if not messages:
        return None
    for message in reversed(messages):
        role = str(message.get("role") or "").strip().lower()
        candidates: list[Any] = []
        if role == "tool":
            name = str(message.get("name") or message.get("tool_name") or "").strip().lower()
            if name == "todo":
                candidates.extend((message.get("content"), message.get("result_text"), message.get("result"), message.get("output")))
        elif role == "assistant" and isinstance(message.get("tool_calls"), list):
            for call in reversed(message["tool_calls"]):
                if not isinstance(call, dict):
                    continue
                function: dict[str, Any] = call["function"] if isinstance(call.get("function"), dict) else call
                name = str(function.get("name") or "").strip().lower()
                if name == "todo":
                    candidates.append(function.get("arguments"))
        for candidate in candidates:
            parsed = _parse_todo_payload(candidate)
            if parsed is None:
                continue
            items, revision = parsed
            pending = sum(item["status"] == "pending" for item in items)
            in_progress = sum(item["status"] == "in_progress" for item in items)
            completed = sum(item["status"] == "completed" for item in items)
            cancelled = sum(item["status"] == "cancelled" for item in items)
            current = next((item for item in items if item["status"] == "in_progress"), None)
            next_item = next((item for item in items if item["status"] == "pending"), None)
            resolved = completed + cancelled
            status = "idle" if not items else "complete" if resolved == len(items) else "running" if in_progress else "planning"
            return {
                "items": items,
                "revision": revision,
                "total": len(items),
                "pending": pending,
                "inProgress": in_progress,
                "completed": completed,
                "cancelled": cancelled,
                "current": current,
                "next": next_item,
                "status": status,
            }
    return None


def _recent_chat_messages(
    db: Any,
    session_id: str,
    limit: int = 4,
    messages: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return a small, UI-safe conversation preview for the Sessions list.

    Tool/system rows are intentionally excluded: the row preview is a chat
    affordance, not a second trace viewer. Keep the payload bounded because
    this runs once per visible session row.
    """
    if limit <= 0:
        return []
    if messages is None:
        messages = _session_messages(db, session_id)
    if not messages:
        return []

    recent: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        text = _normalize_text(message.get("content"))
        if not text.strip():
            continue
        recent.append(
            {
                "role": role,
                "text": _single_line_preview(text, limit=240),
                "timestamp": _parse_timestamp(message.get("timestamp")),
            }
        )
    return recent[-limit:]


def _trace_mode_for_artifacts(session_id: str, db_row: dict[str, Any] | None) -> str:
    if db_row:
        return _TRACE_MODE_NATIVE
    if _read_session_jsonl(session_id):
        return _TRACE_MODE_TRANSCRIPT
    return _TRACE_MODE_UNAVAILABLE


def _coerce_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return fallback


def _coerce_token_int(value: Any) -> int:
    """Normalize token counters; corrupted/invalid counters cannot be negative."""
    return max(0, _coerce_int(value, 0))


def _session_display_name(index_entry: dict[str, Any] | None, platform: str, title: str) -> str:
    if index_entry and isinstance(index_entry.get("display_name"), str) and index_entry.get("display_name"):
        return _redact_home_path(str(index_entry["display_name"]))
    if platform == "tui":
        return "TUI local session"
    if platform == "cli":
        return "CLI local session"
    return title or f"{platform} session"


def _session_chat_type(index_entry: dict[str, Any] | None, platform: str) -> str:
    if index_entry and isinstance(index_entry.get("chat_type"), str) and index_entry.get("chat_type"):
        return str(index_entry["chat_type"])
    if platform in {"tui", "cli"}:
        return "local"
    return "unknown"


def _classify_session_origin(source: str, platform: str, index_entry: dict[str, Any] | None = None) -> dict[str, Any]:
    explicit_category = (index_entry or {}).get("category")
    category = explicit_category if explicit_category in {"conversation", "automation", "system", "unknown"} else None
    origin = (source or platform or "").strip().lower()
    if category is None:
        if origin in _CONVERSATION_ORIGINS:
            category = "conversation"
        elif origin in _AUTOMATION_ORIGINS:
            category = "automation"
        elif origin in _SYSTEM_ORIGINS:
            category = "system"
        else:
            category = "unknown"
    label = _normalize_text((index_entry or {}).get("origin_label")) or _ORIGIN_LABELS.get(origin) or (origin if origin else "Unknown")
    explicit_resumable = (index_entry or {}).get("is_resumable")
    # Display category is not a gateway capability: CLI history remains in
    # System, but its stored conversation can still be resumed.
    resumable = explicit_resumable if isinstance(explicit_resumable, bool) else category == "conversation" or origin in _RESUMABLE_ORIGINS
    return {"category": category, "originLabel": label, "isResumable": resumable}


def _build_session_item(
    session_id: str,
    index_entry: dict[str, Any] | None,
    sidecar: dict[str, Any] | None,
    db_row: dict[str, Any] | None,
    live_window_seconds: int,
    recent_messages: list[dict[str, Any]] | None = None,
    todo_plan: dict[str, Any] | None = None,
    profile: str | None = None,
    bot_profiles: list[str] | None = None,
) -> dict[str, Any]:
    sidecar_messages = sidecar.get("messages") if isinstance(sidecar, dict) and isinstance(sidecar.get("messages"), list) else None
    source = str(
        (sidecar or {}).get("platform")
        or (db_row or {}).get("source")
        or (index_entry or {}).get("platform")
        or "unknown"
    )
    platform = str((sidecar or {}).get("platform") or (index_entry or {}).get("platform") or source or "unknown")
    model = str((sidecar or {}).get("model") or (db_row or {}).get("model") or "unknown")
    started_at = (
        _parse_timestamp((sidecar or {}).get("session_start"))
        or _parse_timestamp((db_row or {}).get("started_at"))
        or _parse_timestamp((index_entry or {}).get("created_at"))
    )
    last_active_at = (
        _parse_timestamp((sidecar or {}).get("last_updated"))
        or _parse_timestamp((db_row or {}).get("last_active"))
        or _parse_timestamp((index_entry or {}).get("updated_at"))
        or started_at
    )
    ended_at = _parse_timestamp((db_row or {}).get("ended_at"))
    title = _derive_title(
        sidecar_messages,
        _normalize_text((db_row or {}).get("title")),
        _normalize_text((db_row or {}).get("preview")),
        _normalize_text((index_entry or {}).get("display_name")),
    )
    stored_title = get_chat_title(
        session_id,
        (db_row or {}).get("session_key"),
        (index_entry or {}).get("session_key"),
    )
    if stored_title:
        title = stored_title
    preview = _derive_preview(sidecar_messages, _normalize_text((db_row or {}).get("preview")))
    message_count = max(
        _coerce_int((sidecar or {}).get("message_count"), 0),
        _coerce_int((db_row or {}).get("message_count"), 0),
        len(sidecar_messages or []),
    )
    status = "live" if _is_live(last_active_at, ended_at, live_window_seconds) else ("ended" if ended_at is not None else "idle")
    agent_id = _build_agent_key(source, model)
    trace_mode = _trace_mode_for_artifacts(session_id, db_row)
    origin = _classify_session_origin(source, platform, index_entry)
    return {
        "sessionId": session_id,
        "sessionKey": _normalize_text((db_row or {}).get("session_key") or (index_entry or {}).get("session_key") or session_id),
        "profile": profile or _normalize_text((db_row or {}).get("profile_name")) or None,
        "botProfiles": bot_profiles or [],
        "agentId": agent_id,
        "title": title,
        "source": source,
        "platform": platform,
        "chatType": _session_chat_type(index_entry, platform),
        "displayName": _session_display_name(index_entry, platform, title),
        "model": model,
        "startedAt": started_at,
        "lastActiveAt": last_active_at,
        "endedAt": ended_at,
        "status": status,
        **origin,
        "messageCount": message_count,
        "traceMode": trace_mode,
        "preview": preview,
        "recentMessages": recent_messages or [],
        "todoPlan": todo_plan,
        # Token usage (from SessionDB, fallback to gateway index)
        "inputTokens": _coerce_token_int((db_row or index_entry or {}).get("input_tokens")),
        "outputTokens": _coerce_token_int((db_row or index_entry or {}).get("output_tokens")),
        "cacheReadTokens": _coerce_token_int((db_row or index_entry or {}).get("cache_read_tokens")),
        "cacheWriteTokens": _coerce_token_int((db_row or index_entry or {}).get("cache_write_tokens")),
        "reasoningTokens": _coerce_token_int((db_row or index_entry or {}).get("reasoning_tokens")),
        "estimatedCostUsd": float((db_row or index_entry or {}).get("estimated_cost_usd") or 0.0),
        "costStatus": _normalize_text((db_row or index_entry or {}).get("cost_status")),
    }


def _build_runtime_presence_item(presence: dict[str, Any]) -> dict[str, Any]:
    """Build a temporary live item for a resumed runtime not persisted yet."""
    session_id = str(presence.get("runtimeSessionId") or "").strip()
    source = _normalize_text(presence.get("source")) or "mission-control"
    model = _normalize_text(presence.get("model")) or "unknown"
    title = _normalize_text(presence.get("title")) or "Resumed Mission Control session"
    now = _parse_timestamp(presence.get("updatedAt")) or time.time()
    return {
        "sessionId": session_id,
        "sessionKey": _normalize_text(presence.get("sessionKey")) or None,
        "profile": _normalize_text(presence.get("profile")) or None,
        "agentId": _build_agent_key(source, model),
        "title": title,
        "source": source,
        "platform": source,
        "chatType": "local",
        "displayName": title,
        "model": model,
        "startedAt": now,
        "lastActiveAt": now,
        "endedAt": None,
        "status": "live",
        "category": "conversation",
        "originLabel": _ORIGIN_LABELS.get(source, source),
        "isResumable": True,
        "messageCount": 0,
        "traceMode": _TRACE_MODE_NATIVE,
        "preview": "",
        "recentMessages": [],
        "todoPlan": None,
        "inputTokens": 0,
        "outputTokens": 0,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "reasoningTokens": 0,
        "estimatedCostUsd": 0.0,
        "costStatus": "",
    }


def _overlay_runtime_presence_item(item: dict[str, Any], presence: dict[str, Any]) -> None:
    """Apply one active runtime lease to a display item without touching SessionDB."""
    item["status"] = "live"
    item["endedAt"] = None
    runtime_session_id = str(presence.get("runtimeSessionId") or "").strip()
    if runtime_session_id and runtime_session_id != str(item.get("sessionId") or ""):
        item["runtimeSessionId"] = runtime_session_id
        item["resumedFrom"] = str(presence.get("resumedFrom") or "").strip() or None
    item["lastActiveAt"] = max(
        _parse_timestamp(item.get("lastActiveAt")) or 0,
        _parse_timestamp(presence.get("updatedAt")) or 0,
    )


def _presence_aliases(presence: dict[str, Any]) -> list[str]:
    return [
        value
        for value in (
            presence.get("runtimeSessionId"),
            presence.get("resumedFrom"),
            presence.get("sessionKey"),
        )
        if isinstance(value, str) and value.strip()
    ]


def _presence_matches_profile(presence: dict[str, Any], profile: str | None) -> bool:
    """Keep a profile-scoped runtime lease out of other profiles' snapshots."""
    # Legacy clients omit the owner only for the default store. Treating that
    # omission as a wildcard injects one runtime into every profile and causes
    # a second row beside its canonical conversation in the global picker.
    lease_profile = _normalize_text(presence.get("profile")) or "default"
    return lease_profile == (profile or "default")


def _item_aliases(item: dict[str, Any]) -> list[str]:
    return [
        value
        for value in (
            _normalize_text(item.get("sessionId")),
            _normalize_text(item.get("sessionKey")),
        )
        if value
    ]


def _apply_runtime_presence(
    items: list[dict[str, Any]],
    filters: dict[str, str] | None = None,
    profile: str | None = None,
) -> None:
    """Overlay active resumed runtimes without mutating canonical SessionDB rows."""
    presences = active_runtime_presences()
    if not presences:
        return

    # Resolve exact durable IDs first. A runtime row can share sessionKey with
    # its stored row, so an alias dictionary alone lets it shadow that history.
    by_id = {str(item.get("sessionId") or ""): item for item in items}
    for presence in presences:
        if not _presence_matches_profile(presence, profile):
            continue
        aliases = _presence_aliases(presence)
        if not aliases:
            continue
        durable_refs = [str(presence.get("resumedFrom") or ""), str(presence.get("sessionKey") or "")]
        item = next((by_id.get(ref) for ref in durable_refs if by_id.get(ref) is not None), None)
        if item is None:
            item = by_id.get(str(presence.get("runtimeSessionId") or ""))
        if item is None:
            item = _build_runtime_presence_item(presence)
            if _session_matches_filters(item, filters):
                items.append(item)
                by_id[str(item["sessionId"])] = item
            continue
        runtime = by_id.get(str(presence.get("runtimeSessionId") or ""))
        if runtime is not None and runtime is not item:
            items[:] = [row for row in items if row is not runtime]
        # Keep the canonical row, its history and model. Runtime identity is
        # metadata, not a second selectable conversation.
        _overlay_runtime_presence_item(item, presence)
        for alias in aliases:
            by_id[alias] = item


def _build_session_facets(items: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    facets = {
        "status": {"live": 0, "idle": 0, "ended": 0},
        "category": {"conversation": 0, "automation": 0, "system": 0, "unknown": 0},
        "origin": {},
        "model": {},
    }
    for item in items:
        status = item.get("status")
        if status in facets["status"]:
            facets["status"][status] += 1
        category = item.get("category")
        if category in facets["category"]:
            facets["category"][category] += 1
        origin = str(item.get("source") or "unknown")
        facets["origin"][origin] = facets["origin"].get(origin, 0) + 1
        model = str(item.get("model") or "").strip()
        if model:
            facets["model"][model] = facets["model"].get(model, 0) + 1
    return facets


def _session_matches_filters(item: dict[str, Any], filters: dict[str, str] | None) -> bool:
    if not filters:
        return True

    category = str(filters.get("category") or "all").strip().lower()
    status = str(filters.get("status") or "all").strip().lower()
    origin = str(filters.get("origin") or "").strip().lower()
    model = str(filters.get("model") or "").strip()
    query = str(filters.get("query") or "").strip().lower()
    tab = str(filters.get("tab") or "all").strip().lower()

    if tab == "live":
        status = "live"
    elif tab in {"conversation", "automation", "system", "unknown"}:
        category = tab

    if category != "all" and str(item.get("category") or "").lower() != category:
        return False
    if status != "all" and str(item.get("status") or "").lower() != status:
        return False
    if origin and str(item.get("source") or "").strip().lower() != origin:
        return False
    if model and str(item.get("model") or "").strip() != model:
        return False
    if query:
        haystack = " ".join(
            str(item.get(field) or "")
            for field in (
                "sessionId",
                "title",
                "preview",
                "source",
                "platform",
                "chatType",
                "displayName",
                "model",
                "originLabel",
            )
        ).lower()
        if query not in haystack:
            return False
    return True


def _build_session_tab_counts(items: list[dict[str, Any]], filters: dict[str, str] | None) -> dict[str, int]:
    """Count every top-level view using the same non-tab filters as the list."""
    base_filters = dict(filters or {})
    base_filters.pop("tab", None)
    base_filters.pop("category", None)
    return {
        "all": sum(1 for item in items if _session_matches_filters(item, {**base_filters, "tab": "all"})),
        "live": sum(1 for item in items if _session_matches_filters(item, {**base_filters, "tab": "live"})),
        "conversation": sum(1 for item in items if _session_matches_filters(item, {**base_filters, "tab": "conversation"})),
        "automation": sum(1 for item in items if _session_matches_filters(item, {**base_filters, "tab": "automation"})),
        "system": sum(1 for item in items if _session_matches_filters(item, {**base_filters, "tab": "system"})),
    }


def _collect_agent_sessions(
    live_window_seconds: int = 300,
    limit: int | None = None,
    offset: int = 0,
    session_id: str | None = None,
    include_recent_messages: bool = True,
    filters: dict[str, str] | None = None,
    profile: str | None = None,
    bot_profiles_by_session: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    index_map = _read_gateway_sessions_index(profile)
    if bot_profiles_by_session is None:
        bot_profiles_by_session = _bot_profiles_by_session()
    presence_by_id: dict[str, dict[str, Any]] = {}
    for presence in active_runtime_presences():
        if not _presence_matches_profile(presence, profile):
            continue
        for alias in _presence_aliases(presence):
            presence_by_id.setdefault(alias, presence)
    # _iter_db_session_ids already returns ids ordered by last_active (recency).
    # Preserve that order, but put index-only sessions first. Those entries are
    # normally live gateway sessions that have not reached SessionDB yet; if we
    # append them after a large DB history, a small first page hides the active
    # session entirely.
    db = _try_get_session_db(profile)
    db_rows_by_id: dict[str, dict[str, Any]] = {}
    if session_id:
        # Narrow to a single session for the chat drawer preview. Keep the
        # recency ordering contract; the id either exists or yields nothing.
        #
        # The reference may be a CANONICAL SESSION KEY rather than an id: a
        # platform chat (Discord DM, Telegram) keys its sessions as
        # `agent:<profile>:<platform>:<type>:<chat_id>` while its rows carry
        # timestamp ids, and the drawer holds the key from the last-chat pointer.
        # Matching it against the id list never hits, so resolve it to the owning
        # id first — otherwise the preview comes back empty and the chat cannot be
        # resumed (the gateway has no key resolver either). Resolution picks the
        # newest row for that key, which is the live conversation among the
        # rotations sharing it.
        resolved = session_id
        db_row = None if session_id.startswith("agent:") else _get_db_rich_row(db, resolved)
        if db_row is None:
            candidate_id, _ = _resolve_chat_session(db, session_id)
            if candidate_id:
                resolved = candidate_id
            db_row = _get_db_rich_row(db, resolved)
        if db_row:
            db_rows_by_id[resolved] = db_row
        ordered_ids = [resolved] if db_row or resolved in index_map or _sessions_artifact_exists(resolved, profile) else []
    else:
        db_rows: list[dict[str, Any]] = []
        db_ids = _iter_db_session_ids(profile, db, db_rows)
        db_rows_by_id = {str(row.get("id") or ""): row for row in db_rows if row.get("id")}
        db_id_set = set(db_ids)
        index_only_ids = [sid for sid in index_map.keys() if sid not in db_id_set]
        index_only_ids.sort(
            key=lambda sid: (_parse_timestamp((index_map.get(sid) or {}).get("updated_at")) or 0),
            reverse=True,
        )
        ordered_ids = index_only_ids + db_ids
    # With filters, pagination must happen after item classification. Without
    # filters retain the cheap id-level window used by existing consumers.
    if not filters:
        if offset:
            ordered_ids = ordered_ids[offset:]
        if limit is not None:
            ordered_ids = ordered_ids[:limit]
    try:
        items: list[dict[str, Any]] = []
        for session_id in ordered_ids:
            db_row = db_rows_by_id.get(session_id) or _get_db_rich_row(db, session_id)
            session_messages = _session_preview_messages(db, session_id, profile) if include_recent_messages else None
            recent_messages = _recent_chat_messages(db, session_id, messages=session_messages) if include_recent_messages else []
            todo_plan = _derive_todo_plan(session_messages) if include_recent_messages else None
            item = _build_session_item(
                session_id,
                index_map.get(session_id),
                None,
                db_row,
                live_window_seconds,
                recent_messages,
                todo_plan,
                profile,
                bot_profiles_by_session.get(session_id),
            )
            if presence := presence_by_id.get(session_id):
                _overlay_runtime_presence_item(item, presence)
            if _session_matches_filters(item, filters):
                items.append(item)
        _apply_runtime_presence(items, filters, profile)
        # Items already follow the ordered_ids sequence (recency first). Do NOT
        # re-sort here — the client may also re-sort, but the page boundaries
        # must stay contiguous, which requires a stable single ordering.
        if filters:
            if offset:
                items = items[offset:]
            if limit is not None:
                items = items[:limit]
        return items
    finally:
        _close_session_db(db)


def _collect_snapshot_sessions(
    live_window_seconds: int = 300,
    limit: int | None = None,
    offset: int = 0,
    session_id: str | None = None,
    include_recent_messages: bool = True,
    filters: dict[str, str] | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    """Collect sessions from one profile, or all local profiles for the list."""
    scopes: list[str | None] = [profile] if profile is not None else [None, *_available_profile_names()]
    # Only the first global page needs transcript previews. Read at most the
    # requested page depth from each profile, then merge/sort globally below.
    # Scanning every JSONL transcript before returning 50 rows exceeds the
    # handler's socket deadline and turns a slow list into a proxy 500.
    per_scope_limit = None if filters else ((offset or 0) + limit if limit is not None else None)
    bot_profiles_by_session = _bot_profiles_by_session()
    items: list[dict[str, Any]] = []
    for scope in scopes:
        items.extend(_collect_agent_sessions(
            live_window_seconds=live_window_seconds,
            limit=per_scope_limit,
            offset=0,
            session_id=session_id,
            include_recent_messages=include_recent_messages,
            filters=filters,
            profile=scope,
            bot_profiles_by_session=bot_profiles_by_session,
        ))
    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        item_id = str(item.get("sessionId") or "").strip()
        if item_id:
            deduped[(str(item.get("profile") or "default"), item_id)] = item
    ordered = sorted(deduped.values(), key=lambda item: _parse_timestamp(item.get("lastActiveAt")) or 0, reverse=True)
    if offset:
        ordered = ordered[offset:]
    if limit is not None:
        ordered = ordered[:limit]
    return ordered


def _load_agents_sessions_snapshot_uncached(
    limit: int = 100,
    live_window_seconds: int = 300,
    offset: int = 0,
    session_id: str | None = None,
    include_facets: bool = True,
    include_recent_messages: bool = True,
    filters: dict[str, str] | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    clamped_limit = max(1, min(limit, 500))
    if session_id:
        all_items = _collect_snapshot_sessions(
            live_window_seconds=live_window_seconds, session_id=session_id,
            include_recent_messages=False, profile=profile,
        )
        freshness = {"state": "fresh", "ageSeconds": 0.0}
    else:
        all_items, freshness = _load_sessions_metadata_catalog(profile, live_window_seconds)
    # Status is time-dependent even when durable metadata is not. Reclassify on
    # every response so a cached live row ages to idle without another DB scan.
    all_items = _refresh_catalog_runtime_state(all_items, live_window_seconds, profile, session_id)
    filtered_items = [item for item in all_items if _session_matches_filters(item, filters)]
    visible_items = filtered_items[offset:offset + clamped_limit]
    if include_recent_messages and visible_items:
        visible_items = _hydrate_session_previews(visible_items)
    facets = _build_session_facets(all_items)
    filtered_total = len(filtered_items)
    tab_counts = _build_session_tab_counts(all_items, filters)
    return {
        "success": True,
        "schemaVersion": _SCHEMA_VERSION,
        "available": True,
        "items": visible_items,
        "offset": offset,
        "pagination": {
            "total": filtered_total,
            "offset": offset,
            "limit": clamped_limit,
            "hasMore": offset + len(visible_items) < filtered_total,
        },
        "stats": {
            "totalSessions": len(all_items),
            "liveSessions": facets["status"]["live"],
            "activeAgents": len({item["agentId"] for item in all_items if item.get("status") == "live"}),
        },
        "facets": facets,
        "tabCounts": tab_counts,
        "catalogFreshness": freshness,
    }


_SESSION_SNAPSHOT_CACHE_TTL_SECONDS = 3.0
_SESSION_CATALOG_MAX_STALE_SECONDS = 300.0
_SESSION_SNAPSHOT_CACHE_LOCK = threading.Lock()
_SESSION_CATALOG_CACHE: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]], str | None]] = {}
_SESSION_CATALOG_INFLIGHT: dict[tuple[Any, ...], threading.Event] = {}
_SESSION_CATALOG_FAILURES: dict[tuple[Any, ...], tuple[float, BaseException]] = {}
_SESSION_CATALOG_FAILURE_TTL_SECONDS = 1.0
_SESSION_CATALOG_MAX_ENTRIES = 32


def _scan_sessions_metadata_catalog(profile: str | None, live_window_seconds: int) -> list[dict[str, Any]]:
    started = time.monotonic()
    items = _collect_snapshot_sessions(
        live_window_seconds=live_window_seconds,
        include_recent_messages=False,
        profile=profile,
    )
    _log.info(
        "sessions metadata catalog scan profile=%s sessions=%d elapsed_ms=%.1f",
        profile or "*", len(items), (time.monotonic() - started) * 1000,
    )
    return items


def _finish_catalog_refresh(key: tuple[Any, ...], profile: str | None, live_window_seconds: int) -> BaseException | None:
    error: str | None = None
    failure: BaseException | None = None
    try:
        items = _scan_sessions_metadata_catalog(profile, live_window_seconds)
    except Exception as exc:
        items = []
        failure = exc
        error = type(exc).__name__
        _log.warning("sessions metadata catalog refresh failed profile=%s error=%s", profile or "*", error)
    with _SESSION_SNAPSHOT_CACHE_LOCK:
        previous = _SESSION_CATALOG_CACHE.get(key)
        if error is None:
            _SESSION_CATALOG_CACHE[key] = (time.monotonic(), items, None)
            _SESSION_CATALOG_FAILURES.pop(key, None)
            if len(_SESSION_CATALOG_CACHE) > _SESSION_CATALOG_MAX_ENTRIES:
                oldest = min(_SESSION_CATALOG_CACHE, key=lambda candidate: _SESSION_CATALOG_CACHE[candidate][0])
                _SESSION_CATALOG_CACHE.pop(oldest, None)
                _SESSION_CATALOG_FAILURES.pop(oldest, None)
        elif previous:
            _SESSION_CATALOG_CACHE[key] = (previous[0], previous[1], error)
            _SESSION_CATALOG_FAILURES[key] = (time.monotonic(), failure or RuntimeError(error))
        else:
            _SESSION_CATALOG_FAILURES[key] = (time.monotonic(), failure or RuntimeError(error or "catalog refresh failed"))
        if len(_SESSION_CATALOG_FAILURES) > _SESSION_CATALOG_MAX_ENTRIES:
            oldest_failure = min(_SESSION_CATALOG_FAILURES, key=lambda candidate: _SESSION_CATALOG_FAILURES[candidate][0])
            _SESSION_CATALOG_FAILURES.pop(oldest_failure, None)
        event = _SESSION_CATALOG_INFLIGHT.pop(key, None)
        if event:
            event.set()
    return failure


def _load_sessions_metadata_catalog(
    profile: str | None, live_window_seconds: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Share one lightweight scan across all filters, pages, and limits."""
    if profile is not None and _profile_home(profile) is None:
        return [], {"state": "fresh", "ageSeconds": 0.0}
    key = (profile, live_window_seconds)
    while True:
        now = time.monotonic()
        with _SESSION_SNAPSHOT_CACHE_LOCK:
            cached = _SESSION_CATALOG_CACHE.get(key)
            age = now - cached[0] if cached else None
            if cached and age is not None and age < _SESSION_SNAPSHOT_CACHE_TTL_SECONDS:
                return cached[1], {"state": "fresh", "ageSeconds": round(age, 3)}
            inflight = _SESSION_CATALOG_INFLIGHT.get(key)
            recent_failure = _SESSION_CATALOG_FAILURES.get(key)
            if cached and age is not None and age < _SESSION_CATALOG_MAX_STALE_SECONDS:
                failure_is_recent = bool(recent_failure and now - recent_failure[0] < _SESSION_CATALOG_FAILURE_TTL_SECONDS)
                if inflight is None and not failure_is_recent:
                    event = threading.Event()
                    _SESSION_CATALOG_INFLIGHT[key] = event
                    threading.Thread(
                        target=_finish_catalog_refresh,
                        args=(key, profile, live_window_seconds),
                        daemon=True,
                        name="mc-session-catalog-refresh",
                    ).start()
                freshness = {"state": "stale", "ageSeconds": round(age, 3)}
                if cached[2]:
                    freshness["refreshError"] = cached[2]
                return cached[1], freshness
            if recent_failure and now - recent_failure[0] < _SESSION_CATALOG_FAILURE_TTL_SECONDS and inflight is None:
                raise recent_failure[1]
            if inflight is None:
                inflight = threading.Event()
                _SESSION_CATALOG_INFLIGHT[key] = inflight
                leader = True
            else:
                leader = False
        if not leader:
            if not inflight.wait(timeout=15):
                raise TimeoutError("Mission Control session catalog timed out.")
            continue
        failure = _finish_catalog_refresh(key, profile, live_window_seconds)
        if failure is not None:
            raise failure
        with _SESSION_SNAPSHOT_CACHE_LOCK:
            cached = _SESSION_CATALOG_CACHE.get(key)
        if cached is None:
            if failure is not None:
                raise failure
            raise RuntimeError("Mission Control session catalog refresh failed.")


def _refresh_catalog_runtime_state(
    items: list[dict[str, Any]], live_window_seconds: int, profile: str | None = None,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    refreshed = deepcopy(items)
    resolved_session_ids = {str(item.get("sessionId") or "") for item in refreshed} if session_id else set()
    for item in refreshed:
        ended_at = _parse_timestamp(item.get("endedAt"))
        item["status"] = "live" if _is_live(_parse_timestamp(item.get("lastActiveAt")), ended_at, live_window_seconds) else ("ended" if ended_at is not None else "idle")
    for presence in active_runtime_presences():
        owner = _normalize_text(presence.get("profile")) or "default"
        aliases = set(_presence_aliases(presence))
        match = next((item for item in refreshed if (item.get("profile") or "default") == owner and aliases.intersection(_item_aliases(item))), None)
        if match:
            _overlay_runtime_presence_item(match, presence)
        elif profile is None or owner == profile:
            refreshed.append(_build_runtime_presence_item(presence))
    refreshed.sort(key=lambda item: _parse_timestamp(item.get("lastActiveAt")) or 0, reverse=True)
    if session_id:
        refreshed = [
            item for item in refreshed
            if session_id in {
                *_item_aliases(item),
                _normalize_text(item.get("runtimeSessionId")),
                _normalize_text(item.get("resumedFrom")),
            }
            or str(item.get("sessionId") or "") in resolved_session_ids
        ]
    return refreshed


def _hydrate_session_previews(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read message content only for rows already selected for this page."""
    hydrated = deepcopy(items)
    databases: dict[str, Any] = {}
    try:
        for item in hydrated:
            profile = str(item.get("profile") or "default")
            if profile not in databases:
                databases[profile] = _try_get_session_db(None if profile == "default" else profile)
            db = databases[profile]
            messages = _session_preview_messages(db, str(item.get("sessionId") or ""), None if profile == "default" else profile)
            item["recentMessages"] = _recent_chat_messages(db, str(item.get("sessionId") or ""), messages=messages)
            item["todoPlan"] = _derive_todo_plan(messages)
    finally:
        for db in databases.values():
            _close_session_db(db)
    return hydrated


def load_agents_sessions_snapshot(
    limit: int = 100,
    live_window_seconds: int = 300,
    offset: int = 0,
    session_id: str | None = None,
    include_facets: bool = True,
    include_recent_messages: bool = True,
    filters: dict[str, str] | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Return a short-lived, coalesced snapshot for polling clients.

    Mission Control has several consumers polling the same endpoint. Coalesce
    identical snapshot work and reuse it briefly so concurrent browser tabs do
    not multiply the SessionDB scan. The cache lock is never held while the
    SessionDB query runs: a slow read must not block unrelated cache lookups or
    turn one overloaded request into an API-wide access-control-looking outage.
    """
    started = time.monotonic()
    payload = _load_agents_sessions_snapshot_uncached(
        limit=limit, live_window_seconds=live_window_seconds, offset=offset,
        session_id=session_id, include_facets=include_facets,
        include_recent_messages=include_recent_messages, filters=filters, profile=profile,
    )
    _log.info(
        "sessions snapshot profile=%s returned=%d total=%d elapsed_ms=%.1f freshness=%s",
        profile or "*", len(payload["items"]), payload["pagination"]["total"],
        (time.monotonic() - started) * 1000, payload["catalogFreshness"]["state"],
    )
    return payload


def _query_db_token_aggregates() -> dict[str, Any] | None:
    """Query cumulative token totals and per-model breakdown directly from state.db.

    Returns None if the DB is unavailable.  Single SQL query — no N+1.
    """
    db = _try_get_session_db()
    if db is None:
        return None
    try:
        conn = getattr(db, "_conn", None)
        if conn is None:
            return None
        # Newer Hermes versions keep per-call attribution in
        # ``session_model_usage``. Older databases only have the aggregate
        # ``sessions`` row, so retain a schema-compatible fallback while the
        # live gateway performs its migration.
        has_model_usage = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_model_usage'"
        ).fetchone()
        if has_model_usage:
            rows = conn.execute("""
                SELECT
                    COALESCE(NULLIF(TRIM(model), ''), 'unknown') AS model,
                    COUNT(DISTINCT session_id)                    AS session_count,
                    COALESCE(SUM(input_tokens), 0)                AS input_tokens,
                    COALESCE(SUM(output_tokens), 0)               AS output_tokens,
                    COALESCE(SUM(cache_read_tokens), 0)           AS cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0)          AS cache_write_tokens,
                    COALESCE(SUM(reasoning_tokens), 0)            AS reasoning_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0)        AS estimated_cost_usd,
                    COUNT(DISTINCT CASE
                        WHEN cost_status IN ('actual', 'estimated', 'included')
                             OR estimated_cost_usd > 0
                             OR actual_cost_usd > 0
                        THEN session_id END)                      AS priced_session_count
                FROM session_model_usage
                GROUP BY COALESCE(NULLIF(TRIM(model), ''), 'unknown')
                ORDER BY estimated_cost_usd DESC
            """).fetchall()
        else:
            rows = conn.execute("""
                SELECT
                    COALESCE(NULLIF(TRIM(model), ''), 'unknown') AS model,
                    COUNT(*)                                      AS session_count,
                    COALESCE(SUM(input_tokens), 0)                AS input_tokens,
                    COALESCE(SUM(output_tokens), 0)               AS output_tokens,
                    COALESCE(SUM(cache_read_tokens), 0)            AS cache_read_tokens,
                    COALESCE(SUM(cache_write_tokens), 0)           AS cache_write_tokens,
                    COALESCE(SUM(reasoning_tokens), 0)             AS reasoning_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0)         AS estimated_cost_usd,
                    SUM(CASE
                        WHEN cost_status IN ('actual', 'estimated', 'included')
                             OR actual_cost_usd > 0
                        THEN 1 ELSE 0 END)                         AS priced_session_count
                FROM sessions
                GROUP BY COALESCE(NULLIF(TRIM(model), ''), 'unknown')
                ORDER BY estimated_cost_usd DESC
            """).fetchall()

        by_model: list[dict[str, Any]] = []
        totals = {
            "inputTokens": 0, "outputTokens": 0,
            "cacheReadTokens": 0, "cacheWriteTokens": 0,
            "reasoningTokens": 0, "totalTokens": 0,
            "estimatedCostUsd": 0.0, "sessionCount": 0,
            "pricedSessionCount": 0,
        }
        for r in rows:
            d = dict(r)
            model = d["model"]
            inp = max(0, int(d["input_tokens"] or 0))
            out = max(0, int(d["output_tokens"] or 0))
            cr  = max(0, int(d["cache_read_tokens"] or 0))
            cw  = max(0, int(d["cache_write_tokens"] or 0))
            rea = max(0, int(d["reasoning_tokens"] or 0))
            cost = max(0.0, float(d["estimated_cost_usd"] or 0.0))
            # Reasoning is a detail of output, not an additional token bucket.
            total = inp + out + cr + cw
            priced = int(d["priced_session_count"] or 0)
            by_model.append({
                "model": model,
                "inputTokens": inp, "outputTokens": out,
                "cacheReadTokens": cr, "cacheWriteTokens": cw,
                "reasoningTokens": rea, "totalTokens": total,
                "estimatedCostUsd": round(cost, 6),
                "sessionCount": d["session_count"],
                "pricedSessionCount": priced,
            })
            totals["inputTokens"] += inp
            totals["outputTokens"] += out
            totals["cacheReadTokens"] += cr
            totals["cacheWriteTokens"] += cw
            totals["reasoningTokens"] += rea
            totals["totalTokens"] += total
            totals["estimatedCostUsd"] += cost
            totals["sessionCount"] += d["session_count"]
            totals["pricedSessionCount"] += priced

        totals["estimatedCostUsd"] = round(totals["estimatedCostUsd"], 6)
        return {"totals": totals, "byModel": by_model}
    except Exception:
        _log.debug("DB aggregate query failed", exc_info=True)
        return None
    finally:
        _close_session_db(db)


def load_sessions_usage(live_window_seconds: int = 300) -> dict[str, Any]:
    """Aggregate token usage and cost across all sessions, with per-model breakdown.

    Prefers a single aggregate SQL query on state.db (fast, covers ALL 1100+
    sessions).  Falls back to the slower per-session Python loop only when the
    DB is unavailable.
    """
    db_result = _query_db_token_aggregates()
    if db_result is not None:
        return {
            "success": True,
            "available": True,
            "totals": db_result["totals"],
            "byModel": db_result["byModel"],
        }

    # Fallback: iterate sessions in Python (slower, limited by _collect_agent_sessions)
    all_items = _collect_agent_sessions(live_window_seconds=live_window_seconds)
    totals = {
        "inputTokens": 0,
        "outputTokens": 0,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "reasoningTokens": 0,
        "totalTokens": 0,
        "estimatedCostUsd": 0.0,
        "sessionCount": len(all_items),
        "pricedSessionCount": 0,
    }
    by_model: dict[str, dict[str, Any]] = {}
    for item in all_items:
        inp = max(0, int(item.get("inputTokens", 0) or 0))
        out = max(0, int(item.get("outputTokens", 0) or 0))
        cache_r = max(0, int(item.get("cacheReadTokens", 0) or 0))
        cache_w = max(0, int(item.get("cacheWriteTokens", 0) or 0))
        reasoning = max(0, int(item.get("reasoningTokens", 0) or 0))
        cost = max(0.0, float(item.get("estimatedCostUsd", 0.0) or 0.0))
        total = inp + out + cache_r + cache_w
        totals["inputTokens"] += inp
        totals["outputTokens"] += out
        totals["cacheReadTokens"] += cache_r
        totals["cacheWriteTokens"] += cache_w
        totals["reasoningTokens"] += reasoning
        totals["totalTokens"] += total
        totals["estimatedCostUsd"] += cost
        if item.get("costStatus") in {"actual", "estimated", "included"}:
            totals["pricedSessionCount"] += 1
        model = item.get("model", "unknown")
        bucket = by_model.get(model)
        if bucket is None:
            bucket = {
                "model": model,
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 0,
                "totalTokens": 0,
                "estimatedCostUsd": 0.0,
                "sessionCount": 0,
                "pricedSessionCount": 0,
            }
            by_model[model] = bucket
        bucket["inputTokens"] += inp
        bucket["outputTokens"] += out
        bucket["cacheReadTokens"] += cache_r
        bucket["cacheWriteTokens"] += cache_w
        bucket["reasoningTokens"] += reasoning
        bucket["totalTokens"] += total
        bucket["estimatedCostUsd"] += cost
        bucket["sessionCount"] += 1
        if item.get("costStatus") in {"actual", "estimated", "included"}:
            bucket["pricedSessionCount"] += 1
    # Sort by cost descending
    breakdown = sorted(by_model.values(), key=lambda b: b["estimatedCostUsd"], reverse=True)
    # Round cost to 6 decimal places
    totals["estimatedCostUsd"] = round(totals["estimatedCostUsd"], 6)
    for b in breakdown:
        b["estimatedCostUsd"] = round(b["estimatedCostUsd"], 6)
    return {
        "success": True,
        "available": True,
        "totals": totals,
        "byModel": breakdown,
    }


def load_agents_snapshot(live_window_seconds: int = 300) -> dict[str, Any]:
    # Agent registry only needs aggregate fields. Loading four recent messages
    # for every historical session here needlessly builds a ~1 MB payload and
    # makes concurrent dashboard polls compete for SessionDB and socket writes.
    sessions_snapshot = load_agents_sessions_snapshot(
        limit=10000,
        live_window_seconds=live_window_seconds,
        include_facets=False,
        include_recent_messages=False,
    )
    groups: dict[str, dict[str, Any]] = {}
    for item in sessions_snapshot["items"]:
        agent_id = item["agentId"]
        group = groups.get(agent_id)
        if group is None:
            groups[agent_id] = {
                "agentId": agent_id,
                "source": item["source"],
                "model": item["model"],
                "label": f"{item['source']} / {item['model']}",
                "totalSessions": 1,
                "liveSessions": 1 if item["status"] == "live" else 0,
                "lastActiveAt": item.get("lastActiveAt"),
                "traceMode": item["traceMode"],
            }
            continue
        group["totalSessions"] += 1
        if item["status"] == "live":
            group["liveSessions"] += 1
        group["lastActiveAt"] = max(group.get("lastActiveAt") or 0, item.get("lastActiveAt") or 0) or None
        trace_modes = {group["traceMode"], item["traceMode"]}
        if _TRACE_MODE_NATIVE in trace_modes:
            group["traceMode"] = _TRACE_MODE_NATIVE
        elif _TRACE_MODE_TRANSCRIPT in trace_modes:
            group["traceMode"] = _TRACE_MODE_TRANSCRIPT
        else:
            group["traceMode"] = _TRACE_MODE_UNAVAILABLE
    items = sorted(groups.values(), key=lambda item: ((item.get("liveSessions") or 0), (item.get("lastActiveAt") or 0)), reverse=True)
    return {
        "success": True,
        "schemaVersion": _SCHEMA_VERSION,
        "available": True,
        "capabilities": {
            "trace": {
                "stream": True,
                "compact": True,
                "namedSseTraceEvent": True,
            },
            "traceModes": [_TRACE_MODE_NATIVE, _TRACE_MODE_TRANSCRIPT, _TRACE_MODE_UNAVAILABLE],
        },
        "items": items,
    }


def _normalize_trace_session_ref(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if not item:
        return None
    return {
        "sessionId": item.get("sessionId"),
        "agentId": item.get("agentId"),
        "title": item.get("title"),
        "model": item.get("model"),
        "source": item.get("source"),
        "startedAt": item.get("startedAt"),
        "lastActiveAt": item.get("lastActiveAt"),
    }


def _has_error_value(value: Any) -> bool:
    return value not in (None, "", False)


def _tool_result_status(raw_content: str) -> tuple[str, str]:
    text = raw_content.strip()
    if not text:
        return "good", "completed"
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            status = parsed.get("status")
            status_text = status.lower() if isinstance(status, str) else ""
            if parsed.get("success") is False or parsed.get("ok") is False:
                return "bad", "failed"
            if isinstance(parsed.get("exit_code"), int) and parsed.get("exit_code") != 0:
                return "bad", "failed"
            if status_text in {"error", "failed"}:
                return "bad", "failed"
            if _has_error_value(parsed.get("error")):
                return "bad", "failed"
            return "good", "completed"
    except Exception:
        pass
    lower = text.lower()
    if "traceback" in lower or "error:" in lower:
        return "bad", "failed"
    return "good", "completed"


def _build_sequence_edges(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    for index in range(1, len(events)):
        edges.append({"from": events[index - 1]["id"], "to": events[index]["id"], "kind": "sequence"})
    event_by_id = {event["id"]: event for event in events}
    for event in events:
        parent = event.get("parentEventId")
        if parent and parent in event_by_id:
            edges.append({"from": parent, "to": event["id"], "kind": "parent"})
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for edge in edges:
        key = (edge["from"], edge["to"], edge["kind"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(edge)
    return deduped


def _slice_trace_payload(payload: dict[str, Any], limit: int) -> dict[str, Any]:
    if limit <= 0:
        return payload
    events = payload["events"]
    if len(events) <= limit:
        return payload
    visible_events = events[-limit:]
    visible_ids = {event["id"] for event in visible_events}
    payload["events"] = visible_events
    payload["nodes"] = [node for node in payload["nodes"] if node["id"] in visible_ids]
    payload["edges"] = [edge for edge in payload["edges"] if edge["from"] in visible_ids and edge["to"] in visible_ids]
    payload["stats"] = _trace_stats(payload["events"], payload["session"])
    return payload


def _trace_stats(events: list[dict[str, Any]], session_ref: dict[str, Any] | None) -> dict[str, Any]:
    turns = {event.get("turnId", 0) for event in events if event.get("turnId")}
    timestamps = [event.get("timestamp") for event in events if isinstance(event.get("timestamp"), (int, float))]
    duration_seconds = 0
    if timestamps:
        duration_seconds = max(0, int(max(timestamps) - min(timestamps)))
    elif session_ref:
        start = session_ref.get("startedAt")
        end = session_ref.get("lastActiveAt")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            duration_seconds = max(0, int(end - start))
    return {
        "turns": len(turns),
        "toolCalls": len([event for event in events if event.get("type") == "tool_call_started"]),
        "skills": len([event for event in events if event.get("type") == "skill_used"]),
        "thoughts": len([event for event in events if event.get("type") == "thought"]),
        "errors": len([event for event in events if event.get("tone") == "bad"]),
        "durationSeconds": duration_seconds,
    }


def _extract_trace_reasoning(message: dict[str, Any]) -> str:
    direct = message.get("reasoning") or message.get("reasoning_content")
    if direct:
        return _normalize_text(direct)

    details = message.get("reasoning_details")
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except (json.JSONDecodeError, TypeError):
            details = [details]
    if isinstance(details, dict):
        details = [details]
    if not isinstance(details, list):
        return ""

    parts: list[str] = []
    for item in details:
        if isinstance(item, str):
            text = item
        elif isinstance(item, dict):
            candidate = next(
                (item.get(key) for key in ("thinking", "text", "summary") if isinstance(item.get(key), str)),
                None,
            )
            text = candidate if isinstance(candidate, str) else ""
        else:
            text = ""
        if text.strip():
            parts.append(text)
    return "\n\n".join(parts)


def _build_trace_from_messages(
    session_item: dict[str, Any] | None,
    messages: list[dict[str, Any]],
    trace_mode: str,
    limit: int,
    compact: bool,
    warnings: list[str] | None = None,
    handoff_id: str | None = None,
) -> dict[str, Any]:
    trace_warnings = list(warnings or [])
    if handoff_id:
        marker = f"handoff_id: {handoff_id.strip()}"
        start_index = next(
            (
                index
                for index, message in enumerate(messages)
                if marker in _normalize_text(message.get("content"))
            ),
            None,
        )
        if start_index is None:
            messages = []
            trace_warnings.append(f"Handoff {handoff_id} was not found in this session transcript.")
        else:
            end_index = next(
                (
                    index
                    for index in range(start_index + 1, len(messages))
                    if str(messages[index].get("role") or "") == "user"
                ),
                len(messages),
            )
            messages = messages[start_index:end_index]

    session_ref = _normalize_trace_session_ref(session_item)
    base_ts = None
    if session_ref:
        base_ts = session_ref.get("startedAt") or session_ref.get("lastActiveAt")
    if not isinstance(base_ts, (int, float)):
        base_ts = time.time()

    events: list[dict[str, Any]] = []
    pending_calls: dict[str, dict[str, Any]] = {}
    turn_id = 0
    event_index = 0

    def next_id(prefix: str) -> str:
        nonlocal event_index
        event_index += 1
        return f"{prefix}_{event_index}"

    def append_event(event: dict[str, Any]) -> None:
        if compact:
            for field in ("detail", "request", "response"):
                if isinstance(event.get(field), str):
                    event[field] = _compact_text(event[field])
        events.append(event)

    for message_index, raw_message in enumerate(messages):
        message = raw_message if isinstance(raw_message, dict) else {}
        role = str(message.get("role") or "")
        starts_new_turn = role == "user"
        if starts_new_turn:
            turn_id += 1
        elif turn_id == 0:
            turn_id = 1

        timestamp = _parse_timestamp(message.get("timestamp"))
        if timestamp is None:
            timestamp = base_ts + message_index

        content = _normalize_text(message.get("content"))
        reasoning = _extract_trace_reasoning(message)

        if starts_new_turn:
            append_event({
                "id": next_id("evt"),
                "type": "turn_started",
                "label": f"Turn {turn_id} started",
                "detail": content or f"Turn {turn_id}",
                "tone": "good",
                "status": "completed",
                "timestamp": timestamp,
                "sessionId": session_ref.get("sessionId") if session_ref else "",
                "turnId": turn_id,
            })
            append_event({
                "id": next_id("evt"),
                "type": "user_message",
                "label": "User message",
                "detail": content,
                "tone": "good",
                "status": "completed",
                "timestamp": timestamp,
                "sessionId": session_ref.get("sessionId") if session_ref else "",
                "turnId": turn_id,
            })
            continue

        if role == "assistant" and reasoning.strip():
            append_event({
                "id": next_id("evt"),
                "type": "thought",
                "label": "Model reasoning",
                "detail": reasoning,
                "tone": "good",
                "status": "completed",
                "timestamp": timestamp,
                "sessionId": session_ref.get("sessionId") if session_ref else "",
                "turnId": turn_id,
            })

        tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []
        if role == "assistant" and tool_calls:
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                tool_name = str(function.get("name") or message.get("tool_name") or "tool")
                call_id = str(call.get("call_id") or call.get("id") or message.get("tool_call_id") or next_id("call"))
                request = _normalize_text(function.get("arguments"))
                start_event = {
                    "id": next_id("evt"),
                    "type": "tool_call_started",
                    "label": f"Tool: {tool_name}",
                    "detail": request or f"Calling {tool_name}",
                    "tone": "good",
                    "status": "running",
                    "timestamp": timestamp,
                    "sessionId": session_ref.get("sessionId") if session_ref else "",
                    "turnId": turn_id,
                    "toolName": tool_name,
                    "callId": call_id,
                    "request": request or None,
                }
                pending_calls[call_id] = start_event
                append_event(start_event)
                if tool_name in _SKILL_TOOL_NAMES:
                    append_event({
                        "id": next_id("evt"),
                        "type": "skill_used",
                        "label": f"Skill tool: {tool_name}",
                        "detail": request or tool_name,
                        "tone": "good",
                        "status": "completed",
                        "timestamp": timestamp,
                        "sessionId": session_ref.get("sessionId") if session_ref else "",
                        "turnId": turn_id,
                        "toolName": tool_name,
                        "callId": call_id,
                        "skillName": tool_name,
                        "parentEventId": start_event["id"],
                        "request": request or None,
                    })

        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            pending = pending_calls.get(call_id)
            tool_name = str(message.get("tool_name") or (pending or {}).get("toolName") or "tool")
            tone, status = _tool_result_status(content)
            append_event({
                "id": next_id("evt"),
                "type": "tool_call_completed",
                "label": f"Tool result: {tool_name}",
                "detail": content,
                "tone": tone,
                "status": status,
                "timestamp": timestamp,
                "sessionId": session_ref.get("sessionId") if session_ref else "",
                "turnId": turn_id,
                "toolName": tool_name,
                "callId": call_id or None,
                "parentEventId": (pending or {}).get("id"),
                "response": content or None,
                "request": (pending or {}).get("request"),
            })
            continue

        if role == "assistant" and content.strip():
            append_event({
                "id": next_id("evt"),
                "type": "assistant_response",
                "label": "Assistant response",
                "detail": content,
                "tone": "good",
                "status": "completed",
                "timestamp": timestamp,
                "sessionId": session_ref.get("sessionId") if session_ref else "",
                "turnId": turn_id,
            })

    nodes = [
        {
            "id": event["id"],
            "kind": event["type"],
            "label": event["label"],
            "status": event.get("status") or ("failed" if event.get("tone") == "bad" else "completed"),
            "turnId": event["turnId"],
            "timestamp": event["timestamp"],
        }
        for event in events
    ]
    payload = {
        "success": True,
        "schemaVersion": _SCHEMA_VERSION,
        "available": bool(session_ref),
        "mode": "live" if session_item and session_item.get("status") == "live" else "post",
        "traceMode": trace_mode,
        "session": session_ref,
        "events": events,
        "nodes": nodes,
        "edges": _build_sequence_edges(events),
        "stats": _trace_stats(events, session_ref),
        "warnings": trace_warnings,
    }
    return _slice_trace_payload(payload, limit)


def _build_trace_from_transcript(
    session_id: str,
    limit: int = 300,
    compact: bool = False,
    profile: str | None = None,
    handoff_id: str | None = None,
) -> dict[str, Any] | None:
    session_item = next((item for item in _collect_agent_sessions(include_recent_messages=False, profile=profile) if item["sessionId"] == session_id), None)
    jsonl_rows = _read_session_jsonl(session_id, profile)
    if jsonl_rows:
        messages = [row for row in jsonl_rows if row.get("role") != "session_meta"]
        if messages:
            return _build_trace_from_messages(
                session_item,
                messages,
                trace_mode=_TRACE_MODE_TRANSCRIPT,
                limit=limit,
                compact=compact,
                warnings=["Native tool-call trace unavailable; built from transcript artifacts."],
                handoff_id=handoff_id,
            )
    return None


def _build_trace_native(
    session_id: str,
    limit: int = 300,
    compact: bool = False,
    profile: str | None = None,
    handoff_id: str | None = None,
) -> dict[str, Any] | None:
    db = _try_get_session_db(profile)
    try:
        if db is None:
            return None
        messages = _get_db_messages(db, session_id)
        if not messages:
            return None
        row = _get_db_rich_row(db, session_id)
        session_item = _build_session_item(session_id, _read_gateway_sessions_index(profile).get(session_id), None, row, 300)
        return _build_trace_from_messages(session_item, messages, trace_mode=_TRACE_MODE_NATIVE, limit=limit, compact=compact, handoff_id=handoff_id)
    finally:
        _close_session_db(db)


def _fallback_unavailable_trace(session_id: str | None, reason: str) -> dict[str, Any]:
    session_item = None
    if session_id:
        session_item = next((item for item in _collect_agent_sessions(include_recent_messages=False) if item["sessionId"] == session_id), None)
    return {
        "success": True,
        "schemaVersion": _SCHEMA_VERSION,
        "available": False,
        "mode": "post",
        "traceMode": _TRACE_MODE_UNAVAILABLE,
        "session": _normalize_trace_session_ref(session_item),
        "events": [],
        "nodes": [],
        "edges": [],
        "stats": {
            "turns": 0,
            "toolCalls": 0,
            "skills": 0,
            "thoughts": 0,
            "errors": 0,
            "durationSeconds": 0,
        },
        "warnings": [reason],
    }


def _pick_default_session_id() -> str | None:
    snapshot = load_agents_sessions_snapshot(limit=10000, include_recent_messages=False)
    items = snapshot["items"]
    if not items:
        return None
    live_items = [item for item in items if item.get("status") == "live"]
    candidate_pool = live_items or items
    rich = next((item for item in candidate_pool if item.get("messageCount", 0) >= 4), None)
    chosen = rich or candidate_pool[0]
    return chosen.get("sessionId")


def load_agent_trace_snapshot(
    session_id: str | None = None,
    limit: int = 300,
    compact: bool = False,
    profile: str | None = None,
    handoff_id: str | None = None,
) -> dict[str, Any]:
    resolved_session_id = session_id or _pick_default_session_id()
    if not resolved_session_id:
        return _fallback_unavailable_trace(None, "No session artifacts were found for Mission Control trace.")

    native = _build_trace_native(
        resolved_session_id,
        limit=limit,
        compact=compact,
        profile=profile,
        handoff_id=handoff_id,
    )
    if native is not None:
        return native

    transcript = _build_trace_from_transcript(
        resolved_session_id,
        limit=limit,
        compact=compact,
        profile=profile,
        handoff_id=handoff_id,
    )
    if transcript is not None:
        return transcript

    return _fallback_unavailable_trace(resolved_session_id, "No transcript or native trace data available for this session.")
