"""Header layout and shared settings dialog regressions."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QBoxLayout
from src.power_supply_control.generator import SignalMode
from src.power_supply_control.transport.serial_transport import GeneratorSerialSettings, SerialSettings
from src.power_supply_control.gui.generator_demo import GeneratorDemoWindow
from src.power_supply_control.gui.window import SettingsDialog
from src.power_supply_control.gui.theme import apply_theme


class ConnectionGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        apply_theme(self.app,"light")
        self.temp=tempfile.TemporaryDirectory()
        self.store=QSettings(str(Path(self.temp.name)/"settings.ini"),QSettings.Format.IniFormat)
        self.w=GeneratorDemoWindow(connection_store=self.store)
        self.w.show()
        self.app.processEvents()
        self.p=self.w.panel

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def test_header_visible_collapsed_and_marker_sync(self):
        p=self.p
        self.w.resize(1250,700)
        p.set_mode_collapsed(True)
        self.app.processEvents()
        self.assertTrue(p.sync.isVisible())
        self.assertTrue(p.invert.isVisible())
        self.assertFalse(p.sweep_marker_enabled.isVisible())
        self.assertTrue(p.mode_content.isHidden())
        p.sync.setChecked(False)
        p.sweep_button.click()
        self.app.processEvents()
        self.assertEqual(p._signal_mode, SignalMode.SWEEP)
        self.assertTrue(p.sweep_marker_enabled.isVisible())
        self.assertEqual(p.mode_row.direction(),QBoxLayout.Direction.LeftToRight)
        p.sweep_marker_enabled.click()
        self.assertTrue(p.sync.isChecked())
        self.assertFalse(p.sync.isEnabled())
        self.assertFalse(p._valid_draft.sync_enabled)
        self.assertTrue(p._valid_draft.effective_sync_enabled)
        p.continuous_button.click()
        self.assertFalse(p.sweep_marker_enabled.isVisible())
        self.assertFalse(p.sync.isChecked())
        self.assertTrue(p.sync.isEnabled())
        p.modulation_button.click()
        p.set_mode_collapsed(False)
        self.app.processEvents()
        self.assertTrue(p.runtime_controls.isHidden())
        self.w.resize(840,550)
        self.app.processEvents()
        self.assertEqual(
            self.w.scroll.horizontalScrollBar().maximum(), 0,
            f"viewport={self.w.scroll.viewport().width()}, panel={p.width()}, "
            f"minimum={p.minimumSizeHint().width()}, "
            f"output={p.output_card.minimumSizeHint().width()}, "
            f"memory={p.memory_card.minimumSizeHint().width()}, "
            f"mode={p.mode_card.minimumSizeHint().width()}, "
            f"preview={p.graph_card.minimumSizeHint().width()}")
        self.assertTrue(p.sync.isVisible())
        self.assertTrue(p.invert.isVisible())
        self.w.change_theme("Dark")
        self.assertTrue(p.sync.isVisible())

    def test_compact_layout_with_wider_native_controls(self):
        # Simulate larger native size hints without depending on a particular
        # Windows font installation or weakening the no-overflow assertion.
        p = self.p
        for button in p._mode_buttons.values():
            button.setMinimumWidth(140)
        p.preview_note.setMinimumWidth(300)
        p.preview_kind.setMinimumWidth(180)
        p.reset_view.setMinimumWidth(110)
        for key, width in zip(("mod_type", "am_source", "am_shape", "am_frequency", "am_depth"),
                              (250, 220, 250, 240, 230)):
            p._burst_fields[key].setMinimumWidth(width)
        self.w.resize(1650, 700)
        p.modulation_button.click()
        p.set_mode_collapsed(False)
        self.app.processEvents()
        self.assertEqual(p._burst_layout_key[1], 5)
        self.w.resize(840, 550)
        self.app.processEvents()
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(), 0)
        self.assertEqual(p.width(), self.w.scroll.viewport().width())
        self.assertLessEqual(p._burst_layout_key[1], 2)
        self.assertEqual(p.mode_nav.layout().direction(), QBoxLayout.Direction.TopToBottom)
        self.assertTrue(p._preview_header_wrapped)
        for control in (p.sync, p.invert, p.continuous_button, p.modulation_button,
                        p.preview_toggle, p.preview_kind, p.reset_view):
            self.assertTrue(control.isVisible())
        p.set_mode_collapsed(True)
        self.app.processEvents()
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(), 0)
        self.assertTrue(p.sync.isVisible())
        self.assertTrue(p.modulation_button.isVisible())
        p.set_mode_collapsed(False)
        self.w.resize(1650, 700)
        self.app.processEvents()
        self.assertEqual(p.mode_nav.layout().direction(), QBoxLayout.Direction.LeftToRight)
        self.assertEqual(p._burst_layout_key[1], 5)
        self.assertFalse(p._preview_header_wrapped)
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(), 0)

    def test_resize_updates_scroll_geometry_without_extra_event_pass(self):
        # A native resize can update the scroll area against the previous
        # (wide) layout before queued LayoutRequests from child cards arrive.
        p = self.p
        self.w.resize(1250, 700)
        p.modulation_button.click()
        p.set_mode_collapsed(False)
        self.app.processEvents()
        self.w.resize(840, 550)
        # Intentionally do NOT process events again: the completed resize
        # must already have committed the new hints and scrollbar geometry.
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(), 0)
        self.assertEqual(p.width(), self.w.scroll.viewport().width())
        self.assertLessEqual(p.minimumSizeHint().width(), p.width())
        self.assertTrue(p.sync.isVisible())
        self.assertTrue(p.invert.isVisible())
        self.app.processEvents()
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(), 0)
        self.w.resize(1250, 700)
        self.app.processEvents()
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(), 0)

    def test_real_minimum_width_is_not_overridden(self):
        from PySide6.QtCore import Qt
        p = self.p
        self.w.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        p.setMinimumWidth(900)
        self.w.resize(840, 550)
        self.app.processEvents()
        # The common main-window generator page may genuinely need a
        # horizontal scrollbar. Do not suppress it or forcibly clip controls.
        self.assertEqual(p.minimumWidth(), 900)
        self.assertGreaterEqual(p.width(), 900)
        self.assertGreater(self.w.scroll.horizontalScrollBar().maximum(), 0)
        p.setMinimumWidth(0)
        self.w.resize(1250, 700)
        self.app.processEvents()
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(), 0)

    def test_shared_settings_and_persistence(self):
        g=self.w.connection_settings
        dialog=SettingsDialog(g,False,self.w)
        self.assertEqual(dialog.baud.currentText(),"115200")
        self.assertEqual(dialog.parity.currentText(),"8N1")
        self.assertEqual(dialog.handshake.currentText(),"None")
        self.assertEqual(dialog.poll_delay.currentData(),500)
        dialog.baud.setCurrentText("57600")
        dialog.parity.setCurrentText("7E1")
        dialog.handshake.setCurrentText("RTS/CTS")
        dialog.scpi_delay.setValue(200)
        dialog.poll_delay.setCurrentIndex(dialog.poll_delay.findData(250))
        settings=dialog.values()
        self.assertEqual(settings,replace(g,baudrate=57600,bytesize=7,parity="E",
                                          handshake="RTS/CTS",scpi_delay_ms=200,polling_delay_ms=250))
        dialog.deleteLater()
        self.w.apply_connection_settings(settings)
        self.assertEqual(self.w.active_connection_settings,g)
        self.assertIn("115200",self.w.connection_summary.text())
        self.assertEqual(self.w._read_connection_settings("COM19"),settings)
        self.assertEqual(self.w._read_connection_settings("COM20"),GeneratorSerialSettings("COM20"))
        self.w.disconnect_sim()
        self.w.connect_sim()
        self.assertEqual(self.w.active_connection_settings,settings)
        self.assertIn("57600 · 7E1 · RTS/CTS",self.w.connection_summary.text())
        other=GeneratorDemoWindow(connection_store=self.store)
        try:
            self.assertEqual(other.connection_settings,settings)
        finally:
            other.close()
            other.deleteLater()
        # Original PSU window retains its own data bits, rates and return format.
        psu=SerialSettings("COM35")
        dialog=SettingsDialog(psu,True,self.w)
        s,animate,mode,delay=dialog.values()
        self.assertEqual(replace(s,port=psu.port),psu)
        self.assertTrue(animate)
        self.assertEqual(dialog.parity.currentText(),"8N2")
        self.assertEqual(dialog.baud.findText("115200"),-1)
        dialog.deleteLater()


if __name__=="__main__":
    unittest.main()
