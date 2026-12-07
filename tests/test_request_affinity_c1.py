"""C1 isolation and outgoing transport capture; synthetic identities only."""
import json
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
import config
from core import request_affinity as affinity, suspension_runtime, turn_recovery
from core.backends.openrouter import OpenRouterBackend


@pytest.fixture
def scoped(monkeypatch):
    monkeypatch.setattr(config, "OPENROUTER_SESSION_AFFINITY_ENABLED", True)
    monkeypatch.setattr(suspension_runtime, "soul_id", lambda root: "synthetic-soul")
    monkeypatch.setattr(suspension_runtime, "runtime_id", lambda: "synthetic-runtime")
    monkeypatch.setattr(turn_recovery, "capture_authority", lambda c, i: (("grant", False),))
    monkeypatch.setattr(config, "BACKEND_PROVIDER_ROUTING", {"openrouter": {
        "only": ["crusoe/fp4"], "allow_fallbacks": False, "require_parameters": True}})
    backend = OpenRouterBackend(api_key="synthetic-credential")
    backend._model = "synthetic/model"
    agent = SimpleNamespace(owner=True, channel_id="desktop", registry=SimpleNamespace(
        get_schemas=lambda: [{"type": "function", "function": {"name": "read"}}]))
    return agent, backend


def test_compatible_phases_and_recovery_keep_key(scoped):
    agent, backend = scoped
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        key = affinity.session_id(backend)
        assert key and key.startswith("lc1_") and len(key) < 256
        assert all(affinity.session_id(backend) == key for phase in ("work", "gate", "final", "recovery"))
    assert affinity.session_id(backend) is None
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        assert affinity.session_id(backend) == key
    assert "synthetic" not in key and "desktop" not in key


def test_utility_nesting_cleanup_and_exception(scoped):
    agent, backend = scoped
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        key = affinity.session_id(backend)
        with pytest.raises(RuntimeError), affinity.isolated():
            assert affinity.session_id(backend).startswith("lc1i_")
            raise RuntimeError("synthetic failure")
        assert affinity.session_id(backend) == key
    assert affinity.session_id(backend) is None


@pytest.mark.parametrize("change", ["chat", "channel", "account", "model", "route", "authority", "soul", "runtime", "grants", "key"])
def test_every_scope_dimension_isolated(scoped, monkeypatch, change):
    agent, backend = scoped
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        first = affinity.session_id(backend)
        if change == "chat":
            with affinity.foreground(agent, chat_id=2, source="OWNER_DIRECT"):
                assert affinity.session_id(backend) != first
            return
        if change == "channel": agent.channel_id = "telegram"
        if change == "account": backend.headers["Authorization"] = "another-synthetic-account"
        if change == "model": backend._model = "another-model"
        if change == "route": monkeypatch.setattr(config, "BACKEND_PROVIDER_ROUTING", {})
        if change == "authority": monkeypatch.setattr(turn_recovery, "capture_authority", lambda c,i: (("grant", True),))
        if change == "soul": monkeypatch.setattr(suspension_runtime, "soul_id", lambda root: "another-soul")
        if change == "runtime": monkeypatch.setattr(suspension_runtime, "runtime_id", lambda: "another-runtime")
        if change == "grants": agent.registry.get_schemas = lambda: []
        if change == "key": monkeypatch.setattr(affinity, "_KEY", b"x" * 32)
        assert affinity.session_id(backend) != first


@pytest.mark.parametrize("dimension,value", [("owner", False), ("is_subagent", True)])
def test_child_and_nonowner_isolate(scoped, dimension, value):
    agent, backend = scoped
    setattr(agent, dimension, value)
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        assert affinity.session_id(backend).startswith("lc1i_")
        assert affinity.session_id(backend) != affinity.session_id(backend)


@pytest.mark.parametrize("source", ["WIRE_PEER", "SCHEDULED", "TOOL_OUTPUT"])
def test_untrusted_and_scheduled_sources_isolate(scoped, source):
    agent, backend = scoped
    with affinity.foreground(agent, chat_id=1, source=source):
        assert affinity.session_id(backend).startswith("lc1i_")
        assert affinity.session_id(backend) != affinity.session_id(backend)


@pytest.mark.parametrize("url", ["http://openrouter.ai/api/v1", "https://example.test/api/v1",
    "https://openrouter.ai.evil/api/v1", "https://openrouter.ai/api/v1?key=secret", "https://openrouter.ai:bad/api/v1"])
