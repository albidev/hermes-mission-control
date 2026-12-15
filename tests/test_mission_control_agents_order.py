import importlib.util
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).resolve().parents[1] / "server" / "mission_control_agents.py"
SPEC = importlib.util.spec_from_file_location("mission_control_agents_order_test", MODULE_PATH)
assert SPEC and SPEC.loader
mission_control_agents = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = mission_control_agents
SPEC.loader.exec_module(mission_control_agents)


class MissionControlSessionOrderTests(unittest.TestCase):
    def setUp(self):
        with mission_control_agents._SESSION_SNAPSHOT_CACHE_LOCK:
            mission_control_agents._SESSION_CATALOG_CACHE.clear()
            mission_control_agents._SESSION_CATALOG_INFLIGHT.clear()
            mission_control_agents._SESSION_CATALOG_FAILURES.clear()

    def test_rich_row_uses_public_session_list_query(self):
        expected = {"id": "session-1", "message_count": 14, "estimated_cost_usd": 0.25}

        class PublicApiOnlyDb:
            def list_sessions_rich(self, **kwargs):
                self.kwargs = kwargs
                return [{"id": "session-1-extra"}, expected]

        db = PublicApiOnlyDb()
        actual = mission_control_agents._get_db_rich_row(db, "session-1")

        self.assertEqual(actual, expected)
        self.assertEqual(db.kwargs["id_query"], "session-1")
        self.assertTrue(db.kwargs["include_children"])
        self.assertTrue(db.kwargs["include_archived"])
        self.assertTrue(db.kwargs["include_hidden"])
        self.assertTrue(db.kwargs["compact_rows"])

    def test_rich_row_falls_back_to_public_get_session(self):
        expected = {"id": "session-2", "title": "Recovered title"}

        class PublicApiOnlyDb:
            def list_sessions_rich(self, **kwargs):
                return [{"id": "other-session"}]

            def get_session(self, session_id):
                self.asserted_session_id = session_id
                return expected

        db = PublicApiOnlyDb()
        self.assertEqual(mission_control_agents._get_db_rich_row(db, "session-2"), expected)
        self.assertEqual(db.asserted_session_id, "session-2")

    def test_agent_trace_extracts_reasoning_from_bot_reasoning_details(self):
        payload = mission_control_agents._build_trace_from_messages(
            {"sessionId": "bot-session", "status": "live"},
            [{
                "role": "assistant",
                "content": "",
                "reasoning_details": json.dumps([{
                    "type": "thinking",
                    "thinking": "I should inspect the repository before acting.",
                    "signature": "provider-private-signature",
                }]),
                "timestamp": 1789047541.0,
            }],
            trace_mode="native",
            limit=50,
            compact=True,
        )

        thoughts = [event for event in payload["events"] if event["type"] == "thought"]
        self.assertEqual(len(thoughts), 1)
        self.assertEqual(thoughts[0]["detail"], "I should inspect the repository before acting.")
        self.assertNotIn("provider-private-signature", thoughts[0]["detail"])

    def test_profile_scope_filters_before_pagination_and_ignores_handoff_participation(self):
        rows = {
            None: [{"sessionId": "default-handoff", "profile": None, "botProfiles": ["botmaker"],
                    "status": "ended", "category": "conversation", "title": "botmaker handoff", "lastActiveAt": 30}],
            "botmaker": [
                {"sessionId": "bot-newer", "profile": "botmaker", "botProfiles": [], "status": "ended",
                 "category": "conversation", "title": "botmaker chat", "lastActiveAt": 20},
                {"sessionId": "bot-older", "profile": "botmaker", "botProfiles": [], "status": "idle",
                 "category": "conversation", "title": "botmaker chat", "lastActiveAt": 10},
            ],
        }

        def collect(**kwargs):
            items = [item for item in rows.get(kwargs["profile"], [])
                     if mission_control_agents._session_matches_filters(item, kwargs.get("filters"))]
            return items[kwargs.get("offset", 0):][:kwargs["limit"]] if kwargs.get("limit") is not None else items

        with patch.object(mission_control_agents, "_collect_agent_sessions", side_effect=collect), \
             patch.object(mission_control_agents, "_available_profile_names", return_value=["botmaker"]):
            first = mission_control_agents._load_agents_sessions_snapshot_uncached(
                limit=1, offset=0, filters={"tab": "conversation"}, profile="botmaker")
            second = mission_control_agents._load_agents_sessions_snapshot_uncached(
                limit=1, offset=1, filters={"tab": "conversation"}, profile="botmaker")
            live = mission_control_agents._load_agents_sessions_snapshot_uncached(
                limit=1, filters={"tab": "live"}, profile="botmaker")
            global_view = mission_control_agents._load_agents_sessions_snapshot_uncached(
                limit=1, filters={"tab": "conversation"})

        self.assertEqual([item["sessionId"] for item in first["items"]], ["bot-newer"])
        self.assertEqual([item["sessionId"] for item in second["items"]], ["bot-older"])
        self.assertEqual(first["pagination"]["total"], 2)
        self.assertTrue(first["pagination"]["hasMore"])
        self.assertFalse(second["pagination"]["hasMore"])
        self.assertEqual(first["stats"]["totalSessions"], 2)
        self.assertEqual(first["tabCounts"]["conversation"], 2)
        self.assertEqual(live["pagination"]["total"], 0)
        self.assertEqual(global_view["pagination"]["total"], 3)

    def test_canonical_transcript_uses_requested_profile_scope(self):
        calls = []

        class FakeDb:
            def list_sessions_rich(self, **kwargs):
                return []

            def resolve_resume_session_id(self, session_id):
                return session_id

            def get_resume_conversations(self, session_id):
                return [], [{
                    "_row_id": 77,
                    "role": "assistant",
                    "content": "Example Bot reply",
                    "timestamp": 1789047549.0,
                }]

        def open_db(profile=None):
            calls.append(profile)
            return FakeDb()

        with patch.object(mission_control_agents, "_try_get_session_db", side_effect=open_db):
            payload = mission_control_agents.load_chat_transcript(
                "bot-session", "bot-session-key", profile="example-bot"
            )

        self.assertEqual(calls, ["example-bot"])
        self.assertEqual(payload["sessionId"], "bot-session-key")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["messages"][0]["content"], "Example Bot reply")

    def test_session_preview_resolves_a_canonical_session_key_to_its_id(self):
        """A platform chat keys its sessions canonically
        (`agent:<profile>:<platform>:<type>:<chat_id>`) while the rows carry
        timestamp ids, so filtering the id list by the key never hits: the preview
        came back empty and the chat could not be resumed."""

        class FakeDb:
            def list_sessions_rich(self, **kwargs):
                # Mirrors SessionDB: a session_key query resolves, an id query does not.
                if kwargs.get("session_key") == "agent:main:discord:dm:123":
                    return [{"id": "20260913_152827_5ed6a5cf"}]
                return []

            def get_session(self, session_id):
                return {"id": session_id, "source": "discord", "message_count": 78}

            def resolve_resume_session_id(self, session_id):
                return session_id

            def get_resume_conversations(self, session_id):
                return [], [{"_row_id": 1, "role": "user", "content": "ciao"}]

        with patch.object(mission_control_agents, "_try_get_session_db", return_value=FakeDb()), \
             patch.object(mission_control_agents, "_iter_db_session_ids",
                          return_value=["20260913_152827_5ed6a5cf"]):
            payload = mission_control_agents.load_agents_sessions_snapshot(
                limit=1, offset=0, session_id="agent:main:discord:dm:123"
            )

        items = payload.get("items") or []
        self.assertEqual(len(items), 1, "the key must resolve to the owning session")
        self.assertEqual(items[0]["sessionId"], "20260913_152827_5ed6a5cf")

    def test_session_preview_still_filters_by_a_plain_id(self):
        """The id path must not gain a resolver round trip or change its result."""

        class FakeDb:
            def list_sessions_rich(self, **kwargs):
                return []

            def get_session(self, session_id):
                return {"id": session_id, "source": "tui", "message_count": 3}

            def resolve_resume_session_id(self, session_id):
                return session_id

            def get_resume_conversations(self, session_id):
                return [], [{"_row_id": 2, "role": "user", "content": "hi"}]

        with patch.object(mission_control_agents, "_try_get_session_db", return_value=FakeDb()), \
             patch.object(mission_control_agents, "_iter_db_session_ids",
                          return_value=["20260913_120000_aaaaaa"]):
            payload = mission_control_agents.load_agents_sessions_snapshot(
                limit=1, offset=0, session_id="20260913_120000_aaaaaa"
            )

        items = payload.get("items") or []
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["sessionId"], "20260913_120000_aaaaaa")

    def test_tool_rows_expose_the_result_separately_from_the_arguments(self):
        """A tool row's `content` is the RESULT. The client reads `content` as the input
        fallback and the result from `result_text`, so emitting the result as `content`
        rendered the output under the label "Input" and left "Output" empty."""

        class FakeDb:
            def resolve_resume_session_id(self, session_id):
                return session_id

            def get_resume_conversations(self, session_id):
                return [], [
                    {
                        "_row_id": 1,
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "call_a",
                            "function": {"name": "skill_view", "arguments": '{"name":"graphify"}'},
                        }],
                    },
                    {
                        "_row_id": 2,
                        "role": "tool",
                        "tool_call_id": "call_a",
                        "tool_name": "skill_view",
                        "content": '{"success":true,"description":"long result"}',
                    },
                ]

        with patch.object(mission_control_agents, "_try_get_session_db", return_value=FakeDb()):
            payload = mission_control_agents.load_chat_transcript("s", "s")

        tool_row = next(m for m in payload["messages"] if m["role"] == "tool")
        self.assertEqual(tool_row["result_text"], '{"success":true,"description":"long result"}')
        self.assertEqual(tool_row["content"], '{"name":"graphify"}')

    def test_tool_rows_without_a_matching_call_still_carry_their_result(self):
        class FakeDb:
            def resolve_resume_session_id(self, session_id):
                return session_id

            def get_resume_conversations(self, session_id):
                return [], [{
                    "_row_id": 5,
                    "role": "tool",
                    "tool_call_id": "call_missing",
                    "tool_name": "terminal",
                    "content": '{"output":"done"}',
                }]

        with patch.object(mission_control_agents, "_try_get_session_db", return_value=FakeDb()):
            payload = mission_control_agents.load_chat_transcript("s", "s")

        tool_row = next(m for m in payload["messages"] if m["role"] == "tool")
        self.assertEqual(tool_row["result_text"], '{"output":"done"}', "the result must survive a missing call")
        self.assertEqual(tool_row["content"], "", "no arguments are known, but never the result")

    def test_non_tool_rows_keep_content_untouched(self):
        class FakeDb:
            def resolve_resume_session_id(self, session_id):
                return session_id

            def get_resume_conversations(self, session_id):
                return [], [
                    {"_row_id": 1, "role": "user", "content": "hello"},
                    {"_row_id": 2, "role": "assistant", "content": "the reply"},
                ]

        with patch.object(mission_control_agents, "_try_get_session_db", return_value=FakeDb()):
            payload = mission_control_agents.load_chat_transcript("s", "s")

        self.assertEqual(payload["messages"][0]["content"], "hello")
        self.assertEqual(payload["messages"][1]["content"], "the reply")
        self.assertNotIn("result_text", payload["messages"][0])

    def test_runtime_presence_overlays_canonical_session_key_in_its_profile(self):
        canonical = {
            "sessionId": "stored-bot-session",
            "sessionKey": "stored-bot-session",
            "profile": "example-bot",
            "status": "idle",
            "endedAt": 1,
            "lastActiveAt": 1,
            "messageCount": 42,
        }
        presence = {
            "runtimeSessionId": "runtime-alias",
            "resumedFrom": "stored-bot-session",
            "sessionKey": "stored-bot-session",
            "profile": "example-bot",
            "updatedAt": 2,
            "source": "mission-control",
        }
        with patch.object(mission_control_agents, "active_runtime_presences", return_value=[presence]):
            items = [dict(canonical)]
            mission_control_agents._apply_runtime_presence(items, profile="example-bot")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["messageCount"], 42)
            self.assertEqual(items[0]["runtimeSessionId"], "runtime-alias")
            self.assertEqual(items[0]["status"], "live")

            default_items = []
            mission_control_agents._apply_runtime_presence(default_items, profile=None)
            self.assertEqual(default_items, [])

    def test_agent_trace_uses_requested_profile_scope(self):
        calls = []

        class FakeDb:
            def get_messages(self, session_id):
                return [{"role": "assistant", "content": "Bot trace reply", "timestamp": 1789047549.0}]

            def _get_session_rich_row(self, session_id, **kwargs):
                return {"id": session_id, "title": "Bot Chat"}

            def close(self):
                pass

        def open_db(profile=None):
            calls.append(profile)
            return FakeDb()

        with (
            patch.object(mission_control_agents, "_try_get_session_db", side_effect=open_db),
            patch.object(mission_control_agents, "_read_gateway_sessions_index", return_value={}),
        ):
            payload = mission_control_agents.load_agent_trace_snapshot(
                session_id="bot-session", profile="example-bot", limit=20, compact=True
            )

        self.assertEqual(calls, ["example-bot"])
        self.assertTrue(payload["available"])
        self.assertEqual(payload["traceMode"], "native")
        self.assertGreater(len(payload["events"]), 0)

    def test_agent_trace_filters_to_requested_handoff_and_keeps_reasoning_and_tools(self):
        messages = [
            {
                "role": "user",
                "content": "[MISSION CONTROL HANDOFF — NEW REQUEST]\\nhandoff_id: h1\\nCURRENT REQUEST:\\nfirst",
                "timestamp": 1789047540.0,
            },
            {
                "role": "assistant",
                "reasoning": "Reasoning for first handoff",
                "tool_calls": [{"id": "call-1", "function": {"name": "search", "arguments": "{\\\"q\\\":\\\"first\\\"}"}}],
                "timestamp": 1789047541.0,
            },
            {"role": "tool", "tool_call_id": "call-1", "content": "first tool result", "timestamp": 1789047542.0},
            {"role": "assistant", "content": "first answer", "timestamp": 1789047543.0},
            {
                "role": "user",
                "content": "[MISSION CONTROL HANDOFF — NEW REQUEST]\\nhandoff_id: h2\\nCURRENT REQUEST:\\nsecond",
                "timestamp": 1789047550.0,
            },
            {"role": "assistant", "reasoning": "Reasoning for second handoff", "content": "second answer", "timestamp": 1789047551.0},
        ]
        session_item = {"sessionId": "bot-session", "title": "Bot Chat", "model": "test", "status": "ended"}
        with (
            patch.object(mission_control_agents, "_build_trace_native", return_value=None),
            patch.object(mission_control_agents, "_collect_agent_sessions", return_value=[session_item]),
            patch.object(mission_control_agents, "_read_session_jsonl", return_value=messages) as read_jsonl,
        ):
            payload = mission_control_agents.load_agent_trace_snapshot(
                session_id="bot-session",
                profile="researcher",
                handoff_id="h1",
                limit=50,
            )

        read_jsonl.assert_called_once_with("bot-session", "researcher")
        self.assertEqual([event["type"] for event in payload["events"]], [
            "turn_started", "user_message", "thought", "tool_call_started", "tool_call_completed", "assistant_response",
        ])
        self.assertTrue(all("second" not in event.get("detail", "") for event in payload["events"]))
        self.assertEqual(payload["stats"]["toolCalls"], 1)
        self.assertEqual(payload["stats"]["thoughts"], 1)

        index = {
            "gateway-live": {
                "session_id": "gateway-live",
                "platform": "telegram",
                "updated_at": "2026-08-24T12:00:10+00:00",
            },
            "gateway-recent": {
                "session_id": "gateway-recent",
                "platform": "discord",
                "updated_at": "2026-08-24T12:00:05+00:00",
            },
        }
        with (
            patch.object(mission_control_agents, "_read_gateway_sessions_index", return_value=index),
            patch.object(mission_control_agents, "_iter_db_session_ids", return_value=["db-new", "db-old"]),
            patch.object(mission_control_agents, "_try_get_session_db", return_value=None),
            patch.object(mission_control_agents, "_read_session_jsonl", return_value=[]),
        ):
            items = mission_control_agents._collect_agent_sessions(limit=2)

        self.assertEqual([item["sessionId"] for item in items], ["gateway-live", "gateway-recent"])

    def test_concurrent_request_variants_share_catalog_scan(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def slow_scan(profile, live_window_seconds):
            calls.append((profile, live_window_seconds))
            self.assertFalse(mission_control_agents._SESSION_SNAPSHOT_CACHE_LOCK.locked())
            started.set()
            self.assertTrue(release.wait(timeout=2))
            return []

        results = []
        with patch.object(mission_control_agents, "_scan_sessions_metadata_catalog", side_effect=slow_scan):
            first = threading.Thread(target=lambda: results.append(mission_control_agents.load_agents_sessions_snapshot(limit=7)))
            second = threading.Thread(target=lambda: results.append(mission_control_agents.load_agents_sessions_snapshot(limit=1, offset=4, filters={"status": "idle"})))
            first.start()
            self.assertTrue(started.wait(timeout=1))
            second.start()
            time.sleep(0.05)
            self.assertEqual(len(calls), 1)
            release.set()
            first.join(timeout=2)
            second.join(timeout=2)

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["pagination"]["limit"], 7)
        self.assertEqual(results[1]["pagination"]["limit"], 1)
        self.assertEqual(len(calls), 1)

    def test_catalog_status_ages_without_rescan(self):
        now = time.time()
        row = {"sessionId": "aging", "profile": None, "lastActiveAt": now,
               "endedAt": None, "status": "live", "category": "conversation",
               "source": "tui", "model": "m", "agentId": "a"}
        clock = [now]
        with patch.object(mission_control_agents, "_scan_sessions_metadata_catalog", return_value=[row]) as scan, \
             patch.object(mission_control_agents.time, "time", side_effect=lambda: clock[0]):
            live = mission_control_agents.load_agents_sessions_snapshot(include_recent_messages=False)
            clock[0] = now + 301
            aged = mission_control_agents.load_agents_sessions_snapshot(include_recent_messages=False)
        self.assertEqual(live["items"][0]["status"], "live")
        self.assertEqual(aged["items"][0]["status"], "idle")
        scan.assert_called_once()

    def test_preview_hydration_is_bounded_to_selected_page_and_profile(self):
        rows = [
            {"sessionId": f"s-{index}", "profile": "research" if index == 1 else None,
             "lastActiveAt": 10 - index, "endedAt": None, "status": "idle",
             "category": "conversation", "source": "tui", "model": "m", "agentId": "a"}
            for index in range(4)
        ]
        with patch.object(mission_control_agents, "_scan_sessions_metadata_catalog", return_value=rows), \
             patch.object(mission_control_agents, "_try_get_session_db", return_value=None) as open_db, \
             patch.object(mission_control_agents, "_session_preview_messages", return_value=[]) as messages:
            payload = mission_control_agents.load_agents_sessions_snapshot(limit=1, offset=1, include_recent_messages=True)
        self.assertEqual([item["sessionId"] for item in payload["items"]], ["s-1"])
        self.assertEqual(messages.call_count, 1)
        open_db.assert_called_once_with("research")

    def test_large_metadata_catalog_uses_one_bounded_list_query_without_n_plus_one_hydration(self):
        rows = [
            {"id": f"session-{index}", "source": "tui", "model": "m",
             "last_active": 10_000 - index, "message_count": index}
            for index in range(2048)
        ]

        class FakeDb:
            def __init__(self):
                self.list_calls = []
                self.row_calls = 0
            def list_sessions_rich(self, **kwargs):
                self.list_calls.append(kwargs)
                return rows
            def _get_session_rich_row(self, *_args, **_kwargs):
                self.row_calls += 1
                raise AssertionError("metadata catalog must not hydrate rows one at a time")
            def close(self):
                pass

        db = FakeDb()
        with patch.object(mission_control_agents, "_try_get_session_db", return_value=db), \
             patch.object(mission_control_agents, "_read_gateway_sessions_index", return_value={}), \
             patch.object(mission_control_agents, "_bot_profiles_by_session", return_value={}), \
             patch.object(mission_control_agents, "_trace_mode_for_artifacts", return_value="native"), \
             patch.object(mission_control_agents, "get_chat_title", return_value=None):
            items = mission_control_agents._collect_agent_sessions(include_recent_messages=False)

        self.assertEqual(len(items), 2048)
        self.assertEqual(len(db.list_calls), 1)
        self.assertGreaterEqual(db.list_calls[0]["limit"], 2048)
        self.assertTrue(db.list_calls[0]["compact_rows"])
        self.assertEqual(db.row_calls, 0)

    def test_selected_preview_uses_bounded_latest_message_query(self):
        calls = []

        class FakeDb:
            def get_messages(self, session_id, **kwargs):
                calls.append((session_id, kwargs))
                if kwargs.get("limit") is None or not kwargs.get("latest"):
                    raise AssertionError("preview query must be bounded to the newest rows")
                return []
            def close(self):
                pass

        item = {"sessionId": "large-history", "profile": None}
        with patch.object(mission_control_agents, "_try_get_session_db", return_value=FakeDb()), \
             patch.object(mission_control_agents, "_read_session_jsonl", side_effect=AssertionError("full JSONL read is forbidden")):
            hydrated = mission_control_agents._hydrate_session_previews([item])

        self.assertEqual(len(calls), 1)
        self.assertLessEqual(calls[0][1]["limit"], 200)
        self.assertTrue(calls[0][1]["latest"])
        self.assertEqual(hydrated[0]["recentMessages"], [])

    def test_stale_catalog_survives_background_refresh_failure(self):
        row = {"sessionId": "cached", "profile": None, "lastActiveAt": 1,
               "endedAt": None, "status": "idle", "category": "conversation",
               "source": "tui", "model": "m", "agentId": "a"}
        key = (None, 300)
        mission_control_agents._SESSION_CATALOG_CACHE[key] = (time.monotonic() - 4, [row], None)
        finished = threading.Event()
        def fail(*_args):
            finished.set()
            raise OSError("isolated failure")
        with patch.object(mission_control_agents, "_scan_sessions_metadata_catalog", side_effect=fail) as scan:
            payload = mission_control_agents.load_agents_sessions_snapshot(include_recent_messages=False)
            self.assertTrue(finished.wait(timeout=1))
            deadline = time.monotonic() + 1
            while mission_control_agents._SESSION_CATALOG_CACHE[key][2] is None and time.monotonic() < deadline:
                time.sleep(0.005)
            again = mission_control_agents.load_agents_sessions_snapshot(include_recent_messages=False)
        self.assertEqual(payload["items"][0]["sessionId"], "cached")
        self.assertEqual(payload["catalogFreshness"]["state"], "stale")
        self.assertEqual(again["catalogFreshness"]["refreshError"], "OSError")
        self.assertEqual(scan.call_count, 1)
        self.assertEqual(mission_control_agents._SESSION_CATALOG_CACHE[key][2], "OSError")

    def test_catalog_older_than_thirty_seconds_revalidates_without_blocking_request(self):
        row = {"sessionId": "stale-but-usable", "profile": None, "lastActiveAt": 1,
               "endedAt": None, "status": "idle", "category": "conversation",
               "source": "tui", "model": "m", "agentId": "a"}
        key = (None, 300)
        mission_control_agents._SESSION_CATALOG_CACHE[key] = (time.monotonic() - 31, [row], None)
        started = threading.Event()
        release = threading.Event()

        def slow(*_args):
            started.set()
            self.assertTrue(release.wait(timeout=1))
            return [row]

        with patch.object(mission_control_agents, "_scan_sessions_metadata_catalog", side_effect=slow):
            before = time.monotonic()
            payload = mission_control_agents.load_agents_sessions_snapshot(include_recent_messages=False)
            elapsed = time.monotonic() - before
            self.assertTrue(started.wait(timeout=1))
            self.assertLess(elapsed, 0.1)
            release.set()
            deadline = time.monotonic() + 1
            while key in mission_control_agents._SESSION_CATALOG_INFLIGHT and time.monotonic() < deadline:
                time.sleep(0.005)
        self.assertEqual(payload["catalogFreshness"]["state"], "stale")
        self.assertEqual(payload["items"][0]["sessionId"], "stale-but-usable")

    def test_expired_catalog_failure_is_shared_by_waiters_without_retry_loop(self):
        key = (None, 300)
        row = {"sessionId": "expired"}
        mission_control_agents._SESSION_CATALOG_CACHE[key] = (
            time.monotonic() - mission_control_agents._SESSION_CATALOG_MAX_STALE_SECONDS - 1,
            [row], None,
        )
        started = threading.Event()
        release = threading.Event()
        calls = []
        errors = []

        def fail(*_args):
            calls.append(1)
            started.set()
            self.assertTrue(release.wait(timeout=1))
            raise OSError("catalog unavailable")

        def load():
            try:
                mission_control_agents._load_sessions_metadata_catalog(None, 300)
            except Exception as exc:
                errors.append(exc)

        with patch.object(mission_control_agents, "_scan_sessions_metadata_catalog", side_effect=fail):
            first = threading.Thread(target=load)
            second = threading.Thread(target=load)
            first.start()
            self.assertTrue(started.wait(timeout=1))
            second.start()
            release.set()
            first.join(timeout=2)
            second.join(timeout=2)

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(isinstance(error, OSError) for error in errors))

    def test_single_session_lookup_excludes_unrelated_runtime_presence(self):
        requested = {"sessionId": "wanted", "sessionKey": "wanted-key", "profile": None,
                     "lastActiveAt": 1, "endedAt": None, "status": "idle"}
        unrelated = {"runtimeSessionId": "other", "sessionKey": "other-key", "profile": "default",
                     "updatedAt": 2, "source": "mission-control", "model": "m"}
        with patch.object(mission_control_agents, "active_runtime_presences", return_value=[unrelated]):
            refreshed = mission_control_agents._refresh_catalog_runtime_state(
                [requested], 300, None, "wanted-key",
            )
        self.assertEqual([item["sessionId"] for item in refreshed], ["wanted"])

    def test_invalid_profile_does_not_allocate_catalog_cache_entry(self):
        items, freshness = mission_control_agents._load_sessions_metadata_catalog("../../arbitrary", 300)
        self.assertEqual(items, [])
        self.assertEqual(freshness["state"], "fresh")
        self.assertEqual(mission_control_agents._SESSION_CATALOG_CACHE, {})

    def test_db_discovery_uses_compact_rows(self):
        calls = {}

        class FakeDb:
            def list_sessions_rich(self, **kwargs):
                calls.update(kwargs)
                return [{"id": "session-1"}]

        with patch.object(mission_control_agents, "_try_get_session_db", return_value=FakeDb()):
            self.assertEqual(mission_control_agents._iter_db_session_ids(), ["session-1"])

        self.assertTrue(calls["compact_rows"])

    def test_db_hydration_uses_compact_rows(self):
        calls = {}

        class FakeDb:
            def list_sessions_rich(self, **kwargs):
                calls.update(kwargs)
                return [{"id": "session-1"}]

        row = mission_control_agents._get_db_rich_row(FakeDb(), "session-1")

        self.assertEqual(row, {"id": "session-1"})
        self.assertTrue(calls["compact_rows"])

    def test_session_item_exposes_todo_plan_for_preview(self):
        todo_plan = mission_control_agents._derive_todo_plan([
            {
                "role": "tool",
                "name": "todo",
                "content": '{"todos":[{"id":"one","content":"First task","status":"completed"},{"id":"two","content":"Second task","status":"in_progress"},{"id":"three","content":"Third task","status":"pending"}],"revision":4}',
            },
        ])

        self.assertEqual(todo_plan["total"], 3)
        self.assertEqual(todo_plan["completed"], 1)
        self.assertEqual(todo_plan["inProgress"], 1)
        self.assertEqual(todo_plan["current"]["id"], "two")
        self.assertEqual(todo_plan["next"]["id"], "three")

    def test_todo_plan_reads_assistant_tool_call_when_result_is_not_present(self):
        todo_plan = mission_control_agents._derive_todo_plan([
            {
                "role": "assistant",
                "tool_calls": [{
                    "function": {
                        "name": "todo",
                        "arguments": '{"todos":[{"id":"live","content":"Live task","status":"in_progress"}]}'
                    }
                }],
            },
        ])

        self.assertEqual(todo_plan["current"]["content"], "Live task")

    def test_desktop_session_is_a_resumable_conversation(self):
        with patch.object(mission_control_agents, "_trace_mode_for_artifacts", return_value="native"):
            item = mission_control_agents._build_session_item(
                "desktop-1",
                None,
                None,
                {
                    "source": "desktop",
                    "model": "gpt-test",
                    "title": "Desktop chat",
                    "last_active": "2026-08-28T10:00:00+00:00",
                },
                300,
                bot_profiles=["example-bot"],
            )

        self.assertEqual(item["category"], "conversation")
        self.assertEqual(item["originLabel"], "Desktop")
        self.assertEqual(item["botProfiles"], ["example-bot"])
        self.assertTrue(item["isResumable"])

    def test_session_item_exposes_canonical_origin_metadata(self):
        with patch.object(mission_control_agents, "_trace_mode_for_artifacts", return_value="native"):
            item = mission_control_agents._build_session_item(
                "cron-1",
                None,
                None,
                {
                    "source": "cron",
                    "model": "deepseek-v4-flash",
                    "title": "Nightly consolidation",
                    "last_active": "2026-08-28T10:00:00+00:00",
                    "ended_at": "2026-08-28T10:01:00+00:00",
                },
                300,
            )

        self.assertEqual(item["category"], "automation")
        self.assertEqual(item["originLabel"], "Cron")
        self.assertFalse(item["isResumable"])
        self.assertEqual(item["status"], "ended")

    def test_session_title_ignores_workspace_path_and_uses_preview(self):
        with patch.object(mission_control_agents, "_trace_mode_for_artifacts", return_value="native"):
            item = mission_control_agents._build_session_item(
                "session-1",
                {"display_name": "~/Projects/hermes-mission-control"},
                None,
                {
                    "source": "mission-control",
                    "model": "gpt-test",
                    "title": "~/Projects/hermes-mission-control",
                    "preview": "Mostrare il titolo della sessione",
                    "last_active": "2026-08-28T10:00:00+00:00",
                },
                300,
            )

        self.assertEqual(item["title"], "Mostrare il titolo della sessione")

    def test_session_title_uses_untitled_when_only_path_fallbacks_exist(self):
        with patch.object(mission_control_agents, "_trace_mode_for_artifacts", return_value="native"):
            item = mission_control_agents._build_session_item(
                "session-2",
                {"display_name": "~/Projects/hermes-mission-control"},
                None,
                {
                    "source": "mission-control",
                    "model": "gpt-test",
                    "title": "/home/example/Projects/hermes-mission-control",
                    "preview": "~/Projects/hermes-mission-control",
                    "last_active": "2026-08-28T10:00:00+00:00",
                },
                300,
            )

        self.assertEqual(item["title"], "Untitled session")

    def test_session_facets_group_status_and_category(self):
        items = [
            {"status": "live", "category": "conversation", "source": "tui"},
            {"status": "ended", "category": "automation", "source": "cron"},
            {"status": "idle", "category": "automation", "source": "kanban"},
        ]
        facets = mission_control_agents._build_session_facets(items)
        self.assertEqual(facets["status"], {"live": 1, "idle": 1, "ended": 1})
        self.assertEqual(facets["category"], {"conversation": 1, "automation": 2, "system": 0, "unknown": 0})
        self.assertEqual(facets["origin"], {"tui": 1, "cron": 1, "kanban": 1})
        self.assertEqual(facets["model"], {})

    def test_session_tab_counts_apply_shared_filters_without_tab_leaking(self):
        items = [
            {"status": "live", "category": "conversation", "source": "tui", "model": "model-a", "title": "alpha"},
            {"status": "ended", "category": "conversation", "source": "discord", "model": "model-a", "title": "alpha"},
            {"status": "ended", "category": "automation", "source": "cron", "model": "model-a", "title": "alpha"},
            {"status": "live", "category": "system", "source": "system", "model": "model-b", "title": "beta"},
        ]
        counts = mission_control_agents._build_session_tab_counts(items, {"query": "alpha", "model": "model-a"})
        self.assertEqual(counts, {"all": 3, "live": 1, "conversation": 2, "automation": 1, "system": 0})

    def test_filtered_snapshot_applies_filter_before_offset_and_limit(self):
        index = {
            "conversation-1": {"session_id": "conversation-1", "platform": "tui", "updated_at": "2026-08-20T12:00:00+00:00"},
            "system-1": {"session_id": "system-1", "platform": "system", "updated_at": "2026-08-19T12:00:00+00:00"},
            "system-2": {"session_id": "system-2", "platform": "system", "updated_at": "2026-08-18T12:00:00+00:00"},
        }
        with (
            patch.object(mission_control_agents, "_read_gateway_sessions_index", return_value=index),
            patch.object(mission_control_agents, "_available_profile_names", return_value=[]),
            patch.object(mission_control_agents, "_iter_db_session_ids", return_value=[]),
            patch.object(mission_control_agents, "_try_get_session_db", return_value=None),
            patch.object(mission_control_agents, "_read_session_jsonl", return_value=[]),
        ):
            snapshot = mission_control_agents.load_agents_sessions_snapshot(
                limit=1,
                offset=1,
                filters={"category": "system"},
            )

        self.assertEqual([item["sessionId"] for item in snapshot["items"]], ["system-2"])
        self.assertEqual(snapshot["pagination"], {"total": 2, "offset": 1, "limit": 1, "hasMore": False})
        self.assertEqual(snapshot["stats"]["totalSessions"], 3)
        self.assertEqual(snapshot["facets"]["category"]["system"], 2)
        self.assertEqual(snapshot["tabCounts"], {"all": 3, "live": 0, "conversation": 1, "automation": 0, "system": 2})

    def test_request_variants_use_short_catalog_cache(self):
        with patch.object(mission_control_agents, "_scan_sessions_metadata_catalog", return_value=[]) as scan:
            first = mission_control_agents.load_agents_sessions_snapshot(limit=7, offset=0, filters={"query": "cache-probe"})
            second = mission_control_agents.load_agents_sessions_snapshot(limit=1, offset=9, filters={"status": "idle"})

        self.assertEqual(first["pagination"]["limit"], 7)
        self.assertEqual(second["pagination"]["limit"], 1)
        scan.assert_called_once()

    def test_agent_registry_skips_recent_messages(self):
        snapshot = {"success": True, "items": []}
        with patch.object(mission_control_agents, "load_agents_sessions_snapshot", return_value=snapshot) as loader:
            result = mission_control_agents.load_agents_snapshot()

        self.assertEqual(result["items"], [])
        loader.assert_called_once_with(
            limit=10000,
            live_window_seconds=300,
            include_facets=False,
            include_recent_messages=False,
        )


if __name__ == "__main__":
    unittest.main()
