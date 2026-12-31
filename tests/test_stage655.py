"""Daily journal, runtime policy and persistent settings regressions for 6.5.5."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import TestCase, skipIf
from unittest.mock import patch
import json
import sys

from src.power_supply_control.activity_log import ActivityLog
from src.power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus
from src.power_supply_control.gui.demo import DemoTransport, DEMO_PORTS
from src.power_supply_control.transport.serial_transport import SerialSettings
from test_protection import Instrument, wait_for


def rows(path):
    return [json.loads(line) for line in Path(path).read_bytes().splitlines()]


class DailyLoggingTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)/"logs"
        self.now = datetime(2026, 12, 18, 23, 59, 58,
                            tzinfo=timezone(timedelta(hours=3)))
        self.t = 0.
        self.log = ActivityLog(clock=lambda: self.now, elapsed=lambda: self.t)
        self.addCleanup(self.log.join, 3)
        self.addCleanup(self.log.stop)

    def finish(self):
        self.log.stop()
        self.assertTrue(self.log.join(3))
        self.assertEqual(self.log.status.phase, "off")

    def test_daily_append_restart_preserves_prefix_and_unique_run_ids(self):
        path = self.directory/"PowerSupplyControl_20261218.jsonl"
        self.assertFalse(self.directory.exists())
        self.log.start_daily(self.directory)
        self.assertTrue(self.log.emit("command_requested", command="OUTPUT ON"))
        self.finish()
        prefix = path.read_bytes()
        first = rows(path)
        self.assertEqual([r["event"] for r in first], ["log_start", "command_requested", "log_end"])
        self.log.start_daily(self.directory, events_only=False)
        self.assertTrue(self.log.emit("measurement", session_id="a", voltage_v=1.))
        self.finish()
        self.assertTrue(path.read_bytes().startswith(prefix))
        all_rows = rows(path)
        second = all_rows[len(first):]
        self.assertEqual([r["event"] for r in second], ["log_start", "measurement", "log_end"])
        self.assertNotEqual(first[0]["log_id"], second[0]["log_id"])
        self.assertEqual([r["seq"] for r in second], [1,2,3])
        self.assertEqual({p.name for p in self.directory.iterdir()}, {path.name})

    def test_midnight_with_queued_events_routes_by_event_timestamp(self):
        entered, release = Event(), Event()
        original = Path.open

        def gated_open(p, *args, **kwargs):
            if p.name == "PowerSupplyControl_20261218.jsonl":
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test gate not released")
            return original(p, *args, **kwargs)

        with patch.object(Path, "open", gated_open):
            self.log.start_daily(self.directory)
            try:
                self.assertTrue(entered.wait(2))
                self.log.emit("before_midnight", value=1)
                self.now += timedelta(seconds=3)
                self.log.emit("after_midnight", value=2)
            finally:
                release.set()
            self.finish()
        first = rows(self.directory/"PowerSupplyControl_20261218.jsonl")
        second = rows(self.directory/"PowerSupplyControl_20261219.jsonl")
        self.assertEqual([r["event"] for r in first], ["log_start", "before_midnight"])
        self.assertEqual([r["event"] for r in second], ["after_midnight", "log_end"])
        self.assertEqual([r["seq"] for r in first+second], [1,2,3,4])
        self.assertEqual(len({r["log_id"] for r in first+second}), 1)
        self.assertTrue(all(r["timestamp_local"].startswith("2026-12-18") for r in first))
        self.assertTrue(all(r["timestamp_local"].startswith("2026-12-19") for r in second))

    def test_idle_events_only_rotates_at_midnight(self):
        self.log.start_daily(self.directory)
        wait_for(lambda: self.log.status.phase == "running")
        self.now += timedelta(seconds=3)
        path = self.directory/"PowerSupplyControl_20261219.jsonl"
        wait_for(lambda: path.exists() and self.log.status.path == str(path))
        self.finish()
        self.assertEqual([r["event"] for r in rows(path)], ["log_rollover", "log_end"])

    def test_incomplete_old_tail_is_separated_without_truncation(self):
        self.directory.mkdir()
        path = self.directory/"PowerSupplyControl_20261218.jsonl"
        old = b'{"incomplete":'
        path.write_bytes(old)
        self.log.start_daily(self.directory)
        self.log.emit("test_event")
        self.finish()
        contents = path.read_bytes()
        self.assertTrue(contents.startswith(old+b"\n"))
        new_rows = [json.loads(line) for line in contents[len(old)+1:].splitlines()]
        self.assertEqual([r["event"] for r in new_rows], ["log_start", "test_event", "log_end"])

    def test_standard_is_monotonic_per_instrument_and_events_are_immediate(self):
        self.log.start_daily(self.directory)
        self.assertFalse(self.log.wants_measurement("a"))
        self.assertFalse(self.log.emit("measurement", session_id="a", voltage_v=1.))
        self.assertTrue(self.log.emit("protection_trip", reason="CC"))
        self.log.set_events_only(False)
        for name in ("a", "b"):
            self.assertTrue(self.log.wants_measurement(name))
            self.assertTrue(self.log.emit("measurement", session_id=name, voltage_v=1.))
            self.assertFalse(self.log.wants_measurement(name))
        self.t = .999
        # Wall-clock correction must not bypass the one-second monotonic limiter.
        self.now -= timedelta(hours=3)
        self.assertFalse(self.log.emit("measurement", session_id="a"))
        self.assertTrue(self.log.emit("command_result", session_id="a", outcome="completed"))
        self.t = 1.
        self.assertTrue(self.log.emit("measurement", session_id="a", voltage_v=2.))
        self.assertTrue(self.log.emit("measurement", session_id="b", voltage_v=2.))
        self.log.set_events_only(True)
        self.t = 30.
        self.assertFalse(self.log.emit("measurement", session_id="a"))
        self.assertTrue(self.log.emit("state_changed", session_id="a", output_enabled=False))
        self.finish()
        result = rows(self.directory/"PowerSupplyControl_20261218.jsonl")
        self.assertEqual([r["seq"] for r in result], list(range(1,len(result)+1)))
        measurements = [r for r in result if r["event"] == "measurement"]
        self.assertEqual([(r["session_id"],r["voltage_v"]) for r in measurements],
                         [("a",1.),("b",1.),("a",2.),("b",2.)])
        self.assertIn("protection_trip", [r["event"] for r in result])
        self.assertIn("state_changed", [r["event"] for r in result])
        self.assertEqual([r["events_only"] for r in result if r["event"]=="log_mode"], [False, True])

    def test_directory_error_fail_closed_and_retry(self):
        self.directory.write_bytes(b"not a directory")
        self.log.start_daily(self.directory)
        self.assertTrue(self.log.join(3))
        self.assertEqual(self.log.status.phase, "error")
        self.assertIn(str(self.directory), self.log.status.path)
        self.directory.unlink()
        self.log.start_daily(self.directory)
        self.finish()
        self.assertTrue((self.directory/"PowerSupplyControl_20261218.jsonl").exists())


class DailySessionTests(TestCase):
    def test_events_only_capture_trip_and_output_changes_without_graph_dependency(self):
        with TemporaryDirectory() as folder:
            devices = {}
            def factory(settings):
                d = Instrument(settings)
                devices[settings.port] = d
                return d
            manager = DeviceManager(transport_factory=factory, poll_interval=.02,
                                    poll_mode=PollingMode.FAST)
            self.addCleanup(manager.close, 4)
            manager.start_daily_log(Path(folder)/"logs")
            s = manager.connect(SerialSettings("COM35"), allow_remote=True, display=False, protect=True)
            wait_for(lambda: s.snapshot.status == SessionStatus.READY)
            initial = s.snapshot.state
            s.set_output(True, confirm_output_on=True, expected_voltage=initial.voltage_setpoint,
                         expected_current=initial.current_limit, expected_range=initial.output_range).result(2)
            wait_for(lambda: not s.snapshot.verification_pending and s.snapshot.state.output_enabled)
            devices["COM35"].resistance_override = 2.
            wait_for(lambda: s.snapshot.protection.trip_reason == "CC TIMEOUT"
                     and s.snapshot.protection.off_verified and not s.snapshot.verification_pending)
            self.assertFalse(s.recording.status()[0])
            self.assertFalse(devices["COM35"].output)
            self.assertEqual(manager.close(4), ())
            result = rows(manager.activity_log.status.path)
            self.assertFalse(any(r["event"] == "measurement" for r in result))
            states = [r["output_enabled"] for r in result if r["event"] == "state_changed"]
            self.assertIn(True, states)
            self.assertFalse(states[-1])
            self.assertTrue(any(r["event"] == "protection_trip" and r["reason"] == "CC TIMEOUT" for r in result))
            self.assertTrue(any(r["event"] == "protection_shutdown" and r["output_off_verified"] for r in result))

    def test_standard_does_not_reduce_acquisition_or_graph_samples(self):
        with TemporaryDirectory() as folder:
            manager = DeviceManager(transport_factory=DemoTransport, poll_interval=.02,
                                    poll_mode=PollingMode.FAST)
            self.addCleanup(manager.close, 4)
            elapsed = [0.]
            manager.activity_log = ActivityLog(elapsed=lambda: elapsed[0])
            manager.start_daily_log(Path(folder)/"logs", events_only=False)
            sessions = [manager.connect(SerialSettings(port), allow_remote=True, display=False, protect=True)
                        for port in ("COM35", "COM37")]
            wait_for(lambda: all(s.snapshot.status == SessionStatus.READY for s in sessions))
            for s in sessions:
                s.start_recording()
            wait_for(lambda: all(s.recording.status()[1] >= 5 for s in sessions))
            elapsed[0] = 1.
            previous = [s.recording.status()[1] for s in sessions]
            wait_for(lambda: all(s.recording.status()[1] >= n+5 for s,n in zip(sessions,previous)))
            self.assertEqual(manager.close(4), ())
            measurements = [r for r in rows(manager.activity_log.status.path) if r["event"]=="measurement"]
            self.assertEqual(len(measurements), 4)
            self.assertEqual({r["port"] for r in measurements}, {"COM35","COM37"})
            self.assertTrue(all(s.recording.status()[1]>=10 for s in sessions))


try:
    from PySide6.QtCore import Qt, QSettings
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QFileDialog
    from src.power_supply_control.gui.theme import apply_theme
    from src.power_supply_control.gui import window as window_module
except ImportError:
    QApplication = None


@skipIf(QApplication is None, "Qt required")
class DailyGuiTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        apply_theme(cls.app)

    def wait(self, predicate):
        deadline = monotonic()+5
        while monotonic() < deadline:
            if predicate():
                return
            QTest.qWait(20)
        self.fail("Timed out waiting for GUI")

    def open_window(self, directory, settings):
        manager = DeviceManager(transport_factory=DemoTransport, poll_interval=.1)
        with patch.object(QFileDialog, "getSaveFileName", side_effect=AssertionError("No log dialog")):
            w = window_module.MainWindow(manager, lambda: DEMO_PORTS, demo=True,
                                         theme_settings=settings, log_directory=directory)
            w.show()
            QTest.qWait(40)
        return w, manager

    def close_window(self, w, manager):
        w.close()
        self.wait(lambda: w._shutdown_complete)
        manager.close(2)
        w.deleteLater()
        QTest.qWait(20)

    def test_both_flags_default_enabled_and_persist_on_restart(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)/"logs"
            settings = QSettings(str(Path(folder)/"gui.ini"), QSettings.Format.IniFormat)
            first, manager = self.open_window(directory, settings)
            try:
                self.assertTrue(first.log_checkbox.isChecked())
                self.assertTrue(first.events_only_checkbox.isChecked())
                self.wait(lambda: manager.activity_log.status.phase == "running")
                path = Path(manager.activity_log.status.path)
                first.events_only_checkbox.setChecked(False)
                first.log_checkbox.setChecked(False)
                self.wait(lambda: not manager.activity_log.alive)
                self.assertFalse(settings.value("log_to_file", type=bool))
                self.assertFalse(settings.value("events_only", type=bool))
            finally:
                self.close_window(first, manager)

            prefix = path.read_bytes()
            second, manager = self.open_window(directory, QSettings(settings.fileName(), QSettings.Format.IniFormat))
            try:
                self.assertFalse(second.log_checkbox.isChecked())
                self.assertFalse(second.events_only_checkbox.isChecked())
                self.assertEqual(manager.activity_log.status.phase, "off")
                second.log_checkbox.setChecked(True)
                self.wait(lambda: manager.activity_log.status.phase == "running")
            finally:
                self.close_window(second, manager)
            self.assertTrue(path.read_bytes().startswith(prefix))
            self.assertTrue(settings.value("log_to_file", type=bool))
            third, manager = self.open_window(directory, QSettings(settings.fileName(), QSettings.Format.IniFormat))
            try:
                self.assertTrue(third.log_checkbox.isChecked())
                self.assertFalse(third.events_only_checkbox.isChecked())
                self.wait(lambda: manager.activity_log.status.phase == "running")
            finally:
                self.close_window(third, manager)

    def test_default_path_source_and_frozen_exe(self):
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(window_module.default_log_directory(),
                             Path(window_module.__file__).resolve().parents[3]/"logs")
        with TemporaryDirectory() as folder, patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "executable", str(Path(folder)/"PowerSupplyControl.exe")):
            # Match the canonical parent of sys.executable even when TEMP
            # is supplied via a Windows short name or a directory alias.
            self.assertEqual(window_module.default_log_directory(), Path(folder).resolve()/"logs")

    def test_write_failure_reports_error_without_stopping_instruments(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)/"logs"
            directory.write_text("not a directory")
            settings = QSettings(str(Path(folder)/"gui.ini"), QSettings.Format.IniFormat)
            w, manager = self.open_window(directory, settings)
            try:
                self.wait(lambda: manager.activity_log.status.phase == "error" and not w.log_checkbox.isChecked())
                self.assertFalse(settings.value("log_to_file", type=bool))
                self.assertIn("Logging failed", w.log_state.text())
                self.assertFalse(hasattr(w, "log_details"))
                self.assertIn(manager.activity_log.status.error, w.log_state.text())
                s = manager.connect(SerialSettings("COM35"), allow_remote=True, display=False)
                self.wait(lambda: s.snapshot.status == SessionStatus.READY and s.snapshot.samples>=2)
            finally:
                self.close_window(w, manager)
