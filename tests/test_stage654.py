"""6.5.4 regressions: chunk storage, full offline curves, trip markers and SCPI budgets."""
import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from src.power_supply_control.recording import Recording, BLOCK_ROWS, export_csv
from src.power_supply_control.drivers.base import RecalledSettings
from src.power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus
from src.power_supply_control.transport.serial_transport import SerialSettings
from test_protection import Instrument, wait_for


class RecordingStorageTests(unittest.TestCase):
    def test_chunks_shared_filtered_and_streamed_without_loss(self):
        r = Recording()
        r.start()
        for n in range(BLOCK_ROWS*3+9):
            r.append(1760000000+n*.02, float(n), .5)
        all_view = r.view()
        self.assertEqual(all_view.count, BLOCK_ROWS*3+9)
        self.assertEqual(len(all_view.blocks), 4)
        r.append(1760000300, 1, 2)
        latest = r.view()
        self.assertIs(all_view.blocks[0], latest.blocks[0])
        self.assertIs(all_view.blocks[2], latest.blocks[2])
        self.assertIsNot(all_view.blocks[3], latest.blocks[3])
        last = r.view(last_seconds=1)
        self.assertEqual(len(last.blocks), 1)
        self.assertEqual(last.count, latest.count)
        # A backward PC clock correction must not make older ranges inaccessible.
        r.append(1760000001, 42, .5)
        back = r.view(bounds=(1760000000, 1760000002))
        self.assertEqual(len(back.blocks), 2)
        self.assertIs(back.blocks[0], latest.blocks[0])
        r.stop()
        exact = r.view()
        self.assertEqual(list(exact.rows()), list(r.snapshot().rows()))
        r.clear()
        self.assertEqual(r.view().count, 0)
        self.assertEqual(sum(1 for _ in exact.rows()), BLOCK_ROWS*3+11)

    def test_events_while_running_only_clear_and_csv_schema(self):
        r = Recording()
        self.assertIsNone(r.add_event(1760000000, "OVP"))
        r.start()
        r.append(1760000000, 12, .1)
        event = r.add_event(1760000000.02, "CC TIMEOUT")
        self.assertIsNone(r.view().events[0].off_verified)
        self.assertIsNone(r.view().events[0].sample)
        r.confirm_event(event, off_verified=True)
        r.stop()
        self.assertTrue(r.view().events[0].off_verified)
        self.assertIsNone(r.add_event(1760000001, "OCP"))
        with TemporaryDirectory() as folder:
            path = Path(folder)/"graph.csv"
            export_csv(r.view(), path, model="E3645A", port="COM35")
            with path.open(encoding="utf-8-sig") as f:
                rows = list(csv.reader(f, delimiter=";"))
            self.assertEqual(len(rows), 3)
            self.assertEqual(len(rows[1]), 11)
            self.assertIn("CC TIMEOUT", path.read_text(encoding="utf-8-sig"))
        r.clear()
        r.start()
        next_event = r.add_event(1760000002, "OVP")
        self.assertNotEqual(event, next_event)
        r.confirm_event(event, off_verified=False)  # late completion after clear
        self.assertIsNone(r.view().events[0].off_verified)


