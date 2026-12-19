"""Offscreen end-to-end GUI tests using isolated simulated instruments."""
import os
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from time import monotonic

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt, QSettings, QPoint
    from tempfile import TemporaryDirectory
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QBoxLayout, QFileDialog, QWidget, QFrame
except ImportError:
    QApplication = None

if QApplication is not None:
    from src.power_supply_control.gui.demo import DEMO_PORTS, DemoTransport
    from src.power_supply_control.gui.theme import apply_theme, current_theme, themed, POWER, OFF_RED, GREEN, UNKNOWN_GRAY
    from src.power_supply_control.gui.window import MainWindow, SettingsDialog
    from src.power_supply_control.gui.widgets import DEVICE_ROLE, TRIP_ROLE
    from src.power_supply_control.sessions import PollingMode, FAST_DELAYS_MS, SLOW_DELAYS_MS
    from src.power_supply_control.sessions import DeviceManager, SessionStatus
    from src.power_supply_control.transport.base import TransportError

    class RecordingDemo(DemoTransport):
        def __init__(self, settings):
            super().__init__(settings)
            self.commands = []
            self.fail = False

        def write(self, cmd):
            self.commands.append(cmd)
            super().write(cmd)

        def query(self, cmd):
            self.commands.append(cmd)
            if self.fail:
                raise TransportError("Simulated broken connection")
            return super().query(cmd)


