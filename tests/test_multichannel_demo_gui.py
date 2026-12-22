"""Offscreen GUI regression, runnable with the normal Qt dependencies."""
import os
import time
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QSettings, Qt
    from PySide6.QtTest import QTest
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "Qt not installed")
class Stage4GuiTests(unittest.TestCase):
    def test_channel_selection_and_shared_controls(self):
        from src.power_supply_control.gui.window import MainWindow
        from src.power_supply_control.gui.widgets import CHANNEL_ID_ROLE
        from src.power_supply_control.gui.demo import DemoTransport
        from src.power_supply_control.multichannel_demo_session import DemoMultiDeviceManager
        from src.power_supply_control.sessions import SessionStatus
        from src.power_supply_control.transport.serial_transport import SerialSettings
        app = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as directory:
            settings = QSettings(str(Path(directory)/"settings.ini"), QSettings.Format.IniFormat)
            settings.setValue("log_to_file", False)
            manager = DemoMultiDeviceManager(transport_factory=DemoTransport, poll_interval=.1)
            window = MainWindow(manager, lambda: [("COM39", "Simulated E3648A")], demo=True,
                                theme_settings=settings, log_directory=directory)
            window.show()
            try:
                owner = manager.connect(SerialSettings("COM39"), allow_remote=True)
                end = time.monotonic()+3
                while owner.snapshot.status != SessionStatus.READY and time.monotonic()<end:
                    QTest.qWait(10)
                window.tick()
                self.assertEqual(window.devices.count(), 3)
                def select(channel):
                    row = next(i for i in range(window.devices.count())
                               if window.devices.item(i).data(CHANNEL_ID_ROLE) == channel)
                    window.devices.setCurrentRow(row)
                    window.tick()
                select("1")
                self.assertEqual(window.voltage.text(), "1")
                window.memory_slot.setCurrentIndex(2)
                self.assertIs(window._session(), owner.channel_view("1"))
                select("2")
                self.assertEqual(window.voltage.text(), "2")
                self.assertEqual(window.memory_slot.currentIndex(), 2)
                self.assertIs(window._session(), owner.channel_view("2"))
                self.assertTrue(window.disconnect_button.isEnabled())
                self.assertTrue(window.cc_set.isEnabled())
                window.change_output(True)
                end = time.monotonic()+3
                while window._pending and time.monotonic()<end:
                    QTest.qWait(10)
                    window.tick()
                self.assertTrue(owner.channel_view("1").snapshot.state.output_enabled)
                select("1")
                self.assertEqual(window._displayed_output_action, False)
                self.assertFalse(window.apply.isEnabled())
                window.change_output(False)
                end = time.monotonic()+3
                while window._pending and time.monotonic()<end:
                    QTest.qWait(10)
                    window.tick()
                self.assertFalse(owner.channel_view("2").snapshot.state.output_enabled)
            finally:
                manager.close()
                window._shutdown_complete = True
                window.close()

    def test_connect_auto_refresh_shared_authorization_and_values(self):
        from src.power_supply_control.gui.window import MainWindow
        from src.power_supply_control.gui.widgets import CHANNEL_ID_ROLE
        from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport
        from src.power_supply_control.sessions import DeviceManager, SessionStatus
        app = QApplication.instance() or QApplication([])
        for auto, initial_on in ((True, False), (False, False), (True, True)):
            with self.subTest(auto=auto, initial_on=initial_on), TemporaryDirectory() as directory:
                settings = QSettings(str(Path(directory)/"settings.ini"), QSettings.Format.IniFormat)
                settings.setValue("log_to_file", False)
                def factory(serial_settings):
                    wire = DemoE3648Transport(serial_settings)
                    wire.output = initial_on
                    return wire
                manager = DeviceManager(transport_factory=factory, poll_interval=.1)
                window = MainWindow(manager, lambda: [("COM39", "Simulated E3648A")], demo=True,
                                    theme_settings=settings, log_directory=directory)
                window.show()
                try:
                    window.auto_refresh.setChecked(auto)
                    window.ports.setCurrentIndex(window.ports.findData("COM39"))
                    window.connect_selected()
                    owner = manager.get("COM39")
                    end = time.monotonic()+3
                    while owner.snapshot.status == SessionStatus.CONNECTING and time.monotonic()<end:
                        QTest.qWait(10)
                    self.assertEqual(owner.snapshot.status, SessionStatus.READY, owner.snapshot.error)
                    window.tick()
                    refreshed = auto and not initial_on
                    for channel, original in (("1", 1), ("2", 2)):
                        row = next(i for i in range(window.devices.count())
                                   if window.devices.item(i).data(CHANNEL_ID_ROLE) == channel)
                        window.devices.setCurrentRow(row)
                        window.tick()
                        self.assertEqual(window.voltage.text(), "0" if refreshed else str(original))
                        self.assertEqual(window.current.text(), "0.1")
                        self.assertEqual(window.unloaded.isChecked(), refreshed)
                        self.assertEqual(window.recall.isEnabled(), refreshed)
                        self.assertEqual(window.read_memory.isEnabled(), refreshed)
                        self.assertIn(f"{original} V / 0.1 A" if refreshed else "Unknown",
                                      window.memory_slot.itemText(0))
                finally:
                    manager.close()
                    window._shutdown_complete = True
                    window.close()

    def test_manual_shared_refresh_uses_unloaded_checkbox_without_dialog(self):
        from src.power_supply_control.gui.window import MainWindow
        from src.power_supply_control.gui.widgets import CHANNEL_ID_ROLE
        from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport
        from src.power_supply_control.sessions import DeviceManager, SessionStatus
        from src.power_supply_control.transport.serial_transport import SerialSettings
        app = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as directory:
            settings = QSettings(str(Path(directory)/"settings.ini"), QSettings.Format.IniFormat)
            settings.setValue("log_to_file", False)
            wire = DemoE3648Transport(SerialSettings("COM39"))
            wire.stored[5][0]["1"]["current"] = .7
            wire.stored[5][0]["2"]["current"] = .9
            manager = DeviceManager(transport_factory=lambda _: wire, poll_interval=.1)
            window = MainWindow(manager, lambda: [("COM39", "Simulated E3648A")], demo=True,
                                theme_settings=settings, log_directory=directory)
            window.show()
            try:
                owner = manager.connect(SerialSettings("COM39"), allow_remote=True)
                end = time.monotonic()+3
                while owner.snapshot.status == SessionStatus.CONNECTING and time.monotonic()<end:
                    QTest.qWait(10)
                self.assertEqual(owner.snapshot.status, SessionStatus.READY)
                window.tick()
                row = next(i for i in range(window.devices.count())
                           if window.devices.item(i).data(CHANNEL_ID_ROLE) == "2")
                window.devices.setCurrentRow(row)
                window.tick()
                self.assertFalse(window.read_memory.isEnabled())
                dialogs = []
                window._confirm = lambda *args: dialogs.append(args) or False
                window.refresh_memory()
                self.assertFalse(window._pending)
                self.assertEqual(owner.snapshot.configurations, ())
                window.unloaded.setChecked(True)
                self.assertTrue(window.read_memory.isEnabled())
                window.refresh_memory()
                end = time.monotonic()+3
                while window._pending and time.monotonic()<end:
                    QTest.qWait(10)
                    window.tick()
                self.assertFalse(dialogs)
                self.assertEqual(len(owner.snapshot.configurations), 5)
                self.assertEqual(window.voltage.text(), "0")
                self.assertEqual(window.current.text(), "0.1")
                self.assertFalse(wire.output)
                self.assertEqual(wire.stored[5][0]["1"]["current"], .7)
                self.assertEqual(wire.stored[5][0]["2"]["current"], .9)
                self.assertEqual(owner.channel_view("1").snapshot.state.current_limit, .1)
                self.assertEqual(owner.channel_view("2").snapshot.state.current_limit, .1)
            finally:
                manager.close()
                window._shutdown_complete = True
                window.close()

    def test_real_dispatch_confirmation_cancellation_and_channel_selection(self):
        from dataclasses import replace
        from src.power_supply_control.gui.window import MainWindow
        from src.power_supply_control.gui.widgets import CHANNEL_ID_ROLE
        from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport
        from src.power_supply_control.sessions import DeviceManager, SessionStatus
        from src.power_supply_control.transport.serial_transport import SerialSettings

        class SerialWire(DemoE3648Transport):
            is_simulation = False

        app = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as directory:
            settings = QSettings(str(Path(directory)/"settings.ini"), QSettings.Format.IniFormat)
            settings.setValue("log_to_file", False)
            manager = DeviceManager(transport_factory=lambda s: SerialWire(replace(s, port="COM39")),
                                    poll_interval=.1)
            window = MainWindow(manager, lambda: [("COM57", "Injected E3648A")],
                                theme_settings=settings, log_directory=directory)
            window.show()
            try:
                owner = manager.connect(SerialSettings("COM57"), allow_remote=True, protect=True)
                end = time.monotonic()+3
                while owner.snapshot.status != SessionStatus.READY and time.monotonic()<end:
                    QTest.qWait(10)
                window.tick()
                self.assertEqual(window.devices.count(), 3)
                row = next(i for i in range(window.devices.count())
                           if window.devices.item(i).data(CHANNEL_ID_ROLE) == "2")
                window.devices.setCurrentRow(row)
                window.tick()
                dialogs = []
                def cancel(title, text):
                    dialogs.append(text)
                    return False
                window._confirm = cancel
                window.change_output(True)
                self.assertEqual(len(dialogs), 1)
                self.assertIn("CH1: 1 V", dialogs[0])
                self.assertIn("CH2: 2 V", dialogs[0])
                self.assertFalse(owner.snapshot.state.output_enabled)
                self.assertFalse(window._pending)
                self.assertTrue(window.memory_slot.isEnabled())
                self.assertTrue(window.cc_set.isEnabled())
                window._confirm = lambda *args: True
                window.change_output(True)
                end = time.monotonic()+3
                while window._pending and time.monotonic()<end:
                    QTest.qWait(10)
                    window.tick()
                self.assertTrue(owner.snapshot.state.output_enabled)
                self.assertTrue(owner.channel_view("2").snapshot.state.output_enabled)
                window.change_output(False)
                end = time.monotonic()+3
                while window._pending and time.monotonic()<end:
                    QTest.qWait(10)
                    window.tick()
                self.assertFalse(owner.snapshot.state.output_enabled)
            finally:
                manager.close()
                window._shutdown_complete = True
                window.close()