class OptimizedSessionTests(unittest.TestCase):
    def setUp(self):
        self.instruments = {}
        def factory(settings):
            d = Instrument(settings)
            self.instruments[settings.port] = d
            return d
        self.manager = DeviceManager(transport_factory=factory, poll_interval=.2, poll_mode=PollingMode.FAST)
        self.addCleanup(self.manager.close, 4)

    def connect(self, port, *, mode=PollingMode.FAST, delay=.2):
        s = self.manager.connect(SerialSettings(port), allow_remote=True, display=False,
                                 protect=True, poll_mode=mode, poll_interval=delay)
        wait_for(lambda: s.snapshot.status == SessionStatus.READY)
        return s, self.instruments[port]

    def test_status_first_poll_budgets_both_models(self):
        for port, mode, expected in (
            ("COM35", PollingMode.SLOW, ["OUTP?", "STAT:QUES:COND?", "VOLT:RANG?", "VOLT?", "CURR?", "MEAS:VOLT?", "MEAS:CURR?"]),
            ("COM37", PollingMode.FAST, ["OUTP?", "STAT:QUES:COND?", "MEAS:VOLT?", "MEAS:CURR?"]),
        ):
            with self.subTest(port=port):
                s, d = self.connect(port, mode=mode)
                before = s.snapshot.samples
                offset = len(d.commands)
                self.assertEqual(d.commands.count("MEAS:VOLT?"), 1)  # no duplicate initial full read
                wait_for(lambda: s.snapshot.samples > before)
                self.assertEqual(d.commands[offset:offset+len(expected)], expected)
                self.assertEqual(s.snapshot.samples, before+1)
                self.manager.disconnect(port)
                self.assertTrue(s.join(3))

    def test_scan_reads_settings_only_and_preserves_off_sequence(self):
        for port in ("COM35", "COM37"):
            with self.subTest(port=port):
                s, d = self.connect(port, delay=1)
                offset = len(d.commands)
                result = s.refresh_configurations(confirm_unloaded=True, display=False).result(3)
                commands = d.commands[offset:]
                self.assertTrue(all(isinstance(r.state, RecalledSettings) for r in result))
                self.assertTrue(all(not r.state.output_enabled for r in result))
                for r in result:
                    i = commands.index(f"*RCL {r.number}")
                    self.assertEqual(commands[i+1:i+4], ["OUTP OFF", "*OPC?", "OUTP?"])
                self.assertEqual(commands.count("MEAS:VOLT?"), 1)
                self.assertEqual(commands.count("MEAS:CURR?"), 1)
                self.assertEqual(s.snapshot.state.voltage_setpoint, 0)
                self.assertFalse(d.output)
                self.manager.disconnect(port)
                self.assertTrue(s.join(3))

    def test_cc_status_event_no_fabricated_sample_and_off_priority(self):
        s, d = self.connect("COM35", delay=.02)
        initial = s.snapshot.state
        s.set_output(True, confirm_output_on=True, expected_voltage=initial.voltage_setpoint,
                     expected_current=initial.current_limit, expected_range=initial.output_range,
                     auto_record=True).result(2)
        wait_for(lambda: not s.snapshot.verification_pending)
        offset = len(d.commands)
        d.resistance_override = 2
        wait_for(lambda: s.snapshot.protection.trip_reason and s.snapshot.protection.off_verified
                 and not s.snapshot.verification_pending)
        events = s.recording.view().events
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].reason, "CC TIMEOUT")
        self.assertTrue(events[0].off_verified)
        self.assertIsNone(events[0].sample)
        self.assertFalse(d.output)
        commands = d.commands[offset:]
        self.assertEqual(commands[commands.index("OUTP OFF")-1], "STAT:QUES:COND?")
        self.assertTrue(s.recording.status()[0])
        s.reset_trip().result(2)
        self.assertEqual(len(s.recording.view().events), 1)

    def test_failed_off_event_is_not_marked_confirmed(self):
        s, d = self.connect("COM35", delay=.02)
        initial = s.snapshot.state
        s.set_output(True, confirm_output_on=True, expected_voltage=initial.voltage_setpoint,
                     expected_current=initial.current_limit, expected_range=initial.output_range,
                     auto_record=True).result(2)
        wait_for(lambda: not s.snapshot.verification_pending)
        d.ignore_off = True
        d.ovp_tripped = True
        wait_for(lambda: s.snapshot.status == SessionStatus.ERROR)
        self.assertTrue(d.output)
        events = s.recording.view().events
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].reason, "OVERVOLTAGE_PROTECTION")
        self.assertFalse(events[0].off_verified)

    def test_hardware_trip_when_capture_stopped_does_not_create_event(self):
        s, d = self.connect("COM37", delay=.02)
        d.ocp_tripped = True
        wait_for(lambda: s.snapshot.protection.trip_reason is not None)
        self.assertEqual(s.recording.view().events, ())


