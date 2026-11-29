"""PULSE-TRANSPORT-COST-GUARD-01 (S1) -- the ledger at the three dispatch
chokepoints, the compiler fence, /pulse authority, the local exemption and
the Agent Backup integration. Synthetic only: fake backends, no network,
no paid inference. No PySide6 needed."""
import inspect
import json
import os
import re
import sqlite3
import threading
import time
import types

import pytest

import config
from core import dispatch_ledger as dl
from core import operator_ingress as oi
from core import pulse_admin
from core.agent import LuminaAgent, TurnCancelled, _provider_chat_or_error
from core.backends.base import BackendStreamTelemetry, provider_http_error

USAGE = {"prompt_tokens": 120, "completion_tokens": 8, "total_tokens": 128,
         "prompt_tokens_details": {"cached_tokens": 100}}


def rows():
    conn = sqlite3.connect(dl.ledger_path())
    try:
        return conn.execute("SELECT state, expo_u, expo_t, lane, mission_key, phase, operation_kind "
                            "FROM dispatch ORDER BY admitted_at, rowid").fetchall()
    finally:
        conn.close()


class FakeLLM:
    name = "openrouter"
    display_name = "OpenRouter"
    base_url = "https://openrouter.ai/api/v1"

    def __init__(self, outcomes=None, on_chat=None):
        self.outcomes = list(outcomes or [{"usage": USAGE}])
        self.calls = 0
        self.on_chat = on_chat

    def configured_model(self):
        return "z-ai/glm-5.3-flash"

    def chat(self, **kwargs):
        self.calls += 1
        if self.on_chat:
            self.on_chat()
        outcome = self.outcomes[min(self.calls - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def extract_response_telemetry(self, response):
        return {"usage": response.get("usage")} if isinstance(response, dict) else {}


def agent_with(llm):
    return types.SimpleNamespace(llm=llm, on_response_token=lambda t: None, ctx=None)


def dispatch(llm, cancel_event=None, tools_used=()):
    kwargs = {"messages": [{"role": "user", "content": "x" * 300}], "tools": [], "max_tokens": 50}
    return _provider_chat_or_error(agent_with(llm), kwargs, cancel_event, set(tools_used))


@pytest.fixture
def tiny_lane(monkeypatch):
    monkeypatch.setattr(config, "PULSE_LANE_UNCACHED_TOKENS_24H", 10, raising=False)


# ── chokepoint A ─────────────────────────────────────────────────────────

def test_a_records_sent_before_transport_and_holds_no_lock_during_it():
    seen = {}

    def inspect_from_another_connection():
        conn = sqlite3.connect(dl.ledger_path(), timeout=0, isolation_level=None)
        seen["state"] = conn.execute("SELECT state FROM dispatch").fetchone()[0]
        conn.execute("BEGIN IMMEDIATE")  # would raise "database is locked" if held
        conn.execute("ROLLBACK")
        conn.close()

    llm = FakeLLM(on_chat=inspect_from_another_connection)
    with dl.attribution(chat_id=7, root_turn_id="root-1"):
        response, err = dispatch(llm)
    assert err is None and seen["state"] == dl.SENT
    state, u, t, lane, mission, phase, kind = rows()[0]
    assert (state, u, t, lane, mission, phase, kind) == (
        dl.SETTLED_COMPLETE, 20 + 8, 120, "openrouter", "chat:7", "work", "foreground_chat")


def test_a_refusal_sends_nothing_and_is_a_visible_error(tiny_lane):
    llm = FakeLLM()
    response, err = dispatch(llm, tools_used={"read_file"})
    assert response is None and llm.calls == 0
    assert err.startswith("[Lumina error: Tool `read_file` completed, but the next request was refused.")
    assert "24-hour uncached-token allowance" in err
    assert rows() == []


def test_a_ledger_unavailable_refuses_billable_dispatch(tmp_path, monkeypatch):
    blocker = tmp_path / "a_file"
    blocker.write_text("x")
    monkeypatch.setattr(dl, "LEDGER_PATH", str(blocker / "ledger" / "dispatch_ledger.db"))
    llm = FakeLLM()
    response, err = dispatch(llm)
    assert llm.calls == 0 and "dispatch ledger is unavailable" in err


def test_a_verified_local_lane_works_with_the_ledger_down(tmp_path, monkeypatch):
    blocker = tmp_path / "a_file"
    blocker.write_text("x")
    monkeypatch.setattr(dl, "LEDGER_PATH", str(blocker / "ledger" / "dispatch_ledger.db"))
    local = FakeLLM()
    local.name, local.base_url = "lmstudio", "http://127.0.0.1:1234/v1"
    assert dispatch(local)[1] is None and local.calls == 1
    remote = FakeLLM()
    remote.name, remote.base_url = "lmstudio", "http://192.168.1.50:1234/v1"
    assert "unavailable" in dispatch(remote)[1] and remote.calls == 0


@pytest.mark.parametrize("url,exempt", [
    ("http://127.0.0.1:1234/v1", True), ("http://[::1]:1234/v1", True),
    ("http://10.0.0.5:1234/v1", False), ("https://api.example.com/v1", False), (None, False)])
def test_local_exemption_needs_a_local_class_and_a_loopback_endpoint(url, exempt):
    assert dl.is_verified_local("local_compute", url) is exempt
    assert dl.is_verified_local("endpoint_defined", url) is False


def test_localhost_counts_only_when_it_resolves_solely_to_loopback(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("127.0.0.1", 0))])
    assert dl.is_verified_local("local_compute", "http://localhost:1234/v1") is True
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("127.0.0.1", 0)),
                                                                (0, 0, 0, "", ("203.0.113.9", 0))])
    assert dl.is_verified_local("local_compute", "http://localhost:1234/v1") is False


