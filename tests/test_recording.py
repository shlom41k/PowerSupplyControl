import csv
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest

from src.power_supply_control.recording import Recording, CSV_COLUMNS, export_csv
from src.power_supply_control.sessions import DeviceManager, SessionStatus, SessionUnavailable
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.transport.serial_transport import SerialSettings


class RecordingTests(unittest.TestCase):
    def test_starts_stopped_stop_resume_clear_and_gap_segments(self):
        r = Recording()
        r.append(10, 1, .1)
        self.assertEqual(r.status()[1], 0)
        r.start()
        r.append(11, 2, .25)
        r.append(12, 3, .5)
        r.stop()
        r.append(13, 4, .5)
        r.start()
        r.append(14, 5, .5)
        r.append(30, 6, .5)  # time gap
        r.append(29, 7, .5)  # PC clock correction
        rows = list(r.snapshot().rows())
        self.assertEqual([row[0] for row in rows], [11, 12, 14, 30, 29])
        self.assertEqual([int(row[4]) for row in rows], [1, 1, 2, 3, 4])
        self.assertEqual([row[3] for row in rows], [.5, 1.5, 2.5, 3, 3.5])
        self.assertIsNone(r.snapshot(since=r.status()[2]))
        r.clear()
        self.assertEqual(r.status()[:2], (True, 0))
        r.append(31, 1, 2)
        self.assertEqual(list(r.snapshot().rows()), [(31., 1., 2., 2., 1.)])
        r.stop()
        r.clear()
        self.assertEqual(r.status()[:2], (False, 0))

    def test_no_capacity_truncation_and_immutable_versioned_snapshots(self):
        r = Recording()
        r.start()
        for i in range(15000):
            r.append(i, float(i), .01)
        s = r.snapshot()
        self.assertEqual(s.count, 15000)
        r.clear()
        self.assertEqual(s.count, 15000)
        self.assertEqual(len(list(s.rows())), 15000)
        self.assertEqual(r.status()[1], 0)

    def test_csv_exports_all_original_samples_with_local_time_and_segment(self):
        r = Recording()
        r.start()
        r.append(1760000000.125, 1.23456789, .123456789)
        with TemporaryDirectory() as tmp:
            p = Path(tmp)/"points.csv"
            with self.assertRaises(ValueError):
                export_csv(r.snapshot(), p, model="E3645A", port="COM35")
            r.stop()
            r.start()
            r.append(1760000040.25, 3.2, .1)
            r.stop()
            export_csv(r.snapshot(), p, model="E3645A", port="COM35")
            with p.open(encoding="utf-8-sig", newline="") as file:
                reader = csv.DictReader(file, delimiter=";")
                self.assertEqual(tuple(reader.fieldnames), CSV_COLUMNS)
                rows = list(reader)
            self.assertEqual(len(rows), 2)
            self.assertEqual(float(rows[0]["voltage_v"]), 1.23456789)
            self.assertEqual(float(rows[0]["power_w"]), 1.23456789*.123456789)
            self.assertNotIn("timestamp_utc", rows[0])
            from datetime import datetime
            self.assertAlmostEqual(datetime.fromisoformat(rows[0]["timestamp_local"]).timestamp(), 1760000000.125)
            self.assertEqual(tuple(reader.fieldnames), ("port", "model", "segment", "timestamp_local", "voltage_v", "current_a", "power_w"))
            self.assertEqual([int(row["segment"]) for row in rows], [1, 2])
            self.assertEqual(rows[0]["model"], "E3645A")
            self.assertEqual(rows[0]["port"], "COM35")

    def test_thread_safe_stop(self):
        r = Recording()
        r.start()
        def producer():
            for i in range(5000):
                r.append(i, 1, 2)
        worker = Thread(target=producer)
        worker.start()
        r.stop()
        count = r.status()[1]
        worker.join()
        self.assertEqual(r.status()[1], count)


class SessionCaptureTests(unittest.TestCase):
    def wait(self, predicate):
        until = monotonic()+3
        while monotonic() < until:
            if predicate():
                return
            sleep(.01)
        self.fail("Timed out waiting for session state")

    def test_capture_without_gui_polling_and_independent_sessions(self):
        manager = DeviceManager(transport_factory=DemoTransport, poll_interval=.1)
        self.addCleanup(manager.close, 3)
        a = manager.connect(SerialSettings("COM35"), allow_remote=True, display=False)
        b = manager.connect(SerialSettings("COM37"), allow_remote=True, display=False)
        self.wait(lambda: a.snapshot.status == b.snapshot.status == SessionStatus.READY)
        self.assertEqual((a.recording.status()[1], b.recording.status()[1]), (0, 0))
        a.start_recording()
        self.wait(lambda: a.recording.status()[1] >= 3)
        self.assertEqual(b.recording.status()[1], 0)
        a.stop_recording()
        before = a.recording.status()[1]
        previous_sample = a.snapshot.samples
        b.start_recording()
        self.wait(lambda: a.snapshot.samples >= previous_sample+2 and b.recording.status()[1] >= 2)
        self.assertEqual(a.recording.status()[1], before)
        a.start_recording()
        self.wait(lambda: a.recording.status()[1] > before)
        manager.disconnect("COM35")
        self.assertTrue(a.join(3))
        self.assertFalse(a.recording.status()[0])
        self.assertGreater(a.recording.status()[1], before)
        with self.assertRaises(SessionUnavailable):
            a.start_recording()
        self.assertTrue(b.recording.status()[0])
        manager.disconnect("COM37")
        self.assertTrue(b.join(3))
