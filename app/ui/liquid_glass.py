"""Listener materials and the native Windows acrylic backdrop."""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QGuiApplication, QImageReader, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QWidget

_DARK_FRAME = 20  # DWMWA_USE_IMMERSIVE_DARK_MODE
_SYSTEM_BACKDROP = 38  # DWMWA_SYSTEMBACKDROP_TYPE
_ACRYLIC = 3  # DWMSBT_TRANSIENTWINDOW
_NO_BACKDROP = 1  # DWMSBT_NONE


class _Margins(ctypes.Structure):
    _fields_ = [(edge, ctypes.c_int) for edge in ("left", "right", "top", "bottom")]


def enable_desktop_acrylic(window: QWidget) -> bool:
    """Keep native window controls and let DWM composite the client backdrop."""
    if (
        sys.platform != "win32"
        or sys.getwindowsversion().build < 22621
        or QGuiApplication.platformName() != "windows"
    ):
        return False

    try:
        dwm = ctypes.WinDLL("dwmapi")
        set_attribute = dwm.DwmSetWindowAttribute
        set_attribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        set_attribute.restype = ctypes.c_long
        extend_frame = dwm.DwmExtendFrameIntoClientArea
        extend_frame.argtypes = [wintypes.HWND, ctypes.POINTER(_Margins)]
        extend_frame.restype = ctypes.c_long
    except (OSError, AttributeError):
        return False

    # Set the alpha format before Qt creates the native window. Leaving the
    # standard Windows frame in place preserves Snap, resize and caption buttons.
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    handle = int(window.winId())

    def attribute(key: int, value: int) -> int:
        return set_attribute(handle, key, ctypes.byref(ctypes.c_int(value)), ctypes.sizeof(ctypes.c_int))

    attribute(_DARK_FRAME, 1)
    if attribute(_SYSTEM_BACKDROP, _ACRYLIC) == 0:
        if extend_frame(handle, ctypes.byref(_Margins(-1, -1, -1, -1))) == 0:
            return True
        attribute(_SYSTEM_BACKDROP, _NO_BACKDROP)

    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
    window.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
    return False


def _wallpaper_path() -> str:
    try:
        fetch = ctypes.WinDLL("user32").SystemParametersInfoW
        fetch.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
        fetch.restype = wintypes.BOOL
        path = ctypes.create_unicode_buffer(260)
        if fetch(0x0073, len(path), path, 0) and path.value and not path.value.startswith("\\\\"):
            return path.value
    except (AttributeError, OSError):
        pass
    return ""


class GlassRim(QWidget):
    """Add a refracted wallpaper rim over the live DWM background."""

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._wallpaper = QPixmap()
        self._source = None
        window.installEventFilter(self)
        window.windowHandle().screenChanged.connect(lambda _screen: self.update())
        self.setGeometry(window.rect())
        self.raise_()

    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if watched is self.parentWidget():
            if kind == QEvent.Type.Show:
                self._load_wallpaper()
            elif kind == QEvent.Type.Resize:
                self.setGeometry(watched.rect())
            elif kind == QEvent.Type.Move:
                self.update()
        return False

    def _load_wallpaper(self) -> None:
        path = _wallpaper_path()
        try:
            stamp = Path(path).stat().st_mtime_ns if path else None
        except OSError:
            stamp = None
        source = (path, stamp)
        if source == self._source:
            return
        self._source = source
        self._wallpaper = QPixmap()
        if stamp is not None:
            reader = QImageReader(path)
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid():
                reader.setScaledSize(size.scaled(QSize(1000, 720), Qt.AspectRatioMode.KeepAspectRatio))
                self._wallpaper = QPixmap.fromImage(reader.read())
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        w, h = self.width(), self.height()
        if w < 32 or h < 32:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        path = QPainterPath()
        path.addRoundedRect(QRectF(1.5, 1.5, w - 3, h - 3), 12, 12)
        screen = self.screen()
        if screen and not self._wallpaper.isNull():
            screen_rect = screen.geometry()
            fill = self._wallpaper.size().scaled(screen_rect.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding)
            origin = self.mapFromGlobal(screen_rect.center())
            target = QRectF(origin.x() - fill.width() / 2, origin.y() - fill.height() / 2, fill.width(), fill.height())
            source = QRectF(self._wallpaper.rect())
            painter.setOpacity(0.25)
            painter.setClipPath(path)
            for band, shift in (
                (QRect(1, 1, w - 2, 7), QPoint(0, -9)),
                (QRect(1, h - 8, w - 2, 7), QPoint(0, 9)),
                (QRect(1, 8, 7, h - 16), QPoint(-9, 0)),
                (QRect(w - 8, 8, 7, h - 16), QPoint(9, 0)),
            ):
                painter.save()
                painter.setClipRect(band, Qt.ClipOperation.IntersectClip)
                painter.drawPixmap(target.translated(shift.x(), shift.y()), self._wallpaper, source)
                painter.restore()
            painter.setClipping(False)
            painter.setOpacity(1)

        gloss = QLinearGradient(0, 0, w, h)
        gloss.setColorAt(0, QColor(255, 255, 255, 188))
        gloss.setColorAt(0.36, QColor(238, 247, 255, 54))
        gloss.setColorAt(0.65, QColor(205, 230, 255, 48))
        gloss.setColorAt(1, QColor(230, 248, 255, 138))
        painter.setPen(QPen(QBrush(gloss), 1.2))
        painter.drawPath(path)
        painter.end()


