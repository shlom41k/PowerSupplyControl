"""Writer and multi-device integration tests without physical serial hardware."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch
import json

from src.power_supply_control.activity_log import ActivityLog
from src.power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.transport.serial_transport import SerialSettings


def read_rows(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


def wait_for(test, predicate, timeout=3):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        sleep(.01)
    test.fail("Timed out waiting for logger/session.")


class WriterTests(TestCase):
    def test_order_restart_and_exclusive_new_file(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "first.jsonl"
            log = ActivityLog()
            self.addCleanup(log.join)
            self.addCleanup(log.stop)
            self.assertFalse(log.emit("ignored"))
            log.start(path, demo=True)
            for i in range(100):
                self.assertTrue(log.emit("test", index=i, text="тест"))
            log.stop()
            self.assertTrue(log.join(3))
            rows = read_rows(path)
            self.assertEqual(rows[0]["event"], "log_start")
            self.assertTrue(rows[0]["demo"])
            self.assertEqual(rows[-1]["event"], "log_end")
            self.assertTrue(rows[-1]["complete"])
            self.assertEqual([r["seq"] for r in rows], list(range(1, 103)))
            self.assertEqual([r["index"] for r in rows[1:-1]], list(range(100)))
            self.assertEqual(len({r["log_id"] for r in rows}), 1)
            self.assertEqual(log.status.written, len(rows))
            self.assertFalse(log.emit("ignored"))
            original = path.read_bytes()
            log.start(path)
            self.assertTrue(log.join(3))
            self.assertEqual(log.status.phase, "error")
            self.assertEqual(path.read_bytes(), original)
            second = Path(folder) / "second.jsonl"
            log.start(second)
            log.stop()
            self.assertTrue(log.join(3))
            self.assertNotEqual(read_rows(second)[0]["log_id"], rows[0]["log_id"])

    def test_queue_overflow_stops_without_blocking_producer(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "overflow.jsonl"
            log = ActivityLog(capacity=2)
            entered, release = Event(), Event()
            original = Path.open

            def delayed_open(p, *args, **kwargs):
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("test writer gate")
                return original(p, *args, **kwargs)

            with patch.object(Path, "open", delayed_open):
                log.start(path)
                try:
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(log.emit("one"))
                    self.assertTrue(log.emit("two"))
                    start = monotonic()
                    self.assertFalse(log.emit("overflow"))
                    self.assertLess(monotonic() - start, .2)
                    self.assertEqual(log.status.phase, "stopping")
                    self.assertFalse(log.emit("ignored"))
                finally:
                    release.set()
                    log.stop()
                    self.assertTrue(log.join(3))
            self.assertEqual(log.status.phase, "error")
            self.assertIn("queue full", log.status.error)
            rows = read_rows(path)
            self.assertEqual([r["event"] for r in rows], ["log_start", "one", "two", "log_end"])
            self.assertFalse(rows[-1]["complete"])

    def test_open_failure_and_nonfinite_input(self):
        with TemporaryDirectory() as folder:
            log = ActivityLog()
            log.start(Path(folder) / "missing" / "x.jsonl")
            self.assertTrue(log.join(3))
            self.assertEqual(log.status.phase, "error")
            self.assertFalse(log.emit("ignored"))
            path = Path(folder) / "valid.jsonl"
            log.start(path)
            log.emit("invalid_user_input", value=float("nan"))
            log.stop()
            self.assertTrue(log.join(3))
            self.assertEqual(read_rows(path)[1]["value"], "nan")


class SessionLoggingTests(TestCase):
    def test_two_ports_commands_and_samples_even_without_graph_recording(self):
        with TemporaryDirectory() as folder:
            m = DeviceManager(transport_factory=DemoTransport, poll_interval=.02,
                              poll_mode=PollingMode.FAST)
            self.addCleanup(m.close)
            path = Path(folder) / "bench.jsonl"
            # Start after one instrument has already connected.
            a = m.connect(SerialSettings("COM35"), allow_remote=True, display=False)
            wait_for(self, lambda: a.snapshot.status == SessionStatus.READY)
            m.start_log(path, demo=True)
            b = m.connect(SerialSettings("COM37"), allow_remote=True, display=False)
            wait_for(self, lambda: b.snapshot.status == SessionStatus.READY)
            a.set_setpoints(voltage=3, current=.2).result(2)
            a.set_output(True, confirm_output_on=True, expected_voltage=3,
                         expected_current=.2, expected_range=a.snapshot.state.output_range).result(2)
            target = a.snapshot.samples + 3
            wait_for(self, lambda: a.snapshot.samples >= target)
            self.assertEqual(a.recording.status()[1], 0)
            a.set_output(False).result(2)
            self.assertEqual(m.close(timeout=5), ())
            self.assertFalse(m.activity_log.alive)
            rows = read_rows(path)
            self.assertEqual(rows[-1]["event"], "log_end")
            self.assertTrue(rows[-1]["complete"])
            self.assertEqual([r["seq"] for r in rows], list(range(1, len(rows)+1)))
            self.assertTrue(any(r["event"] == "session_context" and r["port"] == "COM35" for r in rows))
            samples = [r for r in rows if r["event"] == "measurement"]
            self.assertEqual({r["port"] for r in samples}, {"COM35", "COM37"})
            self.assertIn("E3645A", {r["model"] for r in samples})
            self.assertIn("E3634A", {r["model"] for r in samples})
            for port in ("COM35", "COM37"):
                seqs = [r["sample"] for r in samples if r["port"] == port]
                self.assertEqual(seqs, sorted(set(seqs)))
                self.assertTrue(all("full_state_at_local" in r for r in samples))
            self.assertTrue(any(r["port"] == "COM35" and r["output_enabled"]
                                and r["voltage_v"] == 3 for r in samples))
            requests = [r for r in rows if r["event"] == "command_requested"]
            self.assertEqual([r["command"] for r in requests], ["Setpoints", "Output ON", "Output OFF"])
            self.assertEqual(requests[0]["parameters"]["voltage_v"], 3)
            for request in requests:
                self.assertTrue(any(r.get("command_id") == request["command_id"]
                                    and r["event"] == "command_result"
                                    and r["outcome"] == "completed" for r in rows))
            disconnected = {r["port"] for r in rows if r["event"] == "session_status"
                            and r["status"] == "DISCONNECTED"}
            self.assertEqual(disconnected, {"COM35", "COM37"})

    def test_disk_failure_does_not_stop_session_or_graph_recording(self):
        with TemporaryDirectory() as folder:
            m = DeviceManager(transport_factory=DemoTransport, poll_interval=.1)
            self.addCleanup(m.close)
            a = m.connect(SerialSettings("COM35"), allow_remote=True, display=False)
            wait_for(self, lambda: a.snapshot.status == SessionStatus.READY)
            a.start_recording()
            m.start_log(Path(folder) / "missing" / "x.jsonl", demo=True)
            self.assertTrue(m.activity_log.join(3))
            self.assertEqual(m.activity_log.status.phase, "error")
            wait_for(self, lambda: a.recording.status()[1] >= 2)
            self.assertEqual(a.snapshot.status, SessionStatus.READY)
            a.set_setpoints(voltage=2).result(2)
            self.assertEqual(a.snapshot.state.voltage_setpoint, 2)