def test_a_transport_failure_keeps_its_reservation_and_three_open_the_breaker():
    tls = ConnectionError("OpenRouter not reachable (SSLError: bad record mac)")
    llm = FakeLLM([tls])
    for _ in range(3):
        assert dispatch(llm)[1] is not None
    assert [r[0] for r in rows()] == [dl.TRANSPORT_UNKNOWN] * 3
    assert all(r[1] > 0 for r in rows())
    response, err = dispatch(llm)
    assert llm.calls == 3 and "circuit breaker is open" in err


def test_a_received_402_books_zero_and_a_statusless_error_stays_conservative():
    dispatch(FakeLLM([provider_http_error("OpenRouter error (billing_required, HTTP 402): x", 402)]))
    dispatch(FakeLLM([RuntimeError("Anthropic error: something")]))
    (s1, u1, t1, *_), (s2, u2, t2, *_) = rows()
    assert (s1, u1, t1) == (dl.REJECTED_HTTP, 0, 0)
    assert s2 == dl.REJECTED_HTTP and u2 == t2 > 0


def test_a_cancel_mid_flight_settles_cancelled_unknown_urgently():
    cancel = threading.Event()
    llm = FakeLLM([ConnectionError("reset")], on_chat=cancel.set)
    with pytest.raises(TurnCancelled):
        dispatch(llm, cancel_event=cancel)
    assert rows()[0][0] == dl.CANCELLED_UNKNOWN


