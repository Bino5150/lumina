"""PALACE-REFORGE-01 closure A: tool-profile fallback, producer report and hooks.

The derived resident view shows palace: references. They are useful only while
THIS agent can call palace_recall, so:

* readback_available exactly True -> derived view; False or unknown (None, no
  probe, a raising probe) -> the authoritative legacy block, byte-identical;
* the agent's probe reads its own registry's live disabled set at every build
  and never enables anything;
* a profile flip mid-session takes effect at the next build, and returning to
  derived never re-hides an append the legacy block already showed
  (every legacy exit forgets all cached budget variants of that owner/pin view);
* the producer report and the observer hooks carry fixed labels and counts only,
  and a missing or raising observer changes nothing;
* write receipts say "saved, resident from next turn" (context.assembly.v1.0.0
  section 3).
"""
import json
import re
import sys
import types

import pytest

import config
import core
from core import dispatch_ledger
from tools import palace
from tools import palace_view as pv

SENTENCE = ("Project Kestrel status note KX{i:03d}: the build pipeline ran clean today and the "
            "release checklist moved forward with the vendor review scheduled next week. "
            "The legacy importer is not part of this release and stays disabled for now.")
REF = re.compile(r"palace:(?:drawer/\d+(?:…\d+)?|closet/\d+#\d+(?:…\d+)?~[0-9a-f]+)")

REPORT_KEYS = {
    "mode", "render_reason", "estimator", "resident_estimate_count", "cap_chars",
    "capped_closet_count", "capped_closet_state", "original_estimate_count",
    "capped_resident_estimate_count", "original_estimate_state", "comparison_scope",
    "projection_state", "projection_generation",
}


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "palace_closure.db"))
    monkeypatch.setattr(config, "PALACE_RESIDENT_VIEW", True)
    monkeypatch.setattr(palace, "_resident_publisher", None)
    monkeypatch.setattr(palace, "_resident_deferrals", type(palace._resident_deferrals)())
    palace.init_palace_db()
    return config.DB_PATH


def _install_observer(monkeypatch, mod):
    """Stand in for core.palace_measurement however palace.py imports it (the
    package attribute wins once the real module has been imported)."""
    monkeypatch.setitem(sys.modules, "core.palace_measurement", mod)
    monkeypatch.setattr(core, "palace_measurement", mod, raising=False)


@pytest.fixture
def observed(monkeypatch):
    """A stand-in core.palace_measurement that records every hook call."""
    calls = []
    mod = types.ModuleType("core.palace_measurement")
    mod.observe_render = lambda report: calls.append(("render", report))
    mod.observe_publication = lambda event: calls.append(("publication", event))
    mod.observe_readback = lambda **kw: calls.append(("readback", kw))
    _install_observer(monkeypatch, mod)
    return calls


def _seed_oversized(n=70):
    return [palace.palace_store(SENTENCE.format(i=i), "work", "kestrel", 2, ["note"],
                                untrusted=bool(i % 3 == 0)) for i in range(n)]


def _legacy(max_tokens=100000, inject_limit=75):
    return palace.build_context_block(max_tokens=max_tokens, inject_limit=inject_limit,
                                      return_meta=True)


def _resident(readback_available, report=None, max_tokens=100000, inject_limit=75):
    return palace.build_resident_block(max_tokens=max_tokens, inject_limit=inject_limit,
                                       readback_available=readback_available, report=report)


class _Turn:
    def __init__(self, root, attempt=None):
        self.root, self.attempt = root, attempt or root

    def __enter__(self):
        self.token = dispatch_ledger.begin_attribution(chat_id=1, root_turn_id=self.root,
                                                       turn_id=self.attempt)
        return self

    def __exit__(self, *exc):
        dispatch_ledger.end_attribution(self.token)


# ── A. fallback ─────────────────────────────────────────────────────────────

def test_fixture_really_exercises_the_cap(db):
    """Guards the guard: without a capped closet the fallback tests prove nothing."""
    _seed_oversized()
    report = {}
    block, _ = _resident(True, report)
    assert report["capped_closet_count"] >= 1
    assert REF.search(block) and palace.RESIDENT_REF_HINT in block
    assert block != _legacy()[0]


