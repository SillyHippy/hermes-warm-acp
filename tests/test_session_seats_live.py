"""Live seat check: per-session isolation, close on finalize, reopen. **Bills ~5 tiny Vibe calls.**

Two concurrent threads each store a different codeword and must recall only their own;
then thread A's seat is closed (session finalize) and A's next turn must still recall
its codeword from the reopened Vibe session.

Usage (on a box with pool keys):
    python3 tests/test_session_seats_live.py [plugin __init__.py]
"""
import importlib.util
import os
import sys
import threading
import time
import uuid
from pathlib import Path

HERMES_TREE = os.environ.get("HERMES_TREE", "/usr/local/lib/hermes-agent")
sys.path.insert(0, HERMES_TREE)
os.environ.setdefault("HERMES_HOME", str(Path.home() / ".hermes"))

plugin = Path(sys.argv[1]) if len(sys.argv) > 1 else (
    Path(os.environ["HERMES_HOME"]) / "plugins/model-providers/mistral-vibe-acp/__init__.py")
spec = importlib.util.spec_from_file_location("vibe_seat_test", plugin)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

tl = threading.local()
m._conversation_key = lambda: "session|" + getattr(tl, "sid", "")
MODEL = os.environ.get("VIBE_TEST_MODEL", "zai-glm-5-3-flash")
client = m.WarmACPClient(command=m._COMMAND, args=list(m._ARGS), pool_size=6,
                         api_key="mistral-vibe-acp", base_url="acp://mistral-vibe-acp")
run = uuid.uuid4().hex[:6]
results, ok = {}, True


def text(resp):
    try:
        return (resp.choices[0].message.content or "").strip()
    except Exception:
        return repr(resp)[:300]


def ask(sid, messages):
    tl.sid = sid
    return text(client._create_chat_completion(model=MODEL, messages=messages))


def convo(name, word):
    sid = f"seat-test-{run}-{name}"
    hist = [{"role": "user", "content": f"Remember this codeword: {word}. Reply with exactly: stored {word}"}]
    r1 = ask(sid, hist)
    hist += [{"role": "assistant", "content": r1},
             {"role": "user", "content": "What codeword did I give you? Reply with only the codeword."}]
    r2 = ask(sid, hist)
    results[name] = (sid, word, r1, r2, hist + [{"role": "assistant", "content": r2}])


words = {"A": "HAWK-5190", "B": "OTTER-2267"}
threads = [threading.Thread(target=convo, args=(n, w)) for n, w in words.items()]
for t in threads:
    t.start()
for t in threads:
    t.join()
for n, (sid, word, r1, r2, _) in results.items():
    other = words["B" if n == "A" else "A"]
    good = word in r1 and word in r2 and other not in r1 + r2
    ok &= good
    print(f"{n}: turn1={r1!r} turn2={r2!r} -> {'PASS' if good else 'FAIL'}")

sid, word, _, _, hist = results["A"]
m._on_session_finalize(session_id=sid)
time.sleep(1)
r3 = ask(sid, hist + [{"role": "user", "content": "Repeat the codeword one more time, only the codeword."}])
good = word in r3 and words["B"] not in r3
ok &= good
print(f"A after close+reopen: {r3!r} -> {'PASS' if good else 'FAIL'}")
m._on_session_finalize(session_id=results["B"][0])
m._on_session_finalize(session_id=sid)
m._shutdown_all_pools()
print("OVERALL", "PASS" if ok else "FAIL", "run", run)
sys.exit(0 if ok else 1)