try:
    import numpy as np
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from src.power_supply_control.gui.plot import GraphPanel, ArchiveDialog, POINT_BUDGET
    from src.power_supply_control.csv_recording import load_csv
    from src.power_supply_control.gui.theme import apply_theme
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "Qt required")
class LongGraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        apply_theme(cls.app)

    def setUp(self):
        class Session:
            def __init__(self):
                self.recording = Recording()
            def start_recording(self):
                self.recording.start()
            def stop_recording(self):
                self.recording.stop()
            def clear_recording(self):
                self.recording.clear()
        self.session = Session()
        self.r = self.session.recording
        self.panel = GraphPanel()
        self.panel.resize(1100, 650)
        self.panel.show()
        self.panel.bind(self.session, model="E3645A", port="COM35")
        self.addCleanup(self.close, self.panel)

    def close(self, panel):
        panel.dispose()
        panel.close()
        panel.deleteLater()
        QTest.qWait(10)

    def fill(self):
        self.r.start()
        for i in range(25000):
            self.r.append(1760000000+i*.02, 99.0 if i == 4123 else 12.0,
                          2.0 if i == 18833 else .1)

    def test_large_main_filter_and_exact_cursor_without_full_snapshot(self):
        self.fill()
        p = self.panel
        self.r.snapshot = lambda **_: self.fail("Main graph copied full recording")
        p.refresh()
        self.assertEqual(p._count, 25000)
        self.assertLessEqual(p._filtered_count, 3001)
        self.assertLess(len(p._recording_view.blocks), 3)
        p.mode.setCurrentIndex(p.mode.findData("all"))
        for checkbox in p.visibility.values():
            checkbox.setChecked(True)
        self.assertEqual(p._filtered_count, 25000)
        self.assertLessEqual(len(p.curves["voltage"].getData()[0]), POINT_BUDGET+2)
        self.assertIn(99.0, p.curves["voltage"].getData()[1])
        self.assertIn(2.0, p.curves["current"].getData()[1])
        self.assertTrue(p._preview_cache)
        p.stop()
        p.cursor_check.setChecked(True)
        time = 1760000000+12345*.02
        p._set_cursor(time+.001)
        self.assertAlmostEqual(p._cursor_time, time, places=5)
        p.plots["power"].getViewBox().setXRange(time-.06, time+.06, padding=0)
        QTest.qWait(60)
        self.assertGreaterEqual(len(p.curves["power"].getData()[0]), 5)
        p.set_collapsed(True)
        self.assertIsNone(p._recording_view)
        self.assertEqual(p._preview_cache, {})
        p.set_collapsed(False)
        self.assertEqual(p._count, 25000)

    def test_offline_all_points_session_and_csv_combined_separate(self):
        self.fill()
        self.r.stop()
        archive = GraphPanel(archive=True)
        archive.resize(1200, 750)
        archive.show()
        self.addCleanup(self.close, archive)
        archive.bind(self.session, model="E3645A", port="COM35")
        originals = np.array(list(self.r.view().rows()))
        def verify():
            for combined in (False, True):
                archive.set_layout_mode(combined)
                curves = archive.combined_plot.curves if combined else archive.curves
                for key, col in (("voltage", 1), ("current", 2), ("power", 3)):
                    x, y = curves[key].getData()
                    np.testing.assert_array_equal(x, originals[:, 0])
                    np.testing.assert_array_equal(y, originals[:, col])
        verify()
        with TemporaryDirectory() as folder:
            path = Path(folder)/"file.csv"
            export_csv(self.r.view(), path, model="E3645A", port="COM35")
            archive.bind_file(load_csv(path))
            verify()

    def test_event_with_real_sample_draws_measured_point_and_last_interval(self):
        self.r.start()
        ts = 1760000000.0
        self.r.append(ts, 10, .2)
        self.r.add_event(ts+.05, "OVP", sample=(ts, 10., .2, 2.))
        self.panel.refresh()
        self.assertEqual(len(self.panel._event_items), 2)
        scatter = self.panel._event_items[1][1]
        x, y = scatter.getData()
        self.assertEqual((x[0], y[0]), (ts, 2.))
        self.assertAlmostEqual(self.panel._view[1]-self.panel._view[0], 60.)
        self.assertEqual(self.panel._view[1], ts+.05)
        self.assertEqual(self.panel._filtered_count, 1)

    def test_sequence_marker_on_live_and_reopened_csv(self):
        generation,_=self.r.begin_sequence_capture(auto_start=True)
        ts=1760000000.
        self.r.append(ts,1,.1)
        self.r.sequence_marker(generation,ts+.05,"SEQ abc · WAIT USER")
        self.r.sequence_marker(generation,ts+.1,"SEQ abc · C1 S2 · OUTPUT ON confirmed")
        self.r.stop_sequence_capture(generation)
        self.panel.mode.setCurrentIndex(self.panel.mode.findData("all"))
        self.panel.refresh(force=True)
        self.assertEqual(len(self.panel._event_items),1)
        self.assertIn("OUTPUT ON confirmed",self.panel._event_items[0][1].toolTip())
        self.assertEqual(self.panel._event_items[0][1].label.format,"ON")
        self.assertNotIn("verification pending",self.panel._event_items[0][1].toolTip())
        with TemporaryDirectory() as folder:
            path=Path(folder)/"sequence.csv"
            export_csv(self.r.view(),path,model="E3645A",port="COM35")
            archive=GraphPanel(archive=True)
            self.addCleanup(self.close,archive)
            archive.bind_file(load_csv(path))
            self.assertEqual(len(archive.events), 1)
            event = archive.events[0]
            self.assertEqual(event.kind, "sequence")
            self.assertIn("OUTPUT ON confirmed", event.reason)

            def verify_lines(keys):
                # One stored event is drawn at the same timestamp on every
                # visible separate graph. Only the top graph has a caption.
                self.assertEqual(len(archive._event_items), len(keys))
                for (view, line), key in zip(archive._event_items, keys):
                    self.assertIs(view, archive.plots[key].getViewBox())
                    self.assertAlmostEqual(line.value(), event.timestamp)
                    self.assertIn("OUTPUT ON confirmed", line.toolTip())
                    self.assertNotIn("verification pending", line.toolTip())
                labels = [line.label.format for _, line in archive._event_items
                          if getattr(line, "label", None) is not None]
                self.assertEqual(labels, ["ON"])

            verify_lines(("voltage", "current", "power"))
            archive.visibility["current"].setChecked(False)
            verify_lines(("voltage", "power"))
            archive.visibility["current"].setChecked(True)
            verify_lines(("voltage", "current", "power"))

            archive.set_layout_mode(True)
            self.assertEqual(len(archive._event_items), 1)
            view, line = archive._event_items[0]
            self.assertIs(view, archive.combined_plot.views["voltage"])
            self.assertAlmostEqual(line.value(), event.timestamp)
            self.assertEqual(line.label.format, "ON")
            self.assertEqual(len(archive.events), 1)

    def test_events_toggle_clear_and_archive_protection_markers(self):
        self.r.start()
        self.r.append(1760000000, 12, .1)
        p = self.panel
        p.mode.setCurrentIndex(p.mode.findData("all"))
        p.set_collapsed(True)
        event = self.r.add_event(1760000000.1, "CC TIMEOUT")
        self.r.confirm_event(event, off_verified=True)
        self.r.append(1760000000.2, 0, 0)
        p.set_collapsed(False)
        self.assertEqual(len(p.events), 1)
        self.assertEqual(len(p._event_items), 1)  # default Power; status-only marker
        self.assertIn("Output OFF confirmed", p._event_items[0][1].toolTip())
        p.events_check.setChecked(False)
        self.assertEqual(p._event_items, [])
        p.events_check.setChecked(True)
        p.stop()
        archive = GraphPanel(archive=True)
        archive.bind(self.session, model="E3645A", port="COM35")
        self.addCleanup(self.close, archive)
        self.assertEqual(len(archive.events), 1)
        archive.set_layout_mode(True)
        self.assertEqual(len(archive._event_items), 1)
        p.clear()
        self.assertEqual(p._event_items, [])
        self.assertEqual(p.events, ())
        self.assertEqual(self.r.event_count(), 0)
