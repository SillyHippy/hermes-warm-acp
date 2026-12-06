"""Mistral Vibe ACP: account-scoped discovery and confirmed model selection."""
import hashlib
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from agent.acp_client import ACPClient, _build_subprocess_env, _model_config_option, _session_model_ids

SLUG = 'mistral-vibe-acp'
_lock = threading.Lock()
_cache = {}

class VibeSelectionError(RuntimeError):
    pass

def selection_error(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, VibeSelectionError):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return None

def enabled_ids(session):
    return _session_model_ids(session, lambda e: bool(e.get('disabled') or (e.get('_meta') or {}).get('disabled')))

class _CatalogClient(ACPClient):
    # Select the credential ONCE; the probe and cache key must describe the same account.
    def _spawn(self):
        env = _build_subprocess_env()
        env['MISTRAL_API_KEY'] = self.api_key
        proc = subprocess.Popen([self._acp_command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1,
            cwd=self._acp_cwd, env=env)
        with self._active_process_lock:
            self._active_processes.add(proc)
        return proc

def catalog(timeout=12):
    from agent.credential_pool import load_pool
    try:
        entry = load_pool('mistral-vibe').select()
        key = entry.runtime_api_key if entry else None
        if not key:
            return ()
        tag = hashlib.sha256(key.encode()).digest()
        with _lock:
            until, ids = _cache.get(tag, (0, ()))
            if time.monotonic() < until:
                return ids
            _cache.pop(tag, None)
            client = _CatalogClient(command=str(Path.home()/'.local/bin/vibe-acp'), api_key=key)
            with client._session(timeout, allow_file_requests=False) as (session, _):
                ids = tuple(enabled_ids(session))
            if ids:
                _cache[tag] = time.monotonic()+60, ids
            return ids
    except Exception as exc:
        logging.getLogger(__name__).warning('Vibe ACP catalog refresh failed (%s)', type(exc).__name__)
        return ()

def confirm(session, model, request):
    # Never let a missing id, a rejected change or an ambiguous acknowledgement send a prompt.
    opt = _model_config_option(session) or {}
    if not model or model not in enabled_ids(session):
        raise VibeSelectionError(f'Mistral Vibe ACP does not offer {model or "that model"} on this account. Choose another with /model. No prompt sent.')
    if opt.get('currentValue') == model:
        return
    try:
        reply = request('session/set_config_option', {'sessionId':session['sessionId'],
                        'configId':opt['id'], 'value':model})
    except Exception as exc:
        raise VibeSelectionError(f'Mistral Vibe ACP did not confirm {model}. Choose another with /model. No prompt sent.') from exc
    if (_model_config_option(reply or {}) or {}).get('currentValue') != model:
        raise VibeSelectionError(f'Mistral Vibe ACP did not confirm {model}. Choose another with /model. No prompt sent.')
