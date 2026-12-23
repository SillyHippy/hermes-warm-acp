"""Dead (no network, no billed call) regression suite for the Vibe ACP provider.

Covers the invariants that cost real evenings, using stubs only:

  keepalive      alive-but-silent turns emit EMPTY progress chunks; the
                 VIBE_KEEPALIVE sentinel NEVER reaches text or a chunk body
  isolation      each streamed turn owns its result holder (shared pool)
  continuation   a second turn on the same thread reuses the ACP session
  invalidation   a failed prompt drops the cached session, so the retry is fresh
  strict catalog the picker catalog comes from hermes_cli.vibe_acp_catalog only;
                 there is no guessed fallback list, and discovery failure raises

Usage:
    python3 tests/test_vibe_acp_plugin.py [plugin __init__.py]

Default path: ./model-providers/mistral-vibe-acp/__init__.py, else the deployed
~/.hermes/plugins copy. Exit code 0 = every check passed.
"""
from __future__ import annotations

import importlib.util
import io
import os
import queue
import sys
import threading
import time
import traceback
import types
from pathlib import Path

HERMES_TREE = Path(os.environ.get("HERMES_TREE", "/usr/local/lib/hermes-agent"))
if HERMES_TREE.is_dir():
    sys.path.insert(0, str(HERMES_TREE))


def _resolve_plugin() -> Path:
    if len(sys.argv) > 1:
        return Path(sys.argv[1]).expanduser()
    for candidate in (
        Path(__file__).resolve().parent.parent / "model-providers/mistral-vibe-acp/__init__.py",
        Path.home() / ".hermes/plugins/model-providers/mistral-vibe-acp/__init__.py",
    ):
        if candidate.is_file():
            return candidate
    raise SystemExit("plugin __init__.py not found; pass its path as argv[1]")


