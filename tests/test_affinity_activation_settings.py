"""Real General Settings save against isolated preferences; no provider calls."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication
import config
from core import persistence
from test_affinity_activation_boundary import PREF, FLAG, load_in_new_process


@pytest.fixture
def tab(tmp_path, monkeypatch):
    from core import secrets
    from core.agent import LuminaAgent
    from core.backends import loader
    from ui.main_window import COLORS
    from ui.settings.general_tab import GeneralTab
    # Save changes many existing global fields; retain every original value.
    for name, value in vars(config).copy().items():
        if name.isupper(): monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "LLM_BACKEND", "llamacpp")
    monkeypatch.setattr(config, FLAG, False)
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    monkeypatch.setattr(secrets, "SECRETS_PATH", str(tmp_path / "credentials.json"))
    import requests
    def refuse(*a, **k): pytest.fail("unexpected network call")
    monkeypatch.setattr(requests.sessions.Session, "request", refuse)
    qapp = QApplication.instance() or QApplication([])
    agent = LuminaAgent(owner=True, channel_id="affinity-settings-test")
    monkeypatch.setattr(loader, "get_llm_backend", lambda: agent.llm)
    result = GeneralTab(agent, COLORS)
    yield result
    result.close()
    result.deleteLater()
    qapp.processEvents()


def test_default_and_selection_do_not_activate(tab):
    assert tab.affinity_enabled_cb.isChecked() is False
    tab.backend_combo.setCurrentText("openrouter")
    tab.backend_combo.setCurrentText("llamacpp")
    assert tab.affinity_enabled_cb.isChecked() is False
    tab.affinity_enabled_cb.setChecked(True)
    assert getattr(config, FLAG) is False
    assert PREF not in persistence.load()


@pytest.mark.parametrize("enabled", [True, False])
def test_successful_owner_save_persists_and_applies_without_restart(tab, tmp_path, enabled):
    tab.affinity_enabled_cb.setChecked(enabled)
    tab._save()
    assert persistence.load()[PREF] is enabled
    assert getattr(config, FLAG) is enabled
    assert load_in_new_process(tmp_path, persistence.load())[0] is enabled
    assert tab.save_btn.text() == "✓ Saved"


@pytest.mark.parametrize("was_enabled", [False, True])
def test_failed_save_keeps_previous_affinity_state(tab, monkeypatch, was_enabled):
    monkeypatch.setattr(config, FLAG, was_enabled)
    persistence.save({PREF: was_enabled})
    tab.affinity_enabled_cb.setChecked(not was_enabled)
    monkeypatch.setattr(persistence, "save", lambda prefs: False)
    tab._save()
    assert getattr(config, FLAG) is was_enabled
    assert persistence.load()[PREF] is was_enabled
    assert tab.save_btn.text() == "⚠ Not Saved"


def test_backend_apply_failure_does_not_undo_saved_choice(tab, monkeypatch):
    from core.backends import loader
    def fail(): raise RuntimeError("synthetic backend failure")
    monkeypatch.setattr(loader, "get_llm_backend", fail)
    tab.affinity_enabled_cb.setChecked(True)
    tab._save()
    assert getattr(config, FLAG) is True
    assert persistence.load()[PREF] is True
    assert tab.save_btn.text() == "⚠ Partial"


def test_nonowner_cannot_change_affinity_even_if_widget_is_manipulated(tab):
    tab.agent.owner = False
    tab.affinity_enabled_cb.setChecked(True)
    tab._save()
    assert getattr(config, FLAG) is False
    assert PREF not in persistence.load()
