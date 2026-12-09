# Hermes Mistral Vibe ACP

Hermes provider for Mistral's `vibe-acp` harness: a warm (keep-alive) ACP client,
a Vibe-pool key rotator, and the core-side patches that make a live-only model
picker honest. One Mistral-specific package, not a generic ACP framework.

Why ACP: as of the December 2026 billing cycle Mistral rebuckets third-party
API-key calls onto the API allowance, while "Mistral harnesses via ACP with
third-party tools" stay on the Vibe allowance. `vibe-acp` is the Mistral harness,
so this path bills the Vibe pool.

## Contents and file hashes

| path | sha256 | what it is |
|---|---|---|
| `model-providers/mistral-vibe-acp/__init__.py` | `67e7fd035dba1aeda1608850bc050579050c1fc49c070f6ba1e895c1939f19dd` | provider profile, `WarmACPClient`, image bridge, keepalive facade |
| `model-providers/mistral-vibe-acp/plugin.yaml` | — | manifest, `version: 1.4.1` |
| `scripts/vibe_acp_rotator.py` | `0a58ca8ac79dac552a431dfaf50d3becc9145f4edbf30b32577d500d4702de5a` | pool-key selector, `vibe-acp` launcher, request fast-fail, Vibe 3.2.x `usage_limit` rotation (bench-before-forward) |
| `core/hermes_cli/vibe_acp_catalog.py` | `909ce38bceaabf404f03d598e0bd72f90e8de105a2b71e235878fbca03cb103e` | **required core dependency** (authenticated catalog + confirmed selection) |
| `patches/94-vibe-acp-strict-*.patch` | — | six core patches, see below |
| `install.sh` | — | idempotent installer: core dependency first, then plugin, then verify |
| `tests/test_vibe_acp_plugin.py` | — | 27 dead checks (keepalive, isolation, reuse, invalidation, strict catalog) |
| `tests/test_rotator_usage_limit.py` | — | dead checks: Vibe 3.2.x `usage_limit` classification + bench-before-forward e2e (fake worker, no keys) |
| `tests/test_acp_idle_guard.py` | — | dead idle-guard check (silent-but-alive worker recycled) |
| `tests/test_acp_idle_guard_live.py` | — | optional live harness check, **bills Vibe calls** |

`mistral_vibe_acp_provider.py` and `vibe_acp_rotator.py` at the repo root are
byte-identical compatibility copies of the two Python files above.

## Install (one command)

```bash
sudo ./install.sh            # core dependency + patches + plugin + rotator + verify
./install.sh --check         # report only, change nothing
./install.sh --no-core       # files only, when the core already carries 94-*
```

The plugin imports `hermes_cli.vibe_acp_catalog` **at call time**, so the core
dependency is installed *before* the plugin file is replaced. Copying the plugin
alone onto a box without that module breaks the picker and every prompt with
`ImportError`. `install.sh` also probes for an interpreter that can actually
import the Hermes tree — `$PYTHON` and the venv are not trustworthy on every box.

Manual equivalent:

```bash
uv tool install --python 3.14 mistral-vibe          # provides vibe-acp
cp core/hermes_cli/vibe_acp_catalog.py  /usr/local/lib/hermes-agent/hermes_cli/
cp model-providers/mistral-vibe-acp/*   ~/.hermes/plugins/model-providers/mistral-vibe-acp/
cp scripts/vibe_acp_rotator.py          ~/.hermes/scripts/
hermes auth add mistral-vibe                        # one or more Vibe pool keys
```

The plugin spawns the rotator through `_COMMAND` (pinned to
`/usr/local/lib/hermes-agent/venv/bin/python3`), because the rotator imports the
credential pool and `ruamel.yaml`. On a box whose interpreter path differs, change
`_COMMAND` to the interpreter that can import `ruamel`.

Provider config block (config values are read live; a plugin-directory edit is
picked up by the provider-plugin stamp, **core** `94-*` patches load only at
gateway boot):

```yaml
providers:
  mistral-vibe-acp:
    name: Mistral Vibe ACP
    base_url: acp://mistral-vibe-acp
    discover_models: false
    enabled: true
    request_timeout_seconds: 300
    stale_timeout_seconds: 300
    models:
      - mistral-vibe-acp/mistral-large-4-0
      - mistral-vibe-acp/zai-glm-5-3
      - mistral-vibe-acp/zai-glm-5-3-flash
      - mistral-vibe-acp/mistral-medium-latest
      - mistral-vibe-acp/mistral-medium-3.5
      - mistral-vibe-acp/deepseek-v4-1-flash-1017
```

## What the provider does

- **Warm harness, one process.** `initialize` is paid once per worker; later turns
  pay `session/new` + model select + model time. Measured cold handshake was
  ~4.8–5.0 s (spawn ~2 ms, `initialize` ~2.4 s, `session/new` ~1.3–1.8 s, model
  select ~0.6 s).
- **Continuation-first.** One ACP session per Hermes thread; a follow-up turn
  sends only the new user message. Fresh sessions are the *fallback*, not the
  default: any prompt-level failure drops the thread's cached session so the retry
  opens a fresh one instead of stacking on a dead `sessionId`.
