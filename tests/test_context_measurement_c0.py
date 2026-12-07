"""Synthetic C0 contract fixtures: no application bootstrap/provider calls."""
import json
import pytest
from core import context_measurement as measure


def test_component_accounting_and_private_revision():
    parts = {"foundation_persona": "private identity", "palace": "secret memory π",
             "separators": "\n\n"}
    result = measure.component_manifest(parts)
    assert sum(v["characters"] for v in result.values()) == len("".join(parts.values()))
    assert sum(v["utf8_bytes"] for v in result.values()) == len("".join(parts.values()).encode())
    assert result == measure.component_manifest(parts)
    assert not any(v in json.dumps(result) for v in parts.values() if len(v) > 2)
    assert result["palace"]["revision"] != measure.fingerprint(parts["palace"])
    with pytest.raises(ValueError):
        measure.component_manifest({"private preference name": "value"})


def test_request_siblings_roles_and_schema_changes_are_measured():
    messages = [{"role": "system", "content": "private"},
                {"role": "assistant", "content": None, "reasoning": "hidden reasoning"},
                {"role": "user", "content": [{"type": "text", "text": "hello π"}]}]
    first = measure.request_manifest(messages, [], phase="work")
    assert first["message_count"] == 3
    assert first["role_counts"]["assistant"] == 1
    assert first["messages_canonical_bytes"] > sum(len(str(m["content"])) for m in messages)
    assert "hidden reasoning" not in json.dumps(first)
    messages[1]["reasoning"] += "changed"
    second = measure.request_manifest(messages, [], phase="gate")
    assert first["request_fingerprint"] != second["request_fingerprint"]
    assert first["system_revision"] == second["system_revision"]
    assert measure.request_manifest(messages, [{}], phase="gate")["schema_revision"] != first["schema_revision"]


@pytest.mark.parametrize("value,state,count", [(None, "invalid", None), (False, "invalid", None),
    (-1, "invalid", None), ("secret", "invalid", None), (0, "reported", 0), (9, "reported", 9)])
def test_cache_field_presence(value, state, count):
    result = measure.usage_manifest({"prompt_tokens": 10, "completion_tokens": 2,
                                    "prompt_tokens_details": {"cached_tokens": value}})
    assert result["cache_read"] == {"state": state, "count": count}
    assert result["uncached_input"]["count"] == (10-count if count is not None else None)


def test_missing_is_not_zero_and_malformed_nested_shapes_are_safe():
    for usage in [None, {}, {"prompt_tokens_details": "secret"}]:
        result = measure.usage_manifest(usage)
        assert result["cache_read"] == {"state": "missing", "count": None}
        assert result["uncached_input"]["count"] is None
    assert measure.usage_manifest({"prompt_tokens_details": {"cached_tokens": 0}})["cache_read"]["count"] == 0


def test_usage_inconsistency_and_reasoning_subset():
    result = measure.usage_manifest({"prompt_tokens": 10, "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 15, "cache_write_tokens": 3},
        "completion_tokens_details": {"reasoning_tokens": 4}})
    assert result["cache_read"]["count"] == 15
    assert result["cache_read_exceeds_input"]
    assert result["uncached_input"]["count"] == 0
    assert result["output"]["count"] == 5
    assert result["reasoning_subset"]["count"] == 4


def test_existing_settlement_arithmetic_512_synthetic_receipts():
    from core.dispatch_ledger import _usage_fields
    for i in range(512):
        usage = {"prompt_tokens": 1000 + i, "completion_tokens": i % 13,
                 "prompt_tokens_details": {"cached_tokens": (i * 31) % 1700},
                 "completion_tokens_details": {"reasoning_tokens": i % 7}}
        before = json.dumps(usage, sort_keys=True)
        inp, read, output, reasoning = _usage_fields(usage)
        manifest = measure.usage_manifest(usage)
        assert manifest["uncached_input"]["count"] + output == inp - read + output
        assert json.dumps(usage, sort_keys=True) == before


