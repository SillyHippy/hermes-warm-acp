#!/usr/bin/env bash
# Install / update the Mistral Vibe ACP Hermes provider on one box.
#
# Order matters: the plugin imports hermes_cli.vibe_acp_catalog at call time, so
# the core dependency is installed BEFORE the plugin file is replaced. Copying the
# plugin alone onto a box without that module makes the picker and every prompt
# fail with ImportError.
#
#   install.sh                 # core dependency + plugin + rotator + verify
#   install.sh --no-core       # files only (core already carries 94-*)
#   install.sh --check         # verify only, change nothing
#
# Never restarts a gateway: core-module patches load at the next boot, and that
# restart is the operator's decision.
set -euo pipefail

HERMES_HOME=${HERMES_HOME:-$HOME/.hermes}
TREE=${HERMES_TREE:-/usr/local/lib/hermes-agent}
SRC=$(cd "$(dirname "$0")" && pwd)
# The interpreter that can actually import the Hermes tree. $PYTHON and the venv
# are not trustworthy on every box (a stray 3.14 env on PATH fails on pydantic),
# so probe instead of assuming.
pick_python() {
  local cand
  for cand in "${PYTHON:-}" "$TREE/venv/bin/python3" "$(command -v python3)" /usr/local/bin/python3; do
    [ -n "$cand" ] && [ -x "$cand" ] || continue
    if PYTHONPATH="$TREE" "$cand" -c 'import providers, agent.acp_client, agent.acp_openai_bridge as b, hermes_cli.vibe_acp_catalog as c; b.extract_tool_calls_from_text("<tool_call>{\"function\":{\"name\":\"x\",\"arguments\":\"{}\"}}</tool_call>")' >/dev/null 2>&1; then
      printf '%s' "$cand"; return 0
    fi
  done
  return 1
}
PY=$(pick_python) || PY=${PYTHON:-$(command -v python3)}
PLUGIN_DST=$HERMES_HOME/plugins/model-providers/mistral-vibe-acp
ROTATOR_DST=$HERMES_HOME/scripts/vibe_acp_rotator.py
TS=$(date -u +%Y%m%dT%H%M%SZ)

MODE=install
case "${1:-}" in
  --no-core) MODE=nocore ;;
  --check)   MODE=check ;;
  "")        : ;;
  *) echo "usage: $0 [--no-core|--check]" >&2; exit 2 ;;
esac

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -d "$TREE" ] || die "Hermes tree not found at $TREE (set HERMES_TREE)"
[ -x "$PY" ] || die "no python interpreter"
say "interpreter: $PY"

# ---------------------------------------------------------------- core patches
# Header contract (same as ~/.hermes/local-patches): "# marker: <string that only
# exists once applied>" + "# paths: <repo-relative files>".
patch_marker() { sed -n 's/^# marker: //p' "$1" | head -1; }
patch_paths()  { sed -n 's/^# paths: //p'  "$1" | head -1; }

patch_present() {
  local p=$1 marker paths f
  marker=$(patch_marker "$p"); paths=$(patch_paths "$p")
  [ -n "$marker" ] && [ -n "$paths" ] || return 1
  for f in $paths; do
    [ -f "$TREE/$f" ] && grep -qF -- "$marker" "$TREE/$f" && return 0
  done
  return 1
}

apply_core_patches() {
  local p name marker paths
  for p in "$SRC"/patches/9[4578]-*.patch; do
    [ -f "$p" ] || continue
    name=$(basename "$p")
    if patch_present "$p"; then say "PRESENT $name"; continue; fi
    # the catalog patch CREATES a file: if the file is already there (vendored
    # copy, or a previous install), the patch cannot apply and must not.
    paths=$(patch_paths "$p")
    if grep -q '^new file mode' "$p" && [ -f "$TREE/${paths%% *}" ]; then
      marker=$(patch_marker "$p")
      if grep -qF -- "$marker" "$TREE/${paths%% *}"; then say "PRESENT $name (file already carries the marker)"; continue; fi
      die "$name creates a file that exists without the expected marker; inspect $TREE/${paths%% *} by hand"
    fi
    if [ "$MODE" = check ]; then say "MISSING $name"; continue; fi
    if git -C "$TREE" apply --3way --whitespace=nowarn "$p"; then
      git -C "$TREE" reset -q HEAD -- $paths 2>/dev/null || true
      if patch_present "$p"; then say "APPLIED  $name"; else die "$name applied but its marker is absent"; fi
    else
      die "$name did not apply cleanly against $TREE (inspect with: git -C $TREE status)"
    fi
  done
}

