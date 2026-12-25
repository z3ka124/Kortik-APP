import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


@unittest.skipUnless(QApplication, "PySide6 is required for the Listener UI")
class ListenerPairingUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from app.config import AppPaths, Settings
        from app.ui.main_window import MainWindow

        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        with patch.object(MainWindow, "_check_updates"):
            self.window = MainWindow(
                AppPaths.build(Path(data.name)).ensure(), Settings(language="en"), Mock(),
                Mock(load=Mock(return_value={})), Mock(), Mock(), logging.getLogger(__name__),
            )
        self.addCleanup(self.window.close)
        self.window.show()
        self.app.processEvents()

    def test_pairing_code_copy_and_expiry(self):
        self.assertIs(self.window.stack.currentWidget(), self.window.connect_page)
        self.assertFalse(self.window.copy_code_btn.isEnabled())
        self.window._on_pairing_code({
            "user_code": "K7M2QP",
            "verification_uri": "https://example.invalid/listener",
            "expires_in": 120,
        })
        self.assertEqual(self.window.code_label.text().replace(" ", ""), "K7M2QP")
        self.window.copy_code_btn.click()
        self.assertEqual(self.app.clipboard().text(), "K7M2QP")
        self.window._on_pairing_code({"seconds_left": 0})
        self.assertFalse(self.window.copy_code_btn.isEnabled())
        self.assertFalse(self.window.open_dash_btn.isEnabled())
        self.assertIn("expired", self.window.conn_status.text())

    def test_advanced_settings_and_language(self):
        from app.i18n import i18n, tr

        self.window.stack.setCurrentWidget(self.window.dashboard_scroll)
        self.app.processEvents()
        self.assertTrue(self.window.advanced_box.isHidden())
        self.assertTrue(self.window.advanced_tools.isHidden())
        self.assertTrue(self.window.local_mode.isVisible())
        self.assertTrue(self.window.mic_combo.isVisible())
        self.window.advanced_toggle.click()
        self.assertFalse(self.window.advanced_box.isHidden())
        self.assertFalse(self.window.advanced_tools.isHidden())
        self.assertEqual(self.window.settings.view_mode, "advanced")
        i18n.set_language("sr")
        self.assertEqual(self.window.advanced_toggle.text(), tr("view_advanced"))
        self.assertNotEqual(self.window.advanced_toggle.text(), "Advanced")

    def test_basic_save_leaves_advanced_edits_untouched(self):
        from app.config import load_settings

        self.window.stack.setCurrentWidget(self.window.dashboard_scroll)
        self.window.advanced_toggle.click()
        self.window.sens_slider.setValue(25)
        self.window.basic_toggle.click()
        self.window.cloud_mode.click()
        self.window.mic_combo.addItem("Fixture microphone", "99")
        self.window.mic_combo.setCurrentIndex(self.window.mic_combo.count() - 1)
        self.window.save_btn.click()
        saved = load_settings(self.window.paths)
        self.assertEqual((saved.view_mode, saved.stt_mode, saved.mic_device), ("basic", "cloud", "99"))
        self.assertEqual(saved.sensitivity, 0.75)
        self.assertEqual(self.window.sens_slider.value(), 25)
        self.window.advanced_toggle.click()
        self.assertTrue(self.window.cloud_model_combo.isVisible())
        self.assertFalse(self.window.model_size_combo.isVisible())
        self.window.save_btn.click()
        self.assertEqual(load_settings(self.window.paths).sensitivity, 0.25)

    def test_history_keeps_only_safe_fields_for_the_current_session(self):
        history = self.window.command_history
        payload = {
            "status": "missing_permission",
            "message": "unfiltered data should stay out of history",
            "_history_command": "play",
            "_latency_ms": 41,
            "_history_generation": history.generation,
        }
        self.window._on_command_result(payload)
        entry = history.results.item(0).text()
        self.assertIn("Play", entry)
        self.assertIn("41 ms", entry)
        self.assertNotIn(payload["message"], entry)
        history.clear()
        self.window._on_command_result(payload)
        self.assertEqual(history.results.count(), 0)
        self.assertFalse(self.window.settings.diagnostic_phrases_enabled)
