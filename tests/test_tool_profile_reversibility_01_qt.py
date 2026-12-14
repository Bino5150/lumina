"""TOOL-PROFILE-REVERSIBILITY-01 (GitHub issue #11, reported by @0utside1n),
Settings -> persistence half.

Defect (confirmed at 1082a7a): ``ToolsTab._on_profile_selected()`` applied the
profile and then ``_save_state()`` persisted ``registry.get_disabled()`` -- the
EFFECTIVE disabled set, profile complement included -- as prefs
``disabled_tools``.  ``apply_tool_profile()`` (TOOL-PROFILE-REFRESH-01) reads that
same key back as the owner's EXPLICIT restrictions and unions it into every later
application.  So every tool a narrow profile excluded became a permanent owner
restriction, and a broader profile could never restore it.

These tests drive the real handlers (the real profile combo signal, the real
per-tool checkboxes, the real Enable All / Disable All buttons) against a real
``core.persistence`` file, then reload prefs and build fresh registries / agents.

Contract pinned here:

* ``disabled_tools`` holds only what the owner explicitly decided: an unchecked box
  or Disable All.  It is never written from the live registry's effective state.
* Selecting a profile changes the live registry only.  Profile exclusions are
  recomputed on every application, so a broader profile restores them.
* An explicit disable always survives a profile change; a profile never grants
  anything (OWNER_ONLY_TOOLS and non-owner default-deny are enforced elsewhere).
* A profile chosen in Settings is a live capability selection, not persisted state:
  after a restart the registry starts from the explicit restrictions and the active
  persona's ``tools_profile`` re-derives the rest.
"""
import os
import threading
from types import SimpleNamespace

import pytest

if os.environ.get("LUMINA_REQUIRE_QT") == "1":
    import PySide6  # noqa: F401  (CI: a missing Qt fails this guard, it never skips)
else:
    pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytestmark = pytest.mark.lumina_qt

import core.persistence as persistence
import core.tool_profiles as tool_profiles
from core.tool_profiles import (
    OWNER_ONLY_TOOLS, apply_tool_profile, fname_from_name, resolve_enabled_set, save_profile,
)
from tools.registry import ToolRegistry

TOOLS = ("get_time", "read_file", "git_status", "save_memory", "web_search",
         "run_command", "create_project")
ALL = set(TOOLS)
MIDDLE = {"get_time", "read_file", "git_status"}
TIGHT = {"get_time"}


def _register(registry, name):
    registry.register(name, lambda: "probe", "probe", {"type": "object", "properties": {}})


class Env:
    def __init__(self, tab, registry):
        self.tab, self.registry = tab, registry

    def select(self, name):
        combo = self.tab.profile_combo
        index = next(i for i in range(combo.count()) if combo.itemText(i).startswith(name + " ("))
        if combo.currentIndex() == index:
            combo.setCurrentIndex(-1)      # make the next change a real signal
        combo.setCurrentIndex(index)

    def box(self, tool):
        table = self.tab.table
        for row in range(table.rowCount()):
            if table.item(row, 0).text() == tool:
                return table.cellWidget(row, 2)
        raise AssertionError(f"no row for {tool}")

    def click(self, text):
        from PySide6.QtWidgets import QPushButton
        button = next(b for b in self.tab.findChildren(QPushButton) if b.text() == text)
        button.click()

    def enabled(self):
        return set(self.registry.list_enabled())

    def prefs(self):
        return persistence.load()

    def explicit(self):
        return list(persistence.load().get("disabled_tools", []) or [])


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """boot(explicit=None, **other_prefs) -> Env.  Mimics a fresh owner start:
    prefs on disk, the registry seeded from the persisted list exactly as
    LuminaAgent.__init__ does, then the Settings tab built on top."""
    from PySide6.QtWidgets import QApplication
    from ui.main_window import COLORS
    from ui.settings.tools_tab import ToolsTab

    QApplication.instance() or QApplication([])
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    profiles = tmp_path / "tool_profiles"
    monkeypatch.setattr(tool_profiles, "PROFILES_DIR", str(profiles))
    for name, enabled in (("All Tools", []), ("Middle", sorted(MIDDLE)), ("Tight", sorted(TIGHT))):
        save_profile(str(profiles / fname_from_name(name)),
                     {"name": name, "description": "synthetic", "enabled": enabled})

    def _boot(explicit=None, **other_prefs):
        prefs = dict(other_prefs)
        if explicit is not None:
            prefs["disabled_tools"] = list(explicit)
        if prefs:
            persistence.save(prefs)
        registry = ToolRegistry()
        for name in TOOLS:
            _register(registry, name)
        if explicit:
            registry.set_disabled(explicit)
        agent = SimpleNamespace(registry=registry, _subagent_depth=0, _background_task_ids=set())
        return Env(ToolsTab(agent, COLORS), registry)

    return _boot


