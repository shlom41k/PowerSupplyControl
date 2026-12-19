"""Short acquisitions never replace complete command verification."""
from time import sleep
import unittest
from unittest.mock import patch

from src.power_supply_control.drivers.base import ControlRejected, RegulationMode, OutputRange
from src.power_supply_control.drivers.factory import create_driver
from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.registry import DeviceRegistry
from src.power_supply_control.sessions import DeviceManager, PollingMode, SessionStatus
from src.power_supply_control.transport.serial_transport import SerialSettings
from test_sessions import WorkerSimulator, wait_until

SHORT = ["MEAS:VOLT?", "MEAS:CURR?", "OUTP?", "STAT:QUES:COND?"]
FULL = ["OUTP?", "VOLT:RANG?", "VOLT?", "CURR?", "MEAS:VOLT?", "MEAS:CURR?",
        "STAT:QUES:COND?", "VOLT:RANG?", "OUTP?"]


class FastDriverTests(unittest.TestCase):
    def driver(self, sim):
        sim.connect()
        profile = DeviceRegistry().resolve(DeviceIdentity("Agilent Technologies", sim.model, "0", "1"))
        return create_driver(sim, profile)

    def test_short_reads_exactly_four_queries_and_caches_only_range_setpoints(self):
        for model in ("E3645A", "E3634A"):
            with self.subTest(model=model):
                sim = WorkerSimulator(model, output=True)
                d = self.driver(sim)
                before = d.read_state()
                sim.voltage, sim.current, sim.condition = 2.5, .3, 1
                sim.commands.clear()
                after = d.read_fast_state(before)
                self.assertEqual(sim.commands, SHORT)
                self.assertEqual(after.measured_voltage, 2.5)
                self.assertEqual(after.voltage_setpoint, before.voltage_setpoint)
                self.assertEqual(after.current_limit, before.current_limit)
                self.assertEqual(after.regulation_mode, RegulationMode.CC)
                self.assertEqual(after.output_range, before.output_range)
                self.assertGreaterEqual(after.timestamp_utc, before.timestamp_utc)

    def test_output_transition_requests_full_read(self):
        sim = WorkerSimulator()
        d = self.driver(sim)
        before = d.read_state()
        sim.output = True
        self.assertIsNone(d.read_fast_state(before))
        sim.commands.clear()
        self.assertTrue(d.read_state().output_enabled)
        self.assertEqual(sim.commands, FULL)