def load_plugin(path: Path):
    spec = importlib.util.spec_from_file_location("vibe_plugin_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["vibe_plugin_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- harness bits
_FAILS: list[str] = []
_PASSES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _PASSES.append(name)
        print(f"PASS  {name}")
    else:
        _FAILS.append(name)
        print(f"FAIL  {name} {detail}")


class FakeTime:
    """Real sleep, accelerated monotonic clock (keepalive cadence tested in ms)."""

    def __init__(self, speed: float = 100.0):
        self.speed = speed
        self.t0 = time.monotonic()

    def monotonic(self) -> float:
        return (time.monotonic() - self.t0) * self.speed

    def sleep(self, seconds: float) -> None:
        time.sleep(min(seconds, 0.002))

    def time(self) -> float:
        return time.time()

    def time_ns(self) -> int:
        return time.time_ns()


class FakeCatalogModule(types.ModuleType):
    def __init__(self, ids=("zai-glm-5-3",), raise_with: Exception | None = None):
        super().__init__("hermes_cli.vibe_acp_catalog")
        self.ids = ids
        self.raise_with = raise_with
        self.calls = 0

        class VibeSelectionError(RuntimeError):
            pass

        self.VibeSelectionError = VibeSelectionError

        def catalog(timeout=12):
            self.calls += 1
            if self.raise_with is not None:
                raise self.raise_with
            return tuple(self.ids)

        self.catalog = catalog
        self.confirm = lambda session, model, request: None
        self.selection_error = lambda exc: None
        self.enabled_ids = lambda session: tuple(self.ids)


class CatalogPatch:
    """Install a fake hermes_cli.vibe_acp_catalog for the duration of a check."""

    def __init__(self, **kwargs):
        self.mod = FakeCatalogModule(**kwargs)

    def __enter__(self):
        self.saved = {k: sys.modules.get(k) for k in ("hermes_cli", "hermes_cli.vibe_acp_catalog")}
        parent = types.ModuleType("hermes_cli")
        parent.__path__ = []  # namespace-ish: do not import the real package
        parent.vibe_acp_catalog = self.mod
        sys.modules["hermes_cli"] = parent
        sys.modules["hermes_cli.vibe_acp_catalog"] = self.mod
        return self.mod

    def __exit__(self, *exc):
        for key, saved in self.saved.items():
            if saved is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = saved
        return False


def new_client(mod):
    return mod.WarmACPClient(command=sys.executable, args=[], pool_size=1,
                             api_key="test", base_url="acp://mistral-vibe-acp")


# --------------------------------------------------------------------- test 1
def test_keepalive_emitted_while_alive_and_silent(mod):
    client = new_client(mod)
    gate = threading.Event()

    def fake_drive(**kwargs):
        gate.wait(2.0)          # alive but silent; no chunks yet
        return "FINAL_TEXT", "some reasoning"

    client._drive_session = fake_drive
    real_time = mod.time
    mod.time = FakeTime(speed=100.0)
    try:
        pieces = list(client._drive_streaming_session(timeout_seconds=5, model="zai-glm-5-3"))
    finally:
        gate.set()
        mod.time = real_time

    sentinels = sum(1 for p in pieces if p is mod.VIBE_KEEPALIVE)
    texts = [p for p in pieces if isinstance(p, str)]
    check("keepalive: >=2 sentinels during a ~1s silent turn", sentinels >= 2, f"got {sentinels}")
    check("keepalive: sentinel carries no text", not any(not isinstance(p, str) and p is not mod.VIBE_KEEPALIVE
                                                         for p in pieces))
    check("keepalive: no text pollution", texts == [], f"got {texts!r}")


# --------------------------------------------------------------------- test 2
def test_keepalive_when_turn_is_silent_and_ends(mod):
    """No keepalive after the turn ends; final text still delivered."""
    client = new_client(mod)
    real_time = mod.time
    mod.time = FakeTime(speed=100.0)
    try:
        client._drive_session = lambda **kw: ("OK_TEXT", "")
        pieces = list(client._drive_streaming_session(timeout_seconds=5, model="m"))
    finally:
        mod.time = real_time
    sentinels = sum(1 for p in pieces if p is mod.VIBE_KEEPALIVE)
    check("keepalive: fast turn emits no sentinel", sentinels == 0, f"got {sentinels}")


# --------------------------------------------------------------------- test 3
def test_facade_converts_sentinel_to_empty_delta(mod):
    client = new_client(mod)
    client.placeholder_model = "mistral-vibe-acp/zai-glm-5-3"

    def fake_stream(**kwargs):
        state = kwargs.get("state")
        check("facade: hands the generator a call-frame holder", isinstance(state, dict), repr(type(state)))
        state = state if isinstance(state, dict) else {}
        yield mod.VIBE_KEEPALIVE
        yield mod.VIBE_KEEPALIVE
        state["final_text"] = "hello world"
        yield "hello world"

    client._drive_streaming_session = fake_stream
    chunks = list(client._create_chat_completion_inner(
        model="mistral-vibe-acp/zai-glm-5-3",
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
    ))
    contents = [getattr(c.choices[0].delta, "content", None) for c in chunks]
    finishes = [c.choices[0].finish_reason for c in chunks]
    check("facade: every chunk has .choices (attribute access)", all(hasattr(c, "choices") for c in chunks))
    check("facade: two empty keepalive deltas", contents[:2] == ["", ""], f"got {contents!r}")
    check("facade: sentinel never rendered", "VIBE_KEEPALIVE" not in "".join(x or "" for x in contents))
    check("facade: text delivered once", contents.count("hello world") == 1, f"got {contents!r}")
    check("facade: final finish_reason=stop", finishes[-1] == "stop", f"got {finishes!r}")


# --------------------------------------------------------------------- test 4
def _tool_names(chunk) -> list[str]:
    names = []
    for call in getattr(chunk.choices[0].delta, "tool_calls", None) or ():
        fn = getattr(call, "function", None) or (call.get("function", {}) if isinstance(call, dict) else None)
        if fn is None:
            continue
        names.append(getattr(fn, "name", None) or (fn.get("name") if isinstance(fn, dict) else None))
    return names


def test_concurrent_streams_keep_their_own_text(mod):
    """Overlapping streamed turns must not read each other's result holder.

    The pool is shared, so a holder stored on ``self`` is clobbered by whichever
    turn wrote last: the turn that finishes LAST then reports the OTHER turn's
    tool calls. Here the slow turn starts first and ends last by design.
    """
    client = new_client(mod)
    client.placeholder_model = "m"

    def fake_stream(**kwargs):
        state = kwargs.get("state")
        state = state if isinstance(state, dict) else {}
        mine = kwargs["model"]
        if mine == "slow":
            time.sleep(0.15)  # started first, finished last
        state["final_text"] = ('<tool_call>{"function":{"name":"%s_tool","arguments":"{}"}}</tool_call>' % mine)
        yield mine + " text"

    client._drive_streaming_session = fake_stream
    out: dict[str, tuple[str, list[str]]] = {}

    def run(model: str) -> None:
        chunks = list(client._create_chat_completion_inner(
            model=model, messages=[{"role": "user", "content": model}], stream=True))
        text = "".join(getattr(c.choices[0].delta, "content", "") or "" for c in chunks)
        out[model] = (text, [n for c in chunks for n in _tool_names(c)])

    t_slow = threading.Thread(target=run, args=("slow",))
    t_slow.start()
    time.sleep(0.02)
    t_fast = threading.Thread(target=run, args=("fast",))
    t_fast.start()
    t_slow.join(5)
    t_fast.join(5)
    check("isolation: slow turn (finishes last) keeps its own tool call",
          out.get("slow", ("", []))[1] == ["slow_tool"], str(out))
    check("isolation: fast turn keeps its own tool call",
          out.get("fast", ("", []))[1] == ["fast_tool"], str(out))
    check("isolation: streams carry their own text",
          out.get("slow", ("",))[0] == "slow text" and out.get("fast", ("",))[0] == "fast text", str(out))


# --------------------------------------------------------------------- test 5
class FakeStdin(io.StringIO):
    def __init__(self, on_write):
        super().__init__()
        self._on_write = on_write

    def write(self, s):  # noqa: D401
        self._on_write(s)
        return len(s)

    def flush(self):
        return None


class FakeProc:
    def __init__(self, sink):
        self.returncode = None
        self.pid = 4242
        self.args = ["fake"]
        self.stderr = io.StringIO("")
        self.stdin = FakeStdin(sink)

    def poll(self):
        return None


class FakeSlot:
    def __init__(self, behaviours):
        self.behaviours = behaviours
        self.sessions: dict = {}
        self.busy = False
        self.initialized = True
        self.key = ""
        self.ephemeral = False
        self.close_after = False
        self.expected_session = None
        self.last_usage = None
        self.request_ids = iter(range(1000, 2000))
        self.inbox = queue.Queue()
        self.stderr_lines = []
        self.proc = FakeProc(self._on_write)

    def _on_write(self, raw):
        import json as _json
        for line in raw.splitlines():
            msg = _json.loads(line)
            method = msg.get("method")
            rid = msg.get("id")
            behaviour = self.behaviours.get(method)
            if behaviour is None:
                continue
            kind, payload = behaviour
            if kind == "ok":
                self.inbox.put({"jsonrpc": "2.0", "id": rid, "result": payload})
            elif kind == "error":
                self.inbox.put({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": payload}})


class FakeTpl:
    _acp_cwd = "/tmp"
    placeholder_model = "placeholder"

    def model_entry_disabled(self, entry):
        return False

    def _handle_server_message(self, msg, **kwargs):
        return False  # nothing here is a server->client request


def _drive_with(mod, slot, *, session_key="thread-1", turn_messages=None, prompt_text="p"):
    client = new_client(mod)
    client._template = lambda: FakeTpl()
    client._acquire_slot = lambda: slot
    client._release_slot = lambda *a, **k: None
    with CatalogPatch():
        return client._drive_session(timeout_seconds=5, model="zai-glm-5-3",
                                     prompt_text=prompt_text, session_key=session_key,
                                     turn_messages=turn_messages)


def test_session_reuse_and_invalidation(mod):
    session_payload = {"sessionId": "S1", "configOptions": [
        {"id": "model", "currentValue": "zai-glm-5-3",
         "options": [{"value": "zai-glm-5-3", "name": "glm"}]}]}

    # turn 1 -> session/new, cached
    slot = FakeSlot({"session/new": ("ok", session_payload), "session/prompt": ("ok", {"stopReason": "end_turn"})})
    msgs = [{"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}]
    _drive_with(mod, slot, turn_messages=msgs)
    check("continuation: first turn caches its ACP session", "thread-1" in slot.sessions, str(slot.sessions))

    # turn 2 -> SAME thread, history grown by one exchange -> prefix matches the
    # cached fingerprint, so the ACP session is REUSED (no session/new).
    msgs2 = msgs + [{"role": "assistant", "content": "c"}, {"role": "user", "content": "d"}]
    writes: list[str] = []
    orig_on_write = slot._on_write

    def counting(raw):
        writes.append(raw)
        orig_on_write(raw)

    slot.proc.stdin._on_write = counting
    _drive_with(mod, slot, turn_messages=msgs2)
    check("continuation: second turn opens no new session",
          not any('"session/new"' in w for w in writes), str(writes)[:300])

    # turn 3 -> prompt fails; the cached entry must be dropped
    slot.behaviours["session/prompt"] = ("error", "worker replaced mid-request")
    raised = False
    try:
        _drive_with(mod, slot, turn_messages=msgs2)
    except Exception:
        raised = True
    check("invalidation: failed prompt raises", raised)
    check("invalidation: cached session dropped after a failed prompt", "thread-1" not in slot.sessions,
          str(slot.sessions))


# --------------------------------------------------------------------- test 6
def test_native_images(mod):
    import base64
    import json as _json
    import struct
    import zlib

    def png(w=4, h=4):
        row = b"\x00" + b"\xff\x00\x00" * w
        chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(row * h)) + chunk(b"IEND", b""))

    def part(raw, mime="image/png"):
        return {"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(raw).decode()}}

    raw = png()
    text, blocks = mod._prepare_acp_prompt([{"role": "user", "content": [{"type": "text", "text": "what is this"}, part(raw)]}])
    check("images: data URL becomes one ACP image block", len(blocks) == 1 and blocks[0]["type"] == "image"
          and blocks[0]["mimeType"] == "image/png" and base64.b64decode(blocks[0]["data"]) == raw, str(blocks)[:200])
    check("images: inline image is not also sent as a disk path", "saved to disk" not in text, text[-300:])
    _, blocks = mod._prepare_acp_prompt([{"role": "user", "content": [part(raw, "image/jpg")]}])
    check("images: image/jpg normalised to image/jpeg", blocks and blocks[0]["mimeType"] == "image/jpeg", str(blocks)[:120])
    text, blocks = mod._prepare_acp_prompt([{"role": "user", "content": [part(raw, "image/bmp")]}])
    check("images: unsupported format falls back to the disk path", not blocks and "saved to disk" in text)
    text, blocks = mod._prepare_acp_prompt([{"role": "user", "content": [part(b"\0" * (8 * 1024 * 1024))]}])
    check("images: oversized image falls back to the disk path", not blocks and "saved to disk" in text)
    text, blocks = mod._prepare_acp_prompt([{"role": "user", "content": [part(raw)] * 10}])
    check("images: at most 8 inline, the rest by disk path", len(blocks) == 8 and text.count("saved to disk:") == 2)
    check("images: text-only formatter never drops an image",
          "saved to disk" in mod._format_messages_as_prompt([{"role": "user", "content": [part(raw)]}]))

    session_payload = {"sessionId": "S9", "configOptions": [
        {"id": "model", "currentValue": "zai-glm-5-3", "options": [{"value": "zai-glm-5-3", "name": "glm"}]}]}
    slot = FakeSlot({"session/new": ("ok", session_payload), "session/prompt": ("ok", {"stopReason": "end_turn"})})
    writes: list[str] = []
    orig = slot._on_write
    slot.proc.stdin._on_write = lambda r: (writes.append(r), orig(r))
    _drive_with(mod, slot, session_key="img-thread", prompt_text=None,
                turn_messages=[{"role": "user", "content": [{"type": "text", "text": "look"}, part(raw)]}])
    prompts = [_json.loads(l) for w in writes for l in w.splitlines() if '"session/prompt"' in l]
    content = prompts[-1]["params"]["prompt"] if prompts else []
    check("images: session/prompt carries text then the image block",
          [b.get("type") for b in content] == ["text", "image"], str([b.get("type") for b in content]))


def test_strict_catalog_dependency(mod):
    check("strict catalog: no guessed fallback ids", tuple(mod._FALLBACK_MODELS) == (),
          repr(mod._FALLBACK_MODELS))
    profile = mod.mistral_vibe_acp
    with CatalogPatch(ids=("zai-glm-5-3", "mistral-large-4-0")) as cat:
        got = profile.fetch_models()
    check("strict catalog: fetch_models comes from the live catalog",
          got == ["mistral-vibe-acp/zai-glm-5-3", "mistral-vibe-acp/mistral-large-4-0"], repr(got))
    check("strict catalog: catalog called once", cat.calls == 1, str(cat.calls))

    boom = RuntimeError("discovery down")
    with CatalogPatch(raise_with=boom):
        raised = False
        try:
            profile.fetch_models()
        except Exception as exc:  # noqa: BLE001
            raised = exc is boom
    check("strict catalog: discovery failure surfaces (no silent guess)", raised)

    # profile contract
    check("profile: registers the custom: alias", "custom:mistral-vibe-acp" in tuple(profile.aliases))
    check("profile: auth_type external_process", profile.auth_type == "external_process")
    check("profile: streaming enabled", bool(profile.supports_streaming))


# --------------------------------------------------------------------- test 7
def test_real_catalog_module_contract(mod):
    """The bundled core module must import and export the documented surface."""
    if not HERMES_TREE.is_dir():
        print("SKIP  catalog module contract (no Hermes tree at %s)" % HERMES_TREE)
        return
    try:
        import hermes_cli.vibe_acp_catalog as cat
    except Exception as exc:  # noqa: BLE001
        check("catalog module: imports on this box", False, repr(exc))
        return
    missing = [n for n in ("catalog", "confirm", "selection_error", "enabled_ids", "VibeSelectionError")
               if not hasattr(cat, n)]
    check("catalog module: exports catalog/confirm/selection_error/enabled_ids/VibeSelectionError",
          not missing, str(missing))
    wrapped = RuntimeError("outer")
    inner = cat.VibeSelectionError("refused")
    wrapped.__cause__ = inner
    check("catalog module: selection_error finds a wrapped VibeSelectionError",
          cat.selection_error(wrapped) is inner)
    check("catalog module: selection_error is None for unrelated errors",
          cat.selection_error(RuntimeError("nope")) is None)


def main() -> int:
    plugin = _resolve_plugin()
    print("plugin:", plugin)
    mod = load_plugin(plugin)
    print("plugin version:", getattr(mod, "_IDLE_GUARD_VERSION", "<missing>"),
          "| fallback ids:", len(tuple(getattr(mod, "_FALLBACK_MODELS", ()))))
    for fn in (test_keepalive_emitted_while_alive_and_silent,
               test_keepalive_when_turn_is_silent_and_ends,
               test_facade_converts_sentinel_to_empty_delta,
               test_concurrent_streams_keep_their_own_text,
               test_session_reuse_and_invalidation,
               test_native_images,
               test_strict_catalog_dependency,
               test_real_catalog_module_contract):
        try:
            fn(mod)
        except Exception:
            _FAILS.append(fn.__name__)
            print(f"ERROR {fn.__name__}")
            traceback.print_exc()
    print("\n%d passed, %d failed" % (len(_PASSES), len(_FAILS)))
    return 1 if _FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
