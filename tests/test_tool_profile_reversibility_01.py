"""TOOL-PROFILE-REVERSIBILITY-01 (GitHub issue #11, reported by @0utside1n),
Qt-free half: the explicit-restriction store, and the paths that consume it.

Three kinds of tool restriction must never be confused:

1. EXPLICIT OWNER RESTRICTIONS -- prefs ``disabled_tools``.  Persisted.  Written only
   by an explicit owner decision (an unchecked box, Disable All).
2. PROFILE-DERIVED EXCLUSIONS -- the complement of whichever profile was applied.
   Recomputed on every application; never persisted.
3. AUTHORIZATION / SECURITY RESTRICTIONS -- OWNER_ONLY_TOOLS stripping for non-owner
   sessions, non-owner default-deny, fail-closed handling of an unresolved profile,
   PIN gates.  Enforced independently of both of the above.

A profile is a capability-selection convenience and never permission authority: it
can only ever remove tools from what the owner has left enabled.  The Settings -> prefs
path is covered by tests/test_tool_profile_reversibility_01_qt.py.
"""
import json

import pytest

import core.persistence as persistence
import core.tool_profiles as tool_profiles
from core.agent import LuminaAgent
from core.tool_profiles import (
    OWNER_ONLY_TOOLS, apply_tool_profile, fname_from_name, resolve_enabled_set, save_profile,
)
from tools.registry import ToolRegistry


# The explicit-restriction store is addressed through the module so each test fails on
# its own (not as a whole-file import error) against a tree that does not have it.
def owner_disabled_tools():
    return tool_profiles.owner_disabled_tools()


def record_owner_restrictions(**kwargs):
    return tool_profiles.record_owner_restrictions(**kwargs)

TOOLS = ("get_time", "read_file", "git_status", "save_memory", "web_search",
         "run_command", "create_project")
ALL = set(TOOLS)


def _registry(names=TOOLS):
    registry = ToolRegistry()
    for name in names:
        registry.register(name, lambda: "probe", "probe", {"type": "object", "properties": {}})
    return registry


@pytest.fixture
def prefs(tmp_path, monkeypatch):
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    return tmp_path / "prefs.json"


@pytest.fixture
def synthetic_profiles(tmp_path, monkeypatch):
    directory = tmp_path / "tool_profiles"
    monkeypatch.setattr(tool_profiles, "PROFILES_DIR", str(directory))
    for name, enabled in (("All Tools", []), ("Middle", ["get_time", "read_file", "git_status"]),
                          ("Tight", ["get_time"])):
        save_profile(str(directory / fname_from_name(name)),
                     {"name": name, "description": "synthetic", "enabled": enabled})


# ---------------------------------------------------------------------------
# The explicit-restriction store
# ---------------------------------------------------------------------------

def test_the_explicit_restriction_pref_is_the_documented_key():
    assert tool_profiles.OWNER_DISABLED_PREF == "disabled_tools"


def test_owner_disabled_tools_reads_only_string_names(prefs):
    persistence.save({"disabled_tools": ["run_command", 7, None, {"x": 1}, "web_search"]})
    assert owner_disabled_tools() == ["run_command", "web_search"]


def test_owner_disabled_tools_is_empty_for_a_missing_or_malformed_value(prefs):
    assert owner_disabled_tools() == []
    persistence.save({"disabled_tools": "run_command"})
    assert owner_disabled_tools() == []


def test_record_owner_restrictions_adds_and_removes_preserving_everything_else(prefs):
    persistence.save({"disabled_tools": ["a", "b", "c"], "backend": "llamacpp"})
    assert record_owner_restrictions(disable=["d"], enable=["b"]) is True
    assert owner_disabled_tools() == ["a", "c", "d"]
    assert persistence.load()["backend"] == "llamacpp"


def test_record_owner_restrictions_does_not_duplicate_and_orders_new_names_last(prefs):
    persistence.save({"disabled_tools": ["a"]})
    record_owner_restrictions(disable=["a", "b", "b", "c"])
    assert owner_disabled_tools() == ["a", "b", "c"]


def test_record_owner_restrictions_disable_wins_when_a_name_is_in_both(prefs):
    record_owner_restrictions(disable=["a"], enable=["a"])
    assert owner_disabled_tools() == ["a"]