class FastSessionTests(unittest.TestCase):
    def setUp(self):
        self.a = WorkerSimulator("E3645A")
        self.b = WorkerSimulator("E3634A")
        self.manager = DeviceManager(transport_factory=lambda s: {"COM35": self.a, "COM37": self.b}[s.port])
        self.addCleanup(self.manager.close, 3)

    def connect(self, port, mode, interval):
        s = self.manager.connect(SerialSettings(port), allow_remote=True, display=False,
                                 poll_mode=mode, poll_interval=interval)
        wait_until(lambda: s.snapshot.status == SessionStatus.READY)
        return s

    @patch("src.power_supply_control.sessions.FULL_POLL_SECONDS", .6)
    def test_fast_records_each_sample_and_refreshes_full_state_periodically(self):
        s = self.connect("COM35", PollingMode.FAST, .1)
        initial = s.snapshot.full_state_timestamp
        s.start_recording()
        wait_until(lambda: s.recording.status()[1] >= 2)
        self.assertEqual(self.a.commands.count("VOLT?"), 1)
        self.assertEqual(s.snapshot.full_state_timestamp, initial)
        self.assertGreater(s.snapshot.state.timestamp_utc, initial)
        self.a.voltage = 2.75  # out-of-band change; visible on next complete read
        wait_until(lambda: s.snapshot.state.voltage_setpoint == 2.75)
        self.assertGreater(s.snapshot.full_state_timestamp, initial)
        wait_until(lambda: s.recording.status()[1] >= 5)
        s.stop_recording()
        rows = list(s.recording.snapshot().rows())
        self.assertGreaterEqual(len(rows), 5)
        self.assertEqual(len({row[0] for row in rows}), len(rows))
        self.assertTrue(all(row[3] == row[1]*row[2] for row in rows))
        self.assertGreater(self.a.commands.count("MEAS:VOLT?"), self.a.commands.count("VOLT?"))
        count = len(rows)
        before = s.snapshot.samples
        wait_until(lambda: s.snapshot.samples > before)
        self.assertEqual(s.recording.status()[1], count)

    def test_fast_20_and_50_ms_both_models(self):
        fast = self.connect("COM35", PollingMode.FAST, .02)
        slower = self.connect("COM37", PollingMode.FAST, .05)
        fast.start_recording()
        slower.start_recording()
        wait_until(lambda: slower.recording.status()[1] >= 6)
        fast.stop_recording()
        slower.stop_recording()
        for session, delay in ((fast, .02), (slower, .05)):
            self.assertEqual(session.poll_interval, delay)
            rows = list(session.recording.snapshot().rows())
            self.assertGreaterEqual(len(rows), 6)
            self.assertTrue(all(b[0]-a[0] >= delay-.003 for a,b in zip(rows, rows[1:])))
            self.assertEqual(session.snapshot.status, SessionStatus.READY)
        self.assertGreater(fast.recording.status()[1], slower.recording.status()[1])

    def test_independent_modes_and_delay(self):
        fast = self.connect("COM35", PollingMode.FAST, .1)
        slow = self.connect("COM37", PollingMode.SLOW, .5)
        fast.start_recording()
        slow.start_recording()
        sleep(.78)
        fast.stop_recording()
        slow.stop_recording()
        self.assertGreater(fast.recording.status()[1], slow.recording.status()[1])
        self.assertEqual(fast.poll_interval, .1)
        self.assertEqual(slow.poll_interval, .5)
        self.assertEqual(slow.poll_mode, PollingMode.SLOW)
        self.assertEqual(self.b.commands.count("MEAS:CURR?"), self.b.commands.count("VOLT?"))

    def test_fast_increases_sample_rate_with_same_configured_delay(self):
        # Give each simulated query a fixed response latency so query-count
        # savings translate into actual acquisition-rate savings.
        for instrument in (self.a, self.b):
            original = instrument.query
            def delayed(command, original=original):
                sleep(.025)
                return original(command)
            instrument.query = delayed
        fast = self.connect("COM35", PollingMode.FAST, .1)
        slow = self.connect("COM37", PollingMode.SLOW, .1)
        fast.start_recording()
        slow.start_recording()
        sleep(1.6)
        fast.stop_recording()
        slow.stop_recording()
        fast_rows = list(fast.recording.snapshot().rows())
        slow_rows = list(slow.recording.snapshot().rows())
        self.assertGreater(len(fast_rows), len(slow_rows))
        for rows in (fast_rows, slow_rows):
            self.assertTrue(all(b[0]-a[0] >= .095 for a,b in zip(rows, rows[1:])))

    def test_changed_output_triggers_full_read_and_no_duplicate_point(self):
        s = self.connect("COM35", PollingMode.FAST, .1)
        initial = s.snapshot.full_state_timestamp
        self.a.output = True
        self.a.voltage = 4.2
        wait_until(lambda: s.snapshot.state.output_enabled)
        self.assertEqual(s.snapshot.state.voltage_setpoint, 4.2)
        self.assertGreater(s.snapshot.full_state_timestamp, initial)
        self.assertEqual(s.snapshot.samples, 2)
        self.assertEqual(self.a.commands.count("VOLT?"), 2)

    def test_commands_still_verify_full_current_range_before_any_write(self):
        s = self.connect("COM35", PollingMode.FAST, .1)
        wait_until(lambda: s.snapshot.samples >= 2)
        self.a.output_range = "HIGH" # cached range is LOW
        with self.assertRaises(ControlRejected):
            s.set_setpoints(voltage=3, current=.1, allow_live=True,
                            expected_range=OutputRange.LOW).result(2)
        self.assertEqual(s.snapshot.state.output_range, OutputRange.HIGH)
        self.assertFalse(any(c.startswith("APPL ") for c in self.a.commands))
        result = s.set_setpoints(voltage=3, current=.1, allow_live=True,
                                  expected_range=OutputRange.HIGH).result(2)
        self.assertEqual(result.voltage_setpoint, 3)
        self.assertEqual(s.snapshot.full_state_timestamp, result.timestamp_utc)
        i = self.a.commands.index("APPL 3,0.1")
        self.assertEqual(self.a.commands[i-9:i], FULL)
        self.assertEqual(self.a.commands[i+2:i+11], FULL)

    def test_fast_read_failure_invalidates_snapshot_and_stops_recording(self):
        s = self.connect("COM35", PollingMode.FAST, .1)
        s.start_recording()
        wait_until(lambda: s.recording.status()[1] >= 1)
        self.a.fail_command = "MEAS:CURR?"
        wait_until(lambda: s.snapshot.status == SessionStatus.ERROR)
        self.assertIsNone(s.snapshot.state)
        self.assertFalse(s.recording.status()[0])
        self.assertGreaterEqual(s.recording.status()[1], 1)

    def test_bad_settings_rejected_before_opening_port(self):
        for interval in (float("nan"), float("inf"), 0, .01, True):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                self.manager.connect(SerialSettings("COM35"), allow_remote=True, poll_interval=interval)
        for delay in (.02, .05):
            with self.assertRaises(ValueError):
                self.manager.connect(SerialSettings("COM35"), allow_remote=True, poll_mode=PollingMode.SLOW, poll_interval=delay)
        with self.assertRaises(ValueError):
            self.manager.connect(SerialSettings("COM35"), allow_remote=True, poll_mode=PollingMode.FAST, poll_interval=.019)
        with self.assertRaises(ValueError):
            self.manager.connect(SerialSettings("COM35"), allow_remote=True, poll_mode="invalid")
        self.assertEqual(self.manager.snapshots(), ())
        self.assertEqual(self.a.commands, [])