STYLE = """
QWidget { color: #f8f4ff; font-family: "Segoe UI"; font-size: 14px; }
QMainWindow#listenerWindow {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #2c204b, stop:0.55 #171127, stop:1 #1f2146);
}
QMainWindow#listenerWindow[acrylic="true"] {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
        stop:0 rgba(72,73,93,54), stop:0.48 rgba(18,20,29,54), stop:1 rgba(35,59,76,60));
}
QStackedWidget#listenerStack, QScrollArea#listenerScroll, QWidget#listenerViewport,
QWidget#listenerDashboard, QWidget#listenerPairing { background: transparent; border: none; }
QDialog, QMessageBox { background: #211831; }
QLabel { background: transparent; }
QLabel#title { font-size: 29px; font-weight: 700; color: #fffaff; }
QLabel#sectionTitle { font-size: 17px; font-weight: 650; color: #f5edff; }
QLabel#subtitle { color: #eae1fa; }
QLabel#code {
    background: rgba(14,9,32,154); border: 1px solid rgba(224,204,255,110);
    border-top-color: rgba(232,223,255,164); border-radius: 13px;
    font-size: 31px; font-weight: 700; letter-spacing: 6px; color: #f1eaff; padding: 10px;
}
QLabel#pill {
    background: rgba(188,158,238,52); color: #f0e6ff; border: 1px solid rgba(230,212,255,92);
    border-radius: 13px; padding: 6px 10px;
}
QLabel#ok { color: #b2f0d8; }
QLabel#warn { color: #ffe1ae; }
QLabel#err { color: #ffc2d0; }
QWidget#glassPanel, QGroupBox {
    background: qlineargradient(x1:0,y1:0,x2:0.95,y2:1,
        stop:0 rgba(45,48,67,166), stop:0.32 rgba(23,26,40,163), stop:1 rgba(22,32,45,163));
    border: 1px solid rgba(214,223,245,122); border-top-color: rgba(248,247,255,211);
    border-bottom-color: rgba(177,199,234,127); border-radius: 19px;
}
QGroupBox { margin-top: 13px; padding: 11px; font-weight: 650; }
QGroupBox::title {
    subcontrol-origin: margin; left: 15px; padding: 3px 9px; color: #fff9ff;
    background: rgba(30,19,55,220); border-radius: 8px;
}
QPushButton {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #e5d7ff, stop:0.5 #bda9fa, stop:1 #bdcfff);
    color: #21153b; border: 1px solid #e4daff; border-top-color: #fff7ff;
    border-radius: 10px; padding: 8px 14px; font-weight: 650;
}
QPushButton:hover { background: #dfd1ff; }
QPushButton:pressed { background: #b59ce9; }
QPushButton:disabled, QPushButton#ghost:disabled {
    background: rgba(114,96,145,66); border-color: rgba(181,161,213,55); color: #bbb0d0;
}
QPushButton#ghost, QToolButton {
    background: qlineargradient(x1:0,y1:0,x2:0.7,y2:1, stop:0 rgba(193,166,244,68), stop:1 rgba(74,53,118,94));
    color: #f6eeff; border: 1px solid rgba(220,195,255,99); border-top-color: rgba(240,223,255,147);
    border-radius: 10px; padding: 8px 12px;
}
QPushButton#ghost:hover, QToolButton:hover { background: rgba(181,151,239,95); border-color: #bea5ed; }
QPushButton#glassSegment, QPushButton#modeChoice {
    background: rgba(30,19,55,170); color: #f5edff;
    border: 1px solid rgba(215,193,255,108); border-top-color: rgba(234,216,255,160);
    border-radius: 11px; padding: 7px 14px;
}
QPushButton#modeChoice { min-height: 28px; border-radius: 12px; font-size: 15px; }
QPushButton#glassSegment:hover, QPushButton#modeChoice:hover { background: rgba(139,102,201,174); }
QPushButton#glassSegment:checked, QPushButton#modeChoice:checked {
    background: qlineargradient(x1:0,y1:0,x2:0.8,y2:1, stop:0 #ebddff, stop:0.6 #c7b3fb, stop:1 #b9cef9);
    color: #241640; border-color: #f8edff;
}
QPushButton#glassSegment:focus, QPushButton#modeChoice:focus { border: 2px solid #91e9ff; padding: 6px 13px; }
QLineEdit, QComboBox, QListWidget, QPlainTextEdit, QTextEdit {
    background: rgba(22,13,43,154); color: #f9f4ff; border: 1px solid rgba(217,195,255,93);
    border-radius: 9px; padding: 7px; selection-background-color: #7353b1; selection-color: #ffffff;
}
QComboBox QAbstractItemView { background: #302044; selection-background-color: #684e96; color: #f8f1ff; }
QPushButton:focus, QPushButton#ghost:focus, QToolButton:focus, QComboBox:focus, QLineEdit:focus,
QCheckBox:focus, QSlider:focus, QListWidget:focus { border-color: #e2ceff; }
QProgressBar { background: rgba(15,10,33,150); border: none; border-radius: 4px; }
QProgressBar::chunk { background: #bbabff; border-radius: 4px; }
QSlider::groove:horizontal { height: 4px; background: rgba(190,166,231,90); border-radius: 2px; }
QSlider::sub-page:horizontal { background: #b0a1f4; border-radius: 2px; }
QSlider::handle:horizontal { background: #ece3ff; width: 14px; margin: -5px 0; border-radius: 7px; }
QCheckBox::indicator {
    width: 15px; height: 15px; border: 1px solid #b9a7d5; border-radius: 4px; background: rgba(30,19,57,165);
}
QCheckBox::indicator:checked { background: #cbb8ff; border: 4px solid #7357a6; width: 9px; height: 9px; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 2px; }
QScrollBar::handle:vertical { background: rgba(193,167,239,130); border-radius: 4px; min-height: 28px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""
