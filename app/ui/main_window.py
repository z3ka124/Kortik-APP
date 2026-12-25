# c:\Kortik\Kortik-Listener-App\app\ui\main_window.py
"""Glavni prozor Kortik Listener aplikacije (PySide6)."""
from __future__ import annotations

import os
import platform as _platform
import time
from dataclasses import replace
from typing import Any, Dict, Optional

from PySide6.QtCore import QEasingCurve, QObject, QPropertyAnimation, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QProgressBar,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app.auth.device_flow import DeviceFlow
from app.config import AppPaths, Settings, save_settings
from app.core.parser import parse_command
from app.i18n import i18n, tr, SUPPORTED_LANGUAGES
from app.logs import tail_log
from app.net.api import ApiError, ListenerApi
from app.phrases import configure_phrases, recent_phrases, record_phrase
from app.security.storage import SecretStore
from app.ui.async_runner import AsyncRunner
from app.ui.command_history import CommandHistory
from app.ui.liquid_glass import GlassRim, STYLE, enable_desktop_acrylic
from app.updater.manifest import needs_update, validate_manifest
from app.version import APP_NAME, APP_VERSION, PLATFORM, UPDATE_CHANNEL, UPDATE_PUBLIC_KEY_HEX

_LANGUAGE_CHOICES = [
    "auto", "sr", "en", "hr", "bs", "mk", "sl",
    "de", "fr", "es", "it", "pt", "nl", "ru", "tr", "uk", "pl",
    "cs", "sk", "bg", "hu", "ro", "sv", "da", "no", "fi", "el",
    "ar", "hi", "zh", "ja", "ko",
]


class UiSignals(QObject):
    pairing_code = Signal(dict)
    pairing_error = Signal(str)
    pairing_done = Signal(dict)
    auth_ready = Signal(dict)
    session_error = Signal(str)
    heartbeat = Signal(dict)
    command_result = Signal(dict)
    update_info = Signal(object)
    update_ready = Signal(object)
    listener_event = Signal(object)
    listen_level = Signal(int)
    hotkey_pressed = Signal()
    hotkey_released = Signal()
    false_positive_pressed = Signal()


