"""Mistral Vibe ACP provider — Hermes drives the real ``vibe-acp`` harness over ACP stdio.

Why ACP instead of the API key: as of the December 2026 billing cycle, Mistral
rebuckets calls from non-Mistral clients (raw API-key usage) onto the monthly
API allowance, but explicitly keeps "Mistral harnesses via ACP with third-party
tools" on the Vibe allowance (the Pro/Education pool). ``vibe-acp`` *is* the
Mistral harness, so this path stays on the Vibe allowance.

Key rotation: the harness reads one MISTRAL_API_KEY, so Hermes spawns it through
``scripts/vibe_acp_rotator.py``, which selects from the mistral-vibe credential
pool (the six paid Vibe keys, fill_first) and benches+rotates on 401/402/429.

KEEP-WARM (2026-11-23): fleet research (Joseph bot design + live timing child)
proved ~4.8-5.0s of every turn is handshake overhead (initialize ~2.4s,
session/new ~1.8s cold). This profile returns ``WarmACPClient``, which keeps ONE
long-lived rotator+vibe-acp process across turns: spawn+initialize once, then a
fresh ACP session per turn (session/new -> model select -> prompt -> close).
Context flow is identical to the cold path (Hermes sends the pruned active
window every turn) — only the spawn/handshake cost is gone.

Failure handling: any request error poisons the worker — slot killed, next
checkout respawns through the rotator, which picks the next live pool key.
``is_closed`` stays False while a warm worker exists (lifecycle code would
otherwise close() the pool right after the first turn). ``close()`` tears down.
Opt-in to THIS provider only — the generic ACPClient and its invariant tests
are untouched, so every other ACP seat keeps today's behavior.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import sys
import threading
import time
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile


def _dbg_log(msg):
    try:
        import time as _t, traceback as _tb
        with open(_DBG_LOG_PATH, "a") as _f:
            _f.write(_t.strftime("%H:%M:%S") + " " + str(msg) + "\n")
    except Exception:
        pass
def _get_platform_config():
    """Return platform-specific configuration for vibe-acp.

    Detects Windows vs Unix-like systems and returns appropriate paths
    for the vibe-acp binary, log files, and image cache directories.
    """
    is_windows = sys.platform == "win32" or os.name == "nt"

    if is_windows:
        # Windows: use LOCALAPPDATA for user-specific paths
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            local_app_data = os.path.expanduser("~\\AppData\\Local")
        hermes_base = os.path.join(local_app_data, "hermes")

        # Binary: try PATH first, then common Windows locations
        binary_path = shutil.which("vibe-acp.exe") or shutil.which("vibe-acp")
        if not binary_path:
            for candidate in [
                os.path.join(local_app_data, "bin", "vibe-acp.exe"),
                os.path.join(local_app_data, "bin", "vibe-acp"),
            ]:
                if os.path.exists(candidate):
                    binary_path = candidate
                    break

        command = binary_path or "vibe-acp.exe"
        args = ()  # On Windows, vibe-acp.exe is called directly
        dbg_log_path = os.path.join(hermes_base, "logs", "vibe_plugin_debug.log")
        image_dir = os.path.join(hermes_base, "cache", "scratch", "vibe_acp_images")
    else:
        # Linux/macOS: existing behavior
        command = "/usr/local/lib/hermes-agent/venv/bin/python3"
        args = ("/root/.hermes/scripts/vibe_acp_rotator.py",)
        dbg_log_path = "/root/.hermes/logs/vibe_plugin_debug.log"
        image_dir = "/root/.hermes/cache/scratch/vibe_acp_images"

    return command, args, dbg_log_path, image_dir


# Platform-specific configuration
_COMMAND, _ARGS, _DBG_LOG_PATH, _VIBE_IMAGE_DIR = _get_platform_config()

# Errors that mean the WORKER's key is bad (rotate) rather than the prompt bad.
_POISON_MARKERS = ("billing_vibe_budget_exhausted", "backend_out_of_capacity", "2304", "3505", "HTTP 401", "HTTP 402", "HTTP 429")

# Silence guard for the long ACP call. The base driver waits on a whole-request
# deadline only (``_DEFAULT_TIMEOUT_SECONDS`` = 900s when the caller passes no
# timeout), so a harness that is ALIVE but produces no session/update is
# indistinguishable from a slow turn — a 2026-11-30 session sat mute for
# 15 minutes on this path. Measured legitimate inter-event gap on a real
# multi-tool turn: 131s (harness bash call + model think). Guard defaults to
# 300s (~2.3x that) and any session/update counts as liveness.
_IDLE_GUARD_ENV = "HERMES_ACP_STREAM_IDLE_TIMEOUT"
_IDLE_GUARD_DEFAULT_SECONDS = 300.0
# Bump when the guard's behaviour changes; also visible in plugin.yaml.
_IDLE_GUARD_VERSION = "1.1.0"
# VIBE_SETUP_IDLE_GUARD: setup requests use the same silence window as session/prompt,
# and a stdin write that does not return is bounded before the silence check can start.


class WarmACPIdleTimeout(TimeoutError):
    """No ACP event for the idle window: the hop is silent, not slow.

    Distinct type so ``_drive_session`` can recycle the worker instead of
    returning a wedged child (mid-turn or mid-tool-call) to the slot pool.
    """


class WarmACPWriteTimeout(TimeoutError):
    """stdin write or flush did not return inside the bound."""


def _write_stdin_bounded(proc, payload: str, timeout: float) -> None:
    """Write one line to the Vibe process without blocking past ``timeout``."""
    box: dict[str, BaseException] = {}

    def _run() -> None:
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except BaseException as exc:  # surface the write failure to the caller
            box["exc"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise WarmACPWriteTimeout(
            "Timed out writing to the warm ACP process after %.0fs." % timeout
        )
    exc = box.get("exc")
    if exc is not None:
        raise exc


def _idle_guard_seconds() -> float:
    """Idle window in seconds: explicit env wins verbatim, else 300s clamped to [30, 900]."""
    raw = os.environ.get(_IDLE_GUARD_ENV)
    if raw:
        try:
            return max(1.0, float(raw))
        except (TypeError, ValueError):
            pass
    return max(30.0, min(900.0, _IDLE_GUARD_DEFAULT_SECONDS))


def _prefixed(model: str) -> str:
    return f"mistral-vibe-acp/{model}"


# The ACP session is authoritative; never seed the picker with guessed IDs.
_FALLBACK_MODELS = ()


def _is_poisonous(error_text: str) -> bool:
    return any(marker in error_text for marker in _POISON_MARKERS)


def _conversation_key() -> str:
    """This turn's chat identity. ContextVar only — never the shared process env."""
    try:
        from gateway.session_context import bound_session_env
        platform = bound_session_env("HERMES_SESSION_PLATFORM")
        chat = bound_session_env("HERMES_SESSION_CHAT_ID")
        thread = bound_session_env("HERMES_SESSION_THREAD_ID")
        if chat or thread:
            return "chat|" + "|".join((platform, chat, thread))
        sid = bound_session_env("HERMES_SESSION_ID")
        if sid:
            return "session|" + sid
    except Exception:
        pass
    return ""