def test_unknown_endpoint_capability_disabled(scoped, url, monkeypatch):
    agent, backend = scoped
    monkeypatch.setattr(type(backend), "endpoint_configurable", True)
    backend.base_url = url
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        assert affinity.session_id(backend) is None


def test_missing_authenticated_identity_isolates(scoped, monkeypatch):
    agent, backend = scoped
    monkeypatch.setattr(suspension_runtime, "soul_id", lambda root: None)
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        assert affinity.session_id(backend).startswith("lc1i_")
        assert affinity.session_id(backend) != affinity.session_id(backend)


@pytest.mark.parametrize("capture", [False, True, "final"])
def test_actual_mock_transport_propagates_compatible_hint_and_keeps_route(scoped, monkeypatch, capture):
    import requests
    from core.backends.base import ToolChoiceMode
    agent, backend = scoped
    posts = []
    class Response:
        status_code = 200
        text = ""
        def raise_for_status(self): pass
        def close(self): pass
        def json(self):
            return {"id": "synthetic-generation", "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        def iter_lines(self):
            frames = [{"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
                      {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                      {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                         "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}}]
            return iter([("data: " + json.dumps(frame)).encode() for frame in frames] + [b"data: [DONE]"])
    def post(*args, **kwargs):
        posts.append(kwargs["json"])
        return Response()
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", lambda *a,**kw: pytest.fail("unexpected discovery request"))
    messages = [{"role": "system", "content": "synthetic shared prefix"}, {"role": "user", "content": "hello"}]
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        key = affinity.session_id(backend)
        if capture == "final":
            list(backend.chat_stream(messages, max_tokens=32))
        else:
            backend.chat(messages, tools=agent.registry.get_schemas(), max_tokens=32,
                         tool_choice_mode=ToolChoiceMode.REQUIRED, capture_telemetry=capture)
        assert posts[-1]["session_id"] == key
        assert posts[-1]["provider"] == config.BACKEND_PROVIDER_ROUTING["openrouter"]
        assert posts[-1]["messages"] == messages
        if capture == "final":
            assert "tools" not in posts[-1] and "tool_choice" not in posts[-1]
        else:
            assert posts[-1]["tools"] == agent.registry.get_schemas()
            assert posts[-1]["tool_choice"] == "required"
    assert len(posts) == 1


def test_project_scope_isolation(scoped):
    agent, backend = scoped
    agent.project_context = SimpleNamespace(get=lambda: SimpleNamespace(name="one", root="/synthetic/one"))
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        before = affinity.session_id(backend)
        agent.project_context.get = lambda: SimpleNamespace(name="two", root="/synthetic/two")
        assert affinity.session_id(backend) != before


def test_context_does_not_leak_to_other_thread(scoped):
    from concurrent.futures import ThreadPoolExecutor
    agent, backend = scoped
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        assert affinity.session_id(backend)
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(affinity.session_id, backend).result(timeout=3) is None


def test_explicit_rotation_and_fork_retire_namespace(scoped, monkeypatch):
    agent, backend = scoped
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        before = affinity.session_id(backend)
        affinity.rotate_namespace()
        rotated = affinity.session_id(backend)
        assert rotated != before
        real_pid = affinity.os.getpid()
        monkeypatch.setattr(affinity.os, "getpid", lambda: real_pid + 1)
        assert affinity.session_id(backend) != rotated


def test_actual_utility_wrapper_cannot_inherit_foreground_hint(scoped, monkeypatch):
    import requests
    agent, backend = scoped
    posts = []
    class Response:
        status_code = 200
        text = ""
        def raise_for_status(self): pass
        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1}}
    def post(*args, **kwargs):
        posts.append(kwargs["json"])
        return Response()
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("unexpected network discovery"))
    backend._reasoning_cache_ready = True
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        foreground = affinity.session_id(backend)
        backend.complete_utility("synthetic utility", max_tokens=16)
        backend.complete_utility("synthetic utility", max_tokens=16)
        assert affinity.session_id(backend) == foreground
    assert len(posts) == 2
    first, second = (p["session_id"] for p in posts)
    assert first.startswith("lc1i_") and second.startswith("lc1i_")
    assert first != second and first != foreground and second != foreground
