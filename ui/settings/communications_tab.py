from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFileDialog, QLineEdit
from PySide6.QtGui import QIcon
from PySide6.QtCore import Qt, QTimer, Signal

import os, sys
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import config
from core import persistence, wire_seat_gate
from comms.wire_prime_execution import PREF_ENABLED as WIRE_PRIME_PREF

from ._widgets import _sec, _lbl, _te, _le, _btn, make_round_pixmap, _scroll_wrap, ButtonFeedback, safe_error_detail


# ── Tab: Communications ──────────────────────────────────────────────────────
# Config for "who the world talks to" — separate from PersonasTab, which is
# "who you talk to." Anything a non-owner channel can see or say lives here,
# not mixed into the desktop persona switcher. See discord_template.json's
# channel_bound flag (core/personas.py list_personas()) for why the Discord
# identity file never shows up in the Personas tab at all.

class CommunicationsTab(QWidget):
    # WIRE-WAKE-01 W1 (R2/B3): the owner flipped the Wire wake-listener
    # control; MainWindow performs the live start/stop and owns the runtime.
    wire_wake_toggle_changed = Signal(bool)
    wire_autonomy_toggle_changed = Signal(bool)
    wire_prime_toggle_changed = Signal(bool)

    def __init__(self, agent, c: dict, parent=None):
        super().__init__(parent)
        self.agent = agent
        self.c = c
        self._prefs = persistence.load()
        self._wire_autonomy_connection = None
        self._build()

    def _wlbl(self, text: str) -> QLabel:
        """Word-wrapping variant of _lbl() — this tab has longer descriptive
        sentences than the rest of Settings, and _lbl() doesn't wrap by
        default, which was forcing the whole tab wider than the window
        (horizontal scroll) instead of wrapping onto multiple lines."""
        lbl = _lbl(text, self.c)
        lbl.setWordWrap(True)
        return lbl

    def _build(self):
        outer = QWidget()
        outer.setStyleSheet(f"background:{self.c['bg_deep']};")
        layout = QVBoxLayout(outer)
        layout.setContentsMargins(28, 20, 28, 20)
        layout.setSpacing(8)
        c = self.c

        # ── Public-Facing Identity (shared across every non-owner channel) ──
        layout.addWidget(_sec("PUBLIC-FACING IDENTITY", c))
        layout.addWidget(self._wlbl(
            "What Lumina knows about you on Discord (and any future public "
            "channel) — separate from your private bio, which never leaves "
            "the desktop. Empty by default; nothing shown to strangers "
            "until you write something here."
        ))
        self.public_bio = _te(
            self._prefs.get("human_bio_public", ""), c, height=90
        )
        self.public_bio.setPlaceholderText(
            "e.g. \"Built by Bino — also makes music as BINO the Great.\""
        )
        layout.addWidget(self.public_bio)
        self.public_bio.textChanged.connect(self._autosave_public_bio)

        # ── Telegram ──
        layout.addWidget(_sec("TELEGRAM", c))
        layout.addWidget(self._wlbl(
            "Owner-only channel — full toolset, no PIN gate. The chat ID "
            "check below is the entire trust boundary; anyone else who "
            "messages the bot is silently ignored."
        ))

        layout.addWidget(_lbl("Owner Chat ID", c))
        # Same prefs-first/config-fallback the bridge itself uses (see
        # comms/telegram_bridge.py's _owner_chat_id()) — otherwise this field
        # shows blank for anyone who set TELEGRAM_OWNER_CHAT_ID in config.py
        # before this tab existed, even though the bridge is reading it fine.
        _existing_chat_id = self._prefs.get("telegram_owner_chat_id") or config.TELEGRAM_OWNER_CHAT_ID or ""
        self.tg_chat_id = _le(str(_existing_chat_id), c)
        self.tg_chat_id.setPlaceholderText("Your numeric Telegram chat ID")
        layout.addWidget(self.tg_chat_id)

        layout.addWidget(_lbl("Bot Token", c))
        tg_token_row = QHBoxLayout()
        self.tg_token = _le("", c)
        self.tg_token.setEchoMode(QLineEdit.Password)
        self.tg_token.setPlaceholderText(
            "•••• configured" if get_secret_safe("telegram_bot_token") else "Not set"
        )
        tg_token_row.addWidget(self.tg_token, 1)
        self.tg_save_btn = _btn("Save", c)
        self.tg_save_btn.clicked.connect(self._save_telegram)
        tg_token_row.addWidget(self.tg_save_btn)
        layout.addLayout(tg_token_row)
        self.tg_save_status_lbl = self._wlbl("")
        layout.addWidget(self.tg_save_status_lbl)
        self._tg_save_feedback = ButtonFeedback(self.tg_save_btn)

        # ── Telegram remote access: the persistent master switch ──
        # TELEGRAM-MASTER-SWITCH-01: ON/OFF survives restarts; OFF wins over
        # everything (no listening, no sending). The emergency stop turns it
        # OFF; only this switch turns it back ON.
        tg_bridge_row = QHBoxLayout()
        self.tg_bridge_status = _lbl("Remote access: checking...", c)
        tg_bridge_row.addWidget(self.tg_bridge_status)
        tg_bridge_row.addStretch()
        self.tg_bridge_toggle = _btn("Turn on", c, accent=True)
        self.tg_bridge_toggle.clicked.connect(self._toggle_telegram_bridge)
        tg_bridge_row.addWidget(self.tg_bridge_toggle)
        layout.addLayout(tg_bridge_row)
        self._refresh_telegram_bridge_status()
        # TELEGRAM-OWNER-INBOUND-WAKE-01 -- the listener starts, retries and
        # can stop on a fault on its own thread; keep the status line true
        # while Settings is open, not just right after a click.
        self._tg_status_timer = QTimer(self)
        self._tg_status_timer.timeout.connect(self._refresh_telegram_bridge_status)
        self._tg_status_timer.start(2000)

        # ── Wire wake listener (WIRE-WAKE-01 W1, R2/B3) ──
        # DEFAULT OFF: the listener registers a claim-capable session on the
        # AIvengers Wire, so it exists only when the owner turns it on here
        # (persisted; absent == off). Turning it on/off takes effect live;
        # the MainWindow owns the listener runtime via the re-emitted signal.
        wake_row = QHBoxLayout()
        self.wire_wake_status = _lbl("Wire wake listener: off", c)
        wake_row.addWidget(self.wire_wake_status)
        wake_row.addStretch()
        self.wire_wake_toggle = _btn("Turn on", c, accent=True)
        self.wire_wake_toggle.clicked.connect(self._toggle_wire_wake)
        wake_row.addWidget(self.wire_wake_toggle)
        layout.addLayout(wake_row)
        layout.addWidget(self._wlbl(
            "Registers this desktop as a wake-capable session on the local "
            "AIvengers Wire. Wake notes are shown as peer data with no owner "
            "authority, even when they reference an owner-granted task. When "
            "on, Wire notifications appear in the inbox strip above the "
            "status bar; Ack records receipt, Claim takes coordination "
            "custody only. With Prime owner assignments enabled below, a canonical "
            "owner task card can separately start Prime work. Off by default."
        ))
        self._refresh_wire_wake_status()

        prime_row = QHBoxLayout()
        self.wire_prime_status = _lbl('', c)
        prime_row.addWidget(self.wire_prime_status)
        prime_row.addStretch()
        self.wire_prime_toggle = _btn('Turn on', c, accent=True)
        self.wire_prime_toggle.clicked.connect(self._toggle_wire_prime)
        prime_row.addWidget(self.wire_prime_toggle)
        layout.addLayout(prime_row)
        layout.addWidget(self._wlbl(
            'Run existing Wire owner assignments addressed to Lumina in GUI Prime, '
            'with her normal tools. Anything using the local owner-role credential, '
            'including another agent, can issue these assignments. Queues behind your current work, preserves your '
            'draft, and reports actual outcomes. Peer requests need a linked owner '
            'assignment; otherwise the intake says Needs Bino. Enabling also turns '
            'on the Wake listener. Works with conversations off, independently of peer-chat pacing. '
            'Turning off prevents further admissions; existing '
            'work stops cooperatively through the normal Stop controls. Off by default.'))
        self._refresh_wire_prime_status()

        # ── Wire autonomous conversations (WIRE-AUTONOMY-01) ──
        # DEFAULT OFF, one owner switch. When on: your next normal turn is told
        # how many new Wire messages arrived (a count, never their text), and
        # a direct message, @lumina mention or reply to her gets ONE bounded,
        # no-tools reply posted back to the Wire. Turning it on starts fresh:
        # history never triggers a reply.
        autonomy_row = QHBoxLayout()
        self.wire_autonomy_status = _lbl("Wire conversations: off", c)
        autonomy_row.addWidget(self.wire_autonomy_status)
        autonomy_row.addStretch()
        self.wire_autonomy_toggle = _btn("Turn on", c, accent=True)
        self.wire_autonomy_toggle.clicked.connect(self._toggle_wire_autonomy)
        autonomy_row.addWidget(self.wire_autonomy_toggle)
        layout.addLayout(autonomy_row)
        layout.addWidget(self._wlbl(
            "Lets Lumina converse on the local AIvengers Wire without you "
            "clicking anything. Owner-role and peer provenance is retained; peer text "
            "is untrusted data. Tool-work requests can be forwarded to Prime for review; "
            "forwarding runs no tools. Unanswered messages are kept for up to 24 hours; "
            "replies run with NO tools, only when she is idle and "
            "neither the emergency stop nor a suspension is active, and are "
            "paced by the relay (12/hour, 60/day, 8 per reply chain); Wire has "
            "no spending limit of its own, Pulse admits every request. Switching off "
            "withholds a running reply but does not stop its model call; "
            "only the emergency stop does. Off by default."
        ))
        self._refresh_wire_autonomy_status()

        # ── Discord ──
        layout.addWidget(_sec("DISCORD", c))
        layout.addWidget(self._wlbl(
            "Public channel — restricted tool profile (Discord-Safe), "
            "hardcoded persona file, PIN-gated for anything sensitive. "
            "Tool access is fixed in code regardless of what's edited below."
        ))

        layout.addWidget(_lbl("Bot Token", c))
        dc_token_row = QHBoxLayout()
        self.dc_token = _le("", c)
        self.dc_token.setEchoMode(QLineEdit.Password)
        self.dc_token.setPlaceholderText(
            "•••• configured" if get_secret_safe("discord_bot_token") else "Not set"
        )
        dc_token_row.addWidget(self.dc_token, 1)
        self.dc_save_btn = _btn("Save", c)
        self.dc_save_btn.clicked.connect(self._save_discord_token)
        dc_token_row.addWidget(self.dc_save_btn)
        layout.addLayout(dc_token_row)
        self.dc_token_status_lbl = self._wlbl("")
        layout.addWidget(self.dc_token_status_lbl)
        self._dc_token_feedback = ButtonFeedback(self.dc_save_btn)

        layout.addWidget(_sec("DISCORD BOT IDENTITY", c))
        layout.addWidget(self._wlbl(
            "This is who Lumina is on Discord — name, avatar, and voice are "
            "yours to customize freely. This file is always what loads for "
            "Discord, no matter what it's renamed to. Tool access is not "
            "controlled here — it's a fixed constant in comms/discord_bridge.py, "
            "not read from this identity."
        ))

        discord_persona = self._load_discord_identity()

        id_row = QHBoxLayout()
        id_row.setSpacing(16)

        self.dc_av_btn = QPushButton()
        self.dc_av_btn.setFixedSize(72, 72)
        self.dc_av_btn.setCursor(Qt.PointingHandCursor)
        self._dc_avatar_path = discord_persona.get("avatar", "")
        self._refresh_dc_avatar_btn(discord_persona.get("name", "?"))
        self.dc_av_btn.clicked.connect(self._pick_discord_avatar)
        id_row.addWidget(self.dc_av_btn)

        id_col = QVBoxLayout()
        id_col.setSpacing(6)
        self.dc_name = _le(discord_persona.get("name", ""), c)
        id_col.addWidget(self.dc_name)
        self.dc_tagline = _le(discord_persona.get("tagline", ""), c)
        self.dc_tagline.setPlaceholderText("Short tagline...")
        id_col.addWidget(self.dc_tagline)
        id_row.addLayout(id_col, 1)
        layout.addLayout(id_row)

        layout.addWidget(_lbl("System Prompt", c))
        self.dc_prompt = _te(discord_persona.get("system_prompt", ""), c, height=140)
        layout.addWidget(self.dc_prompt)

        self.dc_identity_save_btn = _btn("Save Discord Identity", c, accent=True)
        self.dc_identity_save_btn.clicked.connect(self._save_discord_identity)
        dc_identity_save_row = QHBoxLayout()
        self.dc_identity_status_lbl = self._wlbl("")
        dc_identity_save_row.addWidget(self.dc_identity_status_lbl, 1)
        dc_identity_save_row.addWidget(self.dc_identity_save_btn)
        layout.addLayout(dc_identity_save_row)
        self._dc_identity_feedback = ButtonFeedback(self.dc_identity_save_btn)

        # ── Email (stub — Epic B not yet built) ──
        layout.addWidget(_sec("EMAIL", c))
        stub = QLabel("Coming in Epic B — dedicated Gmail default, "
                       "outbound sends routed through Telegram for approval.")
        stub.setStyleSheet(f"color:{c['text_dim']};font-size:12px;background:transparent;")
        stub.setWordWrap(True)
        layout.addWidget(stub)

        layout.addStretch()
        self.setLayout(QVBoxLayout())
        self.layout().setContentsMargins(0, 0, 0, 0)
        self.layout().addWidget(_scroll_wrap(outer, self.c))

    # ── Telegram ──
    def _save_telegram(self):
        """Preserves the original unconditional execution order (prefs save,
        then live config mutation, then optional token secret write) exactly
        -- only the truthful-feedback layer is new. persistence.save()'s
        return value used to be discarded outright; now it's read, but every
        step that used to run unconditionally still runs unconditionally."""
        chat_id = self.tg_chat_id.text().strip()
        # PREFS-STALE-WRITE-01: publish only the owned key via a fresh-load
        # transaction — this tab's startup-era snapshot must never republish
        # whole (it used to restore revoked Telegram bindings and revert
        # unrelated settings).
        self._prefs["telegram_owner_chat_id"] = chat_id  # read-cache only
        prefs_ok = persistence.update({"telegram_owner_chat_id": chat_id})
        config.TELEGRAM_OWNER_CHAT_ID = chat_id or None
        token = self.tg_token.text().strip()
        secret_error = None
        if token:
            from core.secrets import set_secret
            try:
                set_secret("telegram_bot_token", token)
                self.tg_token.clear()
                self.tg_token.setPlaceholderText("•••• configured")
            except Exception as e:
                secret_error = e

        if not prefs_ok:
            self._tg_save_feedback.failure("✗ Failed")
            msg = "Chat ID was not saved to disk."
            if secret_error is not None:
                # Never str(secret_error) -- see safe_error_detail()'s
                # docstring; the exception body is untrusted here.
                msg += f" Bot token was also not stored (credential store error: {safe_error_detail(secret_error)})."
            elif token:
                msg += " Bot token was stored, but this may not survive a restart."
            self.tg_save_status_lbl.setText(msg)
            return
        if secret_error is not None:
            self._tg_save_feedback.failure("✗ Failed")
            self.tg_save_status_lbl.setText(
                f"Chat ID saved; bot token was not stored (credential store error: {safe_error_detail(secret_error)})."
            )
            return

        self._tg_save_feedback.success("✓ Saved")
        self.tg_save_status_lbl.setText("")
        # TELEGRAM-OWNER-INBOUND-WAKE-01 -- "configured" is part of the one
        # rule: with the switch ON and no listener yet, try now.
        from comms import telegram_access
        if telegram_access.remote_access_enabled():
            try:
                from comms import telegram_bridge
                running = telegram_bridge.is_running()
            except Exception:
                running = True
            if not running:
                self._start_telegram_listener("config_saved")
            self._refresh_telegram_bridge_status()

    # TELEGRAM-OWNER-INBOUND-WAKE-01 -- the listener's health, as the owner
    # should read it. Faults are shown even after the thread has stopped.
    _LISTENER_STATUS = {
        "listening": "● Listening",
        "starting": "Starting…",
        "retrying": "Starting (no network, retrying)",
        "token_rejected": "Bot token rejected — check it with BotFather",
        "token_malformed": "Bot token looks malformed — paste it again from BotFather",
        "conflict": "Another Lumina is using this bot",
        "lock_held": "Another Lumina is using this bot",
        "not_configured": "Not configured — set the bot token and chat ID above",
        "error": "Stopped after an error — turn it off and on to retry",
    }

    def _refresh_telegram_bridge_status(self):
        from comms import telegram_access
        if telegram_access.remote_access_enabled():
            try:
                from comms import telegram_bridge
                running = telegram_bridge.is_running()
                state = telegram_bridge.health().get("state")
            except Exception:
                running, state = False, None
            listener = self._LISTENER_STATUS.get(state)
            if listener is None or (running and state not in ("listening", "starting", "retrying")):
                listener = "● Listening" if running else "Not listening — turn it off and on to retry"
            self.tg_bridge_status.setText(f"Remote access: ON · {listener}")
            self.tg_bridge_toggle.setText("Turn off")
        else:
            why = (" (turned off by the emergency stop)"
                   if telegram_access.off_reason() == "emergency_stop" else "")
            self.tg_bridge_status.setText(f"Remote access: OFF{why}")
            self.tg_bridge_toggle.setText("Turn on")

    def _start_telegram_listener(self, reason: str):
        """TELEGRAM-OWNER-INBOUND-WAKE-01 (D-A): with the switch ON, the
        listener runs. start_bridge() holds every gate; a refusal (not
        configured, another Lumina, ...) shows up in the status line."""
        try:
            from comms import telegram_bridge
            telegram_bridge.start_bridge(reason=reason)
        except Exception as e:
            print(f"[TELEGRAM] listener start failed: {type(e).__name__}", flush=True)

    def _toggle_telegram_bridge(self):
        """The owner's explicit local switch -- the only way to turn Telegram
        remote access back ON. Turning it ON starts listening now
        (TELEGRAM-OWNER-INBOUND-WAKE-01, D-A); OFF stops it."""
        from comms import telegram_access
        if telegram_access.remote_access_enabled():
            telegram_access.turn_off("owner")
            try:
                from comms.telegram_bridge import is_running, stop_bridge
                if is_running():
                    stop_bridge()
            except Exception as e:
                print(f"[TELEGRAM] stop after switch-off failed: {type(e).__name__}", flush=True)
        elif not telegram_access.turn_on_by_owner():
            self.tg_bridge_status.setText("Remote access: OFF — the setting could not be saved.")
            return
        else:
            self._start_telegram_listener("switch_on")
        self._refresh_telegram_bridge_status()

    # ── Wire wake listener (WIRE-WAKE-01 W1, R2/B3) ──

    def _toggle_wire_wake(self) -> None:
        """The owner's explicit Wire wake-listener switch (default OFF).

        Persists the pref and emits the change; MainWindow performs the live
        start/stop (bounded shutdown, no UI wait on Wire traffic).
        """
        enabled = not bool(self._prefs.get("wire_wake_listener", False))
        if enabled and self._wire_seat_refused(self.wire_wake_status, self.wire_wake_toggle):
            return  # W-B1: nothing persisted, nothing emitted
        persistence.update({"wire_wake_listener": enabled})
        self._prefs = persistence.load()
        self.wire_wake_toggle_changed.emit(enabled)
        self._refresh_wire_wake_status()

    def _toggle_wire_prime(self):
        enabled = not bool(persistence.load().get(WIRE_PRIME_PREF, False))
        if enabled and self._wire_seat_refused(self.wire_prime_status, self.wire_prime_toggle):
            return
        changes = {WIRE_PRIME_PREF: enabled}
        if enabled:
            changes['wire_wake_listener'] = True
        persistence.update(changes)
        self._prefs = persistence.load()
        if enabled:
            self.wire_wake_toggle_changed.emit(True)
        self.wire_prime_toggle_changed.emit(enabled)
        self._refresh_wire_prime_status()
        self._refresh_wire_wake_status()

    def _refresh_wire_prime_status(self):
        enabled = bool(persistence.load().get(WIRE_PRIME_PREF, False))
        self.wire_prime_status.setText('Wire Prime owner assignments: ON' if enabled else 'Wire Prime owner assignments: off')
        self.wire_prime_toggle.setText('Turn off' if enabled else 'Turn on')

    def _toggle_wire_autonomy(self) -> None:
        """The owner's explicit Wire-conversations switch (default OFF).

        Persists the pref and emits the change; MainWindow starts/stops the
        consumer and records the activation watermark on enable.
        """
        enabled = not bool(self._prefs.get("wire_autonomy", False))
        if enabled and self._wire_seat_refused(self.wire_autonomy_status, self.wire_autonomy_toggle):
            return  # W-B1: nothing persisted, nothing emitted
        persistence.update({"wire_autonomy": enabled})
        self._prefs = persistence.load()
        self.wire_autonomy_toggle_changed.emit(enabled)
        self._refresh_wire_autonomy_status()

    @staticmethod
    def _wire_seat_refused(status_label, toggle) -> bool:
        """W-B1: True (and the label shows why) when this data root may not
        use the Wire seat. Turning a Wire feature OFF never asks."""
        verdict = wire_seat_gate.process_seat_verdict()
        if verdict.allowed:
            toggle.setEnabled(True)
            return False
        status_label.setText(wire_seat_gate.describe(verdict))
        toggle.setText("Turn on")
        toggle.setEnabled(False)
        return True

    def refresh_wire_seat(self) -> None:
        """W-B2 (TW2-01): re-read the Wire seat lock, e.g. after the owner
        allowed this restored copy. Display only: nothing is turned on."""
        self._refresh_wire_wake_status()
        self._refresh_wire_autonomy_status()

    def set_wire_autonomy_connection_status(self, status) -> None:
        """GUI-thread display of the consumer's immutable runtime evidence."""
        if status == self._wire_autonomy_connection:
            return
        self._wire_autonomy_connection = status
        self._refresh_wire_autonomy_status()

    def _refresh_wire_autonomy_status(self) -> None:
        self.wire_autonomy_status.setToolTip("")
        if bool(self._prefs.get("wire_autonomy", False)):
            status = self._wire_autonomy_connection
            text = "Wire conversations: ON"
            if status is not None:
                text += f" — connection {status.state}"
                if status.state == "degraded":
                    text += ": check relay deployment / seat credentials (automatic re-check)"
                def when(value):
                    return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds") if value is not None else "none"
                self.wire_autonomy_status.setToolTip(
                    f"{status.detail}\nRejections: {status.rejections}; "
                    f"last rejection: {when(status.last_rejection_at)}; "
                    f"next check: {when(status.next_retry_at)}; recovered: {when(status.recovered_at)}\n"
                    f"Last probe: {when(status.last_probe_at)}; {status.last_probe_error or 'no error'}\n"
                    f"Attention check deferred: {status.check_deferred or 'no'}"
                )
            self.wire_autonomy_status.setText(text)
            self.wire_autonomy_status.setWordWrap(True)
            self.wire_autonomy_toggle.setText("Turn off")
            self.wire_autonomy_toggle.setEnabled(True)
        elif not self._wire_seat_refused(self.wire_autonomy_status, self.wire_autonomy_toggle):
            self.wire_autonomy_status.setText("Wire conversations: off")
            self.wire_autonomy_toggle.setText("Turn on")

    def _refresh_wire_wake_status(self) -> None:
        enabled = bool(self._prefs.get("wire_wake_listener", False))
        if enabled:
            self.wire_wake_status.setText("Wire wake listener: ON")
            self.wire_wake_toggle.setText("Turn off")
            self.wire_wake_toggle.setEnabled(True)
        elif not self._wire_seat_refused(self.wire_wake_status, self.wire_wake_toggle):
            self.wire_wake_status.setText("Wire wake listener: off")
            self.wire_wake_toggle.setText("Turn on")

    # ── Discord: token ──
    def _save_discord_token(self):
        token = self.dc_token.text().strip()
        if not token:
            self._dc_token_feedback.success("No token entered")
            self.dc_token_status_lbl.setText("")
            return
        from core.secrets import set_secret
        try:
            set_secret("discord_bot_token", token)
        except Exception as e:
            self._dc_token_feedback.failure("✗ Failed")
            # Never str(e) -- see safe_error_detail()'s docstring.
            self.dc_token_status_lbl.setText(
                f"Bot token was not stored (credential store error: {safe_error_detail(e)})."
            )
            return
        self.dc_token.clear()
        self.dc_token.setPlaceholderText("•••• configured")
        self._dc_token_feedback.success("✓ Saved")
        self.dc_token_status_lbl.setText("")

    # ── Discord: identity file ──
    def _load_discord_identity(self) -> dict:
        from core.personas import load_persona, DISCORD_TEMPLATE_PATH
        try:
            return load_persona(DISCORD_TEMPLATE_PATH)
        except Exception:
            return {}

    def _refresh_dc_avatar_btn(self, fallback_letter: str):
        c = self.c
        path = self._dc_avatar_path
        if path and not os.path.isabs(path):
            path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), path
            )
        if path and os.path.exists(path):
            pix = make_round_pixmap(path, 72)
            self.dc_av_btn.setIcon(QIcon(pix))
            self.dc_av_btn.setIconSize(pix.size())
            self.dc_av_btn.setText("")
            self.dc_av_btn.setStyleSheet(f"""
                QPushButton{{background:transparent;border:2px solid {c['border_accent']};border-radius:36px;}}
                QPushButton:hover{{border-color:{c['accent']};}}
            """)
        else:
            self.dc_av_btn.setText((fallback_letter or "?")[0].upper())
            self.dc_av_btn.setStyleSheet(f"""
                QPushButton{{background:{c['accent_glow']};border:1px solid {c['border_accent']};
                border-radius:36px;color:{c['accent']};font-size:24px;font-weight:bold;}}
                QPushButton:hover{{background:{c['bg_card']};}}
            """)

    def _pick_discord_avatar(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Discord Bot Avatar", "", "Images (*.png *.jpg *.jpeg *.webp)"
        )
        if path:
            self._dc_avatar_path = path
            self._refresh_dc_avatar_btn(self.dc_name.text())

    def _save_discord_identity(self):
        """Writes ONLY identity fields (name/tagline/avatar/system_prompt) to
        discord_template.json. Deliberately does not touch tools_profile,
        channel_bound, or protected — those are set once and are not meant
        to be editable from this form, and tools_profile in the file is
        inert anyway (comms/discord_bridge.py never reads it — see that
        file's module docstring)."""
        from core.personas import load_persona, save_persona, DISCORD_TEMPLATE_PATH
        try:
            data = load_persona(DISCORD_TEMPLATE_PATH)
        except Exception:
            data = {"tools_profile": "Discord-Safe", "protected": True, "channel_bound": True}

        data["name"] = self.dc_name.text().strip() or data.get("name", "Lumina")
        data["tagline"] = self.dc_tagline.text().strip()
        data["avatar"] = self._dc_avatar_path
        data["system_prompt"] = self.dc_prompt.toPlainText().strip()
        # Preserve everything else in the file untouched — channel_bound,
        # protected, tts_*, description, and the (inert) tools_profile field.
        try:
            save_persona(DISCORD_TEMPLATE_PATH, data)
        except Exception as e:
            self._dc_identity_feedback.failure("✗ Failed")
            self.dc_identity_status_lbl.setText(f"Discord identity was not saved: {e}")
            return
        self._dc_identity_feedback.success("✓ Saved")
        self.dc_identity_status_lbl.setText("")

    # ── Public bio autosave ──
    def _autosave_public_bio(self):
        self._prefs["human_bio_public"] = self.public_bio.toPlainText().strip()  # read-cache only
        persistence.update({"human_bio_public": self._prefs["human_bio_public"]})


def get_secret_safe(key: str):
    """Local import wrapper so this file doesn't need a hard top-level
    dependency on core.secrets just to check "is something configured"."""
    try:
        from core.secrets import get_secret
        return get_secret(key)
    except Exception:
        return None