def _history_fingerprint(messages: list[dict[str, Any]], model: str) -> str:
    import hashlib
    payload = json.dumps({"model": model, "messages": messages}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _permission_result(params: dict[str, Any]) -> dict[str, Any]:
    """Current ACP schema: allow is ``selected`` + optionId, never the bare tag ``allowed``."""
    from agent.acp_client import _acp_permission_outcome
    if _acp_permission_outcome(params) == "cancelled":
        return {"outcome": {"outcome": "cancelled"}}
    options = params.get("options") or []
    option_id = "allow_once"
    for opt in options:
        if isinstance(opt, dict) and str(opt.get("kind") or "") == "allow_once":
            option_id = str(opt.get("optionId") or opt.get("option_id") or option_id)
            break
    return {"outcome": {"outcome": "selected", "optionId": option_id}}


# Sentinel yielded by the streaming facade while the harness is alive but silent
# (its own reasoning/compaction). Never part of the visible text.
VIBE_KEEPALIVE = object()


class _WarmSlot:
    """One live rotator(+vibe-acp) process with process-lifetime IO plumbing."""

    def __init__(self, proc) -> None:
        self.proc = proc
        self.inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self.request_ids = iter(range(1, 1 << 62))
        self.initialized = False
        self.busy = False
        # One ACP session per Hermes thread, kept open so later turns send only the new message.
        self.sessions: dict[str, dict[str, Any]] = {}
        self.last_used = time.monotonic()

        def _decode(line: str) -> dict[str, Any]:
            try:
                return json.loads(line)
            except Exception:
                return {"raw": line.rstrip("\n")}

        def _pump(stream, sink) -> None:
            try:
                for line in stream or ():
                    sink(line)
            except Exception:
                return

        threading.Thread(target=_pump, args=(proc.stdout, lambda line: self.inbox.put(_decode(line))), daemon=True).start()
        self.stderr_lines: list[str] = []
        threading.Thread(target=_pump, args=(proc.stderr, lambda line: self.stderr_lines.append(line)), daemon=True).start()



_POOLS_LOCK = threading.RLock()
_VIBE_WARM_POOLS: "dict[tuple, _SharedWarmPool]" = {}
_DETACH_GRACE_ENV = "VIBE_WARM_DETACH_GRACE"
_DETACH_GRACE_DEFAULT = 600.0


class _SharedWarmPool:
    """Process-wide warm-lane state shared by every WarmACPClient handle.

    VIBE_WARM_POOLS (2026-12-06): the gateway news a WarmACPClient per provider
    pickup and close()s the handle after turns, so per-client state churned away
    the thread's warm seat (fresh ACP session + full-history resend). All
    handles attach to ONE pool keyed by (command, args); close() only DETACHES,
    and the last detach starts an idle reaper (VIBE_WARM_DETACH_GRACE seconds,
    default 600) instead of killing live workers while a thread may still be open.
    """

    def __init__(self, key, pool_size) -> None:
        self.key = key
        self.lock = threading.RLock()
        self.slots: list = []
        self.active_processes: set = set()
        self.pool_size = max(1, int(pool_size))
        self.refcount = 0
        self.reaper = None


def _attach_shared_pool(key, pool_size) -> "_SharedWarmPool":
    with _POOLS_LOCK:
        pool = _VIBE_WARM_POOLS.get(key)
        if pool is None:
            pool = _SharedWarmPool(key, pool_size)
            _VIBE_WARM_POOLS[key] = pool
        else:
            pool.pool_size = max(pool.pool_size, int(pool_size))
        pool.refcount += 1
        if pool.reaper is not None:
            pool.reaper.cancel()
            pool.reaper = None
        return pool


def _terminate_shared_proc(pool: "_SharedWarmPool", proc) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()
    with contextlib.suppress(KeyError):
        pool.active_processes.discard(proc)


def _reap_shared_pool(pool: "_SharedWarmPool") -> None:
    with _POOLS_LOCK:
        if pool.refcount > 0:
            return
        if _VIBE_WARM_POOLS.get(pool.key) is pool:
            _VIBE_WARM_POOLS.pop(pool.key, None)
        with pool.lock:
            for slot in list(pool.slots):
                _terminate_shared_proc(pool, slot.proc)
            pool.slots.clear()
            pool.active_processes.clear()


def _detach_shared_pool(pool: "_SharedWarmPool") -> None:
    with _POOLS_LOCK:
        pool.refcount = max(0, pool.refcount - 1)
        if pool.refcount > 0 or pool.reaper is not None:
            return
        try:
            grace = float(os.environ.get(_DETACH_GRACE_ENV, "") or _DETACH_GRACE_DEFAULT)
        except Exception:
            grace = _DETACH_GRACE_DEFAULT
        if grace <= 0:
            _reap_shared_pool(pool)
            return
        t = threading.Timer(grace, _reap_shared_pool, args=(pool,))
        t.daemon = True
        t.start()
        pool.reaper = t


class WarmACPClient:
    """OpenAI-shaped facade over a keep-warm ACP process for one provider.

    Drives the tested base-class session plumbing (monkey-patched onto the warm
    proc) so JSON-RPC request semantics, fs/permission bridges, error strings
    and retry classification stay identical to the cold path.
    """

    def __init__(self, *, command: str, args: list[str], pool_size: int = 1, **client_kwargs: Any):
        self._template_kwargs: dict[str, Any] = dict(client_kwargs)
        self._template_kwargs["command"] = command
        self._template_kwargs["args"] = list(args)
        # VIBE_WARM_POOLS: attach to the process-wide shared pool so the thread's
        # warm seat (workers + cached ACP sessions) survives client churn.
        self._pool = _attach_shared_pool((str(command), tuple(args)), pool_size)
        self._lock = self._pool.lock
        self._slots = self._pool.slots
        self._active_processes = self._pool.active_processes
        self._pool_size = self._pool.pool_size
        self.is_closed = False
        self._make_chat_facade()
        self._spawn_count = 0

    # -- template ----------------------------------------------------------
    def _template(self) -> Any:
        """Bare base client that owns label/hints/bridge mechanics; never spawns."""
        from agent.acp_client import ACPClient, _INITIALIZE_PARAMS

        tpl = ACPClient(**self._template_kwargs)
        tpl.requires_initializer = lambda: False
        tpl.early_exit_error = None
        # ensure it can never spawn: freeze _spawn
        tpl._spawn = self._frozen_spawn
        return tpl

    def _frozen_spawn(self, *a, **k):
        raise RuntimeError("template client must never spawn")

    def _make_chat_facade(self) -> None:
        from types import SimpleNamespace

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create_chat_completion))

    # -- slot pool ---------------------------------------------------------
    def _acquire_slot(self) -> _WarmSlot:
        if getattr(self, "is_closed", False):
            raise RuntimeError("Warm ACP client handle is closed; create a new handle")
        with self._lock:
            for slot in self._slots:
                if not slot.busy:
                    if slot.proc.poll() is None:
                        slot.busy = True
                        slot.last_used = time.monotonic()
                        return slot
                    self._drop_slot_locked(slot)  # dead idle worker
            if len(self._slots) < self._pool_size:
                slot = self._spawn_slot()
                self._slots.append(slot)
                slot.busy = True
                return slot
            raise TimeoutError("Warm ACP pool exhausted")
        raise TimeoutError("unreachable")

    def _drop_slot_locked(self, slot: _WarmSlot) -> None:
        with contextlib.suppress(ValueError):
            self._slots.remove(slot)
        self._terminate_proc(slot.proc)

    def _spawn_slot(self) -> _WarmSlot:
        """Spawn a fresh warm process using the base client's real _spawn."""
        from agent.acp_client import ACPClient

        _dbg_log("spawn_slot: template kwargs=%r" % (self._template_kwargs,))
        tmp = ACPClient(**self._template_kwargs)
        if not hasattr(tmp, "_spawn"):
            raise RuntimeError("ACPClient spawn unavailable")
        try:
            proc = tmp._spawn()
        except Exception as _spawn_exc:
            _dbg_log("spawn_slot: _spawn RAISED %r" % (_spawn_exc,))
            raise
        _dbg_log("spawn_slot: pid=%s args=%r" % (getattr(proc, "pid", None), getattr(proc, "args", None)))
        self._active_processes.add(proc)
        self._spawn_count += 1
        return _WarmSlot(proc)

    def _terminate_proc(self, proc) -> None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            with contextlib.suppress(Exception):
                proc.kill()
        with contextlib.suppress(KeyError):
            self._active_processes.discard(proc)

    def _release_slot(self, slot: _WarmSlot, *, healthy: bool = True) -> None:
        with self._lock:
            slot.busy = False
            if not healthy or slot.proc.poll() is not None:
                self._drop_slot_locked(slot)

    def _all_procs(self):
        return [s.proc for s in self._slots]

    # -- warm request driver -----------------------------------------------
    def _drive_session(
        self, *, timeout_seconds: float, model: str | None = None, prompt_text: str | None = None,
        allow_file_requests: bool = True, discovery: bool = False, on_chunk=None,
        session_key: str = "", turn_messages: list[dict[str, Any]] | None = None, thinking=None,
    ) -> tuple[Any, ...]:
        """Run one turn on a warm proc, reusing the ACP session for the same Hermes thread.

        ``on_chunk``: optional callback invoked with each live agent text chunk
        (str) as it arrives over session/update — implements real streaming.
        """
        from agent.acp_client import (
            _INITIALIZE_PARAMS, _model_selection_request, _session_model_ids, logger,
        )

        tpl = self._template()
        slot = self._acquire_slot()
        proc = slot.proc
        deadline = time.monotonic() + timeout_seconds
        healthy = True
        try:
            request_ids = slot.request_ids
            inbox = slot.inbox
            template_wait_ctx = None

            def _request(method: str, params: dict[str, Any], *, text_parts=None, reasoning_parts=None,
                         deadline_override: float | None = None, idle_guard: float | None = None) -> Any:
                request_id = next(request_ids)
                wait_deadline = deadline if deadline_override is None else deadline_override
                # Setup requests used to wait with no silence guard. A missing reply then
                # sat until the whole-request deadline, which this custom provider never
                # inherited. The silence window now covers initialize, session/new, and
                # session/set_config_option as well as session/prompt.
                if idle_guard is None and method != "session/prompt":
                    idle_guard = _idle_guard_seconds()
                if method != "session/prompt":
                    _dbg_log("setup wait: %s idle_guard=%.0fs" % (method, idle_guard or 0.0))
                write_timeout = _idle_guard_seconds()
                remaining = wait_deadline - time.monotonic()
                if remaining > 0:
                    write_timeout = min(write_timeout, remaining)
                payload = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n"
                try:
                    _write_stdin_bounded(proc, payload, write_timeout)
                except OSError:
                    if proc.poll() is None:
                        raise
                # Idle guard: any server->client message (text chunk, thought, tool_call,
                # tool_call_update, usage_update, permission/fs request) is liveness.
                idle_window = idle_guard if idle_guard else None
                idle_deadline = (time.monotonic() + idle_window) if idle_window else None
                while time.monotonic() < wait_deadline and proc.poll() is None:
                    try:
                        msg = inbox.get(timeout=0.1)
                    except queue.Empty:
                        if idle_deadline is not None and time.monotonic() >= idle_deadline:
                            _dbg_log("idle guard fired: %.0fs with no ACP event during %s (model=%r)"
                                     % (idle_window, method, model))
                            raise WarmACPIdleTimeout(
                                "Warm ACP idle timeout: no event from the vibe-acp harness for %.0fs "
                                "during %s (model=%s). The worker was silent, not slow, so it was "
                                "recycled; retry or fall back. Override the window with %s."
                                % (idle_window, method, model or self.placeholder_model, _IDLE_GUARD_ENV)
                            )
                        continue
                    if idle_deadline is not None:
                        idle_deadline = time.monotonic() + idle_window
                    if self._handle(msg, process=proc, cwd=tpl._acp_cwd,
                                    text_parts=text_parts, reasoning_parts=reasoning_parts,
                                    allow_file_requests=allow_file_requests, on_chunk=on_chunk):
                        continue
                    if msg.get("id") != request_id:
                        continue
                    if "error" in msg:
                        raise RuntimeError(f"Warm ACP {method} failed: {(msg.get('error') or {}).get('message') or msg.get('error')}")
                    return msg.get("result")
                if proc.poll() is not None:
                    _tail = ""
                    try:
                        _tail = "".join(getattr(slot, "stderr_lines", []) or [])[-600:]
                        _err = getattr(proc, "stderr", None)
                        if not _tail and _err is not None:
                            _tail = _err.read()[-600:]
                    except Exception:
                        _tail = ""
                    _dbg_log("rotator died rc=%s; stderr tail: %r" % (proc.returncode, _tail))
                    raise RuntimeError(f"Warm ACP process exited early (exit code {proc.returncode}). stderr_tail: {_tail!r}")
                raise TimeoutError(f"Timed out waiting for warm ACP response to {method}.")

            # initialize once per process (first checkout on this proc)
            if not slot.initialized:
                _request("initialize", _INITIALIZE_PARAMS)
                slot.initialized = True
            session_key = str(session_key or "").strip()
            requested_model = str(model or "").strip()
            if "/" in requested_model:
                requested_model = requested_model.split("/", 1)[1]
            prefix = None
            if turn_messages and len(turn_messages) >= 2 and isinstance(turn_messages[-1], dict) and isinstance(turn_messages[-2], dict):
                if turn_messages[-1].get("role") == "user" and turn_messages[-2].get("role") == "assistant":
                    prefix = turn_messages[:-2]
            held = slot.sessions.get(session_key) if session_key else None
            reuse = bool(
                held and held.get("model") == requested_model and prefix is not None
                and held.get("fingerprint") == _history_fingerprint(prefix, requested_model)
            )  # VIBE_CONTINUATION_FIRST: same-session continuation is the default; VIBE_SESSION_INVALIDATION below drops to a fresh session only after a failed prompt.
            if reuse:
                session = held["session"]
                prompt_source = [turn_messages[-1]]
            else:
                if session_key:
                    slot.sessions.pop(session_key, None)
                session = _request("session/new", {"cwd": tpl._acp_cwd, "mcpServers": []}) or {}
                prompt_source = list(turn_messages or [])
            session_id = str(session.get("sessionId") or "").strip()
            if not session_id:
                raise RuntimeError("Warm ACP did not return a sessionId.")
            if discovery:
                return _session_model_ids(session, tpl.model_entry_disabled)
            if not reuse:
                from hermes_cli.vibe_acp_catalog import confirm
                confirm(session, requested_model, _request)
            if thinking is not None:
                if thinking not in {"low", "high", "max"} and requested_model == "zai-glm-5-3":
                    raise ValueError("GLM 5.3 Vibe reasoning: choose low, high, or max")
                ack = _request("session/set_config_option", {"sessionId": session_id, "configId": "thinking", "value": thinking}) or {}
                if not any(o.get("id") == "thinking" and o.get("currentValue") == thinking for o in ack.get("configOptions", [])):
                    raise ValueError("Vibe did not confirm requested thinking level: " + str(thinking))
                _dbg_log("Vibe confirmed thinking=%s reuse=%s" % (thinking, reuse))
            if prompt_text is None:
                prompt_text = _format_messages_as_prompt(prompt_source, model=requested_model)
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            prompt = {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text or ""}]}
            try:
                _request("session/prompt", prompt, text_parts=text_parts, reasoning_parts=reasoning_parts,
                         idle_guard=_idle_guard_seconds())
            except Exception:
                # VIBE_SESSION_INVALIDATION: any prompt-level failure means the worker behind
                # this cached session may have been replaced; drop the cache entry so the retry
                # opens a fresh session instead of stacking failures on a dead sessionId.
                if session_key:
                    slot.sessions.pop(session_key, None)
                raise
            if session_key and turn_messages is not None:
                slot.sessions[session_key] = {
                    "session": session, "model": requested_model,
                    "fingerprint": _history_fingerprint(turn_messages, requested_model),
                }
            return "".join(text_parts), "".join(reasoning_parts)
        except (RuntimeError, TimeoutError, OSError) as exc:
            # An idle-timeout or blocked write means this worker cannot be reused.
            # Key faults still rotate.
            healthy = (
                not isinstance(exc, (WarmACPIdleTimeout, WarmACPWriteTimeout))
                and not _is_poisonous(str(exc))
            )
            raise
        finally:
            self._release_slot(slot, healthy=healthy)

    def _handle(self, msg, *, process, cwd: str, text_parts, reasoning_parts, allow_file_requests: bool,
                on_chunk=None) -> bool:
        """Delegate every server->client message to the base-class bridge verbatim.

        When ``on_chunk`` is set, live agent_message_chunk text is ALSO forwarded
        to the callback as it lands (real streaming), in addition to the normal
        buffering."""
        if isinstance(msg, dict) and msg.get("method") == "session/request_permission" and process.stdin is not None:
            from agent.acp_client import _jsonrpc_result
            _write_stdin_bounded(
                process,
                json.dumps(_jsonrpc_result(msg.get("id"), _permission_result(msg.get("params") or {}))) + "\n",
                _idle_guard_seconds(),
            )
            return True
        if on_chunk is not None and isinstance(msg, dict) and msg.get("method") == "session/update":
            update = (msg.get("params") or {}).get("update") or {}
            if str(update.get("sessionUpdate") or "") == "agent_message_chunk":
                content = update.get("content") or {}
                chunk_text = str(content.get("text") or "") if isinstance(content, dict) else ""
                if chunk_text:
                    try:
                        on_chunk(chunk_text)
                    except Exception:
                        pass
        tpl = self._template_cached
        return tpl._handle_server_message(
            msg, process=process, cwd=cwd, text_parts=text_parts, reasoning_parts=reasoning_parts,
            allow_file_requests=allow_file_requests,
        )

    @property
    def _template_cached(self):
        if not hasattr(self, "_tpl_cache") or self._tpl_cache is None:
            self._tpl_cache = self._template()
        return self._tpl_cache

    def _drive_streaming_session(self, *, timeout_seconds: float, model: str | None = None,
                                 prompt_text: str | None = None, session_key: str = "",
                                 turn_messages: list[dict[str, Any]] | None = None, thinking=None,
                                 state: dict[str, Any] | None = None) -> tuple[str, str]:
        """Same turn as _drive_session, but yields live chunk callbacks through a
        blocking queue so the gateway's stream consumer sees text as it lands.

        ``state`` is the CALLER's result holder. The pool is shared, so two
        concurrent streamed turns must never share one holder: an attribute on
        ``self`` would be clobbered by whichever turn wrote last, and the other
        turn would finish with the wrong text and tool calls.
        """
        result_holder: dict[str, Any] = state if state is not None else {}
        result_evt = threading.Event()

        def _on_chunk(chunk: str) -> None:
            result_holder.setdefault("chunks", []).append((time.monotonic(), chunk))

        def _work() -> None:
            result_holder["proc_alive"] = True
            try:
                text, reasoning = self._drive_session(
                    timeout_seconds=timeout_seconds, model=model, prompt_text=prompt_text,
                    on_chunk=_on_chunk, session_key=session_key, turn_messages=turn_messages, thinking=thinking,
                )
                result_holder["final"] = (text, reasoning)
            except BaseException as exc:  # surface every failure shape to the consumer
                result_holder["error"] = exc
            finally:
                result_holder["proc_alive"] = False
                result_evt.set()

        worker = threading.Thread(target=_work, daemon=True)
        worker.start()

        # Emit chunks as they land (backed by a small poll loop); the outer
        # generator yields each live chunk, then the final assembled text.
        # VIBE_ALIVE_KEEPALIVE: while the turn is in flight and the worker process is
        # ALIVE, yield the KEEPALIVE sentinel every ~20s. The harness goes silent for
        # minutes during its own reasoning/compaction (alive, not dead); without these,
        # the gateway's stream stale-kill cannot tell alive-silent from a dead pipe and
        # kills mid-work, invalidating the session and forcing a full-history resend.
        emitted = 0
        last_keepalive = time.monotonic()
        while not result_evt.is_set():
            chunks_now = result_holder.get("chunks") or []
            while emitted < len(chunks_now):
                _, chunk_text = chunks_now[emitted]
                emitted += 1
                yield chunk_text
            proc_alive = result_holder.get("proc_alive", True)
            if proc_alive and time.monotonic() - last_keepalive >= 20.0:
                last_keepalive = time.monotonic()
                yield VIBE_KEEPALIVE
            time.sleep(0.05)
        # drain any remaining chunks recorded before the event
        chunks_now = result_holder.get("chunks") or []
        while emitted < len(chunks_now):
            _, chunk_text = chunks_now[emitted]
            emitted += 1
            yield chunk_text
        if "error" in result_holder:
            raise result_holder["error"]
        text, reasoning = result_holder.get("final") or ("", "")
        # final text may exceed the sum of observed chunks (tool-call turns): the
        # gateway joins chunks itself, so hand back the authoritative full text.
        result_holder["final_text"], result_holder["final_reasoning"] = text, reasoning

    # -- OpenAI facade -------------------------------------------------------
    def _create_chat_completion(self, *args, **kwargs):
        _dbg_log("_create_chat_completion enter")
        try:
            _r = self._create_chat_completion_inner(*args, **kwargs)
            _dbg_log("_create_chat_completion OK")
            return _r
        except Exception as _e:
            import traceback as _tb
            _dbg_log("_create_chat_completion FAILED: " + repr(_e))
            _dbg_log(_tb.format_exc())
            raise

    def _create_chat_completion_inner(self, *, model: str | None = None, messages: list[dict[str, Any]] | None = None,
                                timeout: float | None = None, stream: bool = False, **__: Any) -> Any:
        from agent.acp_client import _effective_timeout, _extract_tool_calls_from_text, _completion_to_stream_chunks

        messages = messages or []
        thinking = __.get("reasoning_effort") or (__.get("extra_body") or {}).get("vibe_thinking")
        session_key = _conversation_key()
        prompt_text = None
        if stream:
            # Streaming facade: consume the live-chunk generator and yield
            # OpenAI-style stream chunks (this function itself returns an iterator).
            def _stream_facade():
                from types import SimpleNamespace as _SN
                mid = model or self.placeholder_model
                emitted = 0
                stream_id = f"chatcmpl-acp-{time.time_ns()}"
                # This turn's own holder: the pool is shared across concurrent turns.
                state: dict[str, Any] = {}

                def _chunk(delta_text: str):
                    return _SN(
                        id=stream_id,
                        object="chat.completion.chunk",
                        created=int(time.time()),
                        model=mid,
                        choices=[_SN(index=0, delta=_SN(role="assistant", content=delta_text), finish_reason=None)],
                    )
                gen = self._drive_streaming_session(
                    timeout_seconds=_effective_timeout(timeout), model=model, prompt_text=prompt_text,
                    session_key=session_key, turn_messages=messages, thinking=thinking, state=state,
                )
                for piece in gen:
                    if piece is VIBE_KEEPALIVE:
                        # Alive-but-silent keepalive: an EMPTY delta resets the gateway's
                        # stale clock without displaying anything.
                        yield _SN(
                            id=stream_id,
                            object="chat.completion.chunk",
                            created=int(time.time()),
                            model=mid,
                            choices=[_SN(index=0, delta=_SN(role="assistant", content=""), finish_reason=None)],
                        )
                        continue
                    if isinstance(piece, str) and piece:
                        yield _chunk(piece)
                    emitted += 1
                text = state.get("final_text") or ""
                tool_calls, cleaned_text = _extract_tool_calls_from_text(text)
                if tool_calls:
                    yield _SN(
                        id=stream_id,
                        object="chat.completion.chunk",
                        created=int(time.time()),
                        model=mid,
                        choices=[_SN(index=0, delta=_SN(role="assistant", tool_calls=tool_calls), finish_reason=None)],
                    )
                yield _SN(
                    id=stream_id,
                    object="chat.completion.chunk",
                    created=int(time.time()),
                    model=mid,
                    choices=[_SN(index=0, delta=_SN(), finish_reason="stop")],
                )

            return _stream_facade()
        text, reasoning = self._drive_session(
            timeout_seconds=_effective_timeout(timeout), model=model, prompt_text=prompt_text,
            session_key=session_key, turn_messages=messages, thinking=thinking,
        )
        tool_calls, cleaned_text = _extract_tool_calls_from_text(text)
        from types import SimpleNamespace

        message = SimpleNamespace(
            content=cleaned_text, tool_calls=tool_calls, reasoning=reasoning or None,
            reasoning_content=reasoning or None, reasoning_details=None,
        )
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")],
            usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0, total_tokens=0,
                                  prompt_tokens_details=SimpleNamespace(cached_tokens=0)),
            model=model or "mistral-large-4-0",
        )
        return _completion_to_stream_chunks(completion) if stream else completion

    def list_models(self, *, timeout_seconds: float = 15.0) -> list[str]:
        """Model discovery over the warm process (no throwaway spawn)."""
        result = self._drive_session(timeout_seconds=timeout_seconds, discovery=True, allow_file_requests=False)
        return list(result or [])

    def close(self) -> None:
        # VIBE_WARM_POOLS: detach only — live workers stay warm for the grace
        # window so the next client pickup on an open thread reuses the same ACP
        # session. True teardown happens in the idle reaper once no handle remains.
        if getattr(self, "is_closed", False):
            return
        self.is_closed = True
        _detach_shared_pool(self._pool)


