# 2026-12-25: delta resume, on-disk session records, compression and timeout settings

Branch `delta-resume-session-records`. Experimental; measured on Zo, not yet production.

## Plugin changes (`model-providers/mistral-vibe-acp/__init__.py`)

1. **VIBE_DELTA_RESUME**: each remembered session also stores the message `count` it covers.
   If a returning chat's history merely *grew* past that point (cut-off reply kept as a stub,
   tool results, extra user message), the saved Vibe session is reopened with `session/load`
   and only the new tail is sent. Before, any mismatch of the exact-prefix fingerprint fell
   back to `session/new` plus a full-history resend. `SEAT turn` log lines now carry `delta=N`.
2. **VIBE_RECORDS_ON_DISK**: reopen records persist to `$HERMES_HOME/state/vibe_acp_session_records.json`
   (0600, flock-merged, 7-day TTL, 512 max) so they survive a gateway restart.
3. Silence guard default 300s -> 180s (a legit 131s inter-event gap was measured; 90s would cut it).
4. Warm spares default 1 -> 2 (about 300 MB each).

## Hermes settings used with it (`config.yaml`, no secrets)

```yaml
compression:
  model_thresholds:
    mistral-vibe-acp: 0.8
  threshold_tokens_by_provider:      # needs local patch hermes-compaction-provider-cap
    mistral-vibe-acp: 800000
    custom:mistral-vibe-acp: 800000
providers:
  mistral-vibe-acp:
    request_timeout_seconds: 1800    # was 300: the whole-request limit was cutting working turns
```

`patches/100-vibe-hygiene-msg-limit.patch` raises the gateway hygiene message limit to 5000 for
Vibe routes so a long chat is not compressed or clipped at 400 messages.

## Measured (Zo, GLM 5.3 high, 664k-char history, process restart between messages)

| | message 2 time | chars sent |
|---|---|---|
| main (full resend) | 11.6s (7 min gap), 7.6s (immediate) | ~664,000 |
| this branch (reopen + delta) | 14.5s (7 min gap), 13.0s (immediate) | ~450 |

Reopen is **not faster** in these runs: Mistral prefix-caches and prefills quickly, and
`session/load` replays the saved history (about +3s). The benefit is that a lost session no
longer depends on an exact history match, sends far fewer tokens, and avoids the
cut-off -> resend -> cut-off loop. Reproduce with `tests/bench_resume_ab.py`
(`AB_MODEL`, `AB_WORDS`, `AB_SEED`; args: plugin path, phase 1|2, session key).