# ---------------------------------------------------------------------------
# The reported failure, through the real Settings handler
# ---------------------------------------------------------------------------

def test_broad_then_narrow_then_broad_restores_the_broad_profile(boot):
    env = boot()
    env.select("All Tools")
    assert env.enabled() == ALL
    env.select("Tight")
    assert env.enabled() == TIGHT
    env.select("All Tools")
    assert env.enabled() == ALL


def test_three_step_chain_each_profile_applies_exactly_its_own_set(boot):
    env = boot()
    env.select("Tight")
    env.select("Middle")
    assert env.enabled() == MIDDLE
    env.select("Tight")
    assert env.enabled() == TIGHT
    env.select("All Tools")
    assert env.enabled() == ALL


def test_profile_only_exclusions_are_never_persisted_as_owner_restrictions(boot):
    env = boot()
    env.select("Tight")
    assert env.explicit() == []
    env.select("Middle")
    assert env.explicit() == []


# ---------------------------------------------------------------------------
# Explicit owner intent survives, and only explicit owner intent is stored
# ---------------------------------------------------------------------------

def test_a_real_click_on_a_checkbox_disables_when_unchecking_and_enables_when_checking(boot):
    """Found while writing these tests: stateChanged delivers an int and, under the
    pinned PySide6, `2 == Qt.Checked` is False, so a checked box was handled as an
    unchecked one and no individual tool could ever be enabled from the table."""
    env = boot()
    box = env.box("web_search")
    box.click()                                    # real click: checked -> unchecked
    assert not box.isChecked()
    assert "web_search" not in env.enabled() and env.explicit() == ["web_search"]
    box.click()                                    # real click: unchecked -> checked
    assert box.isChecked()
    assert "web_search" in env.enabled() and env.explicit() == []


def test_manual_disable_survives_profile_transitions_and_is_the_only_thing_stored(boot):
    env = boot()
    env.select("All Tools")
    env.box("run_command").setChecked(False)
    assert env.explicit() == ["run_command"]

    env.select("Tight")
    env.select("All Tools")

    assert env.enabled() == ALL - {"run_command"}
    assert env.explicit() == ["run_command"]


def test_manual_disable_of_a_profile_member_holds_when_another_profile_lists_it(boot):
    env = boot()
    env.select("Middle")
    env.box("read_file").setChecked(False)
    env.select("Tight")
    env.select("Middle")
    assert env.enabled() == MIDDLE - {"read_file"}
    assert env.explicit() == ["read_file"]


def test_rechecking_a_manual_disable_removes_only_that_restriction(boot):
    env = boot(explicit=["run_command", "web_search"])
    env.box("run_command").setChecked(True)
    assert env.explicit() == ["web_search"]
    env.select("All Tools")
    assert env.enabled() == ALL - {"web_search"}


def test_enabling_a_tool_the_profile_excludes_is_not_a_persistent_grant(boot):
    env = boot()
    env.select("Tight")
    env.box("read_file").setChecked(True)          # owner overrides the profile live
    assert "read_file" in env.enabled()
    assert env.explicit() == []                    # nothing is stored for it

    env.select("Tight")                            # the profile is authoritative again
    assert env.enabled() == TIGHT


def test_explicit_enable_in_settings_never_reaches_a_non_owner_registry(boot):
    env = boot()
    env.select("All Tools")
    env.box("create_project").setChecked(True)     # an OWNER_ONLY tool, enabled for the owner
    assert "create_project" in env.enabled()

    sub = ToolRegistry()
    for name in TOOLS:
        _register(sub, name)
    apply_tool_profile(sub, tools_enabled=["get_time", "create_project"], owner=False)
    assert "create_project" in OWNER_ONLY_TOOLS
    assert set(sub.list_enabled()) == {"get_time"}


# ---------------------------------------------------------------------------
# Bulk controls
# ---------------------------------------------------------------------------

