"""GUI delivery of Wire requests. No model calls, relay writes or execution."""

import json
import os

from comms.wire_origin import origin_label

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QScrollArea,
    QVBoxLayout, QWidget,
)


class WirePrimePanel(QWidget):
    stage_requested = Signal(str)
    dismiss_requested = Signal(str)
    retry_requested = Signal(str)
    executions_refreshed = Signal(object)

    def __init__(self, store, colors, parent=None):
        super().__init__(parent)
        self.store = store
        self._colors = colors
        self._fingerprint = None
        self.setStyleSheet(
            f"WirePrimePanel {{ background: {colors['bg_panel']}; color: {colors['text_primary']}; }}"
            f"QLabel {{ color: {colors['text_primary']}; }}"
            f"QPlainTextEdit {{ background: {colors['bg_input']}; color: {colors['text_primary']}; "
            f"border: 1px solid {colors['border']}; }}"
            f"QPushButton {{ background: {colors['bg_card']}; color: {colors['text_primary']}; "
            f"border: 1px solid {colors['border']}; padding: 4px; }}"
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 3, 6, 3)
        strip = QHBoxLayout()
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setStyleSheet(f"color: {colors['accent']};")
        strip.addWidget(self.summary, 1)
        self.toggle = QPushButton("Show requests")
        strip.addWidget(self.toggle)
        outer.addLayout(strip)
        self.detail = QScrollArea()
        self.detail.setWidgetResizable(True)
        self.detail.setMaximumHeight(260)
        self.detail.setStyleSheet(f"QScrollArea {{ background: {colors['bg_panel']}; border: none; }}")
        self.detail.setVisible(False)
        host = QWidget()
        host.setObjectName("wirePrimeRows")
        host.setStyleSheet(f"QWidget#wirePrimeRows {{ background: {colors['bg_panel']}; }}")
        self.rows = QVBoxLayout(host)
        self.detail.setWidget(host)
        outer.addWidget(self.detail)
        self.toggle.clicked.connect(self._toggle)
        self.setVisible(False)
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.refresh)
        if not os.environ.get("LUMINA_TESTING"):
            self.refresh()
            self.timer.start()

    def _toggle(self):
        opening = self.detail.isHidden()
        self.detail.setVisible(opening)
        self.toggle.setText("Hide requests" if opening else "Show requests")

    def refresh(self):
        try:
            items, total = self.store.snapshot(limit=50)
            diagnostics = self.store.diagnostics() if hasattr(self.store, 'diagnostics') else {}
            executions = self.store.execution_list() if hasattr(self.store, 'execution_list') else []
            by_task = {(row['relay_root'], row['task_ref']): row for row in executions}
            by_intake = {row['intake_id']: row for row in executions}
        except Exception:
            # Keep already displayed requests; a locked DB must not look empty.
            self.summary.setText("Prime review — intake temporarily unavailable")
            self.setVisible(True)
            self._fingerprint = None
            return
        self.setVisible(total > 0)
        self.executions_refreshed.emit(executions)
        self.summary.setText(f"Prime intake · {total} retained Wire request(s)" if executions or diagnostics
                             else f"Prime review · {total} Wire request(s) awaiting review")
        fingerprint = json.dumps([items, total, diagnostics, executions], sort_keys=True)
        if fingerprint == self._fingerprint:
            return
        self._fingerprint = fingerprint
        while self.rows.count():
            child = self.rows.takeAt(0).widget()
            if child is not None:
                child.deleteLater()
        for item in items:
            source, request = item["source"], item["request"]
            card = QFrame()
            card.setObjectName("wirePrimeCard")
            card.setStyleSheet(
                f"QFrame#wirePrimeCard {{ background: {self._colors['bg_card']}; "
                f"border: 1px solid {self._colors['border']}; }}"
            )
            box = QVBoxLayout(card)
            title = QLabel(f"#{source['channel']} · message {source['id']} · "
                           f"{source['sender']} via {source['transport_actor']} · "
                           f"{origin_label(source)}")
            title.setTextFormat(Qt.TextFormat.PlainText)
            title.setWordWrap(True)
            box.addWidget(title)
            text = QPlainTextEdit()
            text.setReadOnly(True)
            text.setMaximumHeight(130)
            text.setPlainText(request["summary"] + "\n\n" + request["requested_action"]
                              + "\n\nEvidence references (not opened):\n"
                              + "\n".join(request["evidence_refs"]))
            box.addWidget(text)
            execution = by_intake.get(item['intake_id']) or by_task.get((item['relay_root'], request.get('task_ref')))
            diagnostic = diagnostics.get(item['intake_id'])
            status_text = None
            if execution is not None:
                canonical = json.loads(execution['source_json'])
                descriptor = json.loads(execution['descriptor_json'])
                text.setPlainText('Canonical owner task instruction:\n' + canonical['body']
                                  + '\n\nForwarded request data (does not replace the owner task):\n'
                                  + request['summary'] + '\n\n' + request['requested_action']
                                  + '\n\nEvidence references (not opened):\n' + '\n'.join(request['evidence_refs']))
                details = execution['details']
                status_text = ('Task ' + execution['task_ref'] + ': ' + descriptor['title']
                               + '\nPrime execution · ' + execution['phase'] + ' · attempt ' + execution['attempt_id']
                               + '\n' + str(details.get('note') or details.get('delivery_error')
                                              or details.get('artifact') or ''))
                if details.get('full_report'):
                    status_text += '\n' + details['full_report']['report']['summary']
                if execution['phase'] not in {'finished', 'failed', 'interrupted', 'unknown'}:
                    status_text += '\nRetained attempt; never replayed after a restart. A previous-session attempt may need owner reconciliation.'
            elif diagnostic is not None:
                status_text = ('Needs Bino: ' if diagnostic['state'] == 'needs_bino' else 'Unavailable: ') + diagnostic['note']
            status = QLabel(status_text or ("Forwarded for review; no tool work executed. "
                            + ("Wire receipt pending." if item["ack_message_id"] is None
                               else f"Wire receipt #{item['ack_message_id']}.")))
            status.setTextFormat(Qt.TextFormat.PlainText)
            status.setWordWrap(True)
            box.addWidget(status)
            buttons = QHBoxLayout()
            stage = QPushButton("Attach for Prime review")
            stage.setToolTip("Attach peer data to your next message. Does not send "
                             "a turn or authorize tool work.")
            stage.clicked.connect(lambda checked=False, key=item["intake_id"]:
                                  self.stage_requested.emit(key))
            buttons.addWidget(stage)
            if diagnostic is not None and execution is None:
                retry = QPushButton('Retry grant lookup')
                retry.setToolTip('Recheck the existing assignment. Never replays an execution attempt.')
                retry.clicked.connect(lambda checked=False, key=item['intake_id']: self.retry_requested.emit(key))
                buttons.addWidget(retry)
            dismiss = QPushButton("Dismiss from intake")
            dismiss.setToolTip("Dismiss this GUI item only; records no execution outcome on Wire.")
            dismiss.clicked.connect(lambda checked=False, key=item["intake_id"]:
                                    self.dismiss_requested.emit(key))
            buttons.addWidget(dismiss)
            box.addLayout(buttons)
            self.rows.addWidget(card)
        if total > len(items):
            more = QLabel(f"{total - len(items)} more retained; dismiss reviewed items to show more.")
            more.setTextFormat(Qt.TextFormat.PlainText)
            self.rows.addWidget(more)
