"""Offscreen widget + actual LuminaWindow staging-handler companion, no agent boot."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QPushButton

from comms.wire_prime_intake import PrimeIntakeStore
from ui.main_window import COLORS, LuminaWindow
from ui.wire_prime_panel import WirePrimePanel
from test_wire_prime_intake_01 import canonical_event

pytestmark = pytest.mark.lumina_qt


def saved(tmp_path, n=1):
    store = PrimeIntakeStore(tmp_path / "soul.db")
    payload = {"version": 1, "summary": "Review requested by Tech", "requested_action":
               '<a href="https://example.invalid/">Read the compiler evidence</a>',
               "evidence_refs": ["/tmp/compiler-output.json"], "task_ref": None}
    items = [store.enqueue(tmp_path, canonical_event(mid=i + 1, aid=f"a-{i}"), payload)
             for i in range(n)]
    return store, items


def test_panel_renders_plain_data_and_emits_ids_only(tmp_path):
    store, items = saved(tmp_path)
    panel = WirePrimePanel(store, COLORS)
    panel.refresh()
    panel.resize(1050, 330)
    panel.toggle.click()
    panel.show()
    QApplication.processEvents()
    assert "1 Wire request" in panel.summary.text()
    assert all(label.textFormat() == Qt.TextFormat.PlainText for label in panel.findChildren(QLabel))
    assert any("no tool work executed" in label.text()
               for label in panel.findChildren(QLabel))
    assert '<a href=' in panel.findChild(QPlainTextEdit).toPlainText()
    staged, dismissed = [], []
    panel.stage_requested.connect(staged.append)
    panel.dismiss_requested.connect(dismissed.append)
    for button in panel.findChildren(QPushButton):
        if button.text() == "Attach for Prime review": button.click()
        if button.text() == "Dismiss from intake": button.click()
    assert staged == dismissed == [items[0]["intake_id"]]
    assert store.snapshot()[1] == 1, "the widget itself does no writes"
    if os.environ.get("WIRE_PRIME_SHOT"):
        assert panel.grab().save(os.environ["WIRE_PRIME_SHOT"])
    panel.close()
    panel.deleteLater()


def test_actual_staging_handler_preserves_busy_turn_and_owner_draft(tmp_path):
    store, items = saved(tmp_path)
    previews, notes = [], []
    worker = object()
    draft = "My existing MPC question"
    fake = SimpleNamespace(_wire_prime_store=store, _pending_text_attachments=[], worker=worker,
                           chat_widget=SimpleNamespace(show_attachment_preview=previews.append,
                           add_operator_message=notes.append, input=SimpleNamespace(text=draft)))
    LuminaWindow._stage_wire_prime_review(fake, items[0]["intake_id"])
    LuminaWindow._stage_wire_prime_review(fake, items[0]["intake_id"])
    assert len(fake._pending_text_attachments) == len(previews) == 1
    assert fake.worker is worker and fake.chat_widget.input.text == draft
    assert '"owner": false' in fake._pending_text_attachments[0][1]
    assert "no turn was started" in notes[-1]


def test_page_bound_is_visible_and_dismissal_reveals_retained_items(tmp_path):
    store, items = saved(tmp_path, n=51)
    panel = WirePrimePanel(store, COLORS)
    panel.refresh()
    labels = [l.text() for l in panel.findChildren(QLabel)]
    assert any("1 more retained" in s for s in labels)
    assert store.snapshot(limit=200)[1] == 51
    store.dismiss(items[0]["intake_id"])
    panel.refresh()
    assert "50 Wire request" in panel.summary.text()
    panel.deleteLater()


def test_unavailable_store_keeps_existing_cards_visible(tmp_path):
    store, items = saved(tmp_path)
    panel = WirePrimePanel(store, COLORS)
    panel.refresh()
    count = panel.rows.count()
    def locked(**kwargs): raise OSError("locked")
    store.snapshot = locked
    panel.refresh()
    assert "unavailable" in panel.summary.text() and panel.rows.count() == count
    panel.deleteLater()


def test_owner_and_peer_cards_keep_roles_and_staging_preserves_draft(tmp_path):
    store, _ = saved(tmp_path)
    source = canonical_event(mid=20, aid='owner-event')
    source['message'].update(owner=True, authority='owner', sender='bino', transport_actor='bino')
    payload = dict(version=1, summary='Owner task', requested_action='Review the assigned task',
                   evidence_refs=[], task_ref='owner-task')
    item = store.enqueue(tmp_path, source, payload)
    panel = WirePrimePanel(store, COLORS)
    panel.refresh()
    panel.resize(1050, 520)
    panel.toggle.click()
    panel.show()
    QApplication.processEvents()
    labels = [label.text() for label in panel.findChildren(QLabel)]
    assert any('owner-role / owner=true' in text for text in labels)
    assert any('peer / owner=false' in text for text in labels)
    previews, notes = [], []
    worker = object()
    fake = SimpleNamespace(_wire_prime_store=store, _pending_text_attachments=[], worker=worker,
                           chat_widget=SimpleNamespace(show_attachment_preview=previews.append,
                           add_operator_message=notes.append, input=SimpleNamespace(text='Keep my draft')))
    LuminaWindow._stage_wire_prime_review(fake, item['intake_id'])
    assert fake.worker is worker and fake.chat_widget.input.text == 'Keep my draft'
    assert '"owner": true' in fake._pending_text_attachments[0][1]
    assert 'model-authored' in fake._pending_text_attachments[0][1]
    if os.environ.get('WIRE_PRIME_OWNER_SHOT'):
        panel.detail.verticalScrollBar().setValue(panel.detail.verticalScrollBar().maximum())
        QApplication.processEvents()
        assert panel.grab().save(os.environ['WIRE_PRIME_OWNER_SHOT'])
    panel.close()
    panel.deleteLater()
