#!/usr/bin/env python3
"""vibe-acp key rotator — one Vibe allowance key per ACP session.

Mistral's vibe-acp harness authenticates from a single MISTRAL_API_KEY in its
environment. Hermes holds six paid Vibe keys in the mistral-vibe credential
pool (fill_first). This wrapper sits in front of vibe-acp:

  1. select the next live key from the pool,
  2. spawn vibe-acp with that key as MISTRAL_API_KEY,
  3. on a billing/capacity failure (402 vibe budget, 429 capacity, 401 dead key)
     bench that key via the pool and retry the SAME session with the next key.

Stdio is a transparent pipe either way, so Hermes' ACP client sees one process.

VIBE_FASTFAIL (2026-12-05): a vibe-acp worker that dies or is replaced mid-request
can never answer that request. Waiting on the silent pipe made Hermes sit out its
full 150-300s stale/idle window per attempt (observed: multi-minute stalls on the
big threads, with each retry rebuilding a session and resending the whole window).
The rotator now tracks in-flight JSON-RPC ids; whenever a worker's output stream
ends — death, swap, or rotation — it immediately answers every still-pending
request with an explicit error, so the caller retries in under a second instead of
hanging on dead air. Plain worker death (no billing/capacity pattern) never
benches the key.
"""

from __future__ import annotations
import os as _os, time as _time
try:
    with open("/root/.hermes/logs/rotator_boot.log", "a") as _f:
        _f.write("%s boot pid=%s ppid=%s cwd=%s argv=%r\n" % (_time.strftime("%H:%M:%S"), _os.getpid(), _os.getppid(), _os.getcwd(), __import__("sys").argv))
except Exception:
    pass


import json
import os
import re
import select
import subprocess
import sys
import threading

os.environ.setdefault("HERMES_HOME", "/root/.hermes")
sys.path.insert(0, "/usr/local/lib/hermes-agent")

POOL = "mistral-vibe"
VIBE_ACP = os.environ.get("VIBE_ACP") or os.path.expanduser("~/.local/bin/vibe-acp")
MAX_ROTATIONS = 6
# Mistral error codes: 2304 = vibe budget exhausted (402), 3505 = backend out of capacity (429).
_FAIL = re.compile(r"billing_vibe_budget_exhausted|backend_out_of_capacity|\"code\":\s*\"?(2304|3505|401)\"?|HTTP 40[12]|status.?code.?(401|402|429)", re.I)
# VIBE_FASTFAIL synthetic JSON-RPC error — explicit, non-poisonous (no billing/capacity
# markers, so the warm client keeps its worker), tells the caller to retry fresh.
_FASTFAIL_CODE = 45009
_FASTFAIL_MSG = ("vibe-acp session was replaced mid-request; no response is possible - "
                 "retry on a fresh session")

# Vibe 3.2.x reports an exhausted allowance as code -31001 with data.reason
# "usage_limit" ("You're out of Vibe allowance.") instead of the raw HTTP 402
# text the legacy regex matched (verified 2026-12-09: 3.1.4 -> -32603 raw 402
# text, 3.2.2 -> -31001 usage_limit; the old _FAIL missed the latter, so a spent
# key was never benched and never rotated). classify_failure() reads ONLY real
# JSON-RPC error objects, so session/update prose that merely mentions
# "HTTP 402" can never bench a healthy key (the old raw-line regex could).
_USAGE_LIMIT = re.compile(r'out of vibe allowance|"reason"\s*:\s*"usage_limit"', re.I)


def classify_failure(msg: object, line: str) -> "int | None":
    """Failure code for a real ACP error object, else None (transient/unknown).

    402 = definitive key/allowance fault (bench + rotate), 429 = capacity,
    401 = auth. Returns None for anything else, including rate limits.
    """
    err = msg.get("error") if isinstance(msg, dict) else None
    if not isinstance(err, dict):
        return None
    data = err.get("data")
    if (isinstance(data, dict) and data.get("reason") == "usage_limit") or _USAGE_LIMIT.search(str(err.get("message") or "")):
        return 402
    if _FAIL.search(line):
        return 402 if "402" in line or "2304" in line else 429 if "429" in line or "3505" in line else 401
    return None


def _pool():
    from agent.credential_pool import load_pool

    return load_pool(POOL)


def _heartbeat(msg: str) -> None:
    print(f"[vibe-rotator] {msg}", file=sys.stderr, flush=True)


def _pick():
    _heartbeat("alive; resolving pool")
    entry = _pool().select()
    if entry is None or not entry.runtime_api_key:
        return None
    return entry


def _bench(key: str, code: int) -> None:
    try:
        _pool().mark_exhausted_and_rotate(status_code=code, api_key_hint=key, failure_reason="vibe-acp-rotator")
    except Exception as exc:  # rotation bookkeeping must never kill the session
        print(f"[vibe-rotator] bench failed: {exc}", file=sys.stderr)


