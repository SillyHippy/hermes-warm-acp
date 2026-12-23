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
| `model-providers/mistral-vibe-acp/__init__.py` | `c3a6c95bbd13b91a0cdb2688d8ad49855bb6d89f957c63d8dc005ce5b6c9674b` | provider profile, `WarmACPClient` with per-session seats, native image blocks, keepalive facade, setup silence guard |
| `model-providers/mistral-vibe-acp/plugin.yaml` | — | manifest, `version: 1.6.0` |
| `scripts/vibe_acp_rotator.py` | `0a58ca8ac79dac552a431dfaf50d3becc9145f4edbf30b32577d500d4702de5a` | pool-key selector, `vibe-acp` launcher, request fast-fail, Vibe 3.2.x `usage_limit` rotation (bench-before-forward) |
| `core/hermes_cli/vibe_acp_catalog.py` | `909ce38bceaabf404f03d598e0bd72f90e8de105a2b71e235878fbca03cb103e` | **required core dependency** (authenticated catalog + confirmed selection) |
| `patches/94-vibe-acp-strict-*.patch` | — | six core patches, see below |
| `patches/95-named-acp-route.patch` | `8b7628ac7ba5e49179e83abfa3c00bd008941623806d6a2ceaa1cf8e6b28d16f` | named-route fix: resolves a named ACP picker entry to the external-process runtime on every surface (see below) |
| `tests/test_acp_route_parity.py` | — | 2 dead checks x 8 surfaces: `mistral-vibe-acp` and `custom:mistral-vibe-acp` must both resolve to the ACP process runtime, never bare HTTP `custom` |
| `install.sh` | — | idempotent installer: core dependency first, then plugin, then verify |
| `tests/test_vibe_acp_plugin.py` | — | 27 dead checks (keepalive, isolation, reuse, invalidation, strict catalog) |
| `tests/test_rotator_usage_limit.py` | — | dead checks: Vibe 3.2.x `usage_limit` classification + bench-before-forward e2e (fake worker, no keys) |
| `tests/test_acp_idle_guard.py` | — | dead idle-guard check (silent-but-alive worker recycled) |
| `tests/test_vibe_setup_guard.py` | — | setup silence, bounded stdin write, custom timeout alias, blank heartbeat |
| `patches/97-custom-provider-timeout-alias.patch` | — | `custom:<provider>` inherits the bare provider request and stale timeouts |
| `patches/98-blank-stream-heartbeat.patch` | — | empty keepalive refreshes liveness and is not labeled a received reply |
| `tests/test_acp_idle_guard_live.py` | — | optional live harness check, **bills Vibe calls** |
| `tests/test_session_seats_live.py` | — | optional live seat check (two concurrent threads, no codeword bleed, close + reopen), **bills ~5 Vibe calls** |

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
- **Session seats** (`VIBE_SESSION_SEATS`, plugin 1.5.0). Each Hermes session ID
  (`HERMES_SESSION_ID`) owns one worker process for that process's whole life; a
  seat is never handed to another session, so context cannot bleed between
  threads. Up to `pool_size` (6) seats plus `VIBE_WARM_SPARES` (default 1)
  pre-initialized spares, so a new thread skips the ~2.4 s handshake. Many seats
  share the same pool key — keys are not one-per-worker. A turn with no session
  key (discovery, unbound callers) gets a one-off process closed afterwards.
- **Close and reopen.** A seat closes when its session is finalized, reset or
  deleted (session hooks), or after `VIBE_SEAT_IDLE_SECONDS` (default 1800) idle.
  The Vibe `sessionId` is remembered, and when the thread returns its new seat
  reopens the saved session with `session/load` and sends only the new message
  (measured: 466 prompt chars instead of ~60k, prompt cache hit). Key rotation
  or a worker death before any text was delivered retires the seat and retries
  once on a fresh process with the next key, reopening the same Vibe session.
  Each streamed turn owns its result holder in the call frame, and `session/update`
  traffic tagged with another session's ID is dropped (`dropped_foreign`).
- **Seat log.** `SEAT` lines in the plugin debug log record `bind`, `reuse`,
  `reopen`, `retire` (with reason) and `spare_ready`.
- **Alive-keepalive.** While a turn is in flight and the worker process is alive,
  the stream yields an empty-delta chunk every ~20 s. A harness that is thinking
  or compacting is alive, not dead; without these the gateway's stale clock kills
  mid-work. The sentinel never reaches visible text.
- **Idle guard.** Any server→client message resets the timer; silence past
  `HERMES_ACP_STREAM_IDLE_TIMEOUT` (default 300 s) raises `WarmACPIdleTimeout`,
  recycles the worker, and does **not** bench the key. The same window covers
  `initialize`, `session/new`, and `session/set_config_option`. A stdin write
  that does not return inside that window raises `WarmACPWriteTimeout` and
  recycles the worker. The plugin log names the setup request that is waiting.