@pytest.mark.parametrize("availability,reason", [(False, "recall_unavailable"), (None, "unknown")])
def test_recall_not_available_gives_exact_legacy_block(db, availability, reason):
    _seed_oversized()
    report = {}
    assert _resident(availability, report) == _legacy()
    block = _resident(availability)[0]
    assert not REF.search(block) and palace.RESIDENT_REF_HINT not in block
    assert report["mode"] == "legacy" and report["render_reason"] == reason
    assert report["projection_state"] == "legacy_no_manifest"
    assert report["projection_generation"] is None


@pytest.mark.parametrize("truthy", [1, "yes", object()])
def test_only_exactly_true_selects_the_derived_view(db, truthy):
    _seed_oversized()
    assert _resident(truthy) == _legacy()


def test_profile_flip_mid_root_never_rehides_what_legacy_showed(db):
    """Derived (append held to the next root) -> recall disabled (legacy shows the
    append) -> recall enabled again in the SAME root: the append stays visible."""
    _seed_oversized()
    with _Turn("root-1"):
        _resident(True)
        palace.palace_store("Fresh fact FLIP77 noted.", "work", "kestrel", 2, ["note"])
        assert "FLIP77" not in _resident(True)[0]          # ordinary insert held (P2-B)
        assert "FLIP77" in _resident(False)[0]             # legacy shows the current DB
        assert "FLIP77" in _resident(True)[0]              # not re-hidden on return
        assert "FLIP77" in _resident(None)[0]


def test_legacy_exit_forgets_every_budget_variant_but_not_other_pins(db):
    _seed_oversized()
    pub = palace._resident_view_publisher()
    _resident(True, max_tokens=100000)
    _resident(True, max_tokens=50000)
    palace.build_resident_block(max_tokens=100000, inject_limit=75, pin_tag="session:9",
                                readback_available=True)
    assert len(pub._views) == 3
    _resident(False, max_tokens=70000)                 # a budget never seen before
    assert list(pub._views) == [("owner", "session:9", 100000, 75)]


def test_budget_change_with_fallback_never_rehides(db):
    """Goblin #761: disabling palace_recall changes the tool budget, so the
    legacy render arrives under a DIFFERENT scope key than the cached derived
    view. Returning to the old budget must not re-hide what legacy showed."""
    _seed_oversized()
    with _Turn("root-1"):
        _resident(True, max_tokens=100000)
        palace.palace_store("Budget fact BUD42 noted.", "work", "kestrel", 2, ["note"])
        assert "BUD42" not in _resident(True, max_tokens=100000)[0]      # held
        assert "BUD42" in _resident(False, max_tokens=99000)[0]          # legacy, other budget
        assert "BUD42" in _resident(True, max_tokens=100000)[0]          # not re-hidden


def test_view_error_exit_also_forgets(db, monkeypatch):
    _seed_oversized()
    with _Turn("root-1"):
        _resident(True)
        palace.palace_store("Error-window fact ERR7 noted.", "work", "kestrel", 2, ["note"])
        assert "ERR7" not in _resident(True)[0]
        real = pv.load_sources

        def boom(*a, **k):
            raise RuntimeError("transient")
        monkeypatch.setattr(pv, "load_sources", boom)
        assert "ERR7" in _resident(True)[0]                               # view_error -> legacy
        monkeypatch.setattr(pv, "load_sources", real)
        assert "ERR7" in _resident(True)[0]


def test_switch_off_report_says_resident_disabled(db, monkeypatch):
    _seed_oversized()
    monkeypatch.setattr(config, "PALACE_RESIDENT_VIEW", False)
    report = {}
    assert _resident(True, report) == _legacy()
    assert report["render_reason"] == "resident_disabled" and report["mode"] == "legacy"


def test_view_error_report(db, monkeypatch):
    _seed_oversized()

    def boom(*a, **k):
        raise RuntimeError("view broke /secret/path")
    monkeypatch.setattr(pv, "load_sources", boom)
    report = {}
    assert _resident(True, report) == _legacy()
    assert report["render_reason"] == "view_error"
    assert "secret" not in json.dumps(report)


# ── A. the context manager and the agent's probe ────────────────────────────

def _cm(probe):
    from core.context import ContextManager
    cm = ContextManager(owner=True)
    if probe is not ...:
        cm.palace_readback_available = probe
    return cm


