"""Deterministic stub test for the warm-ACP idle guard (no network, no billed call).

Proves: a live-but-silent harness child is abandoned after the idle window with a
named WarmACPIdleTimeout, and the worker is RECYCLED (SIGTERM + dropped from the
pool) instead of being handed to the next request.

Usage:
    HERMES_ACP_STREAM_IDLE_TIMEOUT=2 python3 test_acp_idle_guard.py [plugin __init__.py]

With no path argument it uses ./model-providers/mistral-vibe-acp/__init__.py
(repo checkout) and falls back to ~/.hermes/plugins/model-providers/mistral-vibe-acp/__init__.py
"""
import io
import os
import sys
import time
import importlib.util
from pathlib import Path

sys.path.insert(0, "/usr/local/lib/hermes-agent")

os.environ["HERMES_ACP_STREAM_IDLE_TIMEOUT"] = os.environ.get("HERMES_ACP_STREAM_IDLE_TIMEOUT", "2")


def _resolve_plugin() -> Path:
    if len(sys.argv) > 1:
        return Path(sys.argv[1]).expanduser()
    candidates = [Path(__file__).resolve().parent.parent / "model-providers/mistral-vibe-acp/__init__.py",
                  Path.home() / ".hermes/plugins/model-providers/mistral-vibe-acp/__init__.py"]
    for c in candidates:
        if c.is_file():
            return c
    raise SystemExit("plugin __init__.py not found; pass its path as argv[1]")


plugin_path = _resolve_plugin()
print("plugin:", plugin_path)
spec = importlib.util.spec_from_file_location("vibe_plugin", plugin_path)
mod = importlib.util.module_from_spec(spec)
sys.modules["vibe_plugin"] = mod
spec.loader.exec_module(mod)
print("guard version:", getattr(mod, "_IDLE_GUARD_VERSION", "<missing>"))


class FakeProc:
    """Alive (poll() -> None) but never answers: the exact silent-hop shape."""

    def __init__(self):
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")
        self.pid = 424242
        self.args = ["fake"]
        self.returncode = None
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


class _FakeTemplate:
    _acp_cwd = "/tmp"
    model_entry_disabled = set()
    label = "stub"

    def _handle_server_message(self, msg, **kwargs):
        return False


client = mod.WarmACPClient(command="/bin/true", args=[], pool_size=1,
                           api_key="no-key-required", base_url="acp://mistral-vibe-acp")
client.placeholder_model = "mistral-large-4-0"

proc = FakeProc()
slot = mod._WarmSlot(proc)
slot.busy = False
slot.initialized = True
# initialize is skipped (initialized=True); seed ONLY the session/new reply (id=1).
# session/prompt then takes id=2 and stays silent -> the idle guard must fire.
#
# The reply must ALSO advertise the requested model: since the strict live-only
# catalog landed, _drive_session confirms the selection against the session's own
# configOptions before it sends a prompt, and an unadvertised model is refused
# (VibeSelectionError) instead of being sent blind. That makes this dead test a
# real check that the hermes_cli.vibe_acp_catalog dependency is installed.
# The reply is queued when session/new is written: a turn drains stale inbox messages first.
STUB_MODEL = "stub-model"


class _AnsweringStdin(io.StringIO):
    def write(self, s):
        import json as _json
        for line in s.splitlines():
            msg = _json.loads(line)
            if msg.get("method") == "session/new":
                slot.inbox.put({"jsonrpc": "2.0", "id": msg["id"], "result": {
                    "sessionId": "stub-session",
                    "configOptions": [{
                        "id": "model", "currentValue": STUB_MODEL, "name": "Model",
                        "options": [{"value": STUB_MODEL, "name": STUB_MODEL}],
                    }],
                }})
        return super().write(s)


proc.stdin = _AnsweringStdin()
# Seats: a keyless turn gets a one-off spawned process, so the stub must own a session key.
STUB_KEY = "session|idle-guard-stub"
slot.key = STUB_KEY
client._pool.spare_target = 0
client._pool.slots[:] = [slot]
client._pool.seats[STUB_KEY] = slot
client._template = lambda: _FakeTemplate()
client._tpl_cache = client._template()

window = mod._idle_guard_seconds()
t0 = time.monotonic()
raised = None
try:
    client._drive_session(timeout_seconds=60, model=STUB_MODEL, prompt_text="SILENT_TURN",
                          session_key=STUB_KEY)
except Exception as exc:  # noqa: BLE001 - the type IS the assertion
    raised = exc
elapsed = time.monotonic() - t0
# Retired seats are killed on a background thread.
for _ in range(50):
    if proc.terminated:
        break
    time.sleep(0.1)

results = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail else ""))
    results.append((name, bool(cond), detail))


check("raises WarmACPIdleTimeout", isinstance(raised, mod.WarmACPIdleTimeout), repr(raised)[:120])
check("fires near the window, not the 60s request deadline",
      window - 0.5 <= elapsed <= window + 3.0, "window=%.1fs elapsed=%.2fs" % (window, elapsed))
check("error names window + stage + override env",
      bool(raised) and "no event" in str(raised) and "session/prompt" in str(raised)
      and mod._IDLE_GUARD_ENV in str(raised))
check("worker recycled (SIGTERM)", proc.terminated is True)
check("dead slot dropped from pool", slot not in client._slots)
check("not poisonous (no key rotation)", not mod._is_poisonous(str(raised)))

print("\nRESULT:", "ALL PASS" if all(r[1] for r in results) else "FAILURES PRESENT")
sys.exit(0 if all(r[1] for r in results) else 1)