- **Fast-fail rotator.** On worker death or replacement mid-request the rotator
  answers every pending JSON-RPC id with an explicit error, so a dead worker costs
  ~2 s instead of the full stale window. Rotation is failure-driven only
  (401/402/429); a plain worker death never benches a key.
- **Native images** (`VIBE_NATIVE_IMAGES`, plugin 1.6.0). Image parts are sent to
  `vibe-acp` as ACP image content blocks (the agent advertises
  `promptCapabilities.image`). A vision model (GLM 5.3 Flash, Mistral 5, Large 4,
  DeepSeek V4.1 Flash) views them directly; a model without image input (GLM 5.3)
  gets them described by Vibe's own same-account vision fallback. Up to 8 newest
  images per prompt go inline; an image Vibe would reject (format other than
  PNG/JPEG/GIF/WebP, over 7.5 MiB, or past the count cap) is saved to disk and
  referenced by path instead. The old path-only bridge made a blind model open the
  file with `read_file`, which cannot see it, so it fell back to OCR.
  Hermes only hands an image to the plugin when the model row carries
  `supports_vision: true` (under `providers.mistral-vibe-acp.models.<row>`); without
  it Hermes describes the image with `auxiliary.vision` first, the plugin receives
  text only, and the debug log shows `SEAT turn ... images=0`.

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

## Named ACP route (`patches/95-named-acp-route.patch`)

**Symptom.** One surface (Discord) completes turns on the ACP provider while
another (desktop/mobile, any non-Discord session) dies in ~4 ms with
`APIConnectionError` and silently falls back: the session row holds
`provider: custom` + `base_url: acp://mistral-vibe-acp`, and Hermes builds an
HTTP client against an `acp://` URL — which is not HTTP. The plugin is never
entered.

**Root cause.** The provider profile is registered with
`auth_type: external_process`, and the resolver has an external-process
dispatch (`_resolve_external_process_runtime`) — but only for provider
identities it recognizes as registered external-process providers. A session
whose route was recorded as the generic `custom` (bare, without the
`custom:mistral-vibe-acp` identity) never reaches that dispatch:
`_resolve_named_custom_runtime` returns a plain HTTP `custom` runtime first,
with `base_url` carried straight from the frozen route.

**Fix — exactly this, and nothing broader.** Inside
`_resolve_named_custom_runtime` (`hermes_cli/runtime_provider_custom.py`),
after the entry's `base_url` is resolved and before any credential work: when
the base URL is an ACP scheme (`acp://` or `acp+tcp://`), the requested name is
not bare `custom`, and the registered provider profile behind that name is an
`external_process` profile whose `base_url` equals the entry's base URL —
return the external-process runtime (`_resolve_external_process_runtime`), and
raise if its launch endpoint differs from the selected route. Never infer a
process from an arbitrary URL or a model ID: the registered
(name, `external_process`, same-URL) triple is required, so a misconfigured
`acp://` entry that no plugin registered still resolves as plain HTTP and
fails loudly instead of launching something.

**Implementation order that was verified to work:**

1. Apply the patch. It carries the standard header contract
   (`# marker: ACP_NAMED_PROCESS_ROUTE`, `# paths:`), so on a live box it goes in
   `~/.hermes/local-patches/95-named-acp-route.patch` and
   `apply-local-patches.sh` reapplies it after every Hermes update
   (marker-present = skip; failed apply rolls the file back; never blocks boot).
   On a fresh box, `install.sh` now applies `patches/9[45]-*.patch` in order.
2. Verify the code without restarting:
   `grep -c ACP_NAMED_PROCESS_ROUTE <tree>/hermes_cli/runtime_provider_custom.py`
   → `1`, then `python3 -m py_compile` the file.
3. Run the parity test against the installed tree:
   `tests/test_acp_route_parity.py` asserts both picker spellings
   (`mistral-vibe-acp` and `custom:mistral-vibe-acp`), both launch paths
   (with and without an explicit `base_url`), and both resolution surfaces
   (session `route_runtime` and plain `resolve_runtime_provider`) return the
   external-process runtime — and that HTTP providers are untouched.
4. Restart the gateway (operator-authorized): the resolver loads at boot, so a
   running gateway keeps the old code until it restarts. New provider plugins
   also register at boot only.