def _boom():
    raise RuntimeError("probe broke")


@pytest.mark.parametrize("probe,derived", [
    (lambda: True, True), (lambda: False, False), (..., False), (None, False),
    (_boom, False), (lambda: 1, False),
])
def test_context_manager_follows_the_probe(db, probe, derived):
    _seed_oversized()
    cm = _cm(probe)
    prompt = cm._build_system_prompt(tool_budget=0)
    assert (palace.RESIDENT_REF_HINT in prompt) is derived
    assert bool(REF.search(prompt)) is derived
    palace_report = cm._component_measurement.get("palace")
    assert palace_report["mode"] == ("derived" if derived else "legacy")


def test_context_manager_reads_the_probe_at_every_build(db):
    _seed_oversized()
    state = {"on": True}
    cm = _cm(lambda: state["on"])
    assert palace.RESIDENT_REF_HINT in cm._build_system_prompt(tool_budget=0)
    state["on"] = False
    assert palace.RESIDENT_REF_HINT not in cm._build_system_prompt(tool_budget=0)
    state["on"] = True
    assert palace.RESIDENT_REF_HINT in cm._build_system_prompt(tool_budget=0)


def test_guest_context_has_no_palace_report(db):
    from core.context import ContextManager
    _seed_oversized()
    cm = ContextManager(owner=False)
    cm.palace_readback_available = lambda: True
    cm._build_system_prompt(tool_budget=0)
    assert "palace" not in cm._component_measurement


def test_agent_probe_reads_its_own_registry_and_never_enables(db):
    from core.agent import LuminaAgent
    from core.tool_profiles import apply_tool_profile
    _seed_oversized()
    agent = LuminaAgent(owner=True, channel_id="palace-closure-probe", backend="llamacpp")
    assert "palace_recall" in agent.registry.list_tools()
    agent.registry.enable("palace_recall")
    assert agent.ctx.palace_readback_available() is True
    assert palace.RESIDENT_REF_HINT in agent.ctx._build_system_prompt(tool_budget=0)

    apply_tool_profile(agent.registry, tools_enabled=["palace_remember"], owner=True)
    assert agent.ctx.palace_readback_available() is False
    prompt = agent.ctx._build_system_prompt(tool_budget=0)
    assert palace.RESIDENT_REF_HINT not in prompt and not REF.search(prompt)
    assert agent.registry.is_enabled("palace_recall") is False      # never enabled by us

    agent.registry.enable("palace_recall")                           # the owner turns it back on
    assert palace.RESIDENT_REF_HINT in agent.ctx._build_system_prompt(tool_budget=0)


def test_real_profile_flip_changing_tool_budget_never_rehides(db):
    """The agent's own WORK-round call (agent.py: build_messages with
    tool_budget=registry.schema_token_estimate()) across a real profile flip."""
    from core.agent import LuminaAgent
    from core.tool_profiles import apply_tool_profile
    _seed_oversized()
    agent = LuminaAgent(owner=True, channel_id="palace-closure-budget", backend="llamacpp")
    agent.registry.enable("palace_recall")
    enabled = ["palace_recall", "palace_remember", "palace_hall"]
    apply_tool_profile(agent.registry, tools_enabled=enabled, owner=True)

    def system():
        return agent.ctx.build_messages(tool_budget=agent.registry.schema_token_estimate())[0]["content"]
    with _Turn("root-1"):
        assert palace.RESIDENT_REF_HINT in system()
        budget_on = agent.registry.schema_token_estimate()
        palace.palace_store("Profile fact PRF9 noted.", "work", "kestrel", 2, ["note"])
        assert "PRF9" not in system()                                     # held to next root
        apply_tool_profile(agent.registry, tools_enabled=enabled[1:], owner=True)
        assert agent.registry.schema_token_estimate() != budget_on        # the key really moves
        legacy = system()
        assert "PRF9" in legacy and palace.RESIDENT_REF_HINT not in legacy
        apply_tool_profile(agent.registry, tools_enabled=enabled, owner=True)
        back = system()
        assert palace.RESIDENT_REF_HINT in back and "PRF9" in back        # not re-hidden


