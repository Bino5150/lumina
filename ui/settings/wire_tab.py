"""Optional Settings host for Wire's independently packaged human console."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QVBoxLayout, QWidget,
)

from core import persistence, wire_seat_gate
from ._widgets import _btn, _lbl, _le

PREF_CONNECTION = "wire_console"
INSTALL_COMMAND = "python -m pip install -r requirements-wire-console.txt"


def _default_state_dir() -> str:
    override = os.environ.get("AIVENGERS_WIRE_STATE_DIR")
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return override or str(Path(base) / "aivengers-wire")


def _check_seat_gate() -> None:
    verdict = wire_seat_gate.process_seat_verdict()
    if not verdict.allowed:
        raise RuntimeError(wire_seat_gate.describe(verdict))


def _load_console(config: dict[str, str], parent: QWidget) -> QWidget:
    """Explicit local human-seat setup, then mount the shared socket console."""
    from aivengers_wire.client import WireClient
    from aivengers_wire import console_service
    from aivengers_wire.console_service import ClubhouseService, build_identity_routes
    from aivengers_wire.errors import WireError
    from aivengers_wire.protocol import validate_name
    from aivengers_wire.qt_console import CONSOLE_API_VERSION, WireConsoleWidget
    from aivengers_wire.storage import WireStore

    if CONSOLE_API_VERSION != 1:
        raise RuntimeError("Unsupported Wire console API; install the pinned optional dependency.")
    if (getattr(console_service, "HUMAN_SETUP_API_VERSION", None) != 1
            or not callable(getattr(console_service, "configure_human_seat", None))):
        raise RuntimeError("Update the Wire component for human owner setup. " + INSTALL_COMMAND)
    for field in ("seat", "forward_seat", "forward_for"):
        if config[field]:
            validate_name(config[field], field=field)
    routes = build_identity_routes(config["seat"],
                                   forward_seat=config["forward_seat"] or None,
                                   forward_for=config["forward_for"] or None)

    class GuardedClient(WireClient):
        def request(self, payload: dict[str, Any]) -> dict[str, Any]:
            # Re-evaluate before *each* RPC, including channel pagination on a
            # reused client, before WireClient can read a token or open a socket.
            try:
                _check_seat_gate()
            except Exception as exc:
                # A refused retry cannot settle an earlier lost response.
                # Keep Wire's conservative unknown-result classification so
                # its exact pending identity survives until resolved/dismissed.
                raise WireError(str(exc)) from exc
            return super().request(payload)

    class GuardedService(ClubhouseService):
        def _client(self, seat: str) -> WireClient:
            return GuardedClient(self.store, seat=seat, owner_messages=True)

    store = WireStore(Path(config["state_dir"]).expanduser().resolve())
    _check_seat_gate()
    config["seat"] = console_service.configure_human_seat(store, config["seat"])
    routes = build_identity_routes(config["seat"],
                                   forward_seat=config["forward_seat"] or None,
                                   forward_for=config["forward_for"] or None)
    service = GuardedService(store, seat=config["seat"], routes=routes)
    return WireConsoleWidget(service, parent)


class WireTab(QWidget):
    """Human UI only; no agent, model, token, session or listener is attached."""

    def __init__(self, agent=None, colors=None, parent=None):
        super().__init__(parent)
        self.console: QWidget | None = None
        self._closed = False
        layout = QVBoxLayout(self)
        intro_text = ("Connect sets up an owner account for your chosen human name. "
                      "Lumina’s agent connection and automation controls stay in Communications.")
        intro = _lbl(intro_text, colors) if colors else QLabel(intro_text)
        intro.setWordWrap(True)
        layout.addWidget(intro)
        saved = persistence.load().get(PREF_CONNECTION)
        saved = saved if isinstance(saved, dict) else {}
        defaults = {"state_dir": _default_state_dir(), "seat": "human",
                    "forward_seat": "", "forward_for": ""}
        labels = {"state_dir": "Wire state folder", "seat": "Human seat",
                  "forward_seat": "Forwarding gateway (optional)",
                  "forward_for": "Forwarded identity (optional)"}
        self.form_widget = QWidget()
        form = QFormLayout(self.form_widget)
        self.fields: dict[str, QLineEdit] = {}
        for key, default in defaults.items():
            value = saved.get(key, default)
            value = value if isinstance(value, str) else default
            entry = _le(value, colors) if colors else QLineEdit(value)
            entry.setObjectName("wire_console_" + key)
            self.fields[key] = entry
            label = _lbl(labels[key], colors) if colors else QLabel(labels[key])
            form.addRow(label, entry)
        layout.addWidget(self.form_widget)
        buttons = QHBoxLayout()
        self.connect_button = _btn("Connect", colors, accent=True) if colors else QPushButton("Connect")
        self.connect_button.clicked.connect(self.connect_console)
        buttons.addWidget(self.connect_button)
        self.disconnect_button = _btn("Disconnect", colors) if colors else QPushButton("Disconnect")
        self.disconnect_button.setToolTip("Closes this console and clears its in-memory drafts.")
        self.disconnect_button.clicked.connect(self.disconnect_console)
        self.disconnect_button.setEnabled(False)
        self.disconnect_button.hide()
        buttons.addWidget(self.disconnect_button)
        buttons.addStretch()
        layout.addLayout(buttons)
        initial = "Choose your human seat and connect. Opening Settings does not configure a seat."
        self.status = _lbl(initial, colors) if colors else QLabel(initial)
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.host = QVBoxLayout()
        layout.addLayout(self.host, 1)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    def connect_console(self) -> None:
        if self.console is not None or self._closed:
            return
        config = {key: entry.text().strip() for key, entry in self.fields.items()}
        if not config["state_dir"] or not config["seat"]:
            self.status.setText("Choose a Wire state folder and human seat first.")
            return
        try:
            _check_seat_gate()
            console = _load_console(config, self)
        except ModuleNotFoundError as exc:
            if (exc.name or "").startswith("aivengers_wire"):
                self.status.setText("The optional Wire console is not installed. " + INSTALL_COMMAND)
            else:
                self.status.setText(f"Wire console dependency missing: {exc.name}. " + INSTALL_COMMAND)
            return
        except Exception as exc:
            self.status.setText(f"Wire console could not open: {exc}")
            return
        self.console = console
        self.fields["seat"].setText(config["seat"])
        self.host.addWidget(console)
        self.form_widget.hide()
        for entry in self.fields.values():
            entry.setEnabled(False)
        self.connect_button.setEnabled(False)
        self.connect_button.hide()
        self.disconnect_button.setEnabled(True)
        self.disconnect_button.show()
        if persistence.update({PREF_CONNECTION: config}):
            self.status.setText("Console opened. Connection settings saved on this installation.")
        else:
            self.status.setText("Console opened, but connection settings could not be saved.")

    def disconnect_console(self) -> bool:
        console = self.console
        if console is None:
            return True
        # Wire owns the pending-request confirmation. Cancel preserves the
        # exact widget, drafts, retry identity and active connection.
        if not console.close():
            return False
        console.shutdown()
        self.host.removeWidget(console)
        console.deleteLater()
        self.console = None
        self.form_widget.show()
        for entry in self.fields.values():
            entry.setEnabled(True)
        self.connect_button.setEnabled(not self._closed)
        self.connect_button.show()
        self.disconnect_button.setEnabled(False)
        self.disconnect_button.hide()
        self.status.setText("Disconnected. Connect explicitly to open the console again.")
        return True

    def prepare_close(self) -> bool:
        console = self.console
        if console is not None and console.pending is not None:
            return console.close()
        return True

    def shutdown(self) -> None:
        self._closed = True
        if self.console is not None:
            self.console.shutdown()
