"""C1: OpenRouter-only opaque routing hints, never permission/cache handles.

No persisted map: a random process key and existing runtime/soul identity
rotate all hints on restart, restore into another process, clone or fork.
A live restore must already stop/rebind suspension_runtime; missing identity
uses a fresh one-request hint. No caller may pass an arbitrary transmitted session string.
"""
import contextlib
import contextvars
import hashlib
import hmac
import json
import os
import secrets
from urllib.parse import urlsplit

_KEY = secrets.token_bytes(32)
_ISOLATED = object()
_SCOPE = contextvars.ContextVar("context_affinity_scope", default=None)


def _encode(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError("unsupported affinity scope value")


def _digest(value):
    raw = json.dumps([os.getpid(), value], sort_keys=True, default=_encode,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hmac.new(_KEY, raw, hashlib.sha256).hexdigest()


@contextlib.contextmanager
def isolated():
    """Utility/independent execution cannot inherit foreground affinity."""
    token = _SCOPE.set(_ISOLATED)
    try:
        yield
    finally:
        _SCOPE.reset(token)


@contextlib.contextmanager
def foreground(agent, *, chat_id, source):
    """Same authenticated scope across WORK/gate/final/native recovery.

    Unknown identity, nonowner/peer, child, scheduled, and chatless requests
    receive a fresh one-request opaque hint, preventing inheritance of a
    foreground routing identity. No remote KV isolation guarantee is implied.
    Revalidation is performed for every request by session_id(), so revoked
    or changed authorities never stay pinned by this context manager.
    """
    token = _SCOPE.set((agent, chat_id, source))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def session_id(backend):
    """Return a hint only after explicit opt-in, on canonical OpenRouter."""
    import config
    if getattr(config, "OPENROUTER_SESSION_AFFINITY_ENABLED", False) is not True:
        return None
    scope = _SCOPE.get()
    if scope is None or getattr(backend, "name", None) != "openrouter":
        return None
    if not _canonical_endpoint(backend):
        return None
    try:
        if scope is _ISOLATED:
            return "lc1i_" + secrets.token_hex(32)
        agent, chat_id, source = scope
        if (getattr(agent, "owner", None) is not True or type(chat_id) is not int
                or chat_id <= 0 or source != "OWNER_DIRECT"
                or getattr(agent, "is_subagent", False)):
            return "lc1i_" + secrets.token_hex(32)
        from core import suspension_runtime, turn_recovery
        import config
        soul = suspension_runtime.soul_id(config.DATA_DIR)
        runtime = suspension_runtime.runtime_id()
        if not soul or not runtime:
            return "lc1i_" + secrets.token_hex(32)
        channel = getattr(agent, "channel_id", None)
        authority = turn_recovery.capture_authority(channel, chat_id)
        if authority is None:
            return "lc1i_" + secrets.token_hex(32)
        registry = getattr(agent, "registry", None)
        if registry is None:
            return "lc1i_" + secrets.token_hex(32)
        # Full authorized registry, not the deliberately reduced gate schema.
        schemas = registry.get_schemas()
        account = getattr(backend, "headers", {}).get("Authorization")
        if not isinstance(account, str) or not account.strip():
            return "lc1i_" + secrets.token_hex(32)
        route = backend.provider_routing_summary()
        return "lc1_" + _digest(["v1", soul, runtime, config.DATA_DIR, chat_id,
                                  channel, source, authority, schemas,
                                  _project(agent),
                                  backend.base_url, backend.get_model(), account, route])
    except Exception:
        # Cannot establish compatibility: one-request isolated hint.
        # Never widens routing or triggers a provider retry.
        return "lc1i_" + secrets.token_hex(32)


def _project(agent):
    getter = getattr(getattr(agent, "project_context", None), "get", None)
    project = getter() if callable(getter) else None
    return (project.name, project.root) if project is not None else None


def _canonical_endpoint(backend):
    try:
        url = urlsplit(backend.base_url)
        return (url.scheme == "https" and url.hostname == "openrouter.ai"
                and url.port in (None, 443) and not url.username and not url.password
                and url.path.rstrip("/") == "/api/v1" and not url.query and not url.fragment)
    except (ValueError, TypeError, AttributeError):
        return False


def rotate_namespace():
    """Retire all local hints; no remote deletion or new mission authority.

    Used by an explicitly controlled lifecycle/experiment; no persistence or
    automatic provider retry. Restart already rotates without calling this.
    """
    global _KEY
    _KEY = secrets.token_bytes(32)