def test_record_owner_restrictions_makes_no_write_when_nothing_changes(prefs, monkeypatch):
    persistence.save({"disabled_tools": ["a"]})
    monkeypatch.setattr(persistence, "update",
                        lambda mapping: pytest.fail("no write expected for a no-op"))
    assert record_owner_restrictions(disable=["a"], enable=["zzz"]) is True
    assert record_owner_restrictions() is True


def test_record_owner_restrictions_keeps_unrecognized_entries_it_does_not_own(prefs):
    persistence.save({"disabled_tools": ["a", 7, {"x": 1}]})
    record_owner_restrictions(disable=["b"], enable=["a"])
    assert json.loads(prefs.read_text())["disabled_tools"] == [7, {"x": 1}, "b"]


def test_record_owner_restrictions_replaces_a_malformed_value_only_when_it_must_write(prefs):
    persistence.save({"disabled_tools": "garbage"})
    record_owner_restrictions(enable=["a"])
    assert json.loads(prefs.read_text())["disabled_tools"] == "garbage"   # nothing to do
    record_owner_restrictions(disable=["a"])
    assert json.loads(prefs.read_text())["disabled_tools"] == ["a"]


# ---------------------------------------------------------------------------
# Profile application: reversible, never writes, never grants
# ---------------------------------------------------------------------------

def test_applying_profiles_never_writes_prefs(prefs, synthetic_profiles):
    persistence.save({"disabled_tools": ["run_command"], "backend": "llamacpp"})
    before = prefs.read_bytes()
    registry = _registry()
    for name in ("Tight", "All Tools", "Middle", "Tight"):
        apply_tool_profile(registry, profile_name=name, owner=True)
    assert prefs.read_bytes() == before


def test_profile_chain_with_an_explicit_disable_is_reversible_and_keeps_the_disable(prefs, synthetic_profiles):
    persistence.save({"disabled_tools": ["run_command"]})
    registry = _registry()
    apply_tool_profile(registry, profile_name="Tight", owner=True)
    assert set(registry.list_enabled()) == {"get_time"}
    apply_tool_profile(registry, profile_name="All Tools", owner=True)
    assert set(registry.list_enabled()) == ALL - {"run_command"}


def test_a_profile_never_enables_what_the_owner_left_disabled(prefs, synthetic_profiles):
    persistence.save({"disabled_tools": ["get_time", "web_search"]})
    registry = _registry()
    apply_tool_profile(registry, profile_name="All Tools", owner=True)
    assert not registry.is_enabled("get_time") and not registry.is_enabled("web_search")


def test_profile_application_ignores_malformed_restriction_entries(prefs, synthetic_profiles):
    persistence.save({"disabled_tools": ["run_command", 7, {"x": 1}, None]})
    registry = _registry()
    apply_tool_profile(registry, profile_name="All Tools", owner=True)     # must not raise
    assert set(registry.list_enabled()) == ALL - {"run_command"}


def test_non_owner_application_strips_owner_only_tools_and_still_honors_explicit_restrictions(prefs):
    persistence.save({"disabled_tools": ["read_file"]})
    registry = _registry()
    apply_tool_profile(registry, tools_enabled=list(TOOLS), owner=False)
    assert "create_project" in OWNER_ONLY_TOOLS
    assert set(registry.list_enabled()) == ALL - OWNER_ONLY_TOOLS - {"read_file"}


def test_non_owner_with_an_unresolved_profile_fails_closed(prefs, synthetic_profiles):
    registry = _registry()
    apply_tool_profile(registry, profile_name="No Such Profile", owner=False)
    assert registry.list_enabled() == []
    registry = _registry()
    apply_tool_profile(registry, profile_name=None, tools_enabled=None, owner=False)
    assert registry.list_enabled() == []


def test_owner_with_an_unresolved_profile_changes_nothing(prefs, synthetic_profiles):
    registry = _registry()
    registry.disable("web_search")
    apply_tool_profile(registry, profile_name="No Such Profile", owner=True)
    assert set(registry.list_enabled()) == ALL - {"web_search"}


def test_a_tool_registered_later_follows_the_next_profile_and_prefs_never_change(prefs, synthetic_profiles):
    persistence.save({"disabled_tools": []})
    registry = _registry()
    apply_tool_profile(registry, profile_name="Tight", owner=True)
    registry.register("brand_new_tool", lambda: "probe", "probe", {"type": "object", "properties": {}})
    apply_tool_profile(registry, profile_name="Tight", owner=True)
    assert "brand_new_tool" not in registry.list_enabled()
    apply_tool_profile(registry, profile_name="All Tools", owner=True)
    assert "brand_new_tool" in registry.list_enabled()
    assert owner_disabled_tools() == []