def test_estop_never_waits_on_a_locked_ledger():
    holder = {}

    def lock_the_ledger_then_cancel():
        conn = sqlite3.connect(dl.ledger_path(), isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        holder["conn"] = conn
        cancel.set()

    cancel = threading.Event()
    llm = FakeLLM([ConnectionError("reset")], on_chat=lock_the_ledger_then_cancel)
    started = time.monotonic()
    with pytest.raises(TurnCancelled):
        dispatch(llm, cancel_event=cancel)
    assert time.monotonic() - started < 2.0
    holder["conn"].execute("ROLLBACK")
    holder["conn"].close()
    state, u, *_ = rows()[0]
    assert state == dl.SENT and u > 0  # the durable unresolved reservation


# ── attribution ──────────────────────────────────────────────────────────

def test_a_chatless_subagent_inherits_its_parents_mission():
    with dl.attribution(chat_id=3, root_turn_id="parent"):
        with dl.attribution(chat_id=None, channel_id="subagent:1", root_turn_id="child"):
            assert dl.current_attribution().mission_key == "chat:3"
    with dl.attribution(chat_id=None, channel_id="wire:x"):
        assert dl.current_attribution().mission_key == "channel:wire:x"
    assert dl.current_attribution() is None


def test_typed_continues_share_one_mission(monkeypatch):
    monkeypatch.setattr(config, "PULSE_MISSION_UNCACHED_TOKENS", 250, raising=False)
    llm = FakeLLM([{"usage": None}])  # usage missing: the reservation stays
    with dl.attribution(chat_id=9, root_turn_id="turn-1"):
        assert dispatch(llm)[1] is None
    with dl.attribution(chat_id=9, root_turn_id="typed-continue"):
        assert "allowance" in dispatch(llm)[1]
    assert llm.calls == 1


# ── chokepoint B ─────────────────────────────────────────────────────────

class StreamLLM(FakeLLM):
    def __init__(self, chunks=None, fail=None):
        super().__init__()
        self.chunks = chunks if chunks is not None else [
            "hello", BackendStreamTelemetry({"usage": USAGE})]
        self.fail = fail
        self.streams = 0

    def chat_stream(self, **kwargs):
        self.streams += 1
        for chunk in self.chunks:
            yield chunk
        if self.fail:
            raise self.fail


def stream_self(llm):
    return types.SimpleNamespace(
        llm=llm, on_think_start=lambda s: None, on_think_end=lambda: None,
        on_think_token=lambda t: None, on_response_token=lambda t: None,
        ctx=types.SimpleNamespace(add_assistant=lambda c: None), tts=None)


def test_b_records_and_settles_a_final_stream():
    assert LuminaAgent._stream_final(stream_self(StreamLLM()), messages=[], think_step=[0]) == "hello"
    state, u, t, lane, _, phase, _ = rows()[0]
    assert (state, u, t, phase) == (dl.SETTLED_COMPLETE, 28, 120, "final_stream")


def test_b_refusal_never_opens_the_stream(tiny_lane):
    llm = StreamLLM()
    out = LuminaAgent._stream_final(stream_self(llm), messages=[{"role": "user", "content": "x"}],
                                    think_step=[0])
    assert out.startswith("[Lumina error: Pulse cost guard:") and llm.streams == 0


def test_b_mid_stream_transport_failure_is_unknown():
    llm = StreamLLM(chunks=["partial"], fail=ConnectionError("stream reset"))
    out = LuminaAgent._stream_final(stream_self(llm), messages=[], think_step=[0])
    assert out.startswith("[Stream error:") and rows()[0][0] == dl.TRANSPORT_UNKNOWN


def test_b_cancel_during_the_stream_settles_cancelled_unknown():
    cancel = threading.Event()

    class CancellingStream(StreamLLM):
        def chat_stream(self, **kwargs):
            yield "a"
            cancel.set()
            yield "b"

    with pytest.raises(TurnCancelled):
        LuminaAgent._stream_final(stream_self(CancellingStream()), messages=[], think_step=[0],
                                  cancel_event=cancel)
    assert rows()[0][0] == dl.CANCELLED_UNKNOWN


# ── chokepoint C and the compiler fence ─────────────────────────────────

def remote_lmstudio(chat):
    from core.backends.lmstudio import LMStudioBackend
    backend = LMStudioBackend()
    backend.base_url = "https://gpu.example.com/v1"  # remote: billable
    backend.chat = chat
    return backend


def test_c_utility_transport_failure_is_recorded_and_classified():
    def boom(**kwargs):
        raise ConnectionError("not reachable")
    backend = remote_lmstudio(boom)
    assert backend.complete_utility("summarize") is None
    assert backend.last_utility_failure_class == "transport"
    state, *_rest = rows()[0]
    assert state == dl.TRANSPORT_UNKNOWN and rows()[0][6] == "utility"


def test_c_utility_refusal_sends_nothing(tiny_lane):
    calls = []
    backend = remote_lmstudio(lambda **k: calls.append(k) or {"choices": []})
    assert backend.complete_utility("summarize") is None
    assert calls == [] and backend.last_utility_failure_class == "refused"


def test_compiler_never_resends_after_a_transport_failure(tmp_path, monkeypatch):
    import core.continuity_compiler as cc
    import tools.memory as memory
    import tools.palace as palace
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "lumina.db"))
    memory.init_chat_db()
    palace.init_palace_db()
    chat_id = memory.create_chat("c")
    memory.save_chat_message(chat_id, "user", "please do X")

    class TransportFailing:
        last_utility_failure_class = None
        calls = 0

        def complete_utility_content_only(self, prompt, prefill="", max_tokens=500, temperature=0.3):
            self.calls += 1
            assert dl.current_attribution().mission_key == f"chat:{chat_id}"
            self.last_utility_failure_class = "transport"
            return None

    backend = TransportFailing()
    record = cc.compile_continuity_checkpoint(chat_id, backend, ephemeral_history=[])
    assert backend.calls == 1 and "transport" in (record.failure_reason or "")