def test_agent_probe_is_false_when_recall_is_not_registered(db):
    from core.agent import LuminaAgent
    agent = LuminaAgent(owner=True, channel_id="palace-closure-unregistered", backend="llamacpp")
    agent.registry._tools.pop("palace_recall", None)
    assert agent.ctx.palace_readback_available() is False


# ── C. producer report and hooks (content-free, nonthrowing) ────────────────

def test_derived_report_counts(db, observed):
    _seed_oversized()
    report = {}
    block, _ = _resident(True, report)
    assert set(report) == REPORT_KEYS
    assert report["mode"] == "derived" and report["render_reason"] == "selected"
    assert report["estimator"] == "chars4"
    assert report["resident_estimate_count"] == len(block) // 4      # hint included
    assert report["cap_chars"] == pv.CLOSET_CAP_CHARS
    assert report["capped_closet_state"] == report["original_estimate_state"] == "available"
    assert report["comparison_scope"] == "capped_closet_payloads"
    assert report["original_estimate_count"] > report["capped_resident_estimate_count"] > 0
    assert report["projection_state"] == "current"
    assert re.fullmatch(r"[0-9a-f]{32}", report["projection_generation"])
    assert observed[0] == ("render", report) and observed[0][1] is not report


def test_capped_counts_cover_capped_closet_payloads_only(db):
    _seed_oversized()
    for i in range(3):                       # a small, uncapped closet
        palace.palace_store(f"small note {i}", "work", "small-room", 2, ["note"])
    src = pv.load_sources(palace.get_db(), None)
    view = pv.build_view(src, 100000, 75)
    capped = [c for c in src.closets if pv.render_closet(c, src.drawers.get(c["id"], []))[1]["mode"]
              == "indexed_tail"]
    assert len(capped) == view.counts["capped_closets"] == 1
    c = capped[0]
    assert view.counts["capped_original_chars"] == len(c["compressed"])
    assert view.counts["capped_resident_chars"] == len(pv.render_closet(c, src.drawers[c["id"]])[0])


def test_legacy_report_has_no_derived_counts(db):
    _seed_oversized()
    report = {}
    block, _ = _resident(False, report)
    assert set(report) == REPORT_KEYS
    assert report["resident_estimate_count"] == len(block) // 4
    for key in ("capped_closet_count", "original_estimate_count", "capped_resident_estimate_count"):
        assert report[key] is None                                   # unavailable, never a zero
    assert report["capped_closet_state"] == report["original_estimate_state"] == "unavailable"


def test_report_and_events_carry_no_memory_content(db, observed):
    ids = _seed_oversized()
    with _Turn("root-a"):
        _resident(True)
        palace.palace_store("Private fact ZZPRIVATE99.", "work", "kestrel", 2, ["note"])
        block, _ = _resident(True)
    ref = REF.search(block).group(0)
    palace.palace_recall(ref=ref)
    blob = json.dumps([c[1] for c in observed], default=repr)
    for needle in ("Kestrel", "KX0", "ZZPRIVATE99", "kestrel", "work", "palace:", ref):
        assert needle not in blob, needle
    for kind, payload in observed:
        for key, value in payload.items():
            assert value is None or isinstance(value, (str, int, float, bool)), (kind, key)
            if isinstance(value, str):
                assert len(value) <= 64, (kind, key)
    assert {k for k, _ in observed} == {"render", "publication", "readback"}
    assert ids


def test_readback_hook_gets_fixed_status_and_kind_only(db, observed):
    _seed_oversized()
    block, _ = _resident(True)
    ref = REF.search(block).group(0)
    out = palace.palace_recall(ref=ref)
    palace.palace_recall(ref="palace:drawer/999999")
    palace.palace_recall(ref="not a ref")
    reads = [p for k, p in observed if k == "readback"]
    assert len(reads) == 3
    assert all(set(p) == {"status", "kind"} for p in reads)
    assert reads[0]["status"] in ("resolved", "resolved_moved") and reads[0]["kind"]
    assert reads[2]["status"] == "invalid"
    assert "Kestrel" in out