@unittest.skipIf(QApplication is None, "Install PySide6 from requirements.txt for GUI tests.")
class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        apply_theme(cls.app)

    def setUp(self):
        self.created = {}
        def factory(settings):
            instrument = RecordingDemo(settings)
            self.created[settings.port] = instrument
            return instrument
        self.manager = DeviceManager(transport_factory=factory, poll_interval=0.1)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.log_directory = Path(temp.name)/"logs"
        self.window = MainWindow(self.manager, lambda: DEMO_PORTS, demo=True, log_directory=self.log_directory)
        self.window.animate = False  # Most tests exercise behavior without display dwell.
        self.window._confirm = lambda *args: True
        self.window.show()
        self.addCleanup(self.cleanup)
        QTest.qWait(30)

    def cleanup(self):
        self.window._confirm = lambda *args: True
        self.window.close()
        timeout = monotonic() + 5
        while any(self.manager.get(s.port).alive for s in self.manager.snapshots()) and monotonic() < timeout:
            QTest.qWait(20)
        self.assertEqual(self.manager.close(timeout=2), ())
        QTest.qWait(100)
        self.window.deleteLater()
        QTest.qWait(20)

    def wait(self, predicate, message="GUI condition", timeout=5):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if predicate():
                return
            QTest.qWait(20)
        self.fail(f"Timed out: {message}")

    def click(self, widget):
        self.assertTrue(widget.isEnabled(), f"Disabled widget: {widget.text()}")
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)

    def connect(self, port, *, auto=False):
        if auto is not None:
            self.window.auto_refresh.setChecked(auto)
        index = self.window.ports.findData(port)
        self.assertGreaterEqual(index, 0)
        self.window.ports.setCurrentIndex(index)
        self.click(self.window.connect_button)

    def ready(self, port, *, auto=False):
        self.connect(port, auto=auto)
        self.wait(lambda: port in self.window._device_ports, f"{port} READY")
        self.select(port)
        self.wait(lambda: self.window._usable(self.manager.get(port).snapshot), "usable state")

    def select(self, port):
        row = self.window._device_ports.index(port)
        self.window.devices.setCurrentRow(row)
        QTest.qWait(40)

    def field(self, edit, value):
        edit.setFocus()
        edit.selectAll()
        QTest.keyClicks(edit, str(value))

    def test_get_and_compact_protection_controls(self):
        self.ready("COM35")
        w = self.window
        s = self.manager.get("COM35")
        d = self.created["COM35"]
        self.field(w.voltage, "20")
        self.field(w.current, "1")
        n = len(d.commands)
        self.click(w.get)
        self.wait(lambda: not w._draft_dirty and w.get.isEnabled())
        self.assertEqual((w.voltage.text(), w.current.text()), ("12", "0.5"))
        self.assertFalse(any(c.startswith(("APPL ", "VOLT ", "CURR ", "OUTP ")) for c in d.commands[n:]))
        self.assertTrue(w.protection_content.isHidden())
        self.click(w.protection_toggle)
        self.assertFalse(w.protection_content.isHidden())
        self.assertTrue(w.cc_enabled.isChecked())
        self.assertEqual(w.cc_timeout.value(), 10)
        self.assertFalse(w.ocp.isEnabled())
        self.assertEqual(w.ocp.text(), "N/A")
        self.field(w.ovp, "15")
        self.click(w.ovp_enabled)
        self.click(w.protection_set)
        self.wait(lambda: not w._protection_dirty and w.protection_set.isEnabled())
        self.assertTrue(s.snapshot.protection.hardware.ovp_enabled)
        self.assertEqual(d.ovp, 15)
        self.assertEqual(w.voltage.width(), w.current.width())
        self.assertLessEqual(w.metrics["voltage"].parentWidget().height(), 65)
        self.ready("COM37")
        self.assertTrue(w.ocp.isEnabled())
        self.assertFalse(w.ovp_enabled.isChecked())
        self.assertEqual(w.cc_timeout.value(), 10)

    def test_independent_output_and_protection_drafts(self):
        self.ready("COM37")
        w = self.window
        d = self.created["COM37"]
        self.click(w.protection_toggle)
        self.assertEqual(w.protection_badges["ovp"].text(), "OVP OFF")
        self.assertEqual(w.protection_badges["ocp"].text(), "OCP OFF")
        self.assertEqual(w.protection_badges["cc"].text(), "CC 10 ms")
        old = (d.ovp, d.ocp)
        self.field(w.voltage, "4.5")
        self.field(w.current, ".15")
        n = len(d.commands)
        self.click(w.apply)
        self.wait(lambda: not w._draft_dirty and w.apply.isEnabled())
        self.assertEqual((w.ovp.text(), w.ocp.text()), ("5", "0.15"))
        self.assertEqual((d.ovp, d.ocp), old)
        self.assertTrue(w._protection_dirty)
        self.assertEqual(w.protection_badges["ovp"].text(), "OVP OFF")
        self.assertFalse(any(c.startswith(("VOLT:PROT", "CURR:PROT")) for c in d.commands[n:]))
        self.click(w.ovp_enabled)
        self.click(w.ocp_enabled)
        self.assertTrue(w.apply.isEnabled())
        self.click(w.protection_set)
        self.wait(lambda: not w._protection_dirty and w.protection_set.isEnabled())
        self.assertEqual((d.ovp, d.ocp), (5, .15))
        self.assertEqual(w.protection_badges["ovp"].text(), "OVP 5 V")
        self.assertEqual(w.protection_badges["ocp"].text(), "OCP 0.15 A")
        self.click(w.auto_thresholds)
        self.field(w.voltage, "4")
        self.click(w.apply)
        self.wait(lambda: not w._draft_dirty and w.apply.isEnabled())
        self.assertEqual(w.ovp.text(), "5")
        self.assertFalse(w.auto_thresholds.isChecked())
        self.field(w.ovp, "18")
        self.click(w.get)
        self.wait(lambda: w.get.isEnabled())
        self.assertEqual(w.ovp.text(), "18")
        self.click(w.protection_get)
        self.wait(lambda: not w._protection_dirty and w.protection_get.isEnabled())
        self.assertEqual(w.ovp.text(), "5")
        self.assertFalse(w.auto_thresholds.isChecked())
        self.click(w.protection_toggle)
        self.assertTrue(w.protection_content.isHidden())
        self.assertTrue(w.protection_badges["ovp"].isVisible())

    def test_protection_collapse_preference_restored_both_states(self):
        with TemporaryDirectory() as folder:
            filename = folder + "/gui.ini"
            for initial in (False, True):
                settings = QSettings(filename, QSettings.Format.IniFormat)
                self.window.theme_settings = settings
                self.window._collapse_protection(initial)
                settings.sync()
                manager = DeviceManager(transport_factory=DemoTransport)
                other = MainWindow(manager, lambda: DEMO_PORTS, demo=True,
                                   theme_settings=QSettings(filename, QSettings.Format.IniFormat),
                                   log_directory=Path(folder)/"logs")
                try:
                    self.assertEqual(other.protection_content.isHidden(), initial)
                    self.assertEqual(other.protection_toggle.arrowType(),
                                     Qt.ArrowType.RightArrow if initial else Qt.ArrowType.DownArrow)
                    other._collapse_protection(not initial)
                    settings.sync()
                    self.assertEqual(settings.value("protection_collapsed", type=bool), not initial)
                finally:
                    other.close()
                    manager.close()
                    other.deleteLater()
                    QTest.qWait(30)
            self.window.theme_settings = None

    def test_trip_visible_when_protection_collapsed_and_reset_off(self):
        self.ready("COM35")
        w = self.window
        s = self.manager.get("COM35")
        d = self.created["COM35"]
        self.assertTrue(w.protection_content.isHidden())
        self.click(w.power_button)
        self.wait(lambda: d.output)
        d.resistance_override = 2
        self.wait(lambda: w.metrics["mode"].text() == "TRIPPED" and not d.output)
        self.assertFalse(w.power_button.isEnabled())
        self.assertTrue(w.reset_trip_button.isVisible())
        self.assertIn("TRIPPED", w.devices.item(0).data(DEVICE_ROLE)[2])
        self.assertEqual(w.devices.item(0).data(TRIP_ROLE),
                         ("CC PROTECTION TRIPPED", "Output OFF · confirmed", True))
        self.assertGreater(w.devices.item(0).sizeHint().height(), 83)
        self.click(w.reset_trip_button)
        self.wait(lambda: s.snapshot.protection.trip_reason is None and w.power_button.isEnabled())
        self.assertFalse(d.output)
        self.assertIsNone(w.devices.item(0).data(TRIP_ROLE))

    def test_settings_delay_lists_and_new_session_independence(self):
        w = self.window
        dialog = SettingsDialog(w.settings, True, w)
        self.assertEqual(dialog.poll_mode.currentData(), PollingMode.SLOW)
        self.assertEqual(dialog.poll_delay.currentData(), 1000)
        self.assertEqual(tuple(dialog.poll_delay.itemData(i) for i in range(dialog.poll_delay.count())), SLOW_DELAYS_MS)
        dialog.poll_mode.setCurrentIndex(dialog.poll_mode.findData(PollingMode.FAST))
        self.assertEqual(tuple(dialog.poll_delay.itemData(i) for i in range(dialog.poll_delay.count())), FAST_DELAYS_MS)
        self.assertEqual(dialog.poll_delay.currentData(), 250)
        dialog.poll_delay.setCurrentIndex(dialog.poll_delay.findData(20))
        w.settings, w.animate, w.poll_mode, w.poll_interval = dialog.values()
        w.animate = False
        self.ready("COM35")
        dialog.poll_mode.setCurrentIndex(dialog.poll_mode.findData(PollingMode.SLOW))
        w.settings, w.animate, w.poll_mode, w.poll_interval = dialog.values()
        w.animate = False
        self.ready("COM37")
        a,b = self.manager.get("COM35"), self.manager.get("COM37")
        self.assertEqual((a.poll_mode, a.poll_interval), (PollingMode.FAST, .02))
        self.assertEqual((b.poll_mode, b.poll_interval), (PollingMode.SLOW, 1.))
        dialog.deleteLater()

    def test_device_cards_show_live_measurements_on_inactive_device_and_when_off(self):
        w = self.window
        self.ready("COM35")
        a = self.manager.get("COM35")
        self.assertEqual(w.devices.item(0).data(DEVICE_ROLE)[4:], ("0.000 V", "0.000 A"))
        st = a.snapshot.state
        a.set_output(True, confirm_output_on=True, expected_voltage=st.voltage_setpoint,
                     expected_current=st.current_limit, expected_range=st.output_range).result(2)
        self.ready("COM37")
        self.select("COM37")
        self.wait(lambda: w.devices.item(0).data(DEVICE_ROLE)[4] == "12.000 V")
        old = w.devices.item(0).data(DEVICE_ROLE)[4:]
        a.set_setpoints(voltage=4, current=.2, allow_live=True).result(2)
        self.wait(lambda: w.devices.item(0).data(DEVICE_ROLE)[4] == "4.000 V")
        self.assertNotEqual(w.devices.item(0).data(DEVICE_ROLE)[4:], old)
        self.assertEqual(w._selected, "COM37")
        a.set_output(False).result(2)
        self.wait(lambda: w.devices.item(0).data(DEVICE_ROLE)[4:] == ("0.000 V", "0.000 A"))

    def test_narrow_window_and_compact_buttons(self):
        w = self.window
        self.ready("COM35")
        w.resize(1220, 890)
        QTest.qWait(80)
        w.plot.mode.setCurrentIndex(w.plot.mode.findData("last"))
        QTest.qWait(50)
        hello_width = w.hello.width()
        beep_width = w.beep.width()
        self.assertLessEqual(w.hello.height(), 31)
        self.assertLessEqual(w.beep.height(), 31)
        self.assertEqual(w.power_button.height(), 108)
        self.assertEqual((w.output_badge.width(), w.output_badge.height()), (30, 30))
        self.assertEqual((w.voltage.width(), w.current.width(), w.apply.width()), (86, 86, 52))
        self.assertEqual(w.read_memory.text(), "Refresh")
        self.assertLess(w.metrics["mode"].parentWidget().width(), w.metrics["power"].parentWidget().width())
        self.assertEqual(w.power_button.width(), 125)
        self.assertEqual(w.output_badge.toolTip(), "OUTPUT OFF")
        self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(OFF_RED))
        for widget in (w.plot.run_button, w.plot.stop_button, w.plot.clear_button):
            self.assertFalse(widget.icon().isNull())
            self.assertLessEqual(widget.height(), 31)
        w.resize(1024, 720)
        QTest.qWait(80)
        self.assertEqual(w.controls_layout.direction(), QBoxLayout.Direction.LeftToRight)
        self.assertEqual(w.output_card.y(), w.memory_card.y())
        self.assertLess(w.applied.mapTo(w, w.applied.rect().center()).y(),
                        w.voltage.mapTo(w, w.voltage.rect().center()).y())
        w.resize(850, 720)
        QTest.qWait(100)
        self.assertEqual(w.width(), 850)
        self.assertLessEqual(w.hello.width(), 125)
        self.assertLessEqual(w.beep.width(), 125)
        self.assertLessEqual(w.apply.width(), 125)
        self.assertLessEqual(w.stack.currentWidget().widget().width(), w.stack.currentWidget().viewport().width())
        # Test every filter at narrow width, including the date selectors.
        for mode in ("range", "all", "last"):
            w.plot.mode.setCurrentIndex(w.plot.mode.findData(mode))
            QTest.qWait(40)
            self.assertLessEqual(w.stack.currentWidget().widget().width(), w.stack.currentWidget().viewport().width())
            self.assertLess(w.plot.save_csv_button.mapTo(w.plot, w.plot.save_csv_button.rect().topRight()).x(), w.plot.width())
        w.resize(1220, 890)
        QTest.qWait(100)
        self.assertEqual(w.hello.width(), hello_width)
        self.assertEqual(w.beep.width(), beep_width)

    def test_compact_start_header_and_adaptive_metric_fonts(self):
        w = self.window
        screen = w.screen().availableGeometry()
        self.assertEqual(w.width(), max(850, min(980, screen.width() - 20)))
        self.assertEqual(w.height(), max(560, min(700, screen.height() - 55)))
        w.resize(980, 700)
        self.ready("COM35")
        QTest.qWait(100)
        self.assertEqual((w.width(), w.height()), (980, 700))
        self.assertEqual(w.controls_layout.direction(), QBoxLayout.Direction.LeftToRight)
        self.assertEqual(w.output_card.y(), w.memory_card.y())
        self.assertEqual(w.metadata.toolTip(),
                         "Agilent Technologies · COM35 · 9600 baud · 8N2 · SLOW / 100 ms")
        self.assertEqual(w.firmware_label.toolTip(), "FW DEMO")
        self.assertEqual(w.firmware_label.text(), "FW DEMO")
        self.assertNotIn("FW", w.metadata.text())
        center = lambda x: x.mapTo(w, x.rect().center()).y()
        self.assertLess(center(w.metadata), center(w.firmware_label))
        for widget in (w.hello, w.beep, w.output_badge):
            self.assertLessEqual(abs(center(widget) - center(w.model_label)), 2)
        for width, size in ((980, 25), (920, 20), (850, 17), (980, 25)):
            w.resize(width, 700)
            QTest.qWait(80)
            self.assertEqual(w.width(), width)
            for value in w.metrics.values():
                self.assertEqual(value.font().pixelSize(), size)
            detail = w.stack.currentWidget()
            self.wait(lambda: detail.widget().width() <= detail.viewport().width(),
                      f"detail panel reflows at {width}px", timeout=2)
        mode = w.metrics["mode"]
        self.window.timer.stop()
        try:
            mode.setText("UNREGULATED")
            self.assertLess(mode.font().pixelSize(), 25)
            self.assertLessEqual(mode.fontMetrics().horizontalAdvance(mode.text()),
                                 mode.contentsRect().width())
            mode.setText("OFF")
            self.assertEqual(mode.font().pixelSize(), 25)
        finally:
            self.window.timer.start()
        self.ready("COM37")
        self.assertIn("COM37", w.metadata.toolTip())
        self.assertNotIn("COM35", w.metadata.toolTip())
        self.assertEqual(w.firmware_label.toolTip(), "FW DEMO")

    def test_output_setpoint_text_bold_in_both_themes(self):
        w = self.window
        self.ready("COM35")
        for mode in ("light", "dark"):
            w.theme_buttons[mode].click()
            QTest.qWait(40)
            self.assertTrue(w.voltage.font().bold())
            self.assertTrue(w.current.font().bold())
            self.assertEqual((w.voltage.width(), w.current.width()), (86, 86))
        self.field(w.voltage, "3.3")
        self.field(w.current, "0.4")
        self.assertTrue(w.voltage.font().bold())
        self.assertTrue(w.current.font().bold())
        self.assertTrue(w.voltage.property("dirty"))
        self.assertTrue(w.current.property("dirty"))
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        self.assertTrue(w.voltage.font().bold())
        self.assertFalse(w.voltage.property("dirty"))

    def test_file_dialog_import_and_requested_tooltips_removed(self):
        w = self.window
        # Daily logging starts without a save dialog.
        with patch.object(QFileDialog, "getSaveFileName", side_effect=AssertionError("No log dialog")):
            self.assertTrue(w.log_checkbox.isChecked())
            self.assertTrue(w.events_only_checkbox.isChecked())
            self.wait(lambda: self.manager.activity_log.status.phase == "running")
        self.assertTrue(w.archives_button.isVisible())
        self.click(w.archives_button)
        self.assertTrue(w._archive_dialog.isVisible())
        self.assertTrue(w._archive_dialog.open_csv_button.isEnabled())
        w._archive_dialog.close()
        self.ready("COM35")
        controls = [w.connect_button, w.disconnect_button, *w.theme_buttons.values(),
                    w.power_button, w.apply, w.voltage, w.current,
                    w.recall, w.read_memory, w.memory_slot]
        for widget in controls:
            self.assertEqual(widget.toolTip(), "", str(widget))
        self.assertEqual(w.devices.item(0).toolTip(), "")
        for i in range(w.memory_slot.count()):
            self.assertFalse(w.memory_slot.itemData(i, Qt.ItemDataRole.ToolTipRole))
        for widget in w.findChild(QFrame, "sidebar").findChildren(QWidget):
            self.assertEqual(widget.toolTip(), "", str(widget))
        for widget in w.plot.findChildren(QWidget):
            if widget.isVisible():
                self.assertEqual(widget.toolTip(), "", str(widget))
        self.assertIn("Recall may briefly energize", w.auto_refresh.toolTip())
        self.assertIn("energize", w.unloaded.toolTip())

    def test_log_checkbox_stop_and_close_flush(self):
        w = self.window
        self.wait(lambda: self.manager.activity_log.status.phase == "running")
        self.assertTrue(w.log_checkbox.isChecked())
        self.assertTrue(w.events_only_checkbox.isChecked())
        self.ready("COM35")
        path = Path(self.manager.activity_log.status.path)
        self.assertEqual(path.parent, self.log_directory)
        self.assertRegex(path.name, r"^PowerSupplyControl_\d{8}\.jsonl$")
        self.addCleanup(self.manager.activity_log.stop)

        def click_check(widget):
            self.assertTrue(widget.isEnabled())
            QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(7, widget.height() // 2))

        self.assertFalse(w.plot.running)
        self.field(w.voltage, "2")
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        click_check(w.log_checkbox)
        self.wait(lambda: not self.manager.activity_log.alive and w.log_checkbox.isEnabled())
        prefix = path.read_bytes()
        rows = [json.loads(line) for line in prefix.splitlines()]
        self.assertTrue(any(r["event"] == "command_result" for r in rows))
        self.assertFalse(any(r["event"] == "measurement" for r in rows))
        self.assertEqual(rows[-1]["event"], "log_end")

        click_check(w.events_only_checkbox)  # Standard (still logging off)
        with patch.object(QFileDialog, "getSaveFileName", side_effect=AssertionError("No log dialog")):
            click_check(w.log_checkbox)
            self.wait(lambda: self.manager.activity_log.status.phase == "running")
        self.assertEqual(Path(self.manager.activity_log.status.path), path)
        self.wait(lambda: any(json.loads(line)["event"] == "measurement"
                              for line in path.read_bytes()[len(prefix):].splitlines() if line.endswith(b"}")),
                  "standard measurement in appended daily file")
        w.close()
        self.wait(lambda: w._shutdown_complete)
        self.assertTrue(path.read_bytes().startswith(prefix))
        rows = [json.loads(line) for line in path.read_bytes()[len(prefix):].splitlines()]
        self.assertTrue(any(r["event"] == "session_status" and r["status"] == "DISCONNECTED" for r in rows))
        self.assertEqual(rows[-1]["event"], "log_end")
        self.assertTrue(rows[-1]["complete"])

    def test_graph_collapse_preference_restored_by_new_window(self):
        with TemporaryDirectory() as folder:
            settings = QSettings(folder + "/gui.ini", QSettings.Format.IniFormat)
            w = self.window
            w.theme_settings = settings
            self.assertFalse(w.plot.collapsed)
            w.plot.set_collapsed(True)
            self.assertTrue(settings.value("graphs_collapsed", type=bool))
            manager = DeviceManager(transport_factory=DemoTransport)
            other = MainWindow(manager, lambda: DEMO_PORTS, demo=True, theme_settings=settings,
                               log_directory=Path(folder)/"logs")
            try:
                other.show()
                QTest.qWait(50)
                self.assertTrue(other.plot.collapsed)
                self.assertFalse(other.plot.run_button.isEnabled())
                other.plot.set_collapsed(False)
                self.assertFalse(settings.value("graphs_collapsed", type=bool))
                self.assertTrue(other.log_checkbox.isChecked())
            finally:
                other.close()
                manager.close()
                other.deleteLater()
                QTest.qWait(30)
                w.theme_settings = None

    def test_empty_start_and_two_independent_devices(self):
        w = self.window
        self.assertEqual(self.manager.snapshots(), ())
        self.assertEqual(w.devices.count(), 0)
        self.assertEqual(w.ports.count(), 2)
        self.connect("COM35")
        self.connect("COM37")
        self.wait(lambda: w.devices.count() == 2)
        self.select("COM35")
        self.assertIn("E3645A", w.model_label.text())
        self.assertEqual(w.memory_slot.count(), 5)
        self.assertEqual(w.voltage.text(), "12")
        self.select("COM37")
        self.assertIn("E3634A", w.model_label.text())
        self.assertEqual(w.memory_slot.count(), 3)
        self.assertFalse(w.read_memory.isEnabled())
        self.assertEqual(w.voltage.text(), "5")
        self.assertIsNone(w.ports.currentData())
        for instrument in self.created.values():
            self.assertFalse(any(c.startswith(("*RCL ", "*SAV ", "OUTP ")) for c in instrument.commands))

    def test_drafts_are_not_overwritten_by_polling_and_apply_is_explicit(self):
        self.ready("COM35")
        w = self.window
        old_applied = w.applied.text()
        self.field(w.voltage, "3.5")
        self.field(w.current, "0.2")
        QTest.qWait(300)
        self.assertEqual(w.voltage.text(), "3.5")
        self.assertEqual(w.applied.text(), old_applied)
        self.assertNotIn("unsaved edits", w.applied.text().lower())
        self.assertTrue(w._draft_dirty)
        self.assertTrue(w.voltage.property("dirty"))
        self.assertTrue(w.current.property("dirty"))
        self.assertTrue(w.apply.isEnabled())
        self.assertFalse(w.power_button.isEnabled())
        self.assertEqual(self.created["COM35"].voltage, 12)
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        self.assertEqual(self.created["COM35"].voltage, 3.5)
        self.assertEqual(w.voltage.text(), "3.5")
        self.assertTrue(w.apply.isEnabled())
        self.assertFalse(w._draft_dirty)
        self.assertFalse(w.voltage.property("dirty"))
        self.assertFalse(w.current.property("dirty"))
        self.assertIn("3.5 V", w.applied.text())
        self.assertIn("0.2 A", w.applied.text())
        self.field(w.voltage, "1000")
        self.click(w.apply)
        self.assertIn("finite values", w.notice.text())
        self.assertEqual(self.created["COM35"].voltage, 3.5)
        self.field(w.voltage, "3.5")
        self.click(w.apply)
        self.wait(lambda: not w._draft_dirty and w.apply.isEnabled())
        self.assertEqual(w.voltage.text(), "3.5")

    def test_mouse_drag_selection_survives_polling(self):
        self.ready("COM35")
        w = self.window
        for edit in (w.voltage, w.current):
            original = edit.text()
            y = edit.height() // 2
            QTest.mousePress(edit, Qt.MouseButton.LeftButton, pos=QPoint(10, y))
            QTest.mouseMove(edit, QPoint(edit.width()-5, y))
            QTest.qWait(250)
            QTest.mouseRelease(edit, Qt.MouseButton.LeftButton, pos=QPoint(edit.width()-5, y))
            self.assertTrue(edit.hasSelectedText(), edit.objectName())
            selected = edit.selectedText()
            QTest.qWait(300)
            self.assertEqual(edit.selectedText(), selected)
            self.assertEqual(edit.text(), original)
        w._collapse_protection(False)
        QTest.qWait(40)
        for control in (w.protection_set, w.protection_get, w.cc_set):
            self.assertGreaterEqual(control.width(), 55)

    def test_range_output_without_dialog_and_live_setpoints(self):
        self.ready("COM35")
        w = self.window
        self.click(w.high)
        self.wait(lambda: self.created["COM35"].range == "HIGH" and w.high.property("active"))
        self.assertEqual(w.power_button.property("action"), "off")
        self.assertEqual(w.power_button.text(), "OUTPUT")
        self.assertIn("Output is OFF", w.power_button.accessibleDescription())
        self.assertEqual(w.power_button.toolTip(), "")
        w._confirm = lambda *args: self.fail("Unexpected confirmation dialog")
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        self.assertTrue(w.voltage.isEnabled())
        self.assertFalse(w.low.isEnabled())
        self.assertFalse(w.save.isEnabled())
        self.assertFalse(w.read_memory.isEnabled())
        self.assertEqual(w.power_button.text(), "OUTPUT")
        self.assertEqual(w.power_button.property("action"), "on")
        self.assertIn("Output is ON", w.power_button.accessibleDescription())
        self.assertEqual(w.power_button.toolTip(), "")
        self.assertFalse(w.operation_card.isVisible())
        self.field(w.voltage, "2.5")
        self.field(w.current, "0.3")
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        self.assertTrue(self.created["COM35"].output)
        self.assertEqual((self.created["COM35"].voltage, self.created["COM35"].current), (2.5, .3))
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT OFF")
        self.assertTrue(w.voltage.isEnabled())
        self.assertEqual(w.power_button.property("action"), "off")
        self.assertFalse(w.operation_card.isVisible())

    def test_output_action_targets_selected_device(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        w._confirm = lambda *args: self.fail("Unexpected confirmation dialog")
        self.click(w.power_button)
        self.select("COM37")
        self.wait(lambda: self.created["COM35"].output)
        self.assertFalse(self.created["COM37"].output)

    def test_memory_save_recall_and_cancellation(self):
        self.ready("COM35")
        w = self.window
        w.memory_slot.setCurrentIndex(4)
        w._confirm = lambda *args: False
        self.click(w.save)
        self.assertFalse(w.recall.isEnabled())
        self.assertFalse(any(c.startswith(("*SAV ", "*RCL ")) for c in self.created["COM35"].commands))
        w._confirm = lambda *args: True
        self.click(w.save)
        self.wait(lambda: "Save completed" in w.notice.text())
        self.field(w.voltage, "2")
        self.field(w.current, "0.1")
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        w.unloaded.setChecked(True)
        w._confirm = lambda *args: self.fail("Unexpected recall dialog")
        self.click(w.recall)
        self.wait(lambda: "Recall completed" in w.notice.text())
        instrument = self.created["COM35"]
        self.assertIn("*SAV 5", instrument.commands)
        self.assertIn("*RCL 5", instrument.commands)
        self.assertEqual(instrument.commands[instrument.commands.index("*RCL 5") + 1], "OUTP OFF")
        self.assertEqual(w.voltage.text(), "12")
        self.assertFalse(instrument.output)
        self.assertIn("12 V / 0.5 A", w.memory_slot.currentText())
        self.assertIn("LOW", w.memory_slot.currentText())
        # Set remains available after recall, despite no field edits.
        self.assertFalse(w._draft_dirty)
        self.assertTrue(w.apply.isEnabled())
        n = len(instrument.commands)
        self.click(w.apply)
        self.wait(lambda: "Set setpoints completed" in w.notice.text())
        commands = instrument.commands[n:]
        self.assertIn("APPL 12,0.5", commands)
        self.assertIn("VOLT?", commands)
        self.assertIn("CURR?", commands)
        self.assertFalse(instrument.output)
        self.assertTrue(w.apply.isEnabled())

    def test_refresh_requires_unloaded_checkbox_and_isolated_selection(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        self.assertIn("Unknown", w.memory_slot.currentText())
        self.assertFalse(w.read_memory.isEnabled())
        self.assertFalse(any(c.startswith("*RCL ") for c in self.created["COM35"].commands))
        w.unloaded.setChecked(True)
        w._confirm = lambda *args: self.fail("Unexpected refresh dialog")
        self.click(w.read_memory)
        self.select("COM37")
        self.wait(lambda: "Refresh configurations completed" in w.notice.text())
        self.assertIn("Unknown", w.memory_slot.currentText())
        self.assertFalse(any(c.startswith("*RCL ") for c in self.created["COM37"].commands))
        self.select("COM35")
        self.assertNotIn("Unknown", w.memory_slot.currentText())
        self.assertEqual(w.voltage.text(), "0")
        self.assertFalse(self.created["COM35"].output)
        self.assertEqual([c for c in self.created["COM35"].commands if c.startswith("*RCL ")],
                         [f"*RCL {i}" for i in range(1, 6)])

    def test_identification_actions_only_target_selected_device(self):
        self.ready("COM35")
        self.ready("COM37")
        w = self.window
        self.select("COM35")
        self.click(w.hello)
        self.wait(lambda: self.created["COM35"].display == "HELLO WORLD")
        self.select("COM37")
        self.click(w.beep)
        self.wait(lambda: "SYST:BEEP" in self.created["COM37"].commands)
        self.assertEqual(self.created["COM37"].display, "BEEP")
        self.wait(lambda: self.created["COM35"].display == "")
        self.wait(lambda: self.created["COM37"].display == "")
        self.assertNotIn("SYST:BEEP", self.created["COM35"].commands)
        self.assertNotIn('DISP:TEXT "HELLO WORLD"', self.created["COM37"].commands)
        self.assertTrue(all(not instrument.output for instrument in self.created.values()))

    def test_auto_refresh_defaults_to_enabled_for_multiple_connections(self):
        w = self.window
        self.assertTrue(w.auto_refresh.isChecked())
        self.assertTrue(w.auto_refresh_warning.isVisible())
        self.ready("COM35", auto=None)
        self.assertTrue(w.auto_refresh.isChecked())
        self.assertTrue(w.unloaded.isChecked())
        self.assertTrue(w.recall.isEnabled())
        self.assertTrue(w.read_memory.isEnabled())
        self.assertEqual(w.voltage.text(), "0")
        self.assertNotIn("Unknown", w.memory_slot.currentText())
        self.assertEqual(len(self.manager.get("COM35").snapshot.configurations), 5)
        self.ready("COM37", auto=None)
        self.assertTrue(w.auto_refresh.isChecked())
        self.assertTrue(w.unloaded.isChecked())
        self.assertTrue(w.recall.isEnabled())
        self.assertTrue(w.read_memory.isEnabled())
        self.assertNotIn("Unknown", w.memory_slot.currentText())
        self.assertEqual(len(self.manager.get("COM37").snapshot.configurations), 3)
        self.assertEqual(w.voltage.text(), "0")
        self.assertFalse(self.created["COM37"].output)
        w.unloaded.setChecked(False)
        self.assertFalse(w.recall.isEnabled())
        self.select("COM35")
        self.assertTrue(w.unloaded.isChecked())
        self.select("COM37")
        self.assertFalse(w.unloaded.isChecked())

    def test_auto_refresh_can_be_disabled_and_stays_disabled(self):
        w = self.window
        w.auto_refresh.setChecked(False)
        self.assertFalse(w.auto_refresh_warning.isVisible())
        for port in ("COM35", "COM37"):
            self.ready(port, auto=None)
            self.assertFalse(w.auto_refresh.isChecked())
            self.assertFalse(w.unloaded.isChecked())
            self.assertFalse(w.read_memory.isEnabled())
            self.assertIn("Unknown", w.memory_slot.currentText())
            self.assertFalse(any(c.startswith("*RCL ") for c in self.created[port].commands))

    def test_disconnect_without_confirmation_preserves_output_and_archives(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        a, b = self.manager.get("COM35"), self.manager.get("COM37")
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(GREEN))
        self.wait(lambda: a.recording.status()[1] >= 2)
        w._confirm = lambda *args: self.fail("Disconnect must not show a confirmation dialog")
        self.click(w.disconnect_button)
        self.wait(lambda: w.devices.count() == 1 and "COM35" in w._archives.get(a, (None, "", ""))[2])
        self.assertTrue(self.created["COM35"].output)
        self.assertEqual(self.created["COM35"].commands[-1], "SYST:LOC")
        self.assertFalse(self.created["COM35"].open)
        self.assertFalse(a.recording.status()[0])
        self.assertTrue(w.archives_button.isVisible())
        self.assertEqual(w._selected, "COM37")
        seq = b.snapshot.samples
        self.wait(lambda: b.snapshot.samples > seq)

    def test_compact_connection_dialog(self):
        w = self.window
        for mode in ("dark", "light"):
            w.theme_buttons[mode].click()
            dialog = SettingsDialog(w.settings, True, w)
            dialog.show()
            try:
                QTest.qWait(30)
                self.assertGreaterEqual(dialog.width(), 450)
                self.assertLess(dialog.width(), 500)
                buttons = dialog.findChild(QDialogButtonBox)
                centers = [widget.mapTo(dialog, widget.rect().center()).y() for widget in
                           (dialog.animate, buttons.button(QDialogButtonBox.StandardButton.Ok),
                            buttons.button(QDialogButtonBox.StandardButton.Cancel))]
                self.assertLessEqual(max(centers)-min(centers), 2)
                self.assertLess(buttons.mapTo(dialog, buttons.rect().topRight()).x(), dialog.width())
            finally:
                dialog.close()
                dialog.deleteLater()
        w.theme_buttons["dark"].click()

    def test_clear_errors_does_not_hide_a_new_error(self):
        self.ready("COM35")
        self.created["COM35"].fail = True
        self.wait(lambda: "COM35" in self.window._tasks)
        self.wait(lambda: self.window.clear_errors.isEnabled())
        self.click(self.window.clear_errors)
        QTest.qWait(200)
        self.assertNotIn("COM35", self.window._tasks)
        self.ready("COM35")
        self.created["COM35"].fail = True
        self.wait(lambda: "COM35" in self.window._tasks)
        self.assertTrue(self.window.clear_errors.isEnabled())

    def test_connection_progress_is_model_specific(self):
        w = self.window
        w.animate = True
        self.connect("COM35")
        self.connect("COM37")
        seen = {port: set() for port in ("COM35", "COM37")}
        deadline = monotonic() + 6
        while monotonic() < deadline:
            for s in self.manager.snapshots():
                if s.progress:
                    seen[s.port].add(s.progress.text)
            if w.devices.count() == 2:
                break
            QTest.qWait(30)
        self.assertEqual(w.devices.count(), 2)
        self.assertTrue(any(x.startswith("READING") for x in seen["COM35"]))
        self.assertTrue(any(x.startswith("READING") for x in seen["COM37"]))
        self.assertIn("LOADING.....", seen["COM35"])
        self.assertFalse(any(x.startswith("LOADING") for x in seen["COM37"]))
        self.assertIn('DISP:TEXT "LOADING....."', self.created["COM35"].commands)
        self.assertFalse(any("LOADING" in x for x in self.created["COM37"].commands))

    def test_independent_disconnect_and_explicit_reconnect(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        previous = self.manager.get("COM35")
        self.click(w.disconnect_button)
        self.wait(lambda: w.devices.count() == 1 and w.ports.findData("COM35") >= 0)
        self.assertEqual(w._selected, "COM37")
        count = self.manager.get("COM37").snapshot.samples
        self.wait(lambda: self.manager.get("COM37").snapshot.samples > count)
        self.ready("COM35")
        self.assertIsNot(previous, self.manager.get("COM35"))
        self.assertEqual(w.devices.count(), 2)

    def test_link_failure_removes_device_keeps_other_monitoring(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        self.created["COM35"].fail = True
        self.wait(lambda: self.manager.get("COM35").snapshot.status == SessionStatus.ERROR
                  and "COM35" in self.window._tasks)
        self.assertEqual(self.window._selected, "COM37")
        self.assertEqual(self.window.devices.count(), 1)
        self.assertNotIn("COM35", self.window._device_ports)
        count = self.manager.get("COM37").snapshot.samples
        self.wait(lambda: self.manager.get("COM37").snapshot.samples > count)
        self.assertIn("ERROR", self.window._tasks["COM35"].detail.text())

    def test_graph_recording_independent_and_disconnect_archives_data(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        a, b = self.manager.get("COM35"), self.manager.get("COM37")
        self.assertEqual(a.recording.status()[:2], (False, 0))
        self.click(w.plot.run_button)
        self.wait(lambda: a.recording.status()[1] >= 2)
        self.select("COM37")
        self.assertFalse(w.plot.running)
        self.click(w.plot.run_button)
        old_count = a.recording.status()[1]
        self.wait(lambda: b.recording.status()[1] >= 2 and a.recording.status()[1] > old_count)
        self.click(w.plot.stop_button)
        count = b.recording.status()[1]
        seq = b.snapshot.samples
        self.wait(lambda: b.snapshot.samples > seq + 1)
        self.assertEqual(b.recording.status()[1], count)
        self.select("COM35")
        self.assertTrue(w.plot.running)
        self.click(w.disconnect_button)
        self.wait(lambda: "COM35" in w._archives.get(a, (None, "", ""))[2]
                  and w.archives_button.isVisible())
        self.assertFalse(a.recording.status()[0])
        self.click(w.archives_button)
        QTest.qWait(60)
        self.assertTrue(w._archive_dialog.isVisible())
        self.assertEqual(w._archive_dialog.panel.session, a)
        self.assertTrue(w._archive_dialog.panel.save_csv_button.isEnabled())
        self.assertFalse(w._archive_dialog.panel.run_button.isEnabled())
        w.theme_buttons["light"].click()
        self.assertEqual(w._archive_dialog.panel.plots["power"].backgroundBrush().color().name(), "#ffffff")
        w.theme_buttons["dark"].click()
        w.resize(850, 720)
        QTest.qWait(40)
        self.assertLess(w.connection_count.mapTo(w, w.connection_count.rect().topRight()).x(), w.width())
        self.assertLess(w.archives_button.mapTo(w, w.archives_button.rect().topRight()).x(),
                        w.auto_refresh.mapTo(w, w.auto_refresh.rect().topLeft()).x())
        self.assertLess(w.archives_button.mapTo(w, w.archives_button.rect().topLeft()).x(), w.width() * .53)
        w._archive_dialog.close()

    def test_stale_state_does_not_display_current_measurements(self):
        self.ready("COM35")
        w = self.window
        w._age = lambda _: 20.0
        w.tick()
        self.assertEqual(w.output_badge.text(), "OUTPUT UNKNOWN")
        self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(UNKNOWN_GRAY))
        self.assertEqual(w.metrics["voltage"].text(), "—")
        self.assertTrue(w.power_button.isEnabled())
        self.assertIs(w._displayed_output_action, False)
        self.assertFalse(w.apply.isEnabled())

    def test_theme_switch_and_persist_without_disconnect(self):
        self.ready("COM35")
        w = self.window
        session = self.manager.get("COM35")
        w.plot.start()
        self.wait(lambda: session.recording.status()[1] >= 1)
        with TemporaryDirectory() as folder:
            w.theme_settings = QSettings(folder+"/theme.ini", QSettings.Format.IniFormat)
            try:
                original_icon = w.plot.clear_button.icon().cacheKey()
                w.theme_buttons["light"].click()
                self.assertTrue(w.theme_buttons["light"].isChecked())
                self.assertFalse(w.theme_buttons["dark"].isChecked())
                self.assertNotEqual(w.plot.clear_button.icon().cacheKey(), original_icon)
                self.assertEqual(w.output_badge.grab().toImage().pixelColor(15, 15).name(), themed(OFF_RED))
                self.assertEqual(w.metrics["power"].palette().color(w.metrics["power"].foregroundRole()).name(), themed(POWER))
                self.assertEqual(w.plot.curves["power"].opts["pen"].color().name(), themed(POWER))
                self.assertEqual(current_theme(), "light")
                self.assertEqual(w.theme_settings.value("appearance"), "light")
                self.assertEqual(w.plot.plots["power"].backgroundBrush().color().name(), "#ffffff")
                self.assertIs(self.manager.get("COM35"), session)
                self.assertTrue(session.recording.status()[0])
                self.assertFalse(w.save.icon().isNull())
                w.theme_buttons["dark"].click()
                self.assertEqual(current_theme(), "dark")
                self.assertTrue(w.theme_buttons["dark"].isChecked())
                self.assertFalse(w.theme_buttons["light"].isChecked())
                self.assertEqual(w.metrics["power"].palette().color(w.metrics["power"].foregroundRole()).name(), themed(POWER))
                self.assertEqual(w.plot.plots["power"].backgroundBrush().color().name(), "#19212b")
            finally:
                apply_theme(self.app, "dark")
                w.theme_settings = None

    def test_auto_run_captures_verified_off_and_on_and_keeps_running_after_off(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        w = self.window
        a, b = self.manager.get("COM35"), self.manager.get("COM37")
        self.assertFalse(a.recording.status()[0])
        w.plot.set_collapsed(True)
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        rows = list(a.recording.snapshot().rows())
        self.assertGreaterEqual(len(rows), 2)
        self.assertEqual(rows[0][1], 0.0)
        self.assertGreater(rows[1][1], 0.0)
        self.assertEqual(b.recording.status()[:2], (False, 0))
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT OFF")
        self.assertTrue(a.recording.status()[0])
        self.assertEqual(list(a.recording.snapshot().rows())[-1][1], 0.)
        self.click(w.plot.stop_button)
        self.assertFalse(a.recording.status()[0])
        w.plot.set_collapsed(False)
        self.assertGreaterEqual(len(w.plot.rows), 3)
        old_count = len(w.plot.rows)
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT ON")
        self.wait(lambda: a.recording.status()[1] >= old_count + 2)
        self.click(w.plot.stop_button)
        self.assertFalse(a.recording.status()[0])
        self.click(w.power_button)
        self.wait(lambda: w.output_badge.text() == "OUTPUT OFF")
        self.assertFalse(a.recording.status()[0])
        self.assertGreaterEqual(a.recording.status()[1], old_count + 2)

    def test_shutdown_waits_and_does_not_turn_off_output(self):
        self.ready("COM35")
        self.ready("COM37")
        self.select("COM35")
        self.click(self.window.power_button)
        self.wait(lambda: self.window.output_badge.text() == "OUTPUT ON")
        self.window._confirm = lambda *args: self.fail("Close must not ask for confirmation")
        self.window.close()
        self.wait(lambda: self.window._shutdown_complete)
        self.assertFalse(self.created["COM35"].open)
        self.assertFalse(self.created["COM37"].open)
        self.assertTrue(self.created["COM35"].output)
        self.assertEqual(self.created["COM35"].commands[-1], "SYST:LOC")


if __name__ == "__main__":
    unittest.main()