# ── /pulse authority (desktop + authenticated Telegram only) ─────────────

def test_pulse_control_admits_desktop_and_relayed_owner_telegram_only():
    assert oi.may_control_pulse(oi.local_text_submission()) is True
    assert oi.may_control_pulse(oi.telegram_relayed_text("tg-9")) is True
    assert oi.may_control_pulse(oi.local_runtime_action("image_approval")) is False
    assert oi.may_control_pulse(oi.local_suspension_control("resume")) is False
    assert oi.may_control_pulse(types.SimpleNamespace(kind=oi.IngressKind.LOCAL_TEXT_SUBMISSION,
                                                      _mint=object())) is False
    assert oi.may_control_pulse(None) is False
    # the general operator-command rule is unchanged
    assert oi.may_dispatch_operator_command(oi.telegram_relayed_text("tg-9")) is False


def test_relay_route_reaches_only_pulse_never_the_general_dispatch():
    """R4: structural pin on ui/main_window.py's routing."""
    source = open(os.path.join(os.path.dirname(__file__), "..", "ui", "main_window.py")).read()
    on_user = source[source.index("    def _on_user_message("):]
    on_user = on_user[:on_user.index("\n    def ", 10)]
    pulse_branch = re.search(r'if command\.name == "pulse" and may_control_pulse\(ingress\):\n'
                             r'\s+self\._command_pulse\(command\.argument, ingress=ingress\)\n\s+return',
                             on_user)
    assert pulse_branch, "the /pulse route must be exactly the may_control_pulse branch"
    assert on_user.count("may_control_pulse(") == 1
    assert "_dispatch_operator_command(command, ingress=ingress)" in on_user
    dispatch_src = source[source.index("    def _dispatch_operator_command("):]
    dispatch_src = dispatch_src[:dispatch_src.index("\n    def ", 10)]
    assert "if not may_dispatch_operator_command(ingress):" in dispatch_src
    code_lines = [l for l in dispatch_src.splitlines() if l.strip() and not l.strip().startswith("#")]
    assert not [l for l in code_lines if "pulse" in l]
    from core.operator_commands import KNOWN_COMMANDS
    assert "pulse" not in KNOWN_COMMANDS


@pytest.mark.parametrize("text", ["/btw hi", " /stop", "/context reforge", "/STATUS", "/suspension",
                                  "/compact", "/pulsex reset openrouter", "/ pulse"])