def test_transport_measurement_includes_transforms_without_private_payload(monkeypatch):
    events = []
    monkeypatch.setattr(measure, "_emit", lambda agent,event,admission,fields: events.append((event,fields)))
    from types import SimpleNamespace
    admission = SimpleNamespace(dispatch_id="synthetic", request=None)
    payload = {"messages": [{"role": "user", "content": "private π"}], "tools": [],
               "model": "synthetic", "stream": True, "provider": {"only": ["crusoe/fp4"]}}
    token = measure.begin_request(None, admission, payload["messages"], [], phase="gate")
    try:
        measure.observe_transport_payload(payload)
    finally:
        measure.end_request(token)
    assert len(events) == 2
    result = events[-1][1]
    assert result["stage"] == "transport_payload"
    assert result["transport_json_bytes"] == len(json.dumps(payload, allow_nan=False).encode())
    assert result["phase"] == "gate"
    assert "private" not in json.dumps(events)
    measure.observe_transport_payload(payload)
    assert len(events) == 2


@pytest.mark.parametrize("key", ["pre_estimated_tokens", "post_estimated_tokens", "old_estimated_tokens", "new_estimated_tokens"])
def test_only_strict_numeric_reforge_sizes_survive_redaction(key):
    from core.flight_recorder import _sanitize_fields
    assert _sanitize_fields({key: 0})[key] == 0
    assert _sanitize_fields({key: 250000})[key] == 250000
    for value in [True, -1, 2**70, 1.5, "sk-synthetic-secret-string-12345", {"count": 3}, [3], None]:
        assert _sanitize_fields({key: value})[key] == "[REDACTED]"
    assert _sanitize_fields({"access_token": 123})["access_token"] == "[REDACTED]"
    assert _sanitize_fields({key + "_secret": 123})[key + "_secret"] == "[REDACTED]"


def test_real_context_render_component_sum_and_no_private_content(monkeypatch, tmp_path):
    from core.context import ContextManager
    from core import persistence
    from tools import palace, projects
    monkeypatch.setattr(persistence, "load", lambda: {"human_bio": "synthetic private bio", "human_profile_curated": "synthetic notes"})
    monkeypatch.setattr(palace, "build_resident_block", lambda **kwargs: ("synthetic private palace π", True))
    projectlist = tmp_path / "projectlist.md"
    projectlist.write_text("synthetic projects")
    monkeypatch.setattr(projects, "PROJECTLIST", str(projectlist))
    ctx = ContextManager(owner=True)
    ctx.system_prompt = "synthetic foundation"
    ctx.append_ephemeral("synthetic control tail")
    messages = ctx.build_messages(chat_id=1)
    system = messages[0]["content"]
    components = ctx._component_measurement["components"]
    assert set(components) == measure.COMPONENTS
    assert sum(v["characters"] for v in components.values()) == len(system)
    assert sum(v["utf8_bytes"] for v in components.values()) == len(system.encode())
    assert ctx._component_measurement["revision"] == measure.fingerprint(system, "rendered-system")
    assert "synthetic private" not in json.dumps(ctx._component_measurement)
    assert messages[0]["role"] == "system"