def test_deferred_publication_is_observed_once_per_scope_and_root(db, observed):
    _seed_oversized()
    with _Turn("root-1"):
        _resident(True)
        palace.palace_store("Held fact HF1.", "work", "kestrel", 2, ["note"])
        for _ in range(3):
            _resident(True)
    pubs = [p for k, p in observed if k == "publication"]
    deferred = [p for p in pubs if p.get("kind") == "deferred"]
    assert len(deferred) == 1
    before = len(pubs)
    with _Turn("root-1"):
        _resident(True)                                   # unchanged view: no event
    assert len([p for k, p in observed if k == "publication"]) == before
    with _Turn("root-2"):
        assert "HF1" in _resident(True)[0]
    assert len([p for k, p in observed if k == "publication"]) == before + 1


@pytest.mark.parametrize("failure", ["raise", "missing", "not_callable"])
def test_broken_observer_changes_nothing(db, monkeypatch, failure):
    _seed_oversized()
    expected_block = _resident(True)
    monkeypatch.setattr(palace, "_resident_publisher", None)
    if failure == "raise":
        mod = types.ModuleType("core.palace_measurement")

        def explode(*a, **k):
            raise RuntimeError("observer down")
        mod.observe_render = mod.observe_publication = mod.observe_readback = explode
    elif failure == "missing":
        mod = None                                     # import fails
    else:
        mod = types.ModuleType("core.palace_measurement")
        mod.observe_render = mod.observe_publication = mod.observe_readback = 42
    _install_observer(monkeypatch, mod)
    report = {}
    assert _resident(True, report) == expected_block
    assert report["mode"] == "derived"
    assert _resident(False) == _legacy()
    ref = REF.search(expected_block[0]).group(0)
    assert "Kestrel" in palace.palace_recall(ref=ref)


def test_report_builder_failure_never_breaks_rendering(db, monkeypatch):
    """A failure inside the report builder yields an empty report, never an
    exception or a different block."""
    _seed_oversized()
    expected = _resident(True)
    monkeypatch.setattr(palace, "_resident_publisher", None)
    real_build_view = pv.build_view

    def poisoned_counts(*a, **k):                      # the view is fine; its counts are not
        view = real_build_view(*a, **k)
        view.counts["capped_closets"] = object()
        return view
    monkeypatch.setattr(pv, "build_view", poisoned_counts)
    report = {"stale": 1}
    assert _resident(True, report) == expected
    assert report == {}


# ── section 3 receipt wording ───────────────────────────────────────────────

@pytest.mark.parametrize("layer", [2, 3])
def test_drawer_receipt_matches_what_happens(db, layer):
    """Every clause of the receipt is checked against behavior, per layer."""
    out = palace._palace_remember_tool(content=f"Receipt check note RCPT{layer}.", wing="work",
                                       room=f"receipt-{layer}", layer=layer, tags=["note"])
    assert out.endswith(palace.resident_save_note("drawer", layer))
    assert f"RCPT{layer}" in palace.palace_recall(query=f"RCPT{layer}")        # searchable now
    with _Turn("root-next"):
        resident = f"RCPT{layer}" in _resident(True)[0]
    if layer == 2:
        assert "can join the resident memory block by the next turn" in out and resident
    else:
        assert "never part of the resident memory block" in out and not resident
        assert "can join" not in out


@pytest.mark.parametrize("layer", [2, 3])
def test_hall_receipt_matches_what_happens(db, layer):
    out = palace._palace_hall_tool(content=f"Receipt hall note HRCPT{layer}.", hall="preferences",
                                   layer=layer)
    assert out.endswith(palace.resident_save_note("hall", layer))
    assert "palace_recall search does not cover Hall entries" in out
    assert "searchable now" not in out
    assert f"HRCPT{layer}" not in palace.palace_recall(query=f"HRCPT{layer}")
    with _Turn("root-next"):
        resident = f"HRCPT{layer}" in _resident(True)[0]
    assert resident is (layer == 2)
    assert ("can join" in out) is (layer == 2)


def test_privileged_request_receipt_describes_the_layer_written(db):
    """A requested L0/L1 write lands at L2 (staged for the owner); the receipt
    describes L2, never the requested layer."""
    out = palace._palace_remember_tool(content="Privileged ask PRIV1.", wing="work", room="priv",
                                       layer=0, tags=["note"])
    assert "(L2)" in out and out.endswith(palace.resident_save_note("drawer", 2))