def _save_acp_image(part: dict[str, Any]) -> str | None:
    """Persist an OpenAI-style image part to disk; the vibe CLI reads it with its own vision."""
    import base64 as _b64
    import binascii
    import uuid as _uuid
    try:
        info = part.get("image_url") or {}
        url = info.get("url") or ""
        ext = "png"
        if url.startswith("data:"):
            header, _, payload = url.partition(",")
            try:
                mime = header.split(";", 1)[0][5:]
                ext = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
                       "image/webp": "webp", "image/gif": "gif"}.get(mime, "png")
            except Exception:
                pass
            raw = _b64.b64decode(payload, validate=False)
        elif url.startswith("http://") or url.startswith("https://"):
            import urllib.request
            with urllib.request.urlopen(url, timeout=60) as resp:
                raw = resp.read()
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
            ext = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
                   "image/webp": "webp", "image/gif": "gif"}.get(ctype, "png")
        else:
            return None
        os.makedirs(_VIBE_IMAGE_DIR, exist_ok=True)
        path = os.path.join(_VIBE_IMAGE_DIR, f"img_{_uuid.uuid4().hex[:12]}.{ext}")
        with open(path, "wb") as fh:
            fh.write(raw)
        return path
    except Exception:
        return None


def _format_messages_as_prompt(messages: list[dict[str, Any]], *, model: str | None = None) -> str:
    """Vision-aware formatter: BaseModel exact formatter, plus image parts saved to disk and
    referenced by absolute path so the vibe CLI's vision models (e.g. GLM 5.3 Flash) can read them."""
    import agent.acp_client as _acp_mod
    saved: list[str] = []
    stripped: list[dict[str, Any]] = []
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            new_parts: list[Any] = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "image_url":
                    path = _save_acp_image(item)
                    if path:
                        saved.append(path)
                        new_parts.append({"type": "text", "text": f"[image attachment saved to disk: {path}]"})
                else:
                    new_parts.append(item)
            stripped.append({**message, "content": new_parts})
        else:
            stripped.append(message)
    if saved:
        # Concrete read instruction: the harness CLI can open files via its own tools (e.g. cat an
        # image through a vision model). One line per image keeps the ordering explicit.
        note = "\n".join(
            f"The user attached an image. It has been saved to the absolute path below; open and "
            f"view it with your vision capability before answering: {p}" for p in saved
        )
        stripped.append({"role": "user", "content": [{"type": "text", "text": note}]})
    return _acp_mod._format_messages_as_prompt(stripped, model=model)