@pytest.mark.parametrize("affinity_enabled", [False, True])
def test_actual_agent_request_usage_receipt_join_and_scope_cleanup(monkeypatch, tmp_path, affinity_enabled):
    import config
    monkeypatch.setattr(config, "OPENROUTER_SESSION_AFFINITY_ENABLED", affinity_enabled)
    import requests, sqlite3
    from types import SimpleNamespace
    from core.agent import _provider_chat_or_error
    from core.context import ContextManager
    from core.flight_recorder import FlightRecorder
    from core.backends.openrouter import OpenRouterBackend
    from core import dispatch_ledger, request_affinity, suspension_runtime, turn_recovery
    monkeypatch.setattr(suspension_runtime, "soul_id", lambda root: "synthetic-soul")
    monkeypatch.setattr(suspension_runtime, "runtime_id", lambda: "synthetic-runtime")
    monkeypatch.setattr(turn_recovery, "capture_authority", lambda c,i: ())
    backend = OpenRouterBackend(api_key="synthetic-account")
    posts = []
    usages = [{"prompt_tokens": 100, "completion_tokens": 3},
              {"prompt_tokens": 100, "completion_tokens": 3, "prompt_tokens_details": {"cached_tokens": 0}}]
    class Response:
        status_code = 200
        text = ""
        def raise_for_status(self): pass
        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "synthetic result"}, "finish_reason": "stop"}],
                    "usage": usages[len(posts)-1]}
    def post(*args, **kwargs):
        posts.append(kwargs["json"])
        return Response()
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", lambda *a, **kw: pytest.fail("unexpected network"))
    recorder = FlightRecorder(db_path=str(tmp_path / "c0-events.db"))
    agent = SimpleNamespace(owner=True, channel_id="desktop", llm=backend,
        registry=SimpleNamespace(get_schemas=lambda: []), ctx=ContextManager(owner=True),
        flight_recorder=recorder, on_response_token=lambda text: None)
    kwargs = {"messages": [{"role": "user", "content": "synthetic task"}], "tools": None, "max_tokens": 32}
    with dispatch_ledger.attribution(chat_id=1, root_turn_id="synthetic-root", turn_id="synthetic-turn"):
        with request_affinity.foreground(agent, chat_id=1, source="OWNER_DIRECT"):
            for phase in ("work", "gate"):
                response, error = _provider_chat_or_error(agent, kwargs, None, set(), chat_id=1, phase=phase)
                assert error is None and response is not None
                assert measure._REQUEST.get() is None
    conn = sqlite3.connect(recorder.db_path)
    events = [(e,json.loads(f)) for e,f in conn.execute("SELECT event_type,fields_json FROM events WHERE event_type LIKE 'context.%' ORDER BY seq")]
    conn.close()
    requests_seen = [f for e,f in events if e == "context.request"]
    usage_seen = [f for e,f in events if e == "context.usage"]
    assert len(requests_seen) == 4 and len(usage_seen) == 2
    assert {f["stage"] for f in requests_seen} == {"backend_call", "transport_payload"}
    assert usage_seen[0]["native_cache_read_state"] == "missing"
    assert usage_seen[1]["native_cache_read_state"] == "reported"
    assert usage_seen[1]["native_cache_read_count"] == 0
    assert all(f["dispatch_id"] in {u["dispatch_id"] for u in usage_seen} for f in requests_seen)
    if affinity_enabled:
        assert posts[0]["session_id"] == posts[1]["session_id"]
    else:
        assert all("session_id" not in post for post in posts)
    assert "synthetic task" not in json.dumps(events)


@pytest.mark.parametrize("backend", ["openai", "openai_chatgpt_plan"])
@pytest.mark.parametrize("body", [{}, {"usage": None}, {"usage": {}},
    {"usage": {"input_tokens": 10, "output_tokens": 3}},
    {"usage": {"input_tokens": 10, "output_tokens": 3, "input_tokens_details": {"cached_tokens": 5}}}])
def test_responses_zero_filled_absence_is_not_measured_zero(monkeypatch, backend, body):
    from core.backends.openai_backend import _normalize_responses_usage
    from types import SimpleNamespace
    normalized = _normalize_responses_usage(body)
    before = json.dumps(normalized, sort_keys=True)
    events = []
    monkeypatch.setattr(measure, "_emit", lambda agent,event,admission,fields: events.append(fields))
    admission = SimpleNamespace(request=SimpleNamespace(backend=backend, phase="work"))
    measure.observe_usage(None, admission, normalized, outcome="settled_complete")
    result = events[0]
    assert result["native_usage_basis"] == "responses_zero_filled"
    read = result["native_usage"]["cache_read"]
    if normalized["prompt_tokens_details"]["cached_tokens"] == 0:
        assert read == {"state": "presence_unknown", "count": None}
        assert result["native_cache_read_count"] is None
        assert result["native_usage"]["uncached_input"]["count"] is None
    else:
        assert read == {"state": "reported", "count": 5}
    assert json.dumps(normalized, sort_keys=True) == before  # settlement input untouched


def test_telemetry_reset_failure_is_nonthrowing_and_clears_scope(monkeypatch):
    actual = measure._REQUEST
    class ResetFault:
        def reset(self, token): raise RuntimeError("synthetic telemetry failure")
        def set(self, value): return actual.set(value)
    token = actual.set((None, None, "work"))
    try:
        monkeypatch.setattr(measure, "_REQUEST", ResetFault())
        measure.end_request(object())
        assert actual.get() is None
    finally:
        actual.reset(token)


def test_telemetry_scope_setup_failure_does_not_refuse_request(monkeypatch):
    class SetFault:
        def set(self, value): raise RuntimeError("synthetic telemetry setup failure")
    monkeypatch.setattr(measure, "_REQUEST", SetFault())
    assert measure.begin_request(None, None, [], None, phase="work") is None
