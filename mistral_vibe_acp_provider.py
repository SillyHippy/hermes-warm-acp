# MARKER: VIBE_NATIVE_IMAGES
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

SESSION SEATS (2026-12-18): one warm process per Hermes session key, bound for
the process's life and never handed to another session, so no conversation
can read another's text. Reply text is accepted only when tagged with the
turn's own ACP sessionId. A seat closes on Hermes session finalize/reset/delete
or after VIBE_SEAT_IDLE_SECONDS (default 1800) idle; the session's Vibe
sessionId is remembered and reopened with session/load when the thread returns.

Failure handling: any failed turn retires its process (never reused). The next
checkout spawns through the rotator, which picks the next live pool key, and
reopens the saved session. A key fault or worker death before any text reached
the user is retried once inside the same turn. ``close()`` only detaches.
Opt-in to THIS provider only — the generic ACPClient and its invariant tests
are untouched, so every other ACP seat keeps today's behavior.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import threading
import time
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile


def _dbg_log(msg):
    try:
        import time as _t, traceback as _tb
        with open("/root/.hermes/logs/vibe_plugin_debug.log", "a") as _f:
            _f.write(_t.strftime("%H:%M:%S") + " " + str(msg) + "\n")
    except Exception:
        pass
_COMMAND = "/usr/local/lib/hermes-agent/venv/bin/python3"
_ARGS = ("/root/.hermes/scripts/vibe_acp_rotator.py",)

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
_IDLE_GUARD_DEFAULT_SECONDS = 180.0  # 2026-12-25: was 300; measured legit gap is 131s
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
    """This turn's Hermes session ID (chat identity only as fallback). ContextVar only — never
    the shared process env. Session ID first: subagents and /new get their own seat."""
    try:
        from gateway.session_context import bound_session_env
        sid = bound_session_env("HERMES_SESSION_ID")
        if sid:
            return "session|" + sid
        platform = bound_session_env("HERMES_SESSION_PLATFORM")
        chat = bound_session_env("HERMES_SESSION_CHAT_ID")
        thread = bound_session_env("HERMES_SESSION_THREAD_ID")
        if chat or thread:
            return "chat|" + "|".join((platform, chat, thread))
    except Exception:
        pass
    return ""


_RETRYABLE_MARKERS = ("exited early", "replaced mid-request", "out of vibe allowance", "usage_limit")


def _retryable(exc: BaseException) -> bool:
    """Key fault or dead worker: a fresh process (next key) can finish the same turn."""
    if isinstance(exc, (WarmACPIdleTimeout, WarmACPWriteTimeout)):
        return False
    if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
        return True
    text = str(exc)
    return _is_poisonous(text) or any(m in text.lower() for m in _RETRYABLE_MARKERS)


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
    """One live rotator(+vibe-acp) process with process-lifetime IO plumbing.

    VIBE_SESSION_SEATS: a process serves exactly ONE Hermes session key for its whole
    life (``key``). An unclaimed spare has ``key == ""``; once claimed it is never
    handed to another session — it is retired instead.
    """

    def __init__(self, proc) -> None:
        self.proc = proc
        self.inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self.request_ids = iter(range(1, 1 << 62))
        self.initialized = False
        self.busy = False
        # The owning session's ACP session, kept open so later turns send only the new message.
        self.sessions: dict[str, dict[str, Any]] = {}
        self.last_used = time.monotonic()
        self.key = ""
        self.ephemeral = False
        self.close_after = False
        # Only session/update traffic tagged with this ACP sessionId reaches the reply.
        self.expected_session: str | None = None
        self.last_usage: dict[str, Any] | None = None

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

_SEAT_IDLE_ENV = "VIBE_SEAT_IDLE_SECONDS"
_SEAT_IDLE_DEFAULT = 1800.0
_SPARES_ENV = "VIBE_WARM_SPARES"
_SPARES_DEFAULT = 2  # 2026-12-25: was 1
_SEAT_WAIT_SECONDS = 60.0
_RECORDS_MAX = 512
_RECORD_TTL_SECONDS = 7 * 24 * 3600.0
_JANITOR_INTERVAL = 60.0


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except Exception:
        return default