def test_no_other_relayed_command_shape_reaches_pulse(text):
    from core.operator_commands import parse_operator_command
    command = parse_operator_command(text)
    assert command is not None and command.name != "pulse"


def test_pulse_admin_reset_renew_resolve_and_status():
    tls = ConnectionError("x")
    llm = FakeLLM([tls])
    with dl.attribution(chat_id=5):
        for _ in range(3):
            dispatch(llm)
    status = pulse_admin.run("", ingress_kind="local_text_submission", mission_key="chat:5")
    assert "breaker OPEN: openrouter" in status and "not a dollar ceiling" in status
    assert "3 unknown outcome(s)" in status
    reply = pulse_admin.run("reset openrouter", ingress_kind="telegram_relayed_text",
                            ingress_event_id="tg-1")
    assert "reset" in reply and "nothing was resent" in reply
    assert [r[0] for r in rows()] == [dl.TRANSPORT_UNKNOWN] * 3
    assert "2 allotments" in pulse_admin.run("renew", ingress_kind="local_text_submission",
                                             mission_key="chat:5")
    conn = sqlite3.connect(dl.ledger_path())
    receipt = conn.execute("SELECT receipt_id FROM dispatch LIMIT 1").fetchone()[0]
    conn.close()
    assert "uncharged" in pulse_admin.run(f"resolve {receipt} uncharged",
                                          ingress_kind="local_text_submission")
    assert pulse_admin.run("bogus", ingress_kind="local_text_submission") == pulse_admin.USAGE


# ── backend seams ────────────────────────────────────────────────────────

def test_received_http_errors_carry_their_status():
    from core.backends.lmstudio import LMStudioBackend
    import requests

    class Resp:
        status_code = 402
        text = '{"error": {"message": "insufficient credits"}}'

        def raise_for_status(self):
            raise requests.exceptions.HTTPError("402")

    backend = LMStudioBackend()
    backend.base_url = "https://gpu.example.com/v1"
    backend.get_model = lambda: "test-model"  # no /models discovery
    import core.backends.lmstudio as lm
    original = lm.requests.post
    lm.requests.post = lambda *a, **k: Resp()
    try:
        with pytest.raises(RuntimeError) as info:
            backend.chat(messages=[{"role": "user", "content": "x"}])
    finally:
        lm.requests.post = original
    assert type(info.value) is RuntimeError and info.value.http_status == 402


def test_local_inference_posts_never_follow_redirects(monkeypatch):
    from core.backends.lmstudio import LMStudioBackend
    import core.backends.lmstudio as lm
    seen = {}

    class Redirect:
        status_code = 307
        text = ""

        def raise_for_status(self):
            pass

    def fake_post(url, **kwargs):
        seen.update(kwargs)
        return Redirect()

    monkeypatch.setattr(lm.requests, "post", fake_post)
    local = LMStudioBackend()
    local.base_url = "http://127.0.0.1:1234/v1"
    local.get_model = lambda: "test-model"  # no /models discovery
    with pytest.raises(RuntimeError, match="never followed"):
        local.chat(messages=[{"role": "user", "content": "x"}])
    assert seen["allow_redirects"] is False
    from core.backends.openrouter import OpenRouterBackend
    assert "allow_redirects" not in __import__("core.backends.base", fromlist=["x"]).local_post_options(
        OpenRouterBackend())


def test_openai_and_anthropic_reserve_for_their_temperature_repost():
    from core.backends.openai_backend import OpenAIBackend
    from core.backends.anthropic_backend import AnthropicBackend
    assert OpenAIBackend.MAX_INTERNAL_EXTRA_DISPATCHES == 1
    assert AnthropicBackend.MAX_INTERNAL_EXTRA_DISPATCHES == 1