- **Six warm lanes** (`pool_size=6`), acquired conversation-affinely so one chat
  never splits across two workers. Each streamed turn owns its result holder in
  the call frame — a holder on `self` is clobbered once the pool is shared.
- **Alive-keepalive.** While a turn is in flight and the worker process is alive,
  the stream yields an empty-delta chunk every ~20 s. A harness that is thinking
  or compacting is alive, not dead; without these the gateway's stale clock kills
  mid-work. The sentinel never reaches visible text.
- **Idle guard.** Any server→client message resets the timer; silence past
  `HERMES_ACP_STREAM_IDLE_TIMEOUT` (default 300 s) raises `WarmACPIdleTimeout`,
  recycles the worker, and does **not** bench the key.
- **Fast-fail rotator.** On worker death or replacement mid-request the rotator
  answers every pending JSON-RPC id with an explicit error, so a dead worker costs
  ~2 s instead of the full stale window. Rotation is failure-driven only
  (401/402/429); a plain worker death never benches a key.
- **Native vision.** The CLI reads images from files, so image parts are saved to
  disk and referenced by absolute path; the model views them with its own vision.

## Core patches (`patches/94-*`)

| patch | file | effect |
|---|---|---|
| `adapter` | `plugins/platforms/discord/adapter.py` | refresh failure shows a retry message instead of an empty model select |
| `model_switch_providers` | `hermes_cli/model_switch_providers.py` | this row's models come from the live catalog only; failure keeps the row visible and labelled |
| `vibe_acp_catalog` | `hermes_cli/vibe_acp_catalog.py` | **new module**: account-scoped catalog + `confirm()` selection gate |
| `turn_api_error` | `agent/turn_api_error.py` | a rejected selection ends the turn with `/model` guidance |
| `slash_commands_status` | `gateway/slash_commands_status.py` | `/status` names the served model, or says the saved selection is unavailable |
| `run_turn_persistence` | `gateway/run_turn_persistence.py` | a failed ACP selection never earns a model footer |

The catalog module resolves the account's key once, caches the advertised IDs for
60 s per key, and `confirm()` refuses to send a prompt unless the requested ID is
advertised and the harness acknowledges it (`currentValue`).

## Verify

Dead checks (no network, no billing):

```bash
python3 tests/test_vibe_acp_plugin.py model-providers/mistral-vibe-acp/__init__.py
HERMES_ACP_STREAM_IDLE_TIMEOUT=2 python3 tests/test_acp_idle_guard.py model-providers/mistral-vibe-acp/__init__.py
```

Expected: `27 passed, 0 failed` and `RESULT: ALL PASS`.

One live turn on a box with pool keys (bills a single tiny Vibe call):

```bash
hermes chat --provider mistral-vibe-acp -m mistral-vibe-acp/zai-glm-5-3 \
  -q 'Reply with exactly: HERMES_VIBE_OK' -Q
```

Expected: `HERMES_VIBE_OK`.

## Verification history (what was actually run)

- 2026-12-06, source box with `__init__.py` `d334cf1e…`: `tests/test_vibe_acp_plugin.py`
  → 27/27; `tests/test_acp_idle_guard.py` → ALL PASS; live one-shot →
  `HERMES_VIBE_OK`; `install.sh` re-run on an already-installed box → identical
  files, verify green.
- Same suite against the previous plugin (`97f33f5d…`) → 24/27. The three failures
  are the call-frame holder check and both concurrent-stream isolation checks, i.e.
  the suite reproduces the bug the current file fixes.
- 2026-11-30 idle-guard measurements that set the 300 s window still apply: a
  normal two-tool turn answered in 14.5 s (first text 11.6 s); a `sleep 60` tool
  call with the window forced to 12 s raised the guard at 18.4 s and recycled the
  worker; the next turn answered in 5.2 s.
- Earlier cold/warm figures (2026-11-23/24): cold turn 8.4–13.2 s, warm turns 2.6,
  4.2, 4.8 s, SIGKILL recovery 10.5 s, warm `list_models` 0.9–1.3 s.
- Not verified in this repository: a full Discord turn on a gateway that has
  booted the `94-*` core patches. Those patches load at boot, so that check needs
  an operator-authorized restart and is not claimed here.

## Warm-session rules

- Keep the harness process warm; keep child stderr (discarding it hides the real
  exit reason).
- Reuse one ACP session per Hermes thread (continuation-first) and drop it only
  after a failed prompt.
- A bad key cannot be swapped inside a live process: tear the slot down and respawn
  through the rotator with the next pool key.
- Stream chunks must be `types.SimpleNamespace` objects — a dict chunk raises
  `'dict' object has no attribute 'choices'`, which the gateway reports as
  `Streaming failed before delivery` and then falls back on both attempts.

## Repository layout

```text
core/hermes_cli/vibe_acp_catalog.py      required core dependency
model-providers/mistral-vibe-acp/        plugin (__init__.py, plugin.yaml)
scripts/vibe_acp_rotator.py              rotator
patches/94-vibe-acp-strict-*.patch       core integration patches
tests/                                   dead suites + optional live suite
install.sh                               dependency-aware installer
```