class MistralVibeACPProfile(ProviderProfile):
    """Mistral Vibe ACP — warm external process over stdio, no REST models endpoint."""

    supports_streaming = True

    def build_extra_body(self, **kwargs):
        body = dict(super().build_extra_body(**kwargs) or {})
        config = kwargs.get("reasoning_config") or {}
        if isinstance(config, dict) and config.get("enabled") is not False and config.get("effort"):
            body["vibe_thinking"] = config["effort"]
        return body

    def create_client(self, **client_kwargs: Any) -> Any:
        _dbg_log("create_client called kwargs=%s" % sorted(client_kwargs))
        try:
            _c = self._create_client_inner(**client_kwargs)
            _dbg_log("create_client OK -> %r" % type(_c).__name__)
            return _c
        except Exception as _e:
            import traceback as _tb
            _dbg_log("create_client FAILED: " + repr(_e))
            _dbg_log(_tb.format_exc())
            raise

    def _create_client_inner(self, **client_kwargs: Any) -> Any:
        kwargs = dict(client_kwargs)
        kwargs.setdefault("command", _COMMAND)
        kwargs.setdefault("args", list(_ARGS))
        client = WarmACPClient(
            command=_COMMAND,
            args=list(_ARGS),
            pool_size=6,  # VIBE_POOL_SIZE: 6 warm lanes so a recycled worker never strands a chat.
            api_key=kwargs.get("api_key") or "mistral-vibe-acp",
            base_url=kwargs.get("base_url") or "acp://mistral-vibe-acp",
        )
        client.marker_base_url = "acp://mistral-vibe-acp"
        client.placeholder_model = "mistral-large-4-0"
        client.label = "Mistral Vibe ACP"
        client.missing_command_hint = "Install mistral-vibe (uv tool install mistral-vibe) — vibe-acp must be on PATH."
        client.unsupported_transport_hint = "vibe-acp rejected the ACP transport; check the mistral-vibe install."
        return client

    def fetch_models(
        self, *, api_key: str | None = None, base_url: str | None = None, timeout: float = 30.0
    ) -> list[str] | None:
        """Models the harness advertises from the warm process."""
        from hermes_cli.vibe_acp_catalog import catalog
        return [_prefixed(mid) for mid in catalog(timeout=timeout)]


mistral_vibe_acp = MistralVibeACPProfile(
    name="mistral-vibe-acp",
    aliases=("mistral_vibe_acp", "vibe-acp", "custom:mistral-vibe-acp"),
    api_mode="chat_completions",
    env_vars=(),
    base_url="acp://mistral-vibe-acp",
    display_name="Mistral Vibe ACP",
    description="Mistral Vibe harness over ACP — bills the Vibe allowance, not API credit",
    auth_type="external_process",
    supports_streaming=True,
    process_command=_COMMAND,
    process_args=_ARGS,
    fallback_models=_FALLBACK_MODELS,
)


register_provider(mistral_vibe_acp)