def test_ledger_and_idempotency_cache_are_different_files():
    """R6: never conflated."""
    from core import idempotency
    assert os.path.basename(os.path.dirname(dl.ledger_path())) == "ledger"
    assert os.path.normpath(idempotency.LEDGER_PATH) != os.path.normpath(dl.ledger_path())


# ── Agent Backup integration ─────────────────────────────────────────────

def test_the_ledger_is_captured_verified_and_placed(tmp_path):
    import test_agent_backup as tab
    import core.agent_backup as ab
    import core.agent_backup_inventory as inv
    from core import agent_backup_restore as abr
    data_dir, base_dir = tab._make_env(tmp_path)
    ledger = dl.DispatchLedger(os.path.join(data_dir, "ledger", "dispatch_ledger.db"))
    adm = ledger.admit(dl.DispatchRequest("openrouter", "openrouter", "m", "api_metered", False,
                                          "foreground_chat", "work", 10, 5), dl.Attribution("chat:1"),
                       dl.limits_from_config())
    ledger.mark_sent(adm)
    ledger.settle(adm, dl.TRANSPORT_UNKNOWN)
    ledger.close()
    dest = str(tmp_path / "backup.zip")
    manifest = tab._build(data_dir, base_dir, dest)
    members = {m["archive_path"]: m for m in manifest["members"]}
    assert members["state/databases/pulse_dispatch.db"]["logical_id"] == "state.databases.pulse_dispatch_db"
    assert ab.verify_agent_backup(dest)["valid"] is True
    report = inv.inventory(data_dir)
    assert not [e for e in report.entries if e.cls in (inv.UNDECLARED, inv.UNSAFE)]
    captured = {e.relpath: e for e in report.entries if e.cls == inv.CAPTURED}
    assert captured["ledger/dispatch_ledger.db"].logical_id == "state.databases.pulse_dispatch_db"
    assert abr._placement("state/databases/pulse_dispatch.db", "ab" * 16) == (
        "data", "ledger/dispatch_ledger.db", "sqlite")


def test_a_pre_ledger_archive_still_verifies(tmp_path):
    import test_agent_backup as tab
    import core.agent_backup as ab
    data_dir, base_dir = tab._make_env(tmp_path)
    dest = str(tmp_path / "backup.zip")
    manifest = tab._build(data_dir, base_dir, dest)
    assert "state/databases/pulse_dispatch.db" not in {m["archive_path"] for m in manifest["members"]}
    assert ab.verify_agent_backup(dest)["valid"] is True


def test_verifier_rejects_a_non_ledger_database_in_the_ledger_role(tmp_path):
    import core.agent_backup as ab
    path = tmp_path / "x.db"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    conn.commit()
    data = conn.serialize()
    conn.close()
    ok, reason = ab._verify_sqlite_payload(data, role="pulse_dispatch_ledger")
    assert ok is False and "dispatch ledger" in reason


# ── Pulse limits in a Verified backup's preferences ─────────────────────────

@pytest.mark.parametrize("key,value,kept", [
    ("pulse_mission_uncached_tokens", 10_000_000, True),       # stricter limit survives
    ("pulse_lane_total_input_tokens_24h", "unlimited", True),  # the owner's explicit choice
    ("pulse_mission_total_input_tokens", 0, True),
    ("pulse_breaker_transport_failures", 5, True),
    ("pulse_breaker_transport_failures", "unlimited", False),  # the breaker cannot be disabled
    ("pulse_breaker_transport_failures", 0, False),
    ("pulse_lane_uncached_tokens_24h", True, False),
    ("pulse_lane_uncached_tokens_24h", -1, False),
    ("pulse_mission_uncached_tokens", "lots", False),
])
def test_pulse_limits_are_settings_not_secrets_in_a_backup(key, value, kept):
    import json
    from core import agent_backup_export as ex
    data, counts = ex._scrub_preferences_counts(json.dumps({key: value}).encode())
    assert (key in json.loads(data)) is kept
    assert counts["unclassified"] == (0 if kept else 1)
