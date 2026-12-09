#!/usr/bin/env python3
"""Vibe 3.2.x usage_limit rotation tests — no real keys, no network.

Vibe 3.2.2 reports an exhausted allowance as JSON-RPC -31001 with
data.reason="usage_limit" instead of the raw HTTP 402 text 3.1.4 sent.
These tests pin the rotator behavior that depends on it:

  * classify_failure() benches on usage_limit and the legacy 402/429/401
    shapes, and treats rate limits / credential-unavailable / session-update
    prose as transient (never benches a healthy key);
  * the rotator benches the key BEFORE forwarding the error line (the
    gateway may kill the rotator the moment the error lands on stdout);
  * a benched worker's stream is terminated mid-loop and the loop rotates.

Unit cases run anywhere. The e2e cases spawn a fake vibe-acp worker
(written to a temp dir) driven through rotator main(), so they exercise
the real loop ordering.
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
ROTATOR = REPO / "scripts" / "vibe_acp_rotator.py"

spec = importlib.util.spec_from_file_location("rot_under_test", ROTATOR)
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


def test_classifier():
    cases = [
        # (msg dict, wire line, expected code)
        # 3.2.2 exhausted allowance: -31001 + data.reason=usage_limit -> 402
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": -31001,
           "message": "You're out of Vibe allowance.",
           "data": {"provider": "mistral", "reason": "usage_limit"}}}, "x", 402),
        # 3.2.2 shape without data.reason, message alone -> 402
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": -31001,
           "message": "You're out of Vibe allowance.", "data": None}}, "x", 402),
        # 3.1.4 legacy shape: raw -32603 + HTTP 402 billing text -> 402
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": -32603,
           "message": "HTTP 402: billing_vibe_budget_exhausted", "data": None}}, "x", 402),
        # legacy Mistral code 2304 -> 402
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": 2304,
           "message": "billing_vibe_budget_exhausted", "data": None}}, "x", 402),
        # backend out of capacity -> 429
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": 3505,
           "message": "backend_out_of_capacity", "data": None}}, "x", 429),
        # dead key -> 401
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000,
           "message": "HTTP 401: invalid API key", "data": None}}, "x", 401),
        # transient rate limit is NOT a benchable failure
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": -31001,
           "message": "Rate limit exceeded for mistral (model: zai-glm-5-3).",
           "data": {"provider": "mistral", "reason": "rate_limit"}}}, "x", None),
        # credential-unavailable is retryable, not definitive
        ({"jsonrpc": "2.0", "id": 1, "error": {"code": -31009,
           "message": "Sign-in could not be checked right now.", "data": {"retryable": True}}}, "x", None),
        # session/update PROSE mentioning 402/2304 must never bench a healthy key
        ({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
           "sessionUpdate": "agent_status_chunk",
           "content": {"type": "text", "text": "saw HTTP 402 and 2304 earlier; still working"}}}},
         '{"jsonrpc":"2.0","method":"session/update","params":{"update":{"content":{"text":"saw HTTP 402 and 2304 earlier"}}}}', None),
    ]
    for i, (msg, line, expected) in enumerate(cases, 1):
        if line == "x":  # default: feed the classifier the real wire line it sees at the call site
            line = json.dumps(msg)
        got = r.classify_failure(msg, line)
        assert got == expected, f"case {i}: classify_failure -> {got!r}, expected {expected!r}"
    print("CLASSIFIER_PASS (%d cases)" % len(cases))


FAKE_WORKER = '''#!/usr/bin/env python3
import json, os, sys, time
mode = os.environ.get("FAKE_MODE", "usage_limit")
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n"); sys.stdout.flush()
if mode == "usage_limit":
    send({"jsonrpc": "2.0", "id": 1, "error": {"code": -31001, "message": "You're out of Vibe allowance.",
          "data": {"provider": "mistral", "model": "zai-glm-5-3", "reason": "usage_limit"}}})
    time.sleep(120)  # stays alive; the rotator must terminate it
elif mode == "raw402":
    send({"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "HTTP 402: billing_vibe_budget_exhausted", "data": None}})
    time.sleep(120)
elif mode == "noise":
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_status_chunk",
          "content": {"type": "text", "text": "saw HTTP 402 and 2304 earlier; still working"}}}})
    time.sleep(3)
    sys.exit(0)
'''


class _Recorder(io.TextIOBase):
    def __init__(self):
        self.events = []
    def write(self, s):
        self.events.append(s)
        return len(s)
    def flush(self):
        pass


def _run_case(tmp, mode, expect_bench, expect_exit, max_wait=25):
    bench = []
    events = []  # ordered trace: ("bench", code) vs ("out", chunk)
    r._bench = lambda key, code: (bench.append(code), events.append(("bench", code)))
    class _Entry:
        runtime_api_key = "TESTKEY-1"
        label = "fake"
        id = "t1"
    r._pool = lambda: SimpleNamespace(select=lambda: _Entry())
    r.VIBE_ACP = str(tmp / "fake_vibe_acp.py")

    rec = _Recorder()
    real_write = rec.write
    def traced_write(s):
        events.append(("out", s))
        return real_write(s)
    rec.write = traced_write

    real_stdin, real_stdout = sys.stdin, sys.stdout
    sys.stdin = io.StringIO("")  # no client requests; the stdin relay just ends
    sys.stdout = rec
    os.environ["FAKE_MODE"] = mode
    t0 = time.monotonic()
    exit_code = None
    try:
        exit_code = r.main()
    finally:
        sys.stdin, sys.stdout = real_stdin, real_stdout
    elapsed = time.monotonic() - t0

    out_text = "".join(e[1] for e in events if e[0] == "out")
    first_out = next((i for i, e in enumerate(events) if e[0] == "out" and "jsonrpc" in e[1]), None)
    bench_idx = [i for i, e in enumerate(events) if e[0] == "bench"]
    benched_before_forward = bool(bench_idx) and first_out is not None and bench_idx[0] < first_out

    ok = bench == expect_bench and exit_code == expect_exit and elapsed < max_wait
    if expect_bench:
        ok = ok and benched_before_forward
    if mode == "noise":
        ok = ok and "session/update" in out_text and not bench
    print(f"e2e {mode}: bench={bench} exit={exit_code} bench_before_forward={benched_before_forward} elapsed={elapsed:.1f}s")
    return ok


def test_e2e():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        worker = tmp / "fake_vibe_acp.py"
        worker.write_text(FAKE_WORKER)
        worker.chmod(0o755)
        results = [
            _run_case(tmp, "usage_limit", [402], 3),  # bench 402 + rotate; fake pool re-picks the same key -> dry exit 3
            _run_case(tmp, "raw402", [402], 3),
            _run_case(tmp, "noise", [], 0),           # prose mentioning 402/2304: never benched, clean exit
        ]
    assert all(results), "e2e case failed"
    print("E2E_PASS")


if __name__ == "__main__":
    test_classifier()
    test_e2e()
    print("USAGE_LIMIT_SUITE_PASS")