class MainWindow(QMainWindow):
    HEARTBEAT_INTERVAL_MS = 15000

    def __init__(
        self,
        paths: AppPaths,
        settings: Settings,
        api: ListenerApi,
        store: SecretStore,
        flow: DeviceFlow,
        runner: AsyncRunner,
        logger: Any,
    ):
        super().__init__()
        self.paths = paths
        self.settings = settings
        self.api = api
        self.store = store
        self.flow = flow
        self.runner = runner
        self.logger = logger

        # Inicijalizacija i18n
        i18n.set_language(getattr(self.settings, "language", "sr") or "sr")
        i18n.language_changed.connect(self._retranslate_ui)

        self.access_token: Optional[str] = None
        self.token_expires_at: float = 0.0
        self.last_heartbeat: Dict[str, Any] = {}
        self.pending_update: Optional[Dict[str, Any]] = None
        self.listener_service: Any = None
        self._hotkey: Any = None
        self._false_positive_hotkey: Any = None
        self._restore_listening_pending = False

        self.signals = UiSignals()
        self._wire_signals()
        configure_phrases(self.paths.logs)

        self.setObjectName("listenerWindow")
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        screen = self.screen()
        available = screen.availableGeometry() if screen else None
        self.resize(min(940, available.width() - 24) if available else 940,
                    min(660, available.height() - 64) if available else 660)
        self.stack = QStackedWidget()
        self.stack.setObjectName("listenerStack")
        self.stack.addWidget(self._build_connect_page())
        dashboard = self._build_dashboard_page()
        self.dashboard_scroll = QScrollArea()
        self.dashboard_scroll.setObjectName("listenerScroll")
        self.dashboard_scroll.setWidgetResizable(True)
        self.dashboard_scroll.setWidget(dashboard)
        self.dashboard_scroll.viewport().setObjectName("listenerViewport")
        self.dashboard_scroll.viewport().setAutoFillBackground(False)
        dashboard.setAutoFillBackground(False)
        self.stack.addWidget(self.dashboard_scroll)
        self.setCentralWidget(self.stack)
        acrylic = enable_desktop_acrylic(self)
        self.setProperty("acrylic", acrylic)
        self.setStyleSheet(STYLE)
        if acrylic:
            self.glass_rim = GlassRim(self)

        self.heartbeat_timer = QTimer(self)
        self.heartbeat_timer.setInterval(self.HEARTBEAT_INTERVAL_MS)
        self.heartbeat_timer.timeout.connect(self._heartbeat_tick)

        self._restore_session()
        self._check_updates()

    def _wire_signals(self) -> None:
        self.signals.pairing_code.connect(self._on_pairing_code)
        self.signals.pairing_error.connect(self._on_pairing_error)
        self.signals.pairing_done.connect(self._on_pairing_done)
        self.signals.auth_ready.connect(self._on_auth_ready)
        self.signals.session_error.connect(self._on_session_error)
        self.signals.heartbeat.connect(self._on_heartbeat)
        self.signals.command_result.connect(self._on_command_result)
        self.signals.update_info.connect(self._on_update_info)
        self.signals.update_ready.connect(self._on_update_ready)
        self.signals.listener_event.connect(self._on_listener_event)
        self.signals.listen_level.connect(self._on_listen_level)
        self.signals.hotkey_pressed.connect(self._on_hotkey_pressed)
        self.signals.hotkey_released.connect(self._on_hotkey_released)
        self.signals.false_positive_pressed.connect(self._on_false_positive_pressed)

    @staticmethod
    def _set_status(label: QLabel, text: str, kind: str = "") -> None:
        label.setText(text)
        label.setObjectName(kind)
        label.style().unpolish(label)
        label.style().polish(label)

    # ── Sesija ──────────────────────────────────────────────────────────────
    def _restore_session(self) -> None:
        creds = self.store.load() or {}
        if creds.get("device_secret") and creds.get("refresh_token"):
            self.stack.setCurrentWidget(self.dashboard_scroll)
            self._set_status(self.conn_status, tr("session_restoring"), "warn")
            self.runner.submit(self._task_refresh_session())
        else:
            self.stack.setCurrentWidget(self.connect_page)
            default_name = self.settings.device_name or os.environ.get("COMPUTERNAME", "Windows PC")
            self.device_name_edit.setText(default_name)

    async def _task_refresh_session(self) -> None:
        try:
            await self._ensure_token(force=True)
            self.signals.auth_ready.emit(self.store.load() or {})
            await self._heartbeat_once()
        except ApiError as e:
            if e.status in (401, 403):
                self.signals.session_error.emit("Sesija je istekla — upari uređaj ponovo.")
            else:
                self.signals.session_error.emit(e.message)
        except Exception as e:
            self.signals.session_error.emit(f"Neočekivana greška: {e}")

    async def _ensure_token(self, force: bool = False) -> str:
        if not force and self.access_token and time.time() < self.token_expires_at - 30:
            return self.access_token

        creds = self.store.load() or {}
        if not creds.get("refresh_token") or not creds.get("device_id"):
            raise ApiError(401, "no_session", "Nema sačuvane sesije.")

        data = await self.flow.refresh(creds["device_id"], creds["refresh_token"])
        self.access_token = str(data.get("access_token") or "")
        self.token_expires_at = time.time() + int(data.get("expires_in") or 900)
        if not self.access_token:
            raise ApiError(500, "no_token", "Server nije vratio pristupni token.")
        return self.access_token

    # ── Heartbeat ───────────────────────────────────────────────────────────
    def _heartbeat_tick(self) -> None:
        if self.stack.currentWidget() is not self.dashboard_scroll:
            return
        self.runner.submit(self._heartbeat_once())

    async def _heartbeat_once(self) -> None:
        try:
            token = await self._ensure_token()
            data = await self.api.heartbeat(
                token,
                app_version=APP_VERSION,
                listening=bool(getattr(self, "listen_check", None) and self.listen_check.isChecked()),
                device_name=self.settings.device_name,
            )
            self.last_heartbeat = data
            self.signals.heartbeat.emit(data)
        except ApiError as e:
            if e.status == 401:
                try:
                    token = await self._ensure_token(force=True)
                    data = await self.api.heartbeat(token, app_version=APP_VERSION)
                    self.signals.heartbeat.emit(data)
                    return
                except Exception:
                    pass
            self.signals.session_error.emit(e.message)
        except Exception as e:
            self.signals.session_error.emit(f"Heartbeat greška: {e}")

    # ── Komande ─────────────────────────────────────────────────────────────
    def _send_command(self) -> None:
        text = self.command_edit.text().strip()
        if not text:
            return
        parsed = parse_command(text)
        if parsed is None:
            command, query = "play", text
        else:
            command, query = parsed
        self.command_edit.clear()
        self._set_status(self.command_status, f"Šaljem: {command} {query}".strip(), "warn")
        self.runner.submit(self._task_command(command, query))

    async def _task_command(self, command: str, query: str) -> None:
        start = time.perf_counter()
        generation = self.command_history.generation
        try:
            token = await self._ensure_token()
            secret = (self.store.load() or {}).get("device_secret") or ""
            result = await self.api.send_command(token, secret, command, query)
        except ApiError as e:
            result = {"status": e.code, "message": e.message, "http_status": e.status}
        except Exception as e:
            result = {"status": "error", "message": str(e), "http_status": 0}
        self.signals.command_result.emit({
            **result, "_history_command": command, "_history_generation": generation,
            "_latency_ms": round((time.perf_counter() - start) * 1000),
        })

    # ── Prijava buga ────────────────────────────────────────────────────────
    def _report_bug(self) -> None:
        message, ok = QInputDialog.getMultiLineText(
            self,
            tr("report_bug_title"),
            tr("report_bug_prompt"),
            "",
        )
        if not ok:
            return
        message = (message or "").strip()
        os_info = ""
        try:
            os_info = f"{_platform.system()} {_platform.release()}"
        except Exception:
            os_info = ""
        log_tail = ""
        try:
            log_tail = tail_log(self.paths.logs, lines=40)
        except Exception:
            log_tail = ""
        self._set_status(self.command_status, tr("report_sending"), "warn")
        self.runner.submit(
            self._task_report_bug(
                message,
                recent_phrases() if self.settings.diagnostic_phrases_enabled else [],
                os_info,
                log_tail,
            )
        )

    async def _task_report_bug(self, message: str, phrases: list, os_info: str, log_tail: str) -> None:
        try:
            token = await self._ensure_token()
            if not token:
                self.signals.command_result.emit({"status": "not_logged_in", "message": tr("report_not_logged_in")})
                return
            secret = (self.store.load() or {}).get("device_secret") or ""
            result = await self.api.report_bug(
                token,
                secret,
                message=message,
                phrases=phrases,
                app_version=APP_VERSION,
                platform=PLATFORM,
                language=getattr(self.settings, "language", "") or "sr",
                os_info=os_info,
                log_tail=log_tail,
            )
            self.signals.command_result.emit(result)
        except ApiError as e:
            self.signals.command_result.emit({"status": e.code, "message": e.message, "http_status": e.status})
        except Exception as e:
            self.signals.command_result.emit({"status": "error", "message": str(e), "http_status": 0})

    # ── Update ──────────────────────────────────────────────────────────────
    def _check_updates(self) -> None:
        self.runner.submit(self._task_check_updates())

    async def _task_check_updates(self) -> None:
        try:
            manifest = await self.api.check_update(UPDATE_CHANNEL)
        except Exception:
            self.signals.update_info.emit(None)
            return
        self.signals.update_info.emit(manifest)

    # ── Connect page ────────────────────────────────────────────────────────
    def _build_connect_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("listenerPairing")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(18, 18, 18, 18)
        panel = QWidget()
        panel.setObjectName("glassPanel")
        panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        panel.setMaximumWidth(570)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(25, 22, 25, 22)
        panel_layout.setSpacing(11)
        layout.addStretch()
        layout.addWidget(panel)
        layout.addStretch()

        self.conn_title = QLabel(APP_NAME)
        self.conn_title.setObjectName("title")
        self.conn_subtitle = QLabel(tr("pairing_intro"))
        self.conn_subtitle.setWordWrap(True)
        self.conn_subtitle.setObjectName("subtitle")
        panel_layout.addWidget(self.conn_title)
        panel_layout.addWidget(self.conn_subtitle)

        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.device_name_label = QLabel(tr("device_name_label"))
        self.device_name_edit = QLineEdit()
        self.device_name_edit.setPlaceholderText(tr("device_name_placeholder"))
        form.addRow(self.device_name_label, self.device_name_edit)
        panel_layout.addLayout(form)

        self.pair_btn = QPushButton(tr("pair_device_btn"))
        self.pair_btn.clicked.connect(self._start_pairing)
        panel_layout.addWidget(self.pair_btn)

        self.connect_box = QGroupBox(tr("pairing_box_title"))
        box_layout = QVBoxLayout(self.connect_box)
        self.code_label = QLabel("——————")
        self.code_label.setObjectName("code")
        self.code_label.setAlignment(Qt.AlignCenter)
        self.code_label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        box_layout.addWidget(self.code_label)
        self.code_hint = QLabel(tr("pairing_hint"))
        self.code_hint.setObjectName("subtitle")
        self.code_hint.setWordWrap(True)
        box_layout.addWidget(self.code_hint)
        self.open_dash_btn = QPushButton(tr("open_dashboard_btn"))
        self.open_dash_btn.setObjectName("ghost")
        self.open_dash_btn.setEnabled(False)
        self.open_dash_btn.clicked.connect(self._open_verification_uri)
        box_layout.addWidget(self.open_dash_btn)
        self.copy_code_btn = QPushButton(tr("pairing_copy"))
        self.copy_code_btn.setObjectName("ghost")
        self.copy_code_btn.setEnabled(False)
        self.copy_code_btn.clicked.connect(self._copy_pairing_code)
        box_layout.addWidget(self.copy_code_btn)
        panel_layout.addWidget(self.connect_box)

        self.conn_status = QLabel("")
        self.conn_status.setWordWrap(True)
        panel_layout.addWidget(self.conn_status)

        self._verification_uri = ""
        self._pairing_code = ""
        self.connect_page = page
        return page

    # ── Pairing ─────────────────────────────────────────────────────────────
    def _start_pairing(self) -> None:
        name = self.device_name_edit.text().strip() or os.environ.get("COMPUTERNAME", "Windows PC")
        self.settings.device_name = name
        save_settings(self.paths, self.settings)
        self.pair_btn.setEnabled(False)
        self._set_status(self.conn_status, tr("pairing_starting"), "warn")
        self.runner.submit(self._task_pair(name))

    async def _task_pair(self, name: str) -> None:
        try:
            session = await self.flow.start(name, APP_VERSION)
            self.signals.pairing_code.emit(
                {
                    "user_code": session.user_code,
                    "verification_uri": session.verification_uri,
                    "expires_in": session.expires_in,
                }
            )
            data = await self.flow.wait_for_token(
                on_tick=lambda seconds: self.signals.pairing_code.emit({"seconds_left": seconds}),
            )
            self.signals.pairing_done.emit(data)
        except ApiError as e:
            self.logger.info("Pairing failed with HTTP %s (%s)", e.status, e.code)
            invalid = e.status in (404, 409, 410) or e.code in ("invalid_code", "expired_token", "pairing_timeout")
            key = "pairing_expired" if e.code == "pairing_timeout" else "pairing_invalid" if invalid else "pairing_unavailable"
            self.signals.pairing_error.emit(tr(key))
        except Exception:
            self.logger.exception("Pairing failed")
            self.signals.pairing_error.emit(tr("pairing_unavailable"))

    def _on_pairing_code(self, data: dict) -> None:
        if "user_code" in data:
            self._pairing_code = str(data.get("user_code") or "")
            self.code_label.setText(" ".join(self._pairing_code))
            self.code_hint.setText(tr("pairing_ready_hint"))
            candidate = QUrl(str(data.get("verification_uri") or ""))
            self._verification_uri = candidate.toString() if candidate.scheme() == "https" and candidate.host() else ""
            self.open_dash_btn.setEnabled(bool(self._verification_uri))
            self.copy_code_btn.setEnabled(bool(self._pairing_code))
        seconds = data.get("seconds_left", data.get("expires_in", 0))
        if seconds <= 0:
            self._clear_pairing_code()
            self.code_label.setText("——————")
            self._set_status(self.conn_status, tr("pairing_expired"), "warn")
            return
        minutes, seconds = divmod(seconds, 60)
        self._set_status(
            self.conn_status,
            tr("pairing_countdown", time=f"{minutes}:{seconds:02d}"),
            "warn",
        )

    def _copy_pairing_code(self) -> None:
        if self._pairing_code:
            QApplication.clipboard().setText(self._pairing_code)
            self.copy_code_btn.setText(tr("pairing_copied"))

    def _clear_pairing_code(self) -> None:
        self._pairing_code = ""
        self._verification_uri = ""
        self.open_dash_btn.setEnabled(False)
        self.copy_code_btn.setEnabled(False)
        self.copy_code_btn.setText(tr("pairing_copy"))
        self.code_hint.setText(tr("pairing_hint"))

    def _open_verification_uri(self) -> None:
        if self._verification_uri:
            QDesktopServices.openUrl(QUrl(self._verification_uri))

    def _on_pairing_done(self, data: dict) -> None:
        self.pair_btn.setEnabled(True)
        self._clear_pairing_code()
        self.code_label.setText("✅")
        self._set_status(self.conn_status, tr("pairing_success"), "ok")
        self.signals.auth_ready.emit(data)

    def _on_pairing_error(self, message: str) -> None:
        self.pair_btn.setEnabled(True)
        self._clear_pairing_code()
        self.code_label.setText("——————")
        self._set_status(self.conn_status, message, "err")

    def _on_auth_ready(self, data: dict) -> None:
        self.stack.setCurrentWidget(self.dashboard_scroll)
        self.heartbeat_timer.start()
        self.user_label.setText(tr("connected_device", device=self.settings.device_name or APP_NAME))
        self.runner.submit(self._heartbeat_once())

        # Vrati prethodno stanje slusanja (bez modalnih dijaloga — ne blokira start).
        self._restore_listening_pending = bool(getattr(self.settings, "listening", False))

    def _on_session_error(self, message: str) -> None:
        self.pair_btn.setEnabled(True)
        if self.stack.currentWidget() is self.dashboard_scroll:
            self._set_status(self.voice_label, message, "err")
        else:
            self._set_status(self.conn_status, message, "err")

    # ── Dashboard ───────────────────────────────────────────────────────────
    def _build_dashboard_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("listenerDashboard")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(22, 22, 22, 22)
        layout.setSpacing(14)

        header_panel = QWidget()
        header_panel.setObjectName("glassPanel")
        header_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        header_layout = QVBoxLayout(header_panel)
        header_layout.setContentsMargins(18, 15, 18, 15)
        header = QHBoxLayout()
        title = QLabel(APP_NAME)
        title.setObjectName("title")
        version = QLabel(f"v{APP_VERSION} · {UPDATE_CHANNEL}")
        version.setObjectName("pill")
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(version)
        self.report_btn = QPushButton(tr("report_bug_btn"))
        self.report_btn.setObjectName("ghost")
        self.report_btn.setToolTip(tr("report_bug_title"))
        self.report_btn.clicked.connect(self._report_bug)
        header_layout.addLayout(header)

        self.user_label = QLabel(tr("session_restoring"))
        self.user_label.setObjectName("subtitle")
        identity_row = QHBoxLayout()
        self.user_label.setWordWrap(True)
        identity_row.addWidget(self.user_label, 1)
        view_switch = QHBoxLayout()
        view_switch.setSpacing(4)
        views = QButtonGroup(self)
        self.basic_toggle = QPushButton(tr("view_basic"))
        self.advanced_toggle = QPushButton(tr("view_advanced"))
        for index, button in enumerate((self.basic_toggle, self.advanced_toggle)):
            button.setObjectName("glassSegment")
            button.setCheckable(True)
            views.addButton(button, index)
            view_switch.addWidget(button)
        views.idClicked.connect(lambda index: self._set_view_mode(index == 1))
        identity_row.addLayout(view_switch)
        header_layout.addLayout(identity_row)
        layout.addWidget(header_panel)

        self.advanced_tools = QWidget()
        advanced_tools_layout = QVBoxLayout(self.advanced_tools)
        advanced_tools_layout.setContentsMargins(0, 0, 0, 0)
        advanced_tools_layout.setSpacing(12)
        self.status_box = QGroupBox(tr("status_box_title"))
        status_layout = QVBoxLayout(self.status_box)
        self.bot_label = QLabel(tr("bot_offline"))
        self.vc_label = QLabel(tr("vc_not_in"))
        self.busy_label = QLabel(tr("busy_free"))
        self.plugin_label = QLabel(tr("plugin_unknown"))
        self.voice_label = QLabel(tr("listening_stopped"))
        for widget in (self.bot_label, self.vc_label, self.busy_label, self.plugin_label):
            status_layout.addWidget(widget)
        advanced_tools_layout.addWidget(self.status_box)
        self.activation_hint = QLabel(tr("activation_hint"))
        self.activation_hint.setObjectName("sectionTitle")
        self.activation_hint.setWordWrap(True)
        advanced_tools_layout.addWidget(self.activation_hint)

        listen_panel = QWidget()
        listen_panel.setObjectName("glassPanel")
        listen_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        listen_layout = QVBoxLayout(listen_panel)
        listen_layout.setContentsMargins(16, 12, 16, 12)
        self.voice_label.setWordWrap(True)
        listen_layout.addWidget(self.voice_label)
        listen_row = QHBoxLayout()
        self.listen_check = QCheckBox(tr("listen_wake_checkbox"))
        self.listen_check.setChecked(False)
        self.listen_check.stateChanged.connect(self._on_listen_toggle)
        self.listen_btn = QPushButton(tr("listen_btn_start"))
        self.listen_btn.setObjectName("ghost")
        self.listen_btn.clicked.connect(self._toggle_listen_button)
        # The start/stop button and checkbox share the existing listening state.
        listen_row.addWidget(self.listen_check)
        listen_row.addWidget(self.listen_btn)
        self.listen_level = QProgressBar()
        self.listen_level.setRange(0, 100)
        self.listen_level.setValue(0)
        self.level_animation = QPropertyAnimation(self.listen_level, b"value", self)
        self.level_animation.setDuration(140)
        self.level_animation.setEasingCurve(QEasingCurve.OutCubic)
        self.listen_level.setTextVisible(False)
        self.listen_level.setFixedHeight(8)
        self.listen_level.setFixedWidth(120)
        self.listen_level.setToolTip(tr("listen_mic_level_tooltip"))
        listen_row.addWidget(self.listen_level)
        listen_row.addStretch(1)
        listen_layout.addLayout(listen_row)

        self.cmd_box = QGroupBox(tr("test_cmd_box"))
        cmd_layout = QVBoxLayout(self.cmd_box)
        cmd_row = QHBoxLayout()
        self.command_edit = QLineEdit()
        self.command_edit.setPlaceholderText(tr("test_cmd_placeholder"))
        self.command_edit.returnPressed.connect(self._send_command)
        self.send_btn = QPushButton(tr("send_btn"))
        self.send_btn.clicked.connect(self._send_command)
        cmd_row.addWidget(self.command_edit, 1)
        cmd_row.addWidget(self.send_btn)
        cmd_layout.addLayout(cmd_row)
        self.command_status = QLabel("")
        self.command_status.setWordWrap(True)
        cmd_layout.addWidget(self.command_status)
        advanced_tools_layout.addWidget(self.cmd_box)
        self.command_history = CommandHistory()
        advanced_tools_layout.addWidget(self.command_history)

        self.recognition_box = QGroupBox(tr("recognition_title"))
        recognition_layout = QVBoxLayout(self.recognition_box)
        recognition_modes = QHBoxLayout()
        modes = QButtonGroup(self)
        self.local_mode = QPushButton(tr("recognition_local"))
        self.cloud_mode = QPushButton(tr("recognition_cloud"))
        for index, button in enumerate((self.local_mode, self.cloud_mode)):
            button.setObjectName("modeChoice")
            button.setCheckable(True)
            modes.addButton(button, index)
            recognition_modes.addWidget(button, 1)
        modes.idClicked.connect(lambda index: self._on_stt_mode_changed("cloud" if index else "local"))
        (self.cloud_mode if self.settings.stt_mode == "cloud" else self.local_mode).setChecked(True)
        recognition_layout.addLayout(recognition_modes)
        self.mode_hint = QLabel()
        self.mode_hint.setObjectName("subtitle")
        self.mode_hint.setWordWrap(True)
        recognition_layout.addWidget(self.mode_hint)

        self.settings_box = QGroupBox(tr("mic_label"))
        form = QVBoxLayout(self.settings_box)
        self.advanced_box = QGroupBox(tr("settings_advanced"))
        advanced_form = QFormLayout(self.advanced_box)
        advanced_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        mic_row = QHBoxLayout()
        self.mic_combo = QComboBox()
        self.mic_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.mic_combo.setMinimumContentsLength(16)
        self.mic_combo.currentTextChanged.connect(self.mic_combo.setToolTip)
        mic_row.addWidget(self.mic_combo, 1)
        self.mic_refresh = QPushButton("↻")
        self.mic_refresh.setObjectName("ghost")
        self.mic_refresh.setFixedWidth(38)
        self.mic_refresh.clicked.connect(self._reload_mics)
        mic_row.addWidget(self.mic_refresh)
        self.mic_scan = QPushButton("🔍")
        self.mic_scan.setObjectName("ghost")
        self.mic_scan.setFixedWidth(38)
        self.mic_scan.clicked.connect(lambda: self._scan_mics())
        mic_row.addWidget(self.mic_scan)
        form.addLayout(mic_row)

        self.mic_test_btn = QPushButton(tr("mic_test_btn"))
        self.mic_test_btn.setObjectName("ghost")
        self.mic_test_btn.clicked.connect(self._test_mic)
        self.mic_level = QProgressBar()
        self.mic_level.setRange(0, 100)
        self.mic_level.setValue(0)
        self.mic_level.setTextVisible(False)
        self.mic_level.setFixedHeight(8)
        mic_test_row = QHBoxLayout()
        mic_test_row.addWidget(self.mic_test_btn)
        mic_test_row.addWidget(self.mic_level, 1)
        form.addLayout(mic_test_row)
        self.model_size_combo = QComboBox()
        self.model_size_combo.addItems(["small", "base", "tiny"])
        self.model_size_combo.setCurrentText(getattr(self.settings, "stt_model_size", "small"))
        self.model_size_combo.setToolTip(
            "small = najbolje za srpski (~244 MB RAM)\n"
            "base = kompromis (~74 MB)\n"
            "tiny = najmanje RAM-a (~39 MB), slabija tačnost"
        )
        self.model_size_label = QLabel(tr("model_size_label"))
        advanced_form.addRow(self.model_size_label, self.model_size_combo)
        self.cloud_model_combo = QComboBox()
        self.cloud_model_combo.addItem("Large Turbo (brži)", "whisper-large-v3-turbo")
        self.cloud_model_combo.addItem("Large (najtačniji)", "whisper-large-v3")
        current_cloud = getattr(self.settings, "stt_cloud_model", "whisper-large-v3-turbo")
        cloud_idx = self.cloud_model_combo.findData(current_cloud)
        if cloud_idx >= 0:
            self.cloud_model_combo.setCurrentIndex(cloud_idx)
        self.cloud_model_combo.setToolTip(
            "Groq Whisper model za cloud STT (mnogo tačniji od lokalnog).\n"
            "Large Turbo = brži, skoro isto tačan.\n"
            "Large = najtačniji, malo sporiji."
        )
        self.cloud_model_label = QLabel(tr("cloud_model_label"))
        advanced_form.addRow(self.cloud_model_label, self.cloud_model_combo)

        self.lang_combo = QComboBox()
        for code, name in SUPPORTED_LANGUAGES.items():
            self.lang_combo.addItem(f"{name} ({code})", code)
        lang_idx = self.lang_combo.findData(self.settings.language)
        if lang_idx >= 0:
            self.lang_combo.setCurrentIndex(lang_idx)
        else:
            self.lang_combo.addItem(self.settings.language, self.settings.language)
            self.lang_combo.setCurrentIndex(self.lang_combo.count() - 1)
        self.lang_combo.setToolTip(tr("lang_tooltip"))
        self.lang_combo.currentIndexChanged.connect(self._on_lang_changed)
        self.lang_label = QLabel(tr("lang_label"))
        advanced_form.addRow(self.lang_label, self.lang_combo)

        self.sens_slider = QSlider(Qt.Horizontal)
        self.sens_slider.setRange(0, 100)
        self.sens_slider.setValue(int(round(self.settings.sensitivity * 100)))
        self.sens_slider.setToolTip(tr("sens_tooltip"))
        self.sens_label = QLabel(tr("sens_label"))
        advanced_form.addRow(self.sens_label, self.sens_slider)

        self.trigger_key_edit = QLineEdit()
        self.trigger_key_edit.setText(getattr(self.settings, "trigger_key", "") or "")
        self.trigger_key_edit.setPlaceholderText(tr("trigger_key_placeholder"))
        self.trigger_key_edit.setToolTip(tr("trigger_key_tooltip"))
        self.trigger_mode_combo = QComboBox()
        self.trigger_mode_combo.addItem(tr("trigger_mode_ptt"), "push_to_talk")
        self.trigger_mode_combo.addItem(tr("trigger_mode_toggle"), "toggle")
        mode_idx = self.trigger_mode_combo.findData(
            getattr(self.settings, "trigger_mode", "push_to_talk") or "push_to_talk"
        )
        if mode_idx >= 0:
            self.trigger_mode_combo.setCurrentIndex(mode_idx)
        trigger_row = QHBoxLayout()
        trigger_row.addWidget(self.trigger_key_edit, 1)
        trigger_row.addWidget(self.trigger_mode_combo)
        self.trigger_label = QLabel(tr("trigger_key_label"))
        advanced_form.addRow(self.trigger_label, trigger_row)

        self.false_positive_check = QCheckBox(tr("fp_enable"))
        self.false_positive_check.setChecked(getattr(self.settings, "false_positive_enabled", False))
        self.false_positive_check.setToolTip(tr("fp_tooltip").format(path=str(self.paths.root / "false_positives")))
        advanced_form.addRow("", self.false_positive_check)
        self.false_positive_key = QLineEdit(getattr(self.settings, "false_positive_hotkey", "CTRL+SHIFT+F8"))
        self.false_positive_key.setToolTip(tr("fp_tooltip").format(path=str(self.paths.root / "false_positives")))
        self.false_positive_label = QLabel(tr("fp_hotkey"))
        advanced_form.addRow(self.false_positive_label, self.false_positive_key)
        self.diagnostic_phrases_check = QCheckBox(tr("diagnostic_phrases"))
        self.diagnostic_phrases_check.setChecked(self.settings.diagnostic_phrases_enabled)
        self.diagnostic_phrases_check.setToolTip(tr("diagnostic_phrases_help"))
        advanced_form.addRow("", self.diagnostic_phrases_check)

        self.sound_check = QCheckBox(tr("sound_effects_label"))
        self.sound_check.setChecked(getattr(self.settings, "sound_effects", True))
        advanced_form.addRow("", self.sound_check)
        self.only_vc_check = QCheckBox(tr("listen_only_vc_label"))
        self.only_vc_check.setChecked(self.settings.listen_only_in_voice)
        advanced_form.addRow("", self.only_vc_check)
        self.autostart_check = QCheckBox(tr("autostart_label"))
        self.autostart_check.setChecked(self.settings.autostart)
        advanced_form.addRow("", self.autostart_check)
        self.save_btn = QPushButton(tr("save_settings_btn"))
        self.save_btn.clicked.connect(self._save_settings_ui)
        layout.addWidget(self.recognition_box)
        layout.addWidget(self.settings_box)
        layout.addWidget(self.advanced_box)
        self.settings_status = QLabel()
        self.settings_status.setWordWrap(True)
        self.mic_combo.currentIndexChanged.connect(self.settings_status.clear)
        save_row = QHBoxLayout()
        save_row.addWidget(self.settings_status, 1)
        save_row.addWidget(self.save_btn)
        layout.addLayout(save_row)
        layout.addWidget(listen_panel)
        layout.addWidget(self.advanced_tools)
        layout.addStretch()

        self.ecosystem_box = QGroupBox(tr("ecosystem_title"))
        ecosystem_layout = QVBoxLayout(self.ecosystem_box)
        self.ecosystem_links = []
        for key, url in (
            ("ecosystem_bot", "https://kortikbot.xyz"),
            ("ecosystem_dashboard", "https://kortikbot.xyz/user/home"),
            ("ecosystem_ai", "https://ai.kortikbot.xyz"),
        ):
            link = QPushButton(tr(key))
            link.setObjectName("ghost")
            link.clicked.connect(lambda _checked=False, target=url: QDesktopServices.openUrl(QUrl(target)))
            ecosystem_layout.addWidget(link)
            self.ecosystem_links.append((link, key))
        advanced_tools_layout.addWidget(self.ecosystem_box)

        self.update_label = QLabel(tr("checking_updates"))
        self.update_label.setWordWrap(True)
        advanced_tools_layout.addWidget(self.update_label)

        footer = QHBoxLayout()
        self.dash_btn = QPushButton(tr("open_dashboard_btn"))
        self.dash_btn.setObjectName("ghost")
        self.dash_btn.clicked.connect(self._open_dashboard)
        self.unlink_btn = QPushButton(tr("unlink_device_btn"))
        self.unlink_btn.setObjectName("ghost")
        self.unlink_btn.clicked.connect(self._unlink_device)
        footer.addWidget(self.dash_btn)
        footer.addStretch(1)
        footer.addWidget(self.report_btn)
        footer.addWidget(self.unlink_btn)
        advanced_tools_layout.addLayout(footer)

        self.dashboard_page = page
        self._set_view_mode(self.settings.view_mode == "advanced", persist=False)
        self._translate_basic_view()
        self._reload_mics()
        return page

    def _set_view_mode(self, advanced: bool, *, persist: bool = True) -> None:
        (self.advanced_toggle if advanced else self.basic_toggle).setChecked(True)
        for widget in (self.advanced_box, self.advanced_tools, self.mic_scan, self.listen_check):
            widget.setVisible(advanced)
        self.settings_status.clear()
        mode = "advanced" if advanced else "basic"
        if persist and mode != self.settings.view_mode:
            try:
                save_settings(self.paths, replace(self.settings, view_mode=mode))
            except OSError as exc:
                self.logger.warning("Izbor prikaza nije sačuvan: %s", exc)
            else:
                self.settings.view_mode = mode

    def _translate_basic_view(self) -> None:
        self.basic_toggle.setText(tr("view_basic"))
        self.advanced_toggle.setText(tr("view_advanced"))
        self.recognition_box.setTitle(tr("recognition_title"))
        self.local_mode.setText(tr("recognition_local"))
        self.cloud_mode.setText(tr("recognition_cloud"))
        self.settings_box.setTitle(tr("mic_label"))
        self.mic_combo.setAccessibleName(tr("mic_label"))
        for button, key in ((self.mic_refresh, "mic_refresh_tooltip"), (self.mic_scan, "mic_scan_tooltip")):
            button.setToolTip(tr(key))
            button.setAccessibleName(tr(key))
        self._on_stt_mode_changed("cloud" if self.cloud_mode.isChecked() else "local")

    def _on_lang_changed(self, index: int) -> None:
        code = self.lang_combo.itemData(index) or self.lang_combo.currentText()
        if code and code != self.settings.language:
            self.settings.language = code
            save_settings(self.paths, self.settings)
            i18n.set_language(code)
            self.logger.info("Jezik promenjen: %s", code)

    def _retranslate_ui(self, _lang: Optional[str] = None) -> None:
        self.setWindowTitle(f"{tr('app_title')} {APP_VERSION}")

        # Connect page
        if hasattr(self, "device_name_label"):
            self.conn_subtitle.setText(tr("pairing_intro"))
            self.device_name_label.setText(tr("device_name_label"))
            self.device_name_edit.setPlaceholderText(tr("device_name_placeholder"))
            self.pair_btn.setText(tr("pair_device_btn"))
            self.connect_box.setTitle(tr("pairing_box_title"))
            self.open_dash_btn.setText(tr("open_dashboard_btn"))
            self.copy_code_btn.setText(tr("pairing_copy"))
            if self._pairing_code:
                self.code_hint.setText(tr("pairing_ready_hint"))
            elif not self.pair_btn.isEnabled():
                self.code_hint.setText(tr("pairing_waiting"))
            else:
                self.code_hint.setText(tr("pairing_hint"))

        # Dashboard page
        if hasattr(self, "status_box"):
            self.user_label.setText(tr("connected_device", device=self.settings.device_name or APP_NAME)
                                    if self.access_token else tr("session_restoring"))
            self.status_box.setTitle(tr("status_box_title"))
            self.cmd_box.setTitle(tr("test_cmd_box"))
            self.command_history.retranslate()
            self.advanced_box.setTitle(tr("settings_advanced"))
            self._translate_basic_view()
            self.activation_hint.setText(tr("activation_hint"))
            self.ecosystem_box.setTitle(tr("ecosystem_title"))
            for link, key in self.ecosystem_links:
                link.setText(tr(key))
            self.command_edit.setPlaceholderText(tr("test_cmd_placeholder"))
            self.send_btn.setText(tr("send_btn"))
            self.listen_check.setText(tr("listen_wake_checkbox"))
            self.listen_btn.setText(tr("listen_btn_stop") if self.listener_service else tr("listen_btn_start"))
            self.listen_level.setToolTip(tr("listen_mic_level_tooltip"))
            if self.mic_combo.count():
                self.mic_combo.setItemText(0, tr("mic_system_default"))
            self.mic_test_btn.setText(tr("mic_test_btn"))
            self.model_size_label.setText(tr("model_size_label"))
            self.cloud_model_label.setText(tr("cloud_model_label"))
            self.lang_label.setText(tr("lang_label"))
            self.lang_combo.setToolTip(tr("lang_tooltip"))
            self.sens_label.setText(tr("sens_label"))
            self.sens_slider.setToolTip(tr("sens_tooltip"))
            self.trigger_label.setText(tr("trigger_key_label"))
            self.trigger_key_edit.setPlaceholderText(tr("trigger_key_placeholder"))
            self.trigger_key_edit.setToolTip(tr("trigger_key_tooltip"))
            self.false_positive_check.setText(tr("fp_enable"))
            self.diagnostic_phrases_check.setText(tr("diagnostic_phrases"))
            self.diagnostic_phrases_check.setToolTip(tr("diagnostic_phrases_help"))
            self.false_positive_label.setText(tr("fp_hotkey"))
            self.false_positive_check.setToolTip(tr("fp_tooltip").format(path=str(self.paths.root / "false_positives")))
            self.false_positive_key.setToolTip(self.false_positive_check.toolTip())
            self.sound_check.setText(tr("sound_effects_label"))
            self.only_vc_check.setText(tr("listen_only_vc_label"))
            self.autostart_check.setText(tr("autostart_label"))
            self.save_btn.setText(tr("save_settings_btn"))
            self.dash_btn.setText(tr("open_dashboard_btn"))
            self.unlink_btn.setText(tr("unlink_device_btn"))

            curr_mode = self.trigger_mode_combo.currentData()
            self.trigger_mode_combo.blockSignals(True)
            self.trigger_mode_combo.clear()
            self.trigger_mode_combo.addItem(tr("trigger_mode_ptt"), "push_to_talk")
            self.trigger_mode_combo.addItem(tr("trigger_mode_toggle"), "toggle")
            idx = self.trigger_mode_combo.findData(curr_mode)
            if idx >= 0:
                self.trigger_mode_combo.setCurrentIndex(idx)
            self.trigger_mode_combo.blockSignals(False)

            if self.last_heartbeat:
                self._on_heartbeat(self.last_heartbeat)

    def _on_stt_mode_changed(self, mode: str) -> None:
        """Prikazi odgovarajuci dropdown (local -> model size, cloud -> Groq model)."""
        cloud = (mode or "").strip().lower() == "cloud"
        self.mode_hint.setText(tr("recognition_cloud_hint" if cloud else "recognition_local_hint"))
        self.settings_status.clear()
        for widget in (getattr(self, "model_size_combo", None), getattr(self, "model_size_label", None)):
            if widget is not None:
                widget.setVisible(not cloud)
        for widget in (getattr(self, "cloud_model_combo", None), getattr(self, "cloud_model_label", None)):
            if widget is not None:
                widget.setVisible(cloud)

    # ── Slots ───────────────────────────────────────────────────────────────
    def _on_heartbeat(self, data: dict) -> None:
        self.last_heartbeat = data
        bot_online = data.get("bot_online")
        self._set_status(
            self.bot_label,
            tr("bot_online") if bot_online else tr("bot_offline"),
            "ok" if bot_online else "err",
        )

        in_voice = bool(data.get("in_voice"))
        if self._restore_listening_pending:
            self._restore_listening_pending = False
            if in_voice or not self.settings.listen_only_in_voice:
                self._start_listening()
            else:
                self.settings.listening = False
                save_settings(self.paths, self.settings)
        elif self.listener_service is not None and self.settings.listen_only_in_voice and not in_voice:
            self._stop_listening()
        if in_voice:
            channel = data.get("channel_name") or data.get("channel_id")
            guild = data.get("guild_id")
            self._set_status(self.vc_label, tr("vc_in", channel=channel, guild=guild), "ok")
        else:
            self._set_status(self.vc_label, tr("vc_not_in"), "warn")

        busy = data.get("busy")
        self._set_status(
            self.busy_label,
            tr("busy_other_vc") if busy else tr("busy_free"),
            "warn" if busy else "ok",
        )

        plugin = data.get("plugin_enabled")
        if plugin is None:
            self._set_status(self.plugin_label, tr("plugin_unknown"), "warn")
        else:
            self._set_status(
                self.plugin_label,
                tr("plugin_active") if plugin else tr("plugin_disabled"),
                "ok" if plugin else "warn",
            )

        if self.listener_service is not None:
            self._set_status(self.voice_label, tr("listening_active"), "ok")
            self.listen_btn.setText(tr("listen_btn_stop"))
        elif self.settings.listen_only_in_voice and not in_voice:
            self._set_status(self.voice_label, tr("listening_not_in_vc"), "warn")
            self.listen_btn.setText(tr("listen_btn_start"))
        else:
            self._set_status(self.voice_label, tr("listening_stopped"), "warn")
            self.listen_btn.setText(tr("listen_btn_start"))

        if data.get("user_id"):
            self.user_label.setText(tr("connected_device", device=self.settings.device_name or APP_NAME))

    def _on_command_result(self, data: dict) -> None:
        status = str(data.get("status") or "error")
        message = str(data.get("message") or "")
        code = str(data.get("code") or status)
        if "_history_command" in data:
            self.command_history.append_result(
                data["_history_command"], status, code, data.get("_latency_ms"), data.get("_history_generation"),
            )

        if status == "received":
            self._set_status(self.command_status, f"📨 {message or tr('report_sent')}", "ok")
            return
        if status == "not_logged_in":
            self._set_status(self.command_status, f"⚠️ {message or tr('report_not_logged_in')}", "warn")
            return
        if status == "success":
            track = data.get("track")
            text = message or (tr("cmd_playing", track=track) if track else tr("cmd_executed"))
            self._set_status(self.command_status, f"✅ {text}", "ok")
        elif status == "busy":
            retry = data.get("retry_after")
            text = message or tr("cmd_busy")
            if retry:
                text += tr("cmd_retry_in", seconds=retry)
            self._set_status(self.command_status, f"🎧 {text}", "warn")
        else:
            err_text = tr(f"err_{code}", default=tr("command_failed"))
            is_warn = status in ("not_in_voice", "missing_query", "unsupported_command", "too_fast", "rate_limited", "disabled", "no_dj_role", "missing_permission", "ambiguous_user", "target_not_in_voice", "target_not_found", "hierarchy_error")
            self._set_status(self.command_status, f"⚠️ {err_text}" if is_warn else f"❌ {err_text}", "warn" if is_warn else "err")

    def _on_update_info(self, manifest: dict) -> None:
        if not isinstance(manifest, dict):
            self._set_status(self.update_label, "Provera ažuriranja nije uspela.", "warn")
            return
        ok, reason = validate_manifest(manifest, APP_VERSION, UPDATE_PUBLIC_KEY_HEX)
        if ok and not needs_update(manifest, APP_VERSION):
            self._set_status(self.update_label, "Aplikacija je ažurna.", "ok")
            return
        if ok:
            self.pending_update = manifest
            self._set_status(
                self.update_label,
                f"Verzija {manifest.get('version')} je dostupna (potpis verifikovan) — preuzimam…",
                "warn",
            )
            self.runner.submit(self._task_prepare_update(manifest))
        else:
            self.pending_update = None
            self._set_status(
                self.update_label,
                f"Ažuriranje odbijeno ({reason}) — manifest nije verifikovan.",
                "warn",
            )

    async def _task_prepare_update(self, manifest: dict) -> None:
        from app.updater.installer import UpdateError, download_installer, verify_authenticode

        try:
            path = await download_installer(manifest, self.paths.updates)
        except UpdateError as e:
            self.signals.update_ready.emit({"error": str(e)})
            return
        except Exception as e:
            self.signals.update_ready.emit({"error": f"Neočekivana greška pri preuzimanju: {e}"})
            return

        signed, status = verify_authenticode(path)
        self.signals.update_ready.emit(
            {
                "manifest": manifest,
                "path": str(path),
                "signed": signed,
                "signature_status": status,
            }
        )

    def _on_update_ready(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        if payload.get("error"):
            self._set_status(self.update_label, f"Ažuriranje nije preuzeto: {payload['error']}", "err")
            return

        manifest = payload.get("manifest") or {}
        path = payload.get("path") or ""
        version = manifest.get("version")

        signed = bool(payload.get("signed"))
        if not signed:
            if getattr(self.settings, "require_authenticode", False):
                self._set_status(
                    self.update_label,
                    f"Verzija {version} nije Authenticode-potpisana "
                    f"({payload.get('signature_status')}) — blokirano podešavanjem.",
                    "err",
                )
                self.logger.error("Update odbijen: Authenticode status=%s", payload.get("signature_status"))
                return
            # Beta: manifest je vec Ed25519-verifikovan (sha256 unutra) -> dozvoljavamo
            self.logger.warning(
                "Update nije Authenticode-potpisan (%s); manifest je Ed25519-verifikovan -> nastavljam.",
                payload.get("signature_status"),
            )

        self._set_status(
            self.update_label,
            f"Verzija {version} je preuzeta i verifikovana — spremna za instalaciju.",
            "ok",
        )

        answer = QMessageBox.question(
            self,
            "Ažuriranje spremno",
            (
                f"Verzija {version} je preuzeta i verifikovana"
                f"{' (potpisana)' if signed else ' (Ed25519 manifest, bez Authenticode potpisa)'}.\n\n"
                "Instalirati sada? Aplikacija će se zatvoriti."
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return

        try:
            from app.updater.installer import launch_installer

            launch_installer(path)
        except Exception as e:
            QMessageBox.critical(self, "Greška", f"Installer nije pokrenut: {e}")
            return

        from PySide6.QtWidgets import QApplication

        QApplication.quit()

    def _toggle_listen_button(self) -> None:
        self.listen_check.setChecked(not self.listen_check.isChecked())

    def _on_listen_toggle(self, _state: int) -> None:
        if not self.listen_check.isChecked():
            self._stop_listening()
            return

        in_voice = bool((self.last_heartbeat or {}).get("in_voice"))

        # Ako mikrofon nije izabran — skeniraj i auto-izaberi onaj koji daje signal
        if not (self.mic_combo.currentData() or ""):
            if self._scan_mics(autoselect=True) < 50:
                QMessageBox.warning(
                    self,
                    "Mikrofon ne daje signal",
                    "Nijedan mikrofon nije dao signal tokom skeniranja.\n\n"
                    "1) Proveri Windows → Settings → Privacy → Microphone → "
                    "„Allow desktop apps“\n"
                    "2) Proveri da mikrofon nije mute u Windowsu\n"
                    "3) Ponovi skeniranje i pričaj tokom njega",
                )
                self.listen_check.blockSignals(True)
                self.listen_check.setChecked(False)
                self.listen_check.blockSignals(False)
                return

        if not in_voice and self.settings.listen_only_in_voice:
            answer = QMessageBox.question(
                self,
                "Nisi u voice kanalu",
                "Trenutno nisi u voice kanalu, a uključeno je „slušaj samo u VC“.\n\n"
                "Da slušam i van voice kanala?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if answer != QMessageBox.Yes:
                self.listen_check.blockSignals(True)
                self.listen_check.setChecked(False)
                self.listen_check.blockSignals(False)
                self._set_status(self.voice_label, "⏸️ Slušanje isključeno", "warn")
                return
            self.settings.listen_only_in_voice = False
            if hasattr(self, "only_vc_check"):
                self.only_vc_check.setChecked(False)
            save_settings(self.paths, self.settings)

        self._start_listening()

    # ── Mikrofon (izbor + test) ─────────────────────────────────────────────
    def _reload_mics(self) -> None:
        from app.audio.capture import list_input_devices

        current = (self.mic_combo.currentData() or "") if self.mic_combo.count() else (self.settings.mic_device or "")
        self.mic_combo.blockSignals(True)
        self.mic_combo.clear()
        self.mic_combo.addItem(tr("mic_system_default"), "")
        for device in list_input_devices():
            # cuvamo INDEKS (tacan uredjaj), a prikazujemo ime
            self.mic_combo.addItem(f"{device['index']} — {device['name']}", str(device["index"]))

        index = 0
        for i in range(self.mic_combo.count()):
            if self.mic_combo.itemData(i) == current:
                index = i
                break
        self.mic_combo.setCurrentIndex(index)
        self.mic_combo.blockSignals(False)
        self.mic_combo.setToolTip(self.mic_combo.currentText())

        if hasattr(self, "mic_test_btn"):
            self.mic_test_btn.setEnabled(self.mic_combo.count() > 1)

    def _scan_mics(self, autoselect: bool = False) -> int:
        """Testira svaki ulazni uredjaj ~1.2 s i pokaze peak RMS (dijagnostika)."""
        from PySide6.QtWidgets import QApplication

        from app.audio.capture import MicrophoneCapture, list_input_devices
        from app.audio.vad import rms as _rms

        devices = list_input_devices()
        if not devices:
            QMessageBox.warning(self, "Mikrofoni", "Nijedan ulazni uređaj nije pronađen.")
            return

        QApplication.setOverrideCursor(Qt.WaitCursor)
        rows = []
        try:
            for device in devices:
                capture = MicrophoneCapture(device=str(device["index"]))
                peak = 0
                try:
                    capture.start()
                    deadline = time.monotonic() + 1.2
                    while time.monotonic() < deadline:
                        chunk = capture.read(0.1)
                        if chunk:
                            peak = max(peak, int(_rms(chunk)))
                    rows.append((device["name"], peak, capture.device_label))
                except Exception as exc:
                    rows.append((device["name"], -1, f"greška: {exc}"))
                finally:
                    try:
                        capture.stop()
                    except Exception:
                        pass
        finally:
            QApplication.restoreOverrideCursor()

        rows.sort(key=lambda row: row[1], reverse=True)
        lines = []
        for name, peak, _label in rows:
            mark = "✔" if peak > 100 else ("~" if peak > 20 else "·")
            lines.append(f"{mark}  {peak:>5}  {name}")

        best_peak = rows[0][1] if rows else -1
        note = "Izaberi uređaj sa najvećim RMS-om (✔)."
        if autoselect and rows and best_peak >= 50:
            best_name = rows[0][0]
            for i in range(self.mic_combo.count()):
                if self.mic_combo.itemText(i).endswith(best_name):
                    self.mic_combo.setCurrentIndex(i)
                    self.settings.mic_device = self.mic_combo.currentData() or ""
                    save_settings(self.paths, self.settings)
                    note = f"Automatski izabran: {best_name} (RMS={best_peak})."
                    break

        QMessageBox.information(
            self,
            "Skeniranje mikrofona",
            "Peak RMS po uređaju (pričaj tokom skeniranja):\n\n"
            + "\n".join(lines)
            + f"\n\n{note}",
        )
        return best_peak

    def _detect_wake_word_in_pcm(self, pcm: bytes) -> str:
        """Provera wake word-a nad snimljenim audio baferom (uvek OpenWakeWord)."""
        if not pcm:
            return "nema audio podataka"

        try:
            from app.kws.openwakeword_kws import OpenWakeWordKws, threshold_from_sensitivity

            kws = OpenWakeWordKws(threshold=threshold_from_sensitivity(self.settings.sensitivity))
            if not OpenWakeWordKws.available(kws.model_dir):
                return f"model nije pronađen ({kws.model_dir})"
            kws.load()
            peak = kws.peak_score(pcm)
            verdict = "HEY KORTIK ✔" if peak >= kws.threshold else "nema fraze „Hey Kortik“"
            return f"max skor {peak:.3f} (prag {kws.threshold}) → {verdict}"
        except Exception as exc:
            return f"greška: {exc}"

    def _test_mic(self) -> None:
        from PySide6.QtCore import QTimer

        from app.audio.capture import MicrophoneCapture
        from app.audio.vad import rms

        if getattr(self, "_mic_test_capture", None) is not None:
            return

        # Dok test radi, pauziraj live slušanje da isti uređaj ne otvorimo dva puta
        # (SteelSeries Sonar ume da vrati tišinu na drugom stream-u).
        self._resume_listening_after_test = self.listener_service is not None
        if self._resume_listening_after_test:
            self._stop_listening()

        if not (self.mic_combo.currentData() or ""):
            if self._scan_mics(autoselect=True) < 50:
                QMessageBox.warning(
                    self,
                    "Nema signala",
                    "Nijedan mikrofon nije dao signal. Proveri Windows privatnost "
                    "(Settings → Privacy → Microphone → Allow desktop apps) i da mikrofon nije mute.",
                )
                return

        capture = MicrophoneCapture(device=self.mic_combo.currentData() or None)
        try:
            capture.start()
        except Exception as exc:
            QMessageBox.warning(self, "Mikrofon", f"Ne mogu da otvorim mikrofon:\n{exc}")
            return

        self._mic_test_capture = capture
        self._mic_test_peak = 0
        self._mic_test_ticks = 0
        self._mic_test_pcm: list = []
        self.mic_test_btn.setEnabled(False)
        self.mic_test_btn.setText("Slušam… pričaj")

        def tick() -> None:
            # Ispraznimo SVE dostupne chunkove — ranije se čitao samo 1 po ticku
            # (100 ms), pa je test uzorkovao ~20% zvuka i „nekad čuo, nekad ne".
            try:
                while True:
                    chunk = capture.read(0.0)
                    if not chunk:
                        break
                    if self._mic_test_ticks < 3:  # grace: stream se stabilizuje (~300 ms)
                        continue
                    self._mic_test_pcm.append(chunk)
                    level = rms(chunk)
                    self._mic_test_peak = max(self._mic_test_peak, int(level))
                    self.mic_level.setValue(min(100, int(level / 60)))
            except Exception:
                pass
            self._mic_test_ticks += 1
            if self._mic_test_ticks < 40:  # ~4 s
                return

            self._mic_test_timer.stop()
            try:
                capture.stop()
            except Exception:
                pass
            self._mic_test_capture = None
            self.mic_test_btn.setEnabled(True)
            self.mic_test_btn.setText("Test mikrofona (4 s)")
            self.mic_level.setValue(0)

            peak = self._mic_test_peak
            if peak > 250:
                verdict = "Dobar signal ✔"
            elif peak > 60:
                verdict = "Tiho — pojačaj mikrofon ili priđi bliže."
            else:
                verdict = "Nema signala — verovatno pogrešan uređaj."

            wake = self._detect_wake_word_in_pcm(b"".join(self._mic_test_pcm))
            QMessageBox.information(
                self,
                "Test mikrofona",
                f"Peak RMS: {peak}\n{verdict}\n\nWake word: {wake}\n"
                "Savet: reci „Hey Kortik“ blizu mikrofona; ako score/transkript ne raste, "
                "pojačaj mikrofon ili izaberi drugi uređaj (🔍).",
            )
            if self._resume_listening_after_test:
                self._start_listening()

        self._mic_test_timer = QTimer(self)
        self._mic_test_timer.timeout.connect(tick)
        self._mic_test_timer.start(100)

    def _start_listening(self) -> None:
        if self.listener_service is not None:
            return
        try:
            from app.audio.capture import MicrophoneCapture, available as mic_available
            from app.audio.vad import UtteranceRecorder, VadConfig
            from app.core.listener_core import ListenerCore
            from app.core.listener_service import ListenerService
            from app.kws.openwakeword_kws import OpenWakeWordKws, threshold_from_sensitivity
            from app.stt.base import create_stt

            if not mic_available():
                raise RuntimeError(
                    "Mikrofon nije dostupan (sounddevice / PortAudio nije instaliran)."
                )

            threshold = threshold_from_sensitivity(self.settings.sensitivity)

            # Wake word je UVEK akusticni OpenWakeWord model (nikad STT transkript).
            kws = OpenWakeWordKws(threshold=threshold)
            if not OpenWakeWordKws.available(kws.model_dir):
                raise RuntimeError(f"OpenWakeWord model nije dostupan ({kws.model_dir})")
            kws.load()

            async def _credentials():
                token = await self._ensure_token()
                secret = (self.store.load() or {}).get("device_secret") or ""
                return token, secret

            stt, note = create_stt(
                self.settings.stt_mode,
                self.settings.language,
                model_size=getattr(self.settings, "stt_model_size", "small"),
                cloud_model=getattr(self.settings, "stt_cloud_model", "whisper-large-v3-turbo"),
                api=self.api,
                credentials_provider=_credentials,
            )
            if note:
                if note in ("cloud", "local"):
                    self.logger.info("STT režim: %s", note)
                else:
                    self.logger.warning("STT: %s", note)
            if stt is None:
                raise RuntimeError(f"STT nije dostupan: {note}")

            recorder = UtteranceRecorder(VadConfig())
            core = ListenerCore(kws, recorder, stt)
            capture = MicrophoneCapture(device=self.mic_combo.currentData() or None)
            collector = None
            if self.settings.false_positive_enabled:
                from app.core.false_positive import FalsePositiveCollector
                collector = FalsePositiveCollector(self.paths.root / "false_positives")
            self.listener_service = ListenerService(
                core,
                capture,
                on_action=self._handle_listener_action,
                on_level=lambda level: self.signals.listen_level.emit(int(level)),
                on_error=lambda msg: self.signals.listener_event.emit({"kind": "error", "text": str(msg)}),
                false_positive_collector=collector,
            )
            self.runner.submit(self._start_listener_service(self.listener_service))
            self.listen_check.blockSignals(True)
            self.listen_check.setChecked(True)
            self.listen_check.blockSignals(False)
            self.listen_btn.setText("Zaustavi slušanje")
            self.settings.listening = True
            save_settings(self.paths, self.settings)
            self._apply_hotkey()
            self._set_status(
                self.voice_label,
                f"Slušanje: tražim „Hey Kortik“ (STT={self.settings.stt_mode})",
                "ok",
            )
            self.logger.info(
                "Listening pokrenut (wake=oww, STT=%s, threshold=%.2f)",
                type(stt).__name__,
                threshold,
            )
            self.runner.submit(self._heartbeat_once())
        except Exception as e:
            self.logger.error("Ne mogu da uključim slušanje: %s", e)
            self.listener_service = None
            self.listen_check.blockSignals(True)
            self.listen_check.setChecked(False)
            self.listen_check.blockSignals(False)
            self._set_status(self.voice_label, f"Slušanje: neuspešno ({e})", "err")

    async def _start_listener_service(self, service: Any) -> None:
        try:
            await service.start()
        except Exception as exc:
            self.signals.listener_event.emit({"kind": "start_error", "text": str(exc), "service": service})

    def _stop_listening(self) -> None:
        service, self.listener_service = self.listener_service, None
        if service is not None:
            try:
                self.runner.submit(service.stop())
            except Exception:
                pass
            self.logger.info("Listening zaustavljen.")
        self.listen_check.blockSignals(True)
        self.listen_check.setChecked(False)
        self.listen_check.blockSignals(False)
        if hasattr(self, "listen_btn"):
            self.listen_btn.setText("Uključi slušanje")
        self._remove_hotkey()
        self.settings.listening = False
        save_settings(self.paths, self.settings)
        self._set_status(self.voice_label, "⏸️ Slušanje je isključeno", "warn")
        self.runner.submit(self._heartbeat_once())

    async def _handle_listener_action(self, action: Any) -> None:
        kind = getattr(action, "kind", "")
        if kind == "wake":
            self.signals.listener_event.emit({"kind": "wake", "keyword": getattr(action, "keyword", "")})
        elif kind in ("wake_only", "text"):
            if kind == "text" and self.settings.diagnostic_phrases_enabled:
                try:
                    record_phrase(
                        getattr(action, "text", ""),
                        engine=getattr(self.settings, "stt_mode", "") or "local",
                        language=getattr(self.settings, "language", "") or "sr",
                    )
                except Exception:
                    pass
            self.signals.listener_event.emit({"kind": kind, "text": getattr(action, "text", "")})
        elif kind == "command":
            self.signals.listener_event.emit(
                {
                    "kind": "command",
                    "command": getattr(action, "command", ""),
                    "query": getattr(action, "query", ""),
                }
            )
            await self._task_command(getattr(action, "command", ""), getattr(action, "query", ""))

    def _on_listen_level(self, level: int) -> None:
        if hasattr(self, "listen_level"):
            self.level_animation.stop()
            self.level_animation.setStartValue(self.listen_level.value())
            self.level_animation.setEndValue(max(0, min(100, int(level))))
            self.level_animation.start()

    def _on_listener_event(self, payload: dict) -> None:
        kind = (payload or {}).get("kind")
        if getattr(self.settings, "sound_effects", True):
            try:
                from app.audio.sounds import play_command, play_wake

                if kind in ("wake", "ptt_active"):
                    play_wake()
                elif kind == "command":
                    play_command()
            except Exception:
                pass
        if kind == "wake":
            self._set_status(self.voice_label, f"👂 Čuo sam „{payload.get('keyword')}“ — govori…", "ok")
        elif kind == "ptt_active":
            self._set_status(self.voice_label, "🎙️ PTT: snimam… pusti taster", "ok")
        elif kind == "ptt_off":
            self._set_status(self.voice_label, "⏸️ PTT: snimanje isključeno", "warn")
        elif kind == "wake_only":
            self._set_status(self.voice_label, "👂 Samo wake word — čekam komandu.", "warn")
        elif kind == "text":
            self._set_status(
                self.voice_label,
                f"🤔 Prepoznato: „{payload.get('text')}“ (nije komanda)",
                "warn",
            )
        elif kind == "command":
            self._set_status(
                self.voice_label,
                f"🎙️ Komanda: {payload.get('command')} {payload.get('query')}".strip(),
                "ok",
            )
        elif kind == "fp_saved":
            self._set_status(self.voice_label, tr("fp_saved").format(path=payload.get("path", "")), "ok")
        elif kind == "fp_missing":
            self._set_status(self.voice_label, tr("fp_missing"), "warn")
        elif kind == "fp_error":
            self._set_status(self.voice_label, tr("fp_error").format(error=payload.get("text", "")), "err")
        elif kind == "start_error":
            if payload.get("service") is self.listener_service:
                self._stop_listening()
                self._set_status(self.voice_label, "❌ Slušanje nije pokrenuto — " + str(payload.get("text") or ""), "err")
        elif kind == "error":
            # Petlja slusanja je pala — vrati UI u iskljuceno stanje (bez polu-otvorenog mikrofona).
            self._stop_listening()
            self._set_status(self.voice_label, "❌ Slušanje je prekinuto — " + str(payload.get("text") or ""), "err")

    def _save_settings_ui(self) -> None:
        self.settings_status.clear()
        advanced = self.advanced_toggle.isChecked()
        changes = {
            "mic_device": self.mic_combo.currentData() or "",
            "stt_mode": "cloud" if self.cloud_mode.isChecked() else "local",
        }
        if advanced:
            advanced_changes = self._advanced_settings_changes()
            if advanced_changes is None:
                return
            changes.update(advanced_changes)
        changed = any(getattr(self.settings, name) != value for name, value in changes.items())
        autostart_changed = "autostart" in changes and changes["autostart"] != self.settings.autostart
        try:
            save_settings(self.paths, replace(self.settings, **changes))
        except OSError as exc:
            self.logger.warning("Podešavanja nisu sačuvana: %s", exc)
            self._set_status(self.settings_status, tr("settings_save_failed"), "err")
            return
        for name, value in changes.items():
            setattr(self.settings, name, value)
        if autostart_changed:
            try:
                from app.system.autostart import sync as sync_autostart

                ok, reason = sync_autostart(self.settings.autostart)
                if not ok:
                    self.logger.warning("Autostart nije promenjen: %s", reason)
            except Exception as exc:
                self.logger.warning("Autostart greška: %s", exc)
        self._set_status(self.settings_status, tr("settings_saved"), "ok")
        if changed and self.listener_service is not None:
            self._restart_listening()

    def _advanced_settings_changes(self) -> Optional[Dict[str, Any]]:
        trigger_key = self.trigger_key_edit.text().strip()
        if trigger_key:
            try:
                from app.system.hotkey import normalize_hotkey

                trigger_key = normalize_hotkey(trigger_key)
            except ValueError as exc:
                QMessageBox.warning(self, "Trigger taster", f"Neispravan taster: {exc}")
                return None
        fp_key = self.false_positive_key.text().strip()
        if self.false_positive_check.isChecked():
            try:
                from app.system.hotkey import normalize_hotkey
                fp_key = normalize_hotkey(fp_key)
                if fp_key == trigger_key:
                    raise ValueError(tr("fp_conflict"))
            except ValueError as exc:
                QMessageBox.warning(self, tr("fp_hotkey"), str(exc))
                return None
        return {
            "stt_model_size": self.model_size_combo.currentText(),
            "stt_cloud_model": self.cloud_model_combo.currentData() or "whisper-large-v3-turbo",
            "false_positive_enabled": self.false_positive_check.isChecked(),
            "diagnostic_phrases_enabled": self.diagnostic_phrases_check.isChecked(),
            "false_positive_hotkey": fp_key,
            "trigger_key": trigger_key,
            "trigger_mode": self.trigger_mode_combo.currentData() or "push_to_talk",
            "sound_effects": self.sound_check.isChecked(),
            "sensitivity": self.sens_slider.value() / 100.0,
            "listen_only_in_voice": self.only_vc_check.isChecked(),
            "autostart": self.autostart_check.isChecked(),
        }

    def _restart_listening(self) -> None:
        """Stopni star servis, oslobodi stari STT model i pokreni novi (bez gašenja checkbox-a)."""
        service = self.listener_service
        self.listener_service = None
        if service is not None:
            # Odmah oslobodi mikrofon i stari model iz RAM-a
            try:
                service.capture.stop()
            except Exception:
                pass
            core = getattr(service, "core", None)
            stt = getattr(core, "stt", None) if core is not None else None
            close = getattr(stt, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            try:
                self.runner.submit(service.stop())  # cisti loop task u pozadini
            except Exception:
                pass
            self.logger.info("Listening restartovan (nova podešavanja primenjena).")
        self._start_listening()

    # ── Push-to-talk (globalni taster) ───────────────────────────────────────
    def _on_hotkey_pressed(self) -> None:
        self.runner.submit(self._task_hotkey_down())

    def _on_hotkey_released(self) -> None:
        self.runner.submit(self._task_hotkey_up())

    async def _task_hotkey_down(self) -> None:
        core = getattr(self.listener_service, "core", None)
        if core is None:
            return
        mode = getattr(self.settings, "trigger_mode", "push_to_talk") or "push_to_talk"
        if mode == "toggle":
            action = core.toggle()
            if action is None:
                return
            if getattr(action, "kind", "") == "toggle_off":
                self.signals.listener_event.emit({"kind": "ptt_off"})
            else:
                self.signals.listener_event.emit({"kind": "ptt_active"})
        else:
            action = core.trigger_down()
            if action is not None:
                self.signals.listener_event.emit({"kind": "ptt_active"})

    async def _task_hotkey_up(self) -> None:
        core = getattr(self.listener_service, "core", None)
        if core is None:
            return
        if (getattr(self.settings, "trigger_mode", "push_to_talk") or "push_to_talk") != "push_to_talk":
            return
        action = core.trigger_up()
        if action is None or getattr(action, "kind", "") != "utterance":
            return
        result = await core.process_utterance_async(action.audio)
        if result is not None:
            await self._handle_listener_action(result)

    def _on_false_positive_pressed(self) -> None:
        service = self.listener_service
        if service is not None:
            self.runner.submit(self._save_false_positive(service))

    async def _save_false_positive(self, service: Any) -> None:
        collector = getattr(service, "false_positive_collector", None)
        if collector is None or not service.is_running:
            return
        try:
            path = collector.save_last()
            self.signals.listener_event.emit({"kind": "fp_saved", "path": str(path)} if path
                                             else {"kind": "fp_missing"})
        except Exception as exc:
            self.logger.warning("False positive nije sačuvan: %s", exc)
            self.signals.listener_event.emit({"kind": "fp_error", "text": str(exc)})

    def _apply_hotkey(self) -> None:
        self._remove_hotkey()
        from app.system.hotkey import GlobalHotkey
        key = (getattr(self.settings, "trigger_key", "") or "").strip()
        if key:
            try:
                self._hotkey = GlobalHotkey(
                    on_press=lambda: self.signals.hotkey_pressed.emit(),
                    on_release=lambda: self.signals.hotkey_released.emit(),
                )
                self._hotkey.start(key)
                self.logger.info("Globalni taster registrovan: %s", key)
            except Exception as exc:
                self.logger.warning("Globalni taster nije registrovan (%s): %s", key, exc)
        if self.settings.false_positive_enabled:
            key = self.settings.false_positive_hotkey
            try:
                self._false_positive_hotkey = GlobalHotkey(
                    on_press=lambda: self.signals.false_positive_pressed.emit())
                self._false_positive_hotkey.start(key)
                self.logger.info("False positive taster registrovan: %s", key)
            except Exception as exc:
                self.logger.warning("False positive taster nije registrovan (%s): %s", key, exc)
                self.signals.listener_event.emit({"kind": "fp_error", "text": str(exc)})

    def _remove_hotkey(self) -> None:
        for name in ("_hotkey", "_false_positive_hotkey"):
            hotkey = getattr(self, name, None)
            if hotkey is not None:
                try:
                    hotkey.stop()
                except Exception:
                    pass
                setattr(self, name, None)

    def _open_dashboard(self) -> None:
        QDesktopServices.openUrl(QUrl("https://kortikbot.xyz/user/listener"))

    def _unlink_device(self) -> None:
        answer = QMessageBox.question(
            self,
            "Odjava uređaja",
            "Da li da uklonim lokalne kredencijale? Bot će prestati da prihvata komande sa ovog računara.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        self.heartbeat_timer.stop()
        self._restore_listening_pending = False
        if self.listener_service is not None:
            self._stop_listening()
        self.access_token = None
        self.token_expires_at = 0.0
        self.flow.unlink()
        self.code_label.setText("——————")
        self.open_dash_btn.setEnabled(False)
        self._set_status(self.conn_status, "Uređaj je odjavljen.", "ok")
        self.stack.setCurrentWidget(self.connect_page)
        self.logger.info("Uređaj odjavljen (lokalni kredencijali obrisani).")

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        try:
            self.heartbeat_timer.stop()
            self._remove_hotkey()
            service, self.listener_service = self.listener_service, None
            if service is not None:
                try:
                    service.capture.stop()
                except Exception:
                    pass
            self.runner.stop()
        except Exception:
            pass
        super().closeEvent(event)
