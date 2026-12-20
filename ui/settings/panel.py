from PySide6.QtWidgets import QWidget, QVBoxLayout, QTabWidget
from PySide6.QtCore import Signal

from .general_tab import GeneralTab
from .user_profile_tab import UserProfileTab
from .memory_tab import MemoryTab
from .knowledge_tab import KnowledgeTab
from .skills_tab import SkillsTab
from .tools_tab import ToolsTab
from .tts_tab import MultimodalTab
from .communications_tab import CommunicationsTab
from .personas_tab import PersonasTab
from .scheduled_tasks_tab import ScheduledTasksTab
from .about_tab import AboutTab
from .chatgpt_plan_card import ChatGPTPlanCard
from .coming_soon_tab import ComingSoonTab
from .wire_tab import WireTab


# ── Main Settings Panel ────────────────────────────────────────────────────────

class SettingsPanel(QWidget):
    persona_applied = Signal(str, str)  # (agent_name, avatar_path)
    backend_connection_changed = Signal()  # UI-TRUST-01B: relayed from GeneralTab
    # WIRE-WAKE-01 W1 (R2/B3): relayed from CommunicationsTab so MainWindow
    # can start/stop the listener live when the owner flips the control.
    wire_wake_toggle_changed = Signal(bool)
    # WIRE-AUTONOMY-01: relayed from CommunicationsTab (default OFF).
    wire_autonomy_toggle_changed = Signal(bool)
    wire_prime_toggle_changed = Signal(bool)
    wire_view_selected = Signal(bool)
    def __init__(self, agent, colors: dict, parent=None, turn_running=None):
        super().__init__(parent)
        self.agent = agent
        self.colors = colors
        # CHAT-LIFECYCLE-GUARDS-01: the window's "a main turn is running" predicate, handed to the Tools tab.
        self.turn_running = turn_running
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(0)

        tabs = QTabWidget()
        self.tabs = tabs
        tabs.setStyleSheet(f"""
            QTabWidget::pane {{
                background: {self.colors['bg_deep']};
                border: none;
                border-top: 1px solid {self.colors['border']};
            }}
            QTabBar::tab {{
                background: {self.colors['bg_panel']};
                color: {self.colors['text_muted']};
                border: none;
                border-bottom: 2px solid transparent;
                padding: 10px 2px;
                font-size: 11px;
                font-family: 'JetBrains Mono', monospace;
            }}
            QTabBar::tab:selected {{
                color: {self.colors['accent']};
                border-bottom: 2px solid {self.colors['accent']};
                background: {self.colors['bg_deep']};
            }}
            QTabBar::tab:hover {{
                color: {self.colors['text_primary']};
                background: {self.colors['bg_card']};
            }}
        """)

        c = self.colors
        self.general_tab = GeneralTab(self.agent, c)
        self.chatgpt_plan_card = ChatGPTPlanCard(self.agent, c)
        mount = getattr(self.general_tab, "set_plan_card", None)
        if mount is not None:      # test doubles of GeneralTab may not offer the slot
            mount(self.chatgpt_plan_card)
        tabs.addTab(self.general_tab,      "⚙  General")
        tabs.addTab(UserProfileTab(self.agent, c),  "👤  User Profile")
        self.personas_tab = PersonasTab(self.agent, c)
        self.multimodal_tab = MultimodalTab(self.agent, c)
        # Compatibility alias for existing internal/tests code.  The page is
        # promoted in place; there is not a second TTS surface.
        self.tts_tab = self.multimodal_tab
        self.comms_tab = CommunicationsTab(self.agent, c)
        # WIRE-WAKE-01 W1 (R2/B3): the owner's explicit Wire wake-listener
        # control lives in Communications; the runtime start/stop happens in
        # MainWindow (wired through this re-emitted signal).
        self.comms_tab.wire_wake_toggle_changed.connect(
            self.wire_wake_toggle_changed
        )
        self.comms_tab.wire_autonomy_toggle_changed.connect(
            self.wire_autonomy_toggle_changed
        )
        self.comms_tab.wire_prime_toggle_changed.connect(self.wire_prime_toggle_changed)
        tabs.addTab(self.personas_tab,              "🎭  Personas")
        tabs.addTab(self.comms_tab,                 "📡  Communications")
        self.wire_tab = WireTab(self.agent, c)
        tabs.addTab(self.wire_tab,                  "🔗  Wire")
        tabs.addTab(MemoryTab(self.agent, c),       "🧠  Memory")
        tabs.addTab(KnowledgeTab(self.agent, c),    "📚  Knowledge")
        tabs.addTab(SkillsTab(self.agent, c),       "🧩  Skills")
        tabs.addTab(ToolsTab(self.agent, c, turn_running=self.turn_running), "🔧  Tools")
        tabs.addTab(ScheduledTasksTab(self.agent, c), "🗓  Scheduled Tasks")
        tabs.addTab(self.multimodal_tab,            "🖼  Multimodal")
        self.tts_tab.backend_changed.connect(self.personas_tab.refresh_voices)
        self.general_tab.backend_connection_changed.connect(
            self.backend_connection_changed
        )
        tabs.addTab(ComingSoonTab("Oracle", "A performance-oriented, full featured local inference server with integrated dashboard.", c), "🔮  Oracle")
        tabs.addTab(AboutTab(c),                    "✨  About")

        layout.addWidget(tabs)
        self._last_settings_tab = self.general_tab
        tabs.currentChanged.connect(self._page_changed)

    def _page_changed(self, _index: int) -> None:
        is_wire = self.tabs.currentWidget() is self.wire_tab
        if not is_wire:
            self._last_settings_tab = self.tabs.currentWidget()
        self.wire_view_selected.emit(is_wire)

    def show_wire_tab(self) -> None:
        self.tabs.setCurrentWidget(self.wire_tab)

    def show_settings_tab(self) -> None:
        if self.tabs.currentWidget() is self.wire_tab:
            self.tabs.setCurrentWidget(self._last_settings_tab)

    def prepare_close(self) -> bool:
        return self.wire_tab.prepare_close()

    def shutdown(self) -> None:
        self.wire_tab.shutdown()