5. Verify from the surface that was broken, not just the one that worked:
   the live canary is
   `hermes -z 'Reply with exactly: VIBE_ROUTE_OK' -m mistral-vibe-acp/zai-glm-5-3 --provider mistral-vibe-acp`.
   Expected: `VIBE_ROUTE_OK`. Then confirm the session's own turn log shows
   `client created from provider profile ... WarmACPClient` for the failing
   surface. A first canary right after a gateway restart can fail with
   "does not offer zai-glm-5-3 on this account" (fresh worker's key selection);
   retry once on a fresh session before diagnosing deeper.

**Fleet rollout (2026-12-14):** applied and verified on all three boxes —
Zo main (gateway restarted; live GLM 5.3 turn through the previously-broken
desktop session), VPS jls-nj-01 (gateway restarted; live `VIBE_ROUTE_OK`
canary), InstaBox clone (machine resumed; live `VIBE_ROUTE_OK` canary; machine
suspended back). 403 existing regression tests + the 8-surface parity test
passed before any restart. Rollback: restore
`hermes_cli/runtime_provider_custom.py` from the pre-change backup and remove
the patch from `local-patches/` (next boot reverts the route).

## Verify

Dead checks (no network, no billing):

```bash
python3 tests/test_vibe_acp_plugin.py model-providers/mistral-vibe-acp/__init__.py
HERMES_ACP_STREAM_IDLE_TIMEOUT=2 python3 tests/test_acp_idle_guard.py model-providers/mistral-vibe-acp/__init__.py
python3 tests/test_acp_route_parity.py   # run from the INSTALLED Hermes tree:
#   cd <hermes tree> && PYTHONPATH=$PWD <tree>/venv/bin/python3 <repo>/tests/test_acp_route_parity.py
```

Expected: `27 passed, 0 failed` and `RESULT: ALL PASS`.

One live turn on a box with pool keys (bills a single tiny Vibe call):

```bash
hermes chat --provider mistral-vibe-acp -m mistral-vibe-acp/zai-glm-5-3 \
  -q 'Reply with exactly: HERMES_VIBE_OK' -Q
```

Expected: `HERMES_VIBE_OK`.

## Verification history (what was actually run)

- 2026-12-23, plugin 1.6.0 rolled out with the Hermes v1.0.7/v1.0.6 → v1.0.8 update
  on VPS jls-nj-01 (file byte-identical to this repo) and the InstaBox clone
  (`/data/home` paths + runtime `_COMMAND` resolver kept). The repo's
  `patches/9[4578]-*` apply cleanly to stock v1.0.8 (`a6a705983d77`). Both boxes
  needed `supports_vision: true` added to their `mistral-vibe-acp` model rows; before
  that, Insta's turn logged `images=0` (image pre-described by `auxiliary.vision`).
  After: a one-shot `hermes chat --image` through each restarted gateway logged
  `images: inline=1 disk=0` and `SEAT turn ... images=1`, and GLM 5.3 named the
  colour of a solid test PNG on both boxes.
- 2026-12-23, native images (plugin 1.6.0) on Zo, Vibe 3.2.2: dead suite
  `test_vibe_acp_plugin.py` 35/35 (8 new image checks). Live, fresh process through
  the plugin's `create_client()` streaming path, two turns per thread: GLM 5.3 read
  a 300 KB and a 4 MB PNG screenshot correctly (turn 2 reused the session and
  recalled the image), GLM 5.3 Flash read a 300 KB screenshot correctly. Direct ACP
  comparison: path-only bridge on GLM 5.3 used ~142k tokens and fell back to OCR;
  the inline block used ~28k.
- 2026-12-19, session seats (plugin 1.5.0) on Hermes v1.0.7 (`364f6582025d`):
  dead suites `test_vibe_acp_plugin.py` 27/27, `test_acp_idle_guard.py` ALL PASS,
  `test_vibe_setup_guard.py`, `test_rotator_environment.py`,
  `test_rotator_usage_limit.py` and `test_acp_route_parity.py` pass;
  `patches/94-vibe-acp-strict-model_switch_providers.patch` and
  `patches/98-blank-stream-heartbeat.patch` rebuilt against stock v1.0.7 and
  `git apply --check` clean. Live: `test_session_seats_live.py` PASS (two
  concurrent threads kept their own codewords; thread A recalled its codeword after
  its seat was closed and reopened). Through a restarted Zo gateway: separate seats
  per session, close on finalize, reopen with 466 prompt chars and a cache hit.
  Also deployed to VPS jls-nj-01 (direct plugin test passed twice, no orphaned
  rotators) and the InstaBox clone (gateway turn passed; that box keeps
  `~/.hermes` under `/data/home` and resolves `_COMMAND` at runtime).

- 2026-12-14, named-route rollout: `95-named-acp-route.patch` applied on Zo main,
  VPS jls-nj-01 and the InstaBox clone (all at Hermes `0d114645`). Before any
  restart: 403 gateway/runtime-provider regression tests + the 8-surface parity
  suite passed in an isolated tree. After each box's gateway restart (Insta:
  machine resume): live canary returned `VIBE_ROUTE_OK`, and the previously
  failing desktop session completed a real GLM 5.3 turn through
  `WarmACPClient` with no `APIConnectionError` and no fallback.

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
patches/95-named-acp-route.patch         named ACP entry -> process runtime, all surfaces
patches/97-custom-provider-timeout-alias.patch  custom: provider timeout alias
patches/98-blank-stream-heartbeat.patch  blank keepalive is not a received reply
tests/                                   dead suites + optional live suite
install.sh                               dependency-aware installer
```