def test_disable_all_is_explicit_intent_and_survives_every_profile(boot):
    env = boot()
    env.click("Disable All")
    assert sorted(env.explicit()) == sorted(TOOLS)
    env.select("All Tools")
    assert env.enabled() == set()


def test_enable_all_clears_explicit_restrictions_and_restores_reversibility(boot):
    env = boot(explicit=["run_command", "web_search"])
    env.click("Enable All")
    assert env.explicit() == []
    assert env.enabled() == ALL
    env.select("Tight")
    env.select("All Tools")
    assert env.enabled() == ALL


def test_bulk_controls_leave_names_of_unregistered_tools_alone(boot):
    env = boot(explicit=["web_search", "tool_from_an_uninstalled_extension"])
    env.click("Enable All")
    assert env.explicit() == ["tool_from_an_uninstalled_extension"]
    env.click("Disable All")
    assert set(env.explicit()) == ALL | {"tool_from_an_uninstalled_extension"}


# ---------------------------------------------------------------------------
# Legacy preferences: conservative, never auto-reconciled
# ---------------------------------------------------------------------------

def test_legacy_mixed_list_is_honored_not_cleared_and_not_rewritten_by_selection(boot):
    """A pre-repair install holds the narrow profile's whole complement plus one
    genuine owner disable in the same list.  Provenance cannot be recovered, so the
    list is kept exactly as stored; selecting a profile neither clears nor edits it."""
    legacy = sorted((ALL - TIGHT) | {"run_command"})
    env = boot(explicit=legacy)
    assert env.enabled() == TIGHT

    env.select("All Tools")

    assert env.explicit() == legacy                  # byte-for-byte unchanged
    assert env.enabled() == TIGHT                    # nothing silently re-enabled


def test_legacy_install_recovers_reversibility_through_an_explicit_enable_all(boot):
    legacy = sorted(ALL - TIGHT)
    env = boot(explicit=legacy)
    env.click("Enable All")                          # the owner's explicit act
    env.select("Tight")
    env.select("All Tools")
    assert env.enabled() == ALL
    assert env.explicit() == []


# ---------------------------------------------------------------------------
# Newly registered tools and removed tools
# ---------------------------------------------------------------------------

def test_a_tool_registered_after_a_narrow_profile_follows_the_next_profile(boot):
    env = boot()
    env.select("Tight")
    _register(env.registry, "brand_new_tool")
    env.tab._load_tools()
    env.select("Tight")
    assert "brand_new_tool" not in env.enabled()     # a narrow profile does not list it
    env.select("All Tools")
    assert "brand_new_tool" in env.enabled()         # "All Tools" is computed live
    assert env.explicit() == []


def test_explicit_restriction_for_a_removed_tool_is_kept_and_returns_with_the_tool(boot):
    env = boot(explicit=["gone_tool"])
    env.select("All Tools")
    assert env.enabled() == ALL                      # unknown name is clamped, harmless
    assert env.explicit() == ["gone_tool"]           # but the owner's decision is kept
    _register(env.registry, "gone_tool")
    env.select("All Tools")
    assert "gone_tool" not in env.enabled()          # still explicitly disabled


# ---------------------------------------------------------------------------
# Preference reload and restart
# ---------------------------------------------------------------------------

def test_reloaded_prefs_hold_only_explicit_restrictions_after_a_full_session(boot):
    env = boot()
    env.select("Tight")
    env.select("Middle")
    env.select("All Tools")
    env.box("save_memory").setChecked(False)
    fresh = persistence.load()
    assert fresh.get("disabled_tools") == ["save_memory"]


# ---------------------------------------------------------------------------
# Unrelated preferences are never overwritten
# ---------------------------------------------------------------------------

def test_prefs_written_after_the_tab_was_built_survive_profile_and_toggle_writes(boot):
    env = boot(backend="llamacpp")
    persistence.update({"backend": "openrouter", "telegram_owner_chat_id": "owner-sentinel"})
    env.select("Tight")
    env.select("All Tools")
    env.box("run_command").setChecked(False)
    env.click("Enable All")
    disk = persistence.load()
    assert disk["backend"] == "openrouter"
    assert disk["telegram_owner_chat_id"] == "owner-sentinel"


