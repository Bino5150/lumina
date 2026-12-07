"""C1 activation boundary: strict opt-in, real scripted transports, synthetic prefs."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import config
from core import request_affinity as affinity
from core.backends.openrouter import OpenRouterBackend

PREF = "openrouter_session_affinity_enabled"
FLAG = "OPENROUTER_SESSION_AFFINITY_ENABLED"
INVALID = [None, 0, 1, "true", "false", "yes", [], {}, [True]]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import requests
    def refuse(*args, **kwargs):
        pytest.fail("unexpected real network request")
    monkeypatch.setattr(requests.sessions.Session, "request", refuse)


def load_in_new_process(tmp_path, prefs=None, *, example=False):
    data = tmp_path / "data"
    (data / "memory").mkdir(parents=True, exist_ok=True)
    saved = data / "memory" / "prefs.json"
    if prefs is not None:
        saved.write_text(json.dumps(prefs))
    elif saved.exists():
        saved.unlink()
    env = dict(os.environ, LUMINA_DATA_DIR=str(data),
               LUMINA_SECRETS_PATH=str(tmp_path / "credentials.json"), LUMINA_TESTING="1")
    path = "config.example.py" if example else "config.py"
    result = subprocess.run([sys.executable, "-c",
        f"import runpy,json; c=runpy.run_path({path!r}); "
        f"print('AFFINITY='+json.dumps(c[{FLAG!r}]))"],
        env=env, text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    value = next(line for line in result.stdout.splitlines() if line.startswith("AFFINITY="))
    return json.loads(value.split("=", 1)[1]), result.stderr


@pytest.mark.parametrize("example", [False, True])
@pytest.mark.parametrize("state", ["fresh", "upgrade", "off", "on", *range(len(INVALID))])
def test_fresh_upgrade_and_restart_are_strict_opt_in(tmp_path, state, example):
    if state == "fresh": prefs, expected = None, False
    elif state == "upgrade": prefs, expected = {"llm_backend": "openrouter"}, False
    elif state == "off": prefs, expected = {PREF: False}, False
    elif state == "on": prefs, expected = {PREF: True}, True
    else: prefs, expected = {PREF: INVALID[state]}, False
    value, diagnostic = load_in_new_process(tmp_path, prefs, example=example)
    assert value is expected
    if type(state) is int:
        assert "Invalid openrouter_session_affinity_enabled preference; session affinity is OFF." in diagnostic
    else:
        assert "Invalid openrouter_session_affinity_enabled" not in diagnostic


class Response:
    status_code = 200
    text = ""
    def raise_for_status(self): pass
    def close(self): pass
    def json(self):
        return {"id": "synthetic", "choices": [{"message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop"}]}
    def iter_lines(self):
        frames = [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
        return iter([("data: " + json.dumps(f)).encode() for f in frames] + [b"data: [DONE]"])


@pytest.fixture
def transport(monkeypatch):
    import requests
    posts = []
    def post(*args, **kwargs):
        posts.append(kwargs["json"])
        return Response()
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(config, "BACKEND_PROVIDER_ROUTING", {"openrouter": {
        "only": ["synthetic/provider"], "allow_fallbacks": False}})
    backend = OpenRouterBackend(api_key="synthetic")
    backend._model = "synthetic/model"
    backend._reasoning_cache_ready = True
    return backend, posts


@pytest.mark.parametrize("mode", ["chat", "capture", "stream", "utility"])
@pytest.mark.parametrize("state", ["missing", False, *INVALID])
def test_disabled_or_invalid_never_leaks_hint_on_actual_transport(monkeypatch, transport, state, mode):
    backend, posts = transport
    if state == "missing": monkeypatch.delattr(config, FLAG)
    else: monkeypatch.setattr(config, FLAG, state)
    # Foreground, nonowner, child, scheduled/peer, and nested utility scopes
    # all take the OFF path before identity or random-hint generation.
    messages = [{"role": "user", "content": "synthetic"}]
    agent = SimpleNamespace(owner=True)
    with affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
        if mode == "stream": list(backend.chat_stream(messages, max_tokens=16))
        elif mode == "utility": backend.complete_utility("synthetic", max_tokens=16)
        else: backend.chat(messages, max_tokens=16, capture_telemetry=mode == "capture")
    assert len(posts) == 1
    assert "session_id" not in posts[0]
    assert posts[0]["provider"] == config.BACKEND_PROVIDER_ROUTING["openrouter"]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("scope", ["owner", "child", "peer", "scheduled", "utility"])
def test_every_scope_respects_activation_first(monkeypatch, enabled, scope):
    monkeypatch.setattr(config, FLAG, enabled)
    agent = SimpleNamespace(owner=scope == "owner", is_subagent=scope == "child")
    backend = SimpleNamespace(name="openrouter", base_url="https://openrouter.ai/api/v1")
    with affinity.foreground(agent, chat_id=1, source=scope.upper()):
        with affinity.isolated() if scope == "utility" else affinity.foreground(agent, chat_id=1, source=scope.upper()):
            result = affinity.session_id(backend)
    if enabled: assert result.startswith("lc1i_")
    else: assert result is None


@pytest.mark.parametrize("name,url", [
    ("custom", "https://openrouter.ai/api/v1"),
    ("openai", "https://api.openai.com/v1"),
    ("openrouter", "http://openrouter.ai/api/v1"),
    ("openrouter", "https://example.test/api/v1"),
    ("openrouter", "https://openrouter.ai/api/v1?x=1"),
])
def test_enabled_cannot_bypass_backend_or_endpoint_eligibility(monkeypatch, name, url):
    monkeypatch.setattr(config, FLAG, True)
    backend = SimpleNamespace(name=name, base_url=url)
    with affinity.isolated():
        assert affinity.session_id(backend) is None


def test_disabling_reaches_existing_backend_and_rotated_namespace(monkeypatch, transport):
    backend, posts = transport
    messages = [{"role": "user", "content": "synthetic"}]
    monkeypatch.setattr(config, FLAG, True)
    with affinity.isolated():
        backend.chat(messages, max_tokens=16)
        assert posts[-1]["session_id"].startswith("lc1i_")
        monkeypatch.setattr(config, FLAG, False)
        affinity.rotate_namespace()
        backend.chat(messages, max_tokens=16)
        list(backend.chat_stream(messages, max_tokens=16))
    assert all("session_id" not in p for p in posts[1:])


@pytest.mark.parametrize("value", [True, False, "true", 1])
def test_backup_and_restore_never_transfer_activation(tmp_path, value):
    from core.agent_backup_export import _scrub_preferences_counts
    from core.agent_backup_restore import _prefs_bytes
    raw = json.dumps({PREF: value, "llm_backend": "openrouter"}).encode()
    exported, counts = _scrub_preferences_counts(raw)
    restored, notes = _prefs_bytes(raw, str(tmp_path), set())
    for payload in (exported, restored):
        prefs = json.loads(payload)
        assert PREF not in prefs
        assert load_in_new_process(tmp_path, prefs)[0] is False
    assert counts == {"omitted": 1, "unclassified": 0, "destination_local": 0}
    assert notes == {"security_fields_dropped": 1, "unclassified_keys_omitted": 0,
                     "installation_local_keys_omitted": 0}


@pytest.mark.parametrize("stream", [False, True])
def test_disabled_payload_equals_transport_without_c1(monkeypatch, transport, stream):
    backend, posts = transport
    monkeypatch.setattr(config, FLAG, False)
    messages = [{"role": "user", "content": "synthetic"}]
    def send():
        if stream: list(backend.chat_stream(messages, max_tokens=16))
        else: backend.chat(messages, max_tokens=16)
    with affinity.isolated():
        send()
        monkeypatch.setattr(affinity, "session_id", lambda backend: None)
        send()
    assert posts[0] == posts[1]
