"""Live tests for the warm-ACP idle guard against the real Vibe harness (tiny prompts).

A) a normal multi-tool turn completes unchanged (regression, default window)
B) a silent-but-alive turn is abandoned at the idle window with WarmACPIdleTimeout
C) the NEXT turn on a fresh client is healthy (the guard does not poison the seat)

Bills three small Vibe-allowance calls. Run on a box that has the mistral-vibe pool:
    /usr/local/lib/hermes-agent/venv/bin/python3 test_acp_idle_guard_live.py
"""
import os
import sys
import time

sys.path.insert(0, "/usr/local/lib/hermes-agent")
sys.path.insert(0, os.path.expanduser("~/.hermes/plugins/model-providers"))
from providers import get_provider_profile  # noqa: E402

MODEL = os.environ.get("ACP_TEST_MODEL", "mistral-vibe-acp/zai-glm-5-3")
prof = get_provider_profile("mistral-vibe-acp")
results = []


def turn(client, prompt, timeout=300):
    t0 = time.monotonic()
    text, first = "", None
    stream = client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": prompt}], stream=True, timeout=timeout)
    for ch in stream:
        try:
            t = ch.choices[0].delta.content or ""
        except Exception:
            t = ""
        if t:
            if first is None:
                first = time.monotonic() - t0
            text += t
    return text, first, time.monotonic() - t0


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail else ""))
    results.append((name, bool(cond), detail))


# A) regression: normal multi-tool turn, default window
os.environ.pop("HERMES_ACP_STREAM_IDLE_TIMEOUT", None)
c = prof.create_client()
txt, first, el = turn(c, "Run two bash tool calls in sequence: 'sleep 2; echo A', then 'sleep 2; echo B'. "
                         "After each, one short sentence. Finish with REG_OK.")
check("A normal turn answers", "REG_OK" in txt, "%.1fs first=%.1fs %r" % (el, first or -1, txt[:60]))

# B) silent turn bounded by the guard (12s window; model asked for a 60s tool call)
os.environ["HERMES_ACP_STREAM_IDLE_TIMEOUT"] = "12"
c2 = prof.create_client()
t0 = time.monotonic()
err = None
try:
    turn(c2, "Use your bash tool to run exactly this and wait for it: sleep 60; echo SLOW_DONE. "
             "Then reply GUARD_SHOULD_NOT_REACH_ME.")
except Exception as exc:  # noqa: BLE001
    err = exc
guard_elapsed = time.monotonic() - t0
check("B silent turn raises WarmACPIdleTimeout", type(err).__name__ == "WarmACPIdleTimeout", repr(err)[:120])
check("B fires inside the window + startup overhead", 12.0 <= guard_elapsed <= 40.0, "%.1fs" % guard_elapsed)
check("B error is actionable", bool(err) and "idle timeout" in str(err) and "session/prompt" in str(err))

# C) next turn healthy after the guard fired
os.environ.pop("HERMES_ACP_STREAM_IDLE_TIMEOUT", None)
c3 = prof.create_client()
txt3, first3, el3 = turn(c3, "Reply with exactly: NEXT_TURN_OK")
check("C next turn is healthy", "NEXT_TURN_OK" in txt3, "%.1fs %r" % (el3, txt3[:40]))

print("\nRESULT:", "ALL PASS" if all(r[1] for r in results) else "FAILURES PRESENT")
sys.exit(0 if all(r[1] for r in results) else 1)