def test_a_concurrent_prefs_writer_is_not_overwritten_by_a_tools_write(boot, monkeypatch):
    """Deterministic interleaving: another component writes a key at the exact moment
    this tab is about to publish.  A whole-document publish of an earlier read loses it."""
    env = boot()
    real_save = persistence.save
    seen = {"armed": True}

    def racing_save(prefs):
        if seen["armed"]:
            seen["armed"] = False
            seen["thread"] = threading.Thread(
                target=lambda: persistence.update({"concurrent_owner_setting": "kept"}))
            seen["thread"].start()
            seen["thread"].join(timeout=0.5)
        return real_save(prefs)

    monkeypatch.setattr(persistence, "save", racing_save)
    env.box("run_command").setChecked(False)
    seen["thread"].join(timeout=5)
    monkeypatch.setattr(persistence, "save", real_save)

    disk = persistence.load()
    assert disk["concurrent_owner_setting"] == "kept"
    assert disk["disabled_tools"] == ["run_command"]


# ---------------------------------------------------------------------------
# End to end with a real owner agent and the shipped profiles
# ---------------------------------------------------------------------------

@pytest.fixture
def real(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from core.agent import LuminaAgent
    from ui.main_window import COLORS
    from ui.settings.tools_tab import ToolsTab

    QApplication.instance() or QApplication([])
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    counter = {"n": 0}

    def make(**prefs):
        if prefs:
            persistence.save(prefs)
        counter["n"] += 1
        agent = LuminaAgent(owner=True, channel_id=f"tpr-reversibility-{counter['n']}",
                            backend="llamacpp")
        return agent, Env(ToolsTab(agent, COLORS), agent.registry)

    return make


def _profile_members(agent, name):
    wanted = resolve_enabled_set(name, owner=True, all_tools=agent.registry.all_tool_names())
    return set(wanted) & set(agent.registry.all_tool_names())


def test_real_agent_chat_then_all_tools_restores_every_tool_and_survives_reload(real):
    agent, env = real()
    universe = set(agent.registry.all_tool_names())
    env.select("Chat")
    assert env.enabled() == _profile_members(agent, "Chat")
    env.select("All Tools")
    assert env.enabled() == universe
    assert persistence.load().get("disabled_tools", []) == []

    fresh_agent, _ = real()                          # reload prefs, construct a fresh agent
    assert set(fresh_agent.registry.list_enabled()) == universe


def test_real_agent_explicit_disable_survives_settings_and_persona_changes_and_restart(real):
    agent, env = real()
    env.box("run_command").setChecked(False)
    env.select("Chat")
    env.select("All Tools")
    agent.apply_persona({"name": "narrow", "tools_profile": "Research"})
    agent.apply_persona({"name": "wide", "tools_profile": "All Tools"})
    universe = set(agent.registry.all_tool_names())
    assert set(agent.registry.list_enabled()) == universe - {"run_command"}

    fresh_agent, _ = real()
    assert not fresh_agent.registry.is_enabled("run_command")
    fresh_agent.apply_persona({"name": "wide", "tools_profile": "All Tools"})
    assert set(fresh_agent.registry.list_enabled()) == universe - {"run_command"}


def test_real_agent_persona_profile_replaces_an_earlier_settings_selection(real):
    agent, env = real()
    env.select("Chat")
    agent.apply_persona({"name": "researcher", "tools_profile": "Research"})
    assert set(agent.registry.list_enabled()) == _profile_members(agent, "Research")


def test_settings_profile_selection_is_session_scoped_across_restart(real):
    """DOCUMENTED BEHAVIOR (decision for the owner).  Before this repair a Settings
    selection survived restart only by accident, because its complement was stored
    as if the owner had disabled each tool.  Profile-derived exclusions are now
    recomputed, so after a restart the registry starts from the explicit restrictions
    alone and the persona's tools_profile (or a fresh Settings choice) derives the
    rest.  Durable narrowing belongs in the persona's tools_profile, in the profile
    itself (the tab's Save button), or in explicit disables."""
    agent, env = real()
    universe = set(agent.registry.all_tool_names())
    env.select("Chat")

    fresh_agent, _ = real()
    assert set(fresh_agent.registry.list_enabled()) == universe
    fresh_agent.apply_persona({"name": "chat", "tools_profile": "Chat"})
    assert set(fresh_agent.registry.list_enabled()) == _profile_members(fresh_agent, "Chat")


def test_ci_runs_this_file_as_a_blocking_qt_guard():
    workflow = open(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "tests.yml")).read()
    qt_job = workflow[workflow.index("qt-security-guards:"):]
    assert 'LUMINA_REQUIRE_QT: "1"' in qt_job
    assert "tests/test_tool_profile_reversibility_01_qt.py" in qt_job