def _seat_log(event: str, **fields: Any) -> None:
    _dbg_log("SEAT " + event + " " + " ".join("%s=%s" % (k, fields[k]) for k in sorted(fields)))


# VIBE_RECORDS_ON_DISK: reopen records outlive a gateway restart so a returning thread reopens its
# saved Vibe session instead of resending its whole history. Shared by every process of this Hermes
# home, so writes merge under a file lock.
def _records_path() -> str:
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return os.path.join(home, "state", "vibe_acp_session_records.json")


def _records_disk_read(path: str) -> dict[str, dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _records_disk_load() -> dict[str, dict[str, Any]]:
    cutoff = time.time() - _RECORD_TTL_SECONDS
    rows = [(k, v) for k, v in _records_disk_read(_records_path()).items() if float(v.get("ts") or 0) >= cutoff]
    return dict(sorted(rows, key=lambda kv: float(kv[1].get("ts") or 0))[-_RECORDS_MAX:])


def _records_disk_update(key: str, record: dict[str, Any] | None) -> None:
    import fcntl

    path = _records_path()
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path + ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = _records_disk_read(path)
            if record is None:
                data.pop(key, None)
            else:
                data[key] = record
            cutoff = time.time() - _RECORD_TTL_SECONDS
            rows = sorted(((k, v) for k, v in data.items() if float(v.get("ts") or 0) >= cutoff),
                          key=lambda kv: float(kv[1].get("ts") or 0))[-_RECORDS_MAX:]
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(dict(rows), fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
    except Exception as exc:
        _dbg_log("records disk write failed: %r" % (exc,))


class _SharedWarmPool:
    """Process-wide seat state shared by every WarmACPClient handle.

    VIBE_SESSION_SEATS (2026-12-18): one warm process per Hermes session key.
    ``seats`` maps a key to the process that owns it; ``records`` remembers each
    key's Vibe sessionId after its process is gone so a returning thread reopens
    the saved session (session/load) instead of resending its history. Up to
    ``pool_size`` seats plus ``spare_target`` pre-initialized unclaimed spares.
    """

    def __init__(self, key, pool_size) -> None:
        from collections import OrderedDict

        self.key = key
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.slots: list = []
        self.active_processes: set = set()
        self.pool_size = max(1, int(pool_size))
        self.refcount = 0
        self.reaper = None
        self.seats: dict[str, _WarmSlot] = {}
        self.records: "OrderedDict[str, dict[str, Any]]" = OrderedDict(_records_disk_load())
        self.spare_target = max(0, int(_env_float(_SPARES_ENV, _SPARES_DEFAULT)))
        self.warming = 0
        self.janitor: threading.Thread | None = None
        self.spawn_slot = None
        self.initialize_params = None


def _attach_shared_pool(key, pool_size) -> "_SharedWarmPool":
    with _POOLS_LOCK:
        pool = _VIBE_WARM_POOLS.get(key)
        if pool is None:
            pool = _SharedWarmPool(key, pool_size)
            _VIBE_WARM_POOLS[key] = pool
        else:
            pool.pool_size = max(pool.pool_size, int(pool_size))
        pool.refcount += 1
        return pool


def _detach_shared_pool(pool: "_SharedWarmPool") -> None:
    # Seats outlive client handles: the janitor closes them on idle or session end.
    with _POOLS_LOCK:
        pool.refcount = max(0, pool.refcount - 1)


def _kill_proc(proc) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()


def _retire_locked(pool: "_SharedWarmPool", slot: _WarmSlot, reason: str) -> None:
    """Unhook ``slot`` from the pool now; close its ACP session and kill it off-lock."""
    with contextlib.suppress(ValueError):
        pool.slots.remove(slot)
    if slot.key and pool.seats.get(slot.key) is slot:
        pool.seats.pop(slot.key, None)
    _seat_log("retire", key=slot.key or "-", reason=reason.replace(" ", "_"),
              pid=getattr(slot.proc, "pid", None), ephemeral=slot.ephemeral)
    session_id = slot.expected_session

    def _close() -> None:
        if session_id and slot.proc.poll() is None and getattr(slot.proc, "stdin", None) is not None:
            with contextlib.suppress(Exception):
                _write_stdin_bounded(slot.proc, json.dumps({
                    "jsonrpc": "2.0", "id": next(slot.request_ids), "method": "session/close",
                    "params": {"sessionId": session_id}}) + "\n", 2.0)
                time.sleep(0.3)
        _kill_proc(slot.proc)
        with contextlib.suppress(KeyError):
            pool.active_processes.discard(slot.proc)

    threading.Thread(target=_close, daemon=True).start()
    pool.cond.notify_all()


def _forget_session(session_id: Any, *, forget_record: bool, reason: str) -> None:
    """Close the seat of a Hermes session that ended; drop its reopen record when it is gone for good."""
    sid = str(session_id or "").strip()
    if not sid:
        return
    key = "session|" + sid
    with _POOLS_LOCK:
        pools = list(_VIBE_WARM_POOLS.values())
    for pool in pools:
        with pool.lock:
            slot = pool.seats.get(key)
            if slot is not None:
                if slot.busy:
                    slot.close_after = True
                else:
                    _retire_locked(pool, slot, reason)
            if forget_record:
                pool.records.pop(key, None)
    if forget_record:
        _records_disk_update(key, None)


def _on_session_finalize(session_id: Any = None, **_: Any) -> None:
    _forget_session(session_id, forget_record=False, reason="hermes session finalized")
    return None


def _on_session_reset(old_session_id: Any = None, **_: Any) -> None:
    _forget_session(old_session_id, forget_record=True, reason="hermes session reset")
    return None


def _on_session_delete(session_id: Any = None, **_: Any) -> None:
    _forget_session(session_id, forget_record=True, reason="hermes session deleted")
    return None


_SESSION_HOOKS = (
    ("on_session_finalize", _on_session_finalize),
    ("on_session_reset", _on_session_reset),
    ("on_session_delete", _on_session_delete),
)


def _ensure_session_hooks() -> None:
    """Best-effort: model-provider plugins get no ``register(ctx)``, so subscribe straight on the
    plugin manager. Idempotent; re-run each turn because a plugin reload rebuilds the hook table."""
    try:
        from hermes_cli.plugins import get_plugin_manager

        hooks = getattr(get_plugin_manager(), "_hooks", None)
        if not isinstance(hooks, dict):
            return
        for name, callback in _SESSION_HOOKS:
            callbacks = hooks.setdefault(name, [])
            if callback not in callbacks:
                callbacks.append(callback)
    except Exception:
        pass


def _janitor_loop(pool: "_SharedWarmPool") -> None:
    while True:
        time.sleep(_JANITOR_INTERVAL)
        try:
            idle_limit = _env_float(_SEAT_IDLE_ENV, _SEAT_IDLE_DEFAULT)
            now = time.monotonic()
            with pool.lock:
                for slot in list(pool.slots):
                    if slot.busy:
                        continue
                    if slot.proc.poll() is not None:
                        _retire_locked(pool, slot, "process exited")
                    elif slot.key and now - slot.last_used >= idle_limit:
                        _retire_locked(pool, slot, "idle timeout")
                cutoff = time.time() - _RECORD_TTL_SECONDS
                for key in [k for k, rec in pool.records.items() if rec.get("ts", 0) < cutoff]:
                    pool.records.pop(key, None)
            _ensure_session_hooks()
        except Exception as exc:
            _dbg_log("SEAT janitor error %r" % (exc,))


def _shutdown_all_pools() -> None:
    with _POOLS_LOCK:
        pools = list(_VIBE_WARM_POOLS.values())
    for pool in pools:
        # Retired seats leave pool.slots at once but are killed off-thread; a daemon close thread
        # dies with the interpreter, so reap them from active_processes too.
        procs = {slot.proc for slot in list(pool.slots)} | set(pool.active_processes)
        for proc in procs:
            _kill_proc(proc)


import atexit as _atexit

_atexit.register(_shutdown_all_pools)


class WarmACPClient:
    """OpenAI-shaped facade over keep-warm ACP processes, one per Hermes session.

    Drives the tested base-class session plumbing (monkey-patched onto the warm
    proc) so JSON-RPC request semantics, fs/permission bridges, error strings
    and retry classification stay identical to the cold path.
    """

    def __init__(self, *, command: str, args: list[str], pool_size: int = 1, **client_kwargs: Any):
        self._template_kwargs: dict[str, Any] = dict(client_kwargs)
        self._template_kwargs["command"] = command
        self._template_kwargs["args"] = list(args)
        self._pool = _attach_shared_pool((str(command), tuple(args)), pool_size)
        self._lock = self._pool.lock
        self._slots = self._pool.slots
        self._active_processes = self._pool.active_processes
        self._pool_size = self._pool.pool_size
        self.is_closed = False
        self._make_chat_facade()
        self._spawn_count = 0
        with self._pool.lock:
            if self._pool.spawn_slot is None:
                self._pool.spawn_slot = self._spawn_slot
            if self._pool.janitor is None:
                self._pool.janitor = threading.Thread(target=_janitor_loop, args=(self._pool,), daemon=True)
                self._pool.janitor.start()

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

    # -- seats -------------------------------------------------------------
    def _acquire_slot(self, session_key: str = "", wait_seconds: float = _SEAT_WAIT_SECONDS) -> _WarmSlot:
        """This session's own process. Never another session's: a key's seat is
        bound for life, a new key claims a fresh spare/spawn, and a turn with no
        key (discovery, unbound callers) gets a one-off process closed afterwards."""
        if getattr(self, "is_closed", False):
            raise RuntimeError("Warm ACP client handle is closed; create a new handle")
        if not session_key:
            return self._spawn_ephemeral("no session key")
        pool = self._pool
        deadline = time.monotonic() + max(0.0, wait_seconds)
        with pool.cond:
            while True:
                slot = pool.seats.get(session_key)
                if slot is not None and slot.proc.poll() is not None:
                    _retire_locked(pool, slot, "process exited")
                    slot = None
                if slot is not None:
                    if not slot.busy:
                        slot.busy = True
                        slot.last_used = time.monotonic()
                        return slot
                else:
                    slot = self._claim_locked(session_key)
                    if slot is not None:
                        return slot
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                pool.cond.wait(min(remaining, 1.0))
        return self._spawn_ephemeral("seat busy past wait")

    def _claim_locked(self, session_key: str) -> _WarmSlot | None:
        pool = self._pool
        bound = [s for s in pool.slots if s.key]
        if len(bound) >= pool.pool_size:
            idle = [s for s in bound if not s.busy]
            if not idle:
                return None
            victim = min(idle, key=lambda s: s.last_used)
            _retire_locked(pool, victim, "evicted for new session")
        for slot in list(pool.slots):
            if slot.key or slot.busy:
                continue
            if slot.proc.poll() is not None:
                _retire_locked(pool, slot, "spare exited")
                continue
            self._bind_locked(slot, session_key, "spare")
            return slot
        slot = self._spawn_slot()
        pool.slots.append(slot)
        self._bind_locked(slot, session_key, "spawn")
        return slot

    def _bind_locked(self, slot: _WarmSlot, session_key: str, source: str) -> None:
        slot.key = session_key
        slot.busy = True
        slot.last_used = time.monotonic()
        self._pool.seats[session_key] = slot
        _seat_log("bind", key=session_key, source=source, pid=getattr(slot.proc, "pid", None),
                  seats=len(self._pool.seats))
        self._refill_spares_locked()

    def _spawn_ephemeral(self, reason: str) -> _WarmSlot:
        slot = self._spawn_slot()
        slot.ephemeral = True
        slot.busy = True
        _seat_log("ephemeral", reason=reason.replace(" ", "_"), pid=getattr(slot.proc, "pid", None))
        return slot

    def _refill_spares_locked(self) -> None:
        pool = self._pool
        spares = sum(1 for s in pool.slots if not s.key)
        missing = pool.spare_target - spares - pool.warming
        for _ in range(max(0, missing)):
            pool.warming += 1
            threading.Thread(target=self._warm_spare, daemon=True).start()

    def _warm_spare(self) -> None:
        """Spawn + initialize an unclaimed process so a new thread skips the ~2.4s handshake."""
        from agent.acp_client import _INITIALIZE_PARAMS

        pool = self._pool
        slot = None
        try:
            slot = self._spawn_slot()
            request_id = next(slot.request_ids)
            _write_stdin_bounded(slot.proc, json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "initialize",
                                                        "params": _INITIALIZE_PARAMS}) + "\n", 10.0)
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline and slot.proc.poll() is None:
                try:
                    msg = slot.inbox.get(timeout=0.2)
                except queue.Empty:
                    continue
                if isinstance(msg, dict) and msg.get("id") == request_id:
                    if "error" in msg:
                        raise RuntimeError("spare initialize failed: %r" % (msg.get("error"),))
                    slot.initialized = True
                    break
            if not slot.initialized:
                raise RuntimeError("spare initialize timed out")
            with pool.lock:
                pool.slots.append(slot)
                pool.cond.notify_all()
            _seat_log("spare_ready", pid=getattr(slot.proc, "pid", None))
            slot = None
        except Exception as exc:
            _dbg_log("SEAT spare failed %r" % (exc,))
        finally:
            with pool.lock:
                pool.warming = max(0, pool.warming - 1)
            if slot is not None:
                _kill_proc(slot.proc)

    def _drop_slot_locked(self, slot: _WarmSlot) -> None:
        _retire_locked(self._pool, slot, "dropped")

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
        _kill_proc(proc)
        with contextlib.suppress(KeyError):
            self._active_processes.discard(proc)

    def _release_slot(self, slot: _WarmSlot, *, healthy: bool = True) -> None:
        with self._pool.cond:
            slot.busy = False
            slot.last_used = time.monotonic()
            if slot.ephemeral:
                _retire_locked(self._pool, slot, "ephemeral turn done")
            elif not healthy:
                _retire_locked(self._pool, slot, "turn failed")
            elif slot.proc.poll() is not None:
                _retire_locked(self._pool, slot, "process exited")
            elif slot.close_after:
                _retire_locked(self._pool, slot, "session ended during turn")
            self._pool.cond.notify_all()

    def _all_procs(self):
        return [s.proc for s in self._slots]

    def _checkout(self, session_key: str) -> _WarmSlot:
        import inspect

        acquire = self._acquire_slot
        try:
            takes_key = bool(inspect.signature(acquire).parameters)
        except (TypeError, ValueError):
            takes_key = True
        return acquire(session_key) if takes_key else acquire()

    def _remember(self, session_key: str, entry: dict[str, Any]) -> None:
        pool = self._pool
        with pool.lock:
            pool.records[session_key] = {
                "session_id": str((entry.get("session") or {}).get("sessionId") or ""),
                "model": entry.get("model"), "fingerprint": entry.get("fingerprint"),
                "count": entry.get("count"), "ts": time.time(),
            }
            pool.records.move_to_end(session_key)
            while len(pool.records) > _RECORDS_MAX:
                pool.records.popitem(last=False)
            record = dict(pool.records[session_key])
        _records_disk_update(session_key, record)

    # -- warm request driver -----------------------------------------------
    def _drive_session(
        self, *, timeout_seconds: float, model: str | None = None, prompt_text: str | None = None,
        allow_file_requests: bool = True, discovery: bool = False, on_chunk=None,
        session_key: str = "", turn_messages: list[dict[str, Any]] | None = None, thinking=None,
    ) -> tuple[Any, ...]:
        """Run one turn on this session's own warm process.

        A key fault or worker death before any text reached the user is retried once:
        the failed process is retired, the rotator in the fresh one picks the next live
        key, and the saved Vibe session is reopened (session/load), so the conversation
        continues without resending its history.
        """
        _ensure_session_hooks()
        attempts = 2 if (session_key and not discovery) else 1
        delivered = {"any": False}
        chunk_cb = None
        if on_chunk is not None:
            def chunk_cb(text: str) -> None:
                delivered["any"] = True
                on_chunk(text)
        for attempt in range(attempts):
            try:
                return self._drive_once(
                    timeout_seconds=timeout_seconds, model=model, prompt_text=prompt_text,
                    allow_file_requests=allow_file_requests, discovery=discovery, on_chunk=chunk_cb,
                    session_key=session_key, turn_messages=turn_messages, thinking=thinking,
                )
            except Exception as exc:
                if attempt + 1 >= attempts or delivered["any"] or not _retryable(exc):
                    raise
                _seat_log("retry", key=session_key, error=type(exc).__name__)

    def _drive_once(
        self, *, timeout_seconds: float, model: str | None = None, prompt_text: str | None = None,
        allow_file_requests: bool = True, discovery: bool = False, on_chunk=None,
        session_key: str = "", turn_messages: list[dict[str, Any]] | None = None, thinking=None,
    ) -> tuple[Any, ...]:
        from agent.acp_client import (
            _INITIALIZE_PARAMS, _model_selection_request, _session_model_ids, logger,
        )

        tpl = self._template()
        session_key = str(session_key or "").strip()
        slot = self._checkout(session_key)
        proc = slot.proc
        deadline = time.monotonic() + timeout_seconds
        healthy = True
        dropped = {"n": 0}
        try:
            request_ids = slot.request_ids
            inbox = slot.inbox
            while True:
                try:
                    inbox.get_nowait()
                except queue.Empty:
                    break
            slot.expected_session = None
            slot.last_usage = None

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
                    if isinstance(msg, dict) and msg.get("method") == "session/update":
                        params_ = msg.get("params") or {}
                        tagged = str(params_.get("sessionId") or "")
                        if tagged and tagged != slot.expected_session:
                            # Not this turn's session (replay during session/load, or a stale
                            # session's tail): never part of this reply.
                            dropped["n"] += 1
                            continue
                        update_ = params_.get("update") or {}
                        if update_.get("sessionUpdate") == "usage_update":
                            slot.last_usage = update_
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
            requested_model = str(model or "").strip()
            if "/" in requested_model:
                requested_model = requested_model.split("/", 1)[1]
            prefix = None
            if turn_messages and len(turn_messages) >= 2 and isinstance(turn_messages[-1], dict) and isinstance(turn_messages[-2], dict):
                if turn_messages[-1].get("role") == "user" and turn_messages[-2].get("role") == "assistant":
                    prefix = turn_messages[:-2]
            prefix_fp = _history_fingerprint(prefix, requested_model) if prefix is not None else None
            total = len(turn_messages or [])

            def _delta_start(entry):
                # VIBE_DELTA_RESUME: the Vibe session already holds the first ``count`` messages
                # plus its own reply, so a history that merely grew past it (a cut-off reply kept
                # as a stub, tool results, an extra user message) resumes with only the new tail.
                n = (entry or {}).get("count")
                if (not isinstance(n, int) or n <= 0 or n >= total
                        or entry.get("model") != requested_model
                        or _history_fingerprint(turn_messages[:n], requested_model) != entry.get("fingerprint")):
                    return None
                if isinstance(turn_messages[n], dict) and turn_messages[n].get("role") == "assistant":
                    n += 1
                last = turn_messages[-1] if total else None
                if n >= total or not isinstance(last, dict) or last.get("role") == "assistant":
                    return None
                return n

            held = slot.sessions.get(session_key) if session_key else None
            reopened = False
            if held is None and session_key and not slot.ephemeral:
                with self._pool.lock:
                    record = dict(self._pool.records.get(session_key) or {})
                if (record.get("session_id") and record.get("model") == requested_model
                        and ((prefix_fp is not None and record.get("fingerprint") == prefix_fp)
                             or _delta_start(record) is not None)):
                    # VIBE_SESSION_REOPEN: this session's process was retired (idle, rotation,
                    # crash). Vibe saved the conversation on disk; reopen it rather than resend.
                    try:
                        loaded = _request("session/load", {"sessionId": record["session_id"],
                                                           "cwd": tpl._acp_cwd, "mcpServers": []}) or {}
                        session_ = dict(loaded)
                        session_["sessionId"] = record["session_id"]
                        held = {"session": session_, "model": record["model"], "fingerprint": record["fingerprint"],
                                "count": record.get("count")}
                        slot.sessions[session_key] = held
                        reopened = True
                    except (WarmACPIdleTimeout, WarmACPWriteTimeout):
                        raise
                    except Exception as exc:
                        _seat_log("reopen_failed", key=session_key, error=str(exc)[:160].replace(" ", "_"))
            exact = bool(
                held and held.get("model") == requested_model and prefix_fp is not None
                and held.get("fingerprint") == prefix_fp
            )  # VIBE_CONTINUATION_FIRST: same-session continuation is the default; VIBE_SESSION_INVALIDATION below drops to a fresh session only after a failed prompt.
            delta_at = None if exact or not held else _delta_start(held)
            reuse = exact or delta_at is not None
            if reuse:
                session = held["session"]
                prompt_source = [turn_messages[-1]] if exact else list(turn_messages[delta_at:])
            else:
                if session_key:
                    slot.sessions.pop(session_key, None)
                reopened = False
                session = _request("session/new", {"cwd": tpl._acp_cwd, "mcpServers": []}) or {}
                prompt_source = list(turn_messages or [])
            session_id = str(session.get("sessionId") or "").strip()
            if not session_id:
                raise RuntimeError("Warm ACP did not return a sessionId.")
            slot.expected_session = session_id
            if discovery:
                return _session_model_ids(session, tpl.model_entry_disabled)
            if not reuse or reopened:
                from hermes_cli.vibe_acp_catalog import confirm
                confirm(session, requested_model, _request)
            if thinking is not None:
                if thinking not in {"low", "high", "max"} and requested_model == "zai-glm-5-3":
                    raise ValueError("GLM 5.3 Vibe reasoning: choose low, high, or max")
                ack = _request("session/set_config_option", {"sessionId": session_id, "configId": "thinking", "value": thinking}) or {}
                if not any(o.get("id") == "thinking" and o.get("currentValue") == thinking for o in ack.get("configOptions", [])):
                    raise ValueError("Vibe did not confirm requested thinking level: " + str(thinking))
                _dbg_log("Vibe confirmed thinking=%s reuse=%s" % (thinking, reuse))
            image_blocks: list[dict[str, Any]] = []
            if prompt_text is None:
                prompt_text, image_blocks = _prepare_acp_prompt(prompt_source, model=requested_model)
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            prompt = {"sessionId": session_id,
                      "prompt": [{"type": "text", "text": prompt_text or ""}, *image_blocks]}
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
                entry = {
                    "session": session, "model": requested_model,
                    "fingerprint": _history_fingerprint(turn_messages, requested_model),
                    "count": len(turn_messages),
                }
                slot.sessions[session_key] = entry
                if not slot.ephemeral:
                    self._remember(session_key, entry)
            meta = (slot.last_usage or {}).get("_meta") or {}
            cost = (slot.last_usage or {}).get("cost") or {}
            _seat_log("turn", key=session_key or "-", mode=("reuse" if reuse and not reopened else
                                                           "reopen" if reopened else "new"),
                      model=requested_model, prompt_chars=len(prompt_text or ""), images=len(image_blocks),
                      delta=(len(turn_messages or []) - delta_at) if delta_at is not None else 0,
                      context_tokens=(slot.last_usage or {}).get("used"),
                      session_prompt_tokens=meta.get("promptTokens"), session_cached_tokens=meta.get("cachedTokens"),
                      session_cost_usd=cost.get("amount") if isinstance(cost, dict) else None,
                      dropped_foreign=dropped["n"], ephemeral=slot.ephemeral)
            return "".join(text_parts), "".join(reasoning_parts)
        except BaseException:
            # VIBE_SESSION_SEATS: a failed turn never leaves its process in service — a
            # stale reply tail could otherwise reach the next turn. The seat's record
            # survives, so the next turn reopens the saved session on a fresh process.
            healthy = False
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
        # Detach only: seats stay warm until their session ends or idles out.
        if getattr(self, "is_closed", False):
            return
        self.is_closed = True
        _detach_shared_pool(self._pool)