def test_a_restriction_for_a_removed_tool_neither_lingers_in_effect_nor_is_dropped(prefs, synthetic_profiles):
    persistence.save({"disabled_tools": ["gone_tool"]})
    registry = _registry()
    apply_tool_profile(registry, profile_name="All Tools", owner=True)
    assert "gone_tool" not in registry.get_disabled()
    assert owner_disabled_tools() == ["gone_tool"]
    registry.register("gone_tool", lambda: "probe", "probe", {"type": "object", "properties": {}})
    apply_tool_profile(registry, profile_name="All Tools", owner=True)
    assert not registry.is_enabled("gone_tool")


# ---------------------------------------------------------------------------
# Legacy preferences are never reinterpreted or cleared
# ---------------------------------------------------------------------------

def test_legacy_mixed_list_stays_in_force_through_profile_application(prefs, synthetic_profiles):
    legacy = sorted((ALL - {"get_time"}) | {"run_command"})
    persistence.save({"disabled_tools": legacy})
    registry = _registry()
    apply_tool_profile(registry, profile_name="All Tools", owner=True)
    assert set(registry.list_enabled()) == {"get_time"}
    assert owner_disabled_tools() == legacy


# ---------------------------------------------------------------------------
# Real agent: persona-driven profile changes and headless entry points
# ---------------------------------------------------------------------------

def test_real_agent_persona_profile_changes_are_reversible_and_keep_explicit_restrictions(prefs):
    persistence.save({"disabled_tools": ["run_command"]})
    agent = LuminaAgent(owner=True, channel_id="tpr-rev-persona", backend="llamacpp")
    universe = set(agent.registry.all_tool_names())
    agent.apply_persona({"name": "narrow", "tools_profile": "Chat"})
    assert set(agent.registry.list_enabled()) <= {"get_time"}
    agent.apply_persona({"name": "wide", "tools_profile": "All Tools"})
    assert set(agent.registry.list_enabled()) == universe - {"run_command"}


def test_headless_forced_profile_for_a_non_owner_is_fail_closed_when_unresolved(prefs):
    from core import headless
    channel = "tpr-rev-headless-unresolved"
    try:
        agent = headless.get_headless_agent(channel, owner=False,
                                            force_tools_profile="No Such Profile")
        assert agent.owner is False
        assert agent.registry.list_enabled() == []
    finally:
        headless.reset_headless_agent(channel)


def test_headless_forced_profile_for_a_non_owner_never_exposes_owner_only_tools(prefs):
    from core import headless
    channel = "tpr-rev-headless-owner-only"
    try:
        agent = headless.get_headless_agent(channel, owner=False, force_tools_profile="All Tools")
        assert not (set(agent.registry.list_enabled()) & OWNER_ONLY_TOOLS)
    finally:
        headless.reset_headless_agent(channel)


def test_headless_non_owner_honors_the_owners_explicit_restrictions(prefs):
    from core import headless
    persistence.save({"disabled_tools": ["web_search"]})
    channel = "tpr-rev-headless-explicit"
    try:
        agent = headless.get_headless_agent(channel, owner=False, force_tools_profile="Research")
        assert not agent.registry.is_enabled("web_search")
    finally:
        headless.reset_headless_agent(channel)


# ---------------------------------------------------------------------------
# Structural guard: who may touch the explicit-restriction key
# ---------------------------------------------------------------------------

def test_only_the_reviewed_modules_reference_the_explicit_restriction_key():
    """The persisted list means 'what the owner explicitly restricted'. Writing the
    registry's effective disabled set into it (what the Settings tab used to do) is
    the defect, so a new module touching this key must be a conscious decision:
    core/tool_profiles.py owns it, core/agent.py seeds a fresh owner registry from it,
    core/agent_backup_export.py classifies it for export, core/persistence.py names it
    in a docstring."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    reviewed = {"core/tool_profiles.py", "core/agent.py", "core/agent_backup_export.py",
                "core/persistence.py"}
    found = set()
    for directory in ("core", "ui", "comms", "tools"):
        for path in (root / directory).rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if "disabled_tools" in text:
                found.add(path.relative_to(root).as_posix())
    assert found <= reviewed, f"unreviewed modules reference disabled_tools: {sorted(found - reviewed)}"
    assert "ui/settings/tools_tab.py" not in found, "the Tools tab must record intent only through record_owner_restrictions()"
