"""Failing-first checks for the Vibe setup guard, custom timeout alias, and blank heartbeat."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, "/usr/local/lib/hermes-agent")


class FakeStdin:
    def __init__(self, block_seconds: float = 0.0):
        self.block_seconds = block_seconds
        self.writes: list[str] = []

    def write(self, data):
        if self.block_seconds:
            time.sleep(self.block_seconds)
        self.writes.append(data if isinstance(data, str) else data.decode())
        return len(data)

    def flush(self):
        return None


class FakeProc:
    def __init__(self, stdin):
        self.stdin = stdin
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")
        self.returncode = None
        self.pid = 999999

    def poll(self):
        return None

    def terminate(self):
        return None

    def wait(self, timeout=None):
        return 0

    def kill(self):
        return None


def _load_client():
    from providers import get_provider_profile

    profile = get_provider_profile("mistral-vibe-acp")
    client = profile.create_client()
    module = sys.modules[type(client).__module__]
    return client, module


def _session_payload():
    return {
        "sessionId": "sess-test",
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "currentValue": "zai-glm-5-3",
                "options": [{"value": "zai-glm-5-3"}],
            },
            {
                "id": "thinking",
                "currentValue": "high",
                "options": [{"value": "low"}, {"value": "high"}, {"value": "max"}],
            },
        ],
    }


class SetupGuardTests(unittest.TestCase):
    def setUp(self):
        self._old_idle = os.environ.get("HERMES_ACP_STREAM_IDLE_TIMEOUT")
        os.environ["HERMES_ACP_STREAM_IDLE_TIMEOUT"] = "1"

    def tearDown(self):
        if self._old_idle is None:
            os.environ.pop("HERMES_ACP_STREAM_IDLE_TIMEOUT", None)
        else:
            os.environ["HERMES_ACP_STREAM_IDLE_TIMEOUT"] = self._old_idle

    def _client_with_slot(self, stdin, inbox_feeder=None):
        client, module = _load_client()
        proc = FakeProc(stdin)
        slot = module._WarmSlot(proc)
        slot.initialized = False

        def acquire():
            slot.busy = True
            return slot

        client._acquire_slot = acquire
        client._release_slot = lambda slot, healthy=True: None
        if inbox_feeder is not None:
            inbox_feeder(slot)
        return client, module, slot

    def test_silent_initialize_fails_inside_idle_window(self):
        client, module, slot = self._client_with_slot(FakeStdin())
        started = time.monotonic()
        with self.assertRaises(module.WarmACPIdleTimeout):
            client._drive_session(
                timeout_seconds=4.0,
                model="zai-glm-5-3",
                prompt_text="hello",
                thinking="high",
            )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.5, elapsed)

    def test_setup_wait_logs_the_waiting_method(self):
        client, module, slot = self._client_with_slot(FakeStdin())
        lines = []
        module._dbg_log = lines.append
        with self.assertRaises(Exception):
            client._drive_session(
                timeout_seconds=4.0,
                model="zai-glm-5-3",
                prompt_text="hello",
                thinking="high",
            )
        joined = "\n".join(str(line) for line in lines)
        self.assertIn("initialize", joined)
        self.assertRegex(joined, r"setup wait|waiting for .*initialize|initialize.*wait")

    def test_blocked_stdin_write_returns_inside_the_bound(self):
        client, module, slot = self._client_with_slot(FakeStdin(block_seconds=8.0))
        started = time.monotonic()
        with self.assertRaises(Exception):
            client._drive_session(
                timeout_seconds=2.0,
                model="zai-glm-5-3",
                prompt_text="hello",
                thinking="high",
            )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.5, elapsed)

    def test_silent_thinking_set_fails_inside_idle_window(self):
        stdin = FakeStdin()
        client, module, slot = self._client_with_slot(stdin)

        def feed():
            # Answer initialize and session/new, then go silent on thinking.
            seen = 0
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and seen < 2:
                if len(stdin.writes) > seen:
                    import json

                    req = json.loads(stdin.writes[seen])
                    if req["method"] == "initialize":
                        slot.inbox.put({"jsonrpc": "2.0", "id": req["id"], "result": {}})
                    elif req["method"] == "session/new":
                        slot.inbox.put({"jsonrpc": "2.0", "id": req["id"], "result": _session_payload()})
                    seen += 1
                time.sleep(0.02)

        import threading

        threading.Thread(target=feed, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(module.WarmACPIdleTimeout) as caught:
            client._drive_session(
                timeout_seconds=4.0,
                model="zai-glm-5-3",
                prompt_text="hello",
                thinking="high",
            )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.5, elapsed)
        self.assertIn("session/set_config_option", str(caught.exception))

    def test_normal_setup_still_reaches_prompt_and_reuse_keeps_session(self):
        stdin = FakeStdin()
        client, module, slot = self._client_with_slot(stdin)
        methods = []

        def feed():
            import json

            seen = 0
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if len(stdin.writes) > seen:
                    req = json.loads(stdin.writes[seen])
                    methods.append(req["method"])
                    if req["method"] == "initialize":
                        slot.inbox.put({"jsonrpc": "2.0", "id": req["id"], "result": {}})
                    elif req["method"] == "session/new":
                        slot.inbox.put({"jsonrpc": "2.0", "id": req["id"], "result": _session_payload()})
                    elif req["method"] == "session/set_config_option":
                        ack = _session_payload()
                        if req["params"].get("configId") == "thinking":
                            ack["configOptions"][1]["currentValue"] = req["params"]["value"]
                        slot.inbox.put({"jsonrpc": "2.0", "id": req["id"], "result": ack})
                    elif req["method"] == "session/prompt":
                        slot.inbox.put(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "update": {
                                        "sessionUpdate": "agent_message_chunk",
                                        "content": {"text": "OK"},
                                    }
                                },
                            }
                        )
                        slot.inbox.put({"jsonrpc": "2.0", "id": req["id"], "result": {"stopReason": "end_turn"}})
                    seen += 1
                time.sleep(0.01)

        import threading

        threading.Thread(target=feed, daemon=True).start()
        first = client._drive_session(
            timeout_seconds=4.0,
            model="zai-glm-5-3",
            prompt_text="one",
            session_key="chat|test",
            turn_messages=[{"role": "user", "content": "one"}],
            thinking="high",
        )
        self.assertEqual(first[0], "OK")
        slot.initialized = True
        second = client._drive_session(
            timeout_seconds=4.0,
            model="zai-glm-5-3",
            prompt_text="two",
            session_key="chat|test",
            turn_messages=[
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "OK"},
                {"role": "user", "content": "two"},
            ],
            thinking="high",
        )
        self.assertEqual(second[0], "OK")
        self.assertEqual(methods.count("session/new"), 1)
        self.assertEqual(slot.sessions["chat|test"]["session"]["sessionId"], "sess-test")


class TimeoutAliasTests(unittest.TestCase):
    def test_custom_name_uses_bare_provider_timeouts(self):
        home = tempfile.mkdtemp(prefix="vibe-timeout-")
        config = Path(home) / "config.yaml"
        config.write_text(
            textwrap.dedent(
                """\
                providers:
                  mistral-vibe-acp:
                    request_timeout_seconds: 300
                    stale_timeout_seconds: 300
                """
            ),
            encoding="utf-8",
        )
        (Path(home) / ".env").write_text("", encoding="utf-8")
        os.environ["HERMES_HOME"] = home
        import importlib
        from hermes_cli import config as cfg_mod
        from hermes_cli import timeouts as to_mod

        importlib.reload(cfg_mod)
        importlib.reload(to_mod)
        self.assertEqual(to_mod.get_provider_request_timeout("mistral-vibe-acp"), 300.0)
        self.assertEqual(to_mod.get_provider_stale_timeout("mistral-vibe-acp"), 300.0)
        self.assertEqual(to_mod.get_provider_request_timeout("custom:mistral-vibe-acp"), 300.0)
        self.assertEqual(to_mod.get_provider_stale_timeout("custom:mistral-vibe-acp"), 300.0)

    def test_explicit_custom_timeout_still_wins(self):
        home = tempfile.mkdtemp(prefix="vibe-timeout-custom-")
        Path(home, "config.yaml").write_text(
            textwrap.dedent(
                """\
                providers:
                  mistral-vibe-acp:
                    request_timeout_seconds: 300
                    stale_timeout_seconds: 300
                  custom:mistral-vibe-acp:
                    request_timeout_seconds: 111
                    stale_timeout_seconds: 122
                """
            ),
            encoding="utf-8",
        )
        Path(home, ".env").write_text("", encoding="utf-8")
        os.environ["HERMES_HOME"] = home
        import importlib
        from hermes_cli import config as cfg_mod
        from hermes_cli import timeouts as to_mod

        importlib.reload(cfg_mod)
        importlib.reload(to_mod)
        self.assertEqual(to_mod.get_provider_request_timeout("custom:mistral-vibe-acp"), 111.0)
        self.assertEqual(to_mod.get_provider_stale_timeout("custom:mistral-vibe-acp"), 122.0)


class BlankHeartbeatTests(unittest.TestCase):
    def _call(self):
        from agent.chat_completion_helpers import _StreamingCall

        class Agent:
            def __init__(self):
                self.activity = []

            def _touch_activity(self, msg):
                self.activity.append(msg)

        call = _StreamingCall.__new__(_StreamingCall)
        call.agent = Agent()
        call.last_chunk_time = {"t": 0.0}
        return call

    def test_blank_heartbeat_is_not_a_received_reply(self):
        call = self._call()
        blank = SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="", role="assistant"), finish_reason=None)]
        )
        diag = {}
        call._count_chunk(diag, blank)
        self.assertNotIn("receiving stream response", call.agent.activity)
        self.assertIsNone(diag.get("first_chunk_at"))

    def test_real_text_chunk_still_counts_as_a_reply(self):
        call = self._call()
        chunk = SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hello", role="assistant"), finish_reason=None)]
        )
        diag = {}
        call._count_chunk(diag, chunk)
        self.assertIn("receiving stream response", call.agent.activity)
        self.assertIsNotNone(diag.get("first_chunk_at"))

    def test_blank_heartbeat_still_refreshes_liveness(self):
        call = self._call()
        blank = SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="", role="assistant"), finish_reason=None)]
        )
        call._count_chunk({}, blank)
        self.assertGreater(call.last_chunk_time["t"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
