import importlib.util, sys, time, os, random
sys.path.insert(0, "/usr/local/lib/hermes-agent")
os.chdir("/tmp")
plugin, phase, KEY = sys.argv[1], sys.argv[2], sys.argv[3]
spec = importlib.util.spec_from_file_location("vibe_ab_" + phase, plugin)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod._conversation_key = lambda: KEY
client = mod.MistralVibeACPProfile.__new__(mod.MistralVibeACPProfile)._create_client_inner()
M = os.environ.get("AB_MODEL", "mistral-vibe-acp/mistral-5-0-flash")
random.seed(int(os.environ.get("AB_SEED","7")))
words = "ledger docket affidavit service summons county clerk filing hearing notice motion order exhibit".split()
doc = " ".join(random.choice(words) for _ in range(int(os.environ.get("AB_WORDS","33000"))))
msgs = [{"role": "system", "content": "You are a terse assistant."},
        {"role": "user", "content": "The secret word is MANGO. Background document follows:\n" + doc + "\nReply with exactly: OK"}]
if phase == "2":
    msgs += [{"role": "assistant", "content": "OK"},
             {"role": "user", "content": "What was the secret word? Reply with the word only."}]
t = time.time()
r = client._create_chat_completion(model=M, messages=msgs, reasoning_effort="high")
print(f"phase {phase}: {time.time()-t:.1f}s -> {r.choices[0].message.content!r}  (history chars={sum(len(str(m['content'])) for m in msgs)})")
client.close()
for p in list(client._pool.active_processes):
    p.kill()