_VIBE_IMAGE_DIR = "/root/.hermes/cache/scratch/vibe_acp_images"
# Limits enforced by vibe.acp.image_blocks; an image outside them falls back to the on-disk path note.
_ACP_IMAGE_MIMES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
_ACP_MAX_IMAGE_BYTES = 10 * 1024 * 1024 * 3 // 4
_ACP_MAX_IMAGES_PER_PROMPT = 8


def _load_acp_image(part: dict[str, Any]) -> tuple[str, bytes] | None:
    """Return (mime, raw bytes) for an OpenAI-style image part (data: or http(s) URL)."""
    import base64 as _b64
    try:
        info = part.get("image_url") or {}
        url = (info.get("url") if isinstance(info, dict) else info) or ""
        if url.startswith("data:"):
            header, _, payload = url.partition(",")
            mime = header.split(";", 1)[0][5:].strip().lower()
            raw = _b64.b64decode(payload, validate=False)
        elif url.startswith("http://") or url.startswith("https://"):
            import urllib.request
            with urllib.request.urlopen(url, timeout=60) as resp:
                raw = resp.read()
                mime = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        else:
            return None
        mime = "image/jpeg" if mime == "image/jpg" else mime
        return mime, raw
    except Exception:
        return None


def _save_acp_image(part: dict[str, Any], loaded: tuple[str, bytes] | None = None) -> str | None:
    """Persist an image part to disk (fallback path for images Vibe would reject inline)."""
    import uuid as _uuid
    try:
        loaded = loaded or _load_acp_image(part)
        if not loaded:
            return None
        mime, raw = loaded
        os.makedirs(_VIBE_IMAGE_DIR, exist_ok=True)
        path = os.path.join(_VIBE_IMAGE_DIR, f"img_{_uuid.uuid4().hex[:12]}.{_ACP_IMAGE_MIMES.get(mime, 'png')}")
        with open(path, "wb") as fh:
            fh.write(raw)
        return path
    except Exception as exc:
        _dbg_log("image save failed: %r" % (exc,))
        return None