ensure_catalog_module() {
  local dst=$TREE/hermes_cli/vibe_acp_catalog.py
  if [ -f "$dst" ] && grep -qF 'class VibeSelectionError' "$dst"; then
    say "PRESENT hermes_cli/vibe_acp_catalog.py"
    return
  fi
  [ "$MODE" = check ] && { say "MISSING hermes_cli/vibe_acp_catalog.py"; return; }
  install -m 0644 "$SRC/core/hermes_cli/vibe_acp_catalog.py" "$dst"
  say "INSTALL hermes_cli/vibe_acp_catalog.py"
}

# ------------------------------------------------------------------- plugin
install_files() {
  mkdir -p "$PLUGIN_DST" "$(dirname "$ROTATOR_DST")"
  if [ -f "$PLUGIN_DST/__init__.py" ]; then
    local old_ver current_sha
    old_ver=$(sed -n 's/^version: //p' "$PLUGIN_DST/plugin.yaml" 2>/dev/null | head -1)
    current_sha=$(sha256sum "$PLUGIN_DST/__init__.py" | cut -d' ' -f1)
    if [ "$current_sha" = "$(sha256sum "$SRC/model-providers/mistral-vibe-acp/__init__.py" | cut -d' ' -f1)" ]; then
      say "PRESENT plugin __init__.py (identical)"
    else
      local bak="$PLUGIN_DST.bak-${old_ver:-unknown}-$TS"
      cp -a "$PLUGIN_DST" "$bak"
      say "BACKUP  $bak"
    fi
  fi
  install -m 0644 "$SRC/model-providers/mistral-vibe-acp/__init__.py" "$PLUGIN_DST/__init__.py"
  install -m 0644 "$SRC/model-providers/mistral-vibe-acp/plugin.yaml" "$PLUGIN_DST/plugin.yaml"
  install -m 0644 "$SRC/scripts/vibe_acp_rotator.py" "$ROTATOR_DST"
  say "INSTALL plugin + rotator"
}

# ------------------------------------------------------------------- verify
verify() {
  local rc=0
  "$PY" -m py_compile "$PLUGIN_DST/__init__.py" "$ROTATOR_DST" \
    && say "OK      py_compile plugin + rotator" || rc=1
  "$PY" -m py_compile "$TREE/hermes_cli/vibe_acp_catalog.py" \
    && say "OK      py_compile core catalog module" || rc=1
  PYTHONPATH="$TREE" "$PY" - <<'EOF' || rc=1
import sys
try:
    import hermes_cli.vibe_acp_catalog as c
    assert all(hasattr(c, n) for n in ("catalog", "confirm", "selection_error", "enabled_ids", "VibeSelectionError"))
    print("OK      hermes_cli.vibe_acp_catalog imports with the full surface")
except Exception as exc:
    print("FAIL    core catalog dependency: %r" % (exc,)); sys.exit(1)
EOF
  PYTHONPATH="$TREE" HERMES_TREE="$TREE" "$PY" "$SRC/tests/test_vibe_acp_plugin.py" "$PLUGIN_DST/__init__.py" \
    || rc=1
  PYTHONPATH="$TREE" HERMES_ACP_STREAM_IDLE_TIMEOUT=${HERMES_ACP_STREAM_IDLE_TIMEOUT:-2} \
    "$PY" "$SRC/tests/test_acp_idle_guard.py" "$PLUGIN_DST/__init__.py" || rc=1
  return $rc
}

say "== Vibe ACP install: tree=$TREE home=$HERMES_HOME mode=$MODE"
if [ "$MODE" != nocore ]; then
  apply_core_patches
  ensure_catalog_module
else
  say "SKIP    core patches (--no-core)"
fi
if [ "$MODE" != check ]; then
  install_files
fi
say "== verify"
verify
say ""
say "Core-module patches (94-*) load at the NEXT gateway boot."
say "Live activation of 94-* therefore needs one authorized restart; the plugin"
say "directory itself is picked up by the provider plugin stamp."
say "Check state: hermes config get providers.mistral-vibe-acp"