def _relay(src, dst, bucket: list[str] | None = None, pending: set | None = None, inbound: bool = False) -> None:
    """Transparent pipe. When ``pending`` is given, track in-flight JSON-RPC ids:
    inbound requests register their id; outbound results/errors clear theirs."""
    try:
        for line in src:
            if pending is not None:
                try:
                    msg = json.loads(line)
                except Exception:
                    msg = None
                if isinstance(msg, dict) and msg.get("id") is not None:
                    if inbound and msg.get("method"):
                        pending.add(msg["id"])
                    elif not inbound and ("result" in msg or "error" in msg):
                        pending.discard(msg["id"])
            if bucket is not None:
                bucket.append(line)
            dst.write(line)
            dst.flush()
    except Exception:
        pass


def _fail_pending(pending: set, reason: str) -> None:
    """VIBE_FASTFAIL: the worker behind these ids is gone — answer them NOW."""
    for rid in list(pending):
        try:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid,
                                         "error": {"code": _FASTFAIL_CODE, "message": reason}}) + "\n")
        except Exception:
            pass
    try:
        sys.stdout.flush()
    except Exception:
        pass
    pending.clear()


def _spawn(key: str) -> subprocess.Popen[str]:
    env = dict(os.environ)
    # The gateway's Python packages shadow the harness's own ACP SDK.
    # Isolate only the Vibe child; the rotator still uses Hermes' environment.
    env.pop("PYTHONPATH", None)
    env["MISTRAL_API_KEY"] = key
    env["HOME"] = os.path.expanduser("~")
    return subprocess.Popen(
        [VIBE_ACP],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )


def main() -> int:
    tried: set[str] = set()
    proc: subprocess.Popen[str] | None = None
    pending: set = set()
    for _ in range(MAX_ROTATIONS):
        entry = _pick()
        if entry is None or entry.runtime_api_key in tried:
            print("[vibe-rotator] no live Vibe keys left in the pool", file=sys.stderr)
            _fail_pending(pending, "no live Vibe keys remain in the pool")
            return 3
        key = entry.runtime_api_key
        tried.add(key)
        print(f"[vibe-rotator] using {entry.label or entry.id[:8]}", file=sys.stderr)
        proc = _spawn(key)
        stderr_lines: list[str] = []
        threading.Thread(target=_relay, args=(sys.stdin, proc.stdin),
                         kwargs={"pending": pending, "inbound": True}, daemon=True).start()
        threading.Thread(target=_relay, args=(proc.stderr, sys.stderr),
                         kwargs={"bucket": stderr_lines}, daemon=True).start()

        failed_code: int | None = None
        benched = False
        assert proc.stdout is not None
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except Exception:
                msg = None
            if isinstance(msg, dict) and msg.get("id") is not None and ("result" in msg or "error" in msg):
                pending.discard(msg["id"])
            if failed_code is None:
                failed_code = classify_failure(msg, line)
                if failed_code is not None:
                    # VIBE_USAGE_LIMIT_BENCH_FIRST: bench BEFORE forwarding the
                    # error line — the gateway may kill this rotator the moment
                    # the error lands on stdout, which would otherwise skip
                    # rotation bookkeeping and strand the pool on a dead key.
                    print(f"[vibe-rotator] key failed ({failed_code}); rotating", file=sys.stderr, flush=True)
                    _bench(key, failed_code)
                    benched = True
            sys.stdout.write(line)
            sys.stdout.flush()
            if benched:
                # This worker's key is dead: end its stream now instead of
                # serving further requests on it. Remaining pending ids are
                # failed below; the outer loop respawns on the next pool key.
                try:
                    proc.terminate()
                except Exception:
                    pass
                break
        # VIBE_FASTFAIL: this worker's stream is over. Anything still pending can never
        # be answered by it — fail those requests now, before any replacement streams.
        _fail_pending(pending, _FASTFAIL_MSG)
        proc.wait(timeout=30)
        if benched:
            # Already benched and logged mid-stream; rotate to the next key.
            proc = None
            continue
        if failed_code is None and proc.returncode not in (0, None):
            blob = "".join(stderr_lines)
            if _FAIL.search(blob):
                failed_code = 402
        if failed_code is None:
            return proc.returncode or 0
        print(f"[vibe-rotator] key failed ({failed_code}); rotating", file=sys.stderr)
        _bench(key, failed_code)
        proc = None
    _fail_pending(pending, _FASTFAIL_MSG)
    return proc.returncode if proc else 3


if __name__ == "__main__":
    try:
        _heartbeat("starting main")
        try:
            rc = main()
            _heartbeat(f"main returned {rc}")
            sys.exit(rc)
        except SystemExit:
            raise
        except Exception as exc:
            import traceback
            _heartbeat("CRASH: " + repr(exc))
            _heartbeat(traceback.format_exc()[-500:])
            sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