def _prepare_acp_prompt(messages: list[dict[str, Any]], *, model: str | None = None,
                        inline: bool = True) -> tuple[str, list[dict[str, Any]]]:
    """Text prompt plus native ACP image blocks (VIBE_NATIVE_IMAGES).

    Images go to Vibe as ACP image content blocks so the harness handles them itself: a
    vision model views them directly and a blind model (e.g. GLM 5.3) gets them described by
    Vibe's same-account vision fallback. The newest images up to Vibe's per-prompt cap are
    sent inline; anything Vibe would reject (format, size, count) is saved to disk and
    referenced by path instead.
    """
    import base64 as _b64
    import agent.acp_client as _acp_mod
    positions = [(mi, pi) for mi, m in enumerate(messages or []) if isinstance(m, dict)
                 and isinstance(m.get("content"), list)
                 for pi, item in enumerate(m["content"])
                 if isinstance(item, dict) and item.get("type") == "image_url"]
    inline_ok = set(positions[-_ACP_MAX_IMAGES_PER_PROMPT:]) if inline else set()
    blocks: list[dict[str, Any]] = []
    saved: list[str] = []
    stripped: list[dict[str, Any]] = []
    for mi, message in enumerate(messages or []):
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            stripped.append(message)
            continue
        new_parts: list[Any] = []
        for pi, item in enumerate(content):
            if not (isinstance(item, dict) and item.get("type") == "image_url"):
                new_parts.append(item)
                continue
            loaded = _load_acp_image(item)
            if (loaded and (mi, pi) in inline_ok and loaded[0] in _ACP_IMAGE_MIMES
                    and 0 < len(loaded[1]) <= _ACP_MAX_IMAGE_BYTES):
                blocks.append({"type": "image", "mimeType": loaded[0],
                               "data": _b64.b64encode(loaded[1]).decode("ascii")})
                new_parts.append({"type": "text", "text": f"[image {len(blocks)} attached to this prompt]"})
                continue
            path = _save_acp_image(item, loaded)
            if path:
                saved.append(path)
                new_parts.append({"type": "text", "text": f"[image attachment saved to disk: {path}]"})
        stripped.append({**message, "content": new_parts})
    if saved:
        note = "\n".join(
            f"The user attached an image. It has been saved to the absolute path below; open and "
            f"view it with your vision capability before answering: {p}" for p in saved
        )
        stripped.append({"role": "user", "content": [{"type": "text", "text": note}]})
    if blocks or saved:
        _dbg_log("images: inline=%d disk=%d" % (len(blocks), len(saved)))
    return _acp_mod._format_messages_as_prompt(stripped, model=model), blocks


def _format_messages_as_prompt(messages: list[dict[str, Any]], *, model: str | None = None) -> str:
    """Text-only prompt: every image goes through the on-disk path note."""
    return _prepare_acp_prompt(messages, model=model, inline=False)[0]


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
            pool_size=6,  # VIBE_POOL_SIZE: up to 6 session seats (plus warm spares); 7th evicts the longest-idle.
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