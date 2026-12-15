"""Session-only history of command results, without voice text or arguments."""
from collections import deque
from datetime import datetime

from PySide6.QtWidgets import QGroupBox, QLabel, QListWidget, QPushButton, QVBoxLayout

from app.i18n import tr

COMMANDS = frozenset((
    "play", "skip", "stop", "pause", "resume", "volume", "autoplay", "jump", "disconnect", "mute", "deafen",
))
USER_ERRORS = frozenset((
    "not_in_voice", "missing_query", "unsupported_command", "too_fast", "rate_limited", "disabled",
    "no_dj_role", "missing_permission", "ambiguous_user", "target_not_in_voice", "target_not_found", "hierarchy_error",
))


class CommandHistory(QGroupBox):
    def __init__(self):
        super().__init__()
        self.entries = deque(maxlen=20)
        self.generation = 0
        layout = QVBoxLayout(self)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.results = QListWidget()
        self.results.setMinimumHeight(110)
        layout.addWidget(self.results)
        self.clear_button = QPushButton()
        self.clear_button.setObjectName("ghost")
        self.clear_button.clicked.connect(self.clear)
        layout.addWidget(self.clear_button)
        self.retranslate()

    def append_result(self, command, status, code, latency_ms, generation):
        if generation != self.generation:
            return
        command = command if isinstance(command, str) and command in COMMANDS else "other"
        status = status if status in ("success", "busy") else "error"
        code = code if isinstance(code, str) and code in USER_ERRORS else ""
        latency = latency_ms if isinstance(latency_ms, int) and latency_ms >= 0 else None
        self.entries.appendleft((datetime.now().astimezone(), command, status, code, latency))
        self.render()

    def clear(self):
        self.generation += 1
        self.entries.clear()
        self.render()

    def retranslate(self):
        self.setTitle(tr("history_title"))
        self.results.setAccessibleName(tr("history_title"))
        self.clear_button.setText(tr("history_clear"))
        self.render()

    def render(self):
        self.results.clear()
        empty = not self.entries
        self.hint.setText(tr("history_empty" if empty else "history_description"))
        self.results.setVisible(not empty)
        self.clear_button.setEnabled(not empty)
        for when, command, status, code, latency in self.entries:
            result = tr("cmd_executed") if status == "success" else tr("cmd_busy") if status == "busy" else (
                tr(f"err_{code}", default=tr("command_failed")) if code else tr("command_failed")
            )
            parts = [when.strftime("%H:%M:%S"), tr(f"history_command_{command}"), tr(f"history_status_{status}"), result]
            if latency is not None:
                parts.append(tr("history_latency", milliseconds=latency))
            self.results.addItem(" · ".join(parts))
