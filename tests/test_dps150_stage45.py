"""Production Output Profiles over the byte-level DPS-150 simulator."""
import unittest
from time import monotonic, sleep
from threading import Event
from src.power_supply_control.sessions import DeviceManager, SessionStatus, SessionBusy
from src.power_supply_control.transport.dps150_protocol import Register, SET, GET
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from src.power_supply_control.sequencing import SequenceEngine, Phase, Target
from src.power_supply_control.sequencing.custom import ProfileRow, custom_plan
from src.power_supply_control.sequencing.session_backend import SessionBackend, cycle_plan
from src.power_supply_control.sequencing.multi_backend import MultiSessionBackend
from src.power_supply_control.sequencing.editor import snapshot_specs
from src.power_supply_control.drivers.base import ControlRejected


class BinaryProfileTests(unittest.TestCase):
    def setUp(self):
        self.fake = DPS150SimulatedSerial()
        self.manager = DeviceManager(dps150_transport_factory=lambda settings:
            DPS150Transport(settings, serial_factory=lambda **kw: self.fake))
        self.engines = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for engine, future in self.engines:
            engine.request_stop()
            future.result(10)
        self.assertEqual(self.manager.close(4), ())

    def wait(self, predicate, timeout=5):
        deadline = monotonic()+timeout
        while monotonic()<deadline:
            if predicate():
                return
            sleep(.01)
        self.assertTrue(predicate(), "Timed out")

    def connect(self, delay=.1):
        s = self.manager.connect(DPS150Settings("COM29", response_timeout=.1,
            open_settle_s=0, session_settle_s=0), allow_remote=True, poll_interval=delay)
        self.wait(lambda: s.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(s.snapshot.status, SessionStatus.READY, s.snapshot.error)
        return s

    def run_plan(self, s, plan, *, record=True, backend=None, sink=None):
        engine = SequenceEngine(backend or SessionBackend(s, record=record), event_sink=sink)
        f = engine.start(plan)
        self.engines.append((engine, f))
        return engine, f

    def custom(self, s, rows, repeats=1, **kw):
        return self.run_plan(s, custom_plan(Target(s.session_id), (None,), tuple(rows), repeats), **kw)

    def cycle(self, s, repeats=2, on=.05, off=.05, **kw):
        return self.run_plan(s, cycle_plan(s, [(None, 1., .1)], on_s=on, off_s=off, repeats=repeats), **kw)

    def writes(self):
        return [x for x in self.fake.commands if x.command == SET]

    def output_writes(self):
        return [x.payload for x in self.writes() if x.register == Register.OUTPUT]

    def test_usb_explicit_polling_delay_and_full_snapshots(self):
        s = self.connect(.2)
        self.assertEqual(s.poll_interval, .2)
        self.fake.commands.clear()
        n = s.snapshot.samples
        self.wait(lambda: s.snapshot.samples >= n+3)
        self.assertEqual(s.snapshot.state.timestamp_utc, s.snapshot.dps150.received_utc)
        self.assertTrue(all(x.command == GET and x.register == Register.SNAPSHOT for x in self.fake.commands))
        self.assertEqual(len(s.snapshot.configurations), 6)

    def test_power_cycle_ownership_recording_and_no_memory_writes(self):
        s = self.connect()
        initial = s.snapshot.dps150.presets
        engine, future = self.cycle(s, repeats=3, on=.12)
        result = future.result(10)
        self.assertEqual((result.phase, result.completed_cycles), (Phase.COMPLETED, 3), result.error)
        self.assertTrue(result.off_verified)
        self.assertEqual(self.output_writes(), [b"\x01", b"\x00"]*3)
        self.assertEqual([x.register for x in self.writes() if x.register != Register.OUTPUT],
                         [Register.CURRENT, Register.VOLTAGE])
        self.assertEqual(s.snapshot.dps150.presets, initial)
        self.assertFalse(s.recording.status()[0])
        self.assertGreater(s.recording.status()[1], 0)
        self.assertFalse(s.profile_reserved)

    def test_custom_live_steps_repeats_and_final_off(self):
        s = self.connect()
        rows = [ProfileRow(True, .05, ((None, 1., .1),)),
                ProfileRow(True, .05, ((None, 2., .2),)),
                ProfileRow(True, .05, ((None, 2., .2),))]
        _, f = self.custom(s, rows, repeats=2)
        result = f.result(10)
        self.assertEqual((result.phase, result.completed_cycles), (Phase.COMPLETED, 2), result.error)
        self.assertTrue(result.off_verified)
        self.assertEqual(self.output_writes(), [b"\x01", b"\x00"])
        self.assertAlmostEqual(s.snapshot.state.voltage_setpoint, 2.)
        self.assertAlmostEqual(s.snapshot.state.current_limit, .2, places=5)
        self.assertEqual(len([x for x in self.writes() if x.register != Register.OUTPUT]), 8)

    def test_all_levels_preflight_rejects_late_dynamic_limit(self):
        s = self.connect()
        for v, i, reason in ((25., .1, "dynamic limit"), (2., 5.2, "dynamic limit"),
                             (19., 4., "power limit"), (4., .2, "OVP/OCP")):
            with self.subTest(v=v, i=i):
                self.fake.opp = 50.
                self.fake.ovp = 3. if v == 4. else 30.
                self.fake.commands.clear()
                _, f = self.custom(s, [ProfileRow(True, .05, ((None, 1., .1),)),
                                      ProfileRow(True, .05, ((None, v, i),))])
                result = f.result(5)
                self.assertEqual(result.phase, Phase.REJECTED, result.error)
                self.assertIn(reason, result.error)
                self.assertEqual(self.writes(), [])
                self.assertFalse(s.profile_reserved)
        self.fake.ovp = 30.

    def test_input_temperature_limits(self):
        s = self.connect()
        for field, value, reason in (("input_v", 4., "Input voltage"),
                                      ("temperature", 80., "Temperature")):
            with self.subTest(field=field):
                old = getattr(self.fake, field)
                setattr(self.fake, field, value)
                _, f = self.cycle(s)
                result = f.result(5)
                self.assertEqual(result.phase, Phase.REJECTED, result.error)
                self.assertIn(reason, result.error)
                self.assertEqual(self.writes(), [])
                setattr(self.fake, field, old)

    def test_repeat_boundary_and_continuous_stop(self):
        s = self.connect()
        rows = [ProfileRow(True, .05, ((None, 1., .1),)),
                ProfileRow(True, .05, ((None, 2., .1),)),
                ProfileRow(False, .05)]
        e, f = self.custom(s, rows, repeats=None)
        self.wait(lambda: self.fake.output and s.profile_reserved)
        for action in (lambda: s.set_output(False), lambda: s.save_slot(1, confirm_overwrite=True),
                       lambda: s.request_disconnect()):
            with self.assertRaises(SessionBusy):
                action()
        self.assertTrue(e.request_stop())
        p = f.result(5)
        self.assertEqual(p.phase, Phase.STOPPED, p.error)
        self.assertTrue(p.off_verified)
        self.assertFalse(self.fake.output)
        self.assertFalse(s.profile_reserved)

    def test_hardware_fault_stops_profile_with_one_off(self):
        s = self.connect()
        _, f = self.cycle(s, repeats=None, on=20.)
        self.wait(lambda: s.snapshot.state.output_enabled)
        self.fake.protection = 2
        p = f.result(5)
        self.assertEqual(p.phase, Phase.FAILED, p.error)
        self.assertIn("OCP", p.error)
        self.assertTrue(p.off_verified, p.off_results)
        self.assertEqual(self.output_writes(), [b"\x01", b"\x00"])
        self.assertFalse(self.fake.output)
        self.assertEqual(s.snapshot.protection.trip_reason, "OCP")

    def test_cc_trip_stops_profile(self):
        s = self.connect()
        s.set_software_protection(enabled=True, timeout_ms=0).result(3)
        _, f = self.cycle(s, repeats=None, on=20.)
        self.wait(lambda: s.snapshot.state.output_enabled)
        self.fake.mode = 0
        p = f.result(5)
        self.assertEqual(p.phase, Phase.FAILED, p.error)
        self.assertIn("CC TIMEOUT", p.error)
        self.assertTrue(p.off_verified)
        self.assertEqual(self.output_writes(), [b"\x01", b"\x00"])

    def test_threshold_change_during_dwell_stops(self):
        s = self.connect()
        _, f = self.cycle(s, repeats=None, on=20.)
        self.wait(lambda: s.snapshot.state.output_enabled)
        self.fake.opp = 149.
        p = f.result(5)
        self.assertEqual(p.phase, Phase.FAILED, p.error)
        self.assertIn("thresholds changed", p.error)
        self.assertTrue(p.off_verified)
        self.assertFalse(self.fake.output)

    def test_lost_reply_no_second_on_and_off_not_claimed(self):
        s = self.connect()
        self.fake.drop_after_on = True
        _, f = self.cycle(s, repeats=3)
        p = f.result(5)
        self.assertEqual(p.phase, Phase.FAILED, p.error)
        self.assertFalse(p.off_verified)
        self.assertEqual(self.output_writes(), [b"\x01", b"\x00"])
        self.assertFalse(s.profile_reserved)

    def test_binary_single_device_sequence_supported(self):
        s = self.connect()
        self.assertEqual([spec.identifier for spec in snapshot_specs(self.manager)], [s.session_id])
        plan = cycle_plan(s, [(None,1.,.1)], on_s=.05, off_s=.05, repeats=1)
        _, f = self.run_plan(s, plan, backend=MultiSessionBackend((s,)))
        self.assertEqual(f.result(3).phase, Phase.COMPLETED)
        self.assertEqual(self.output_writes(), [b"\x01", b"\x00"])
        self.assertFalse(s.profile_reserved)

    def test_unverified_df_no_profiles(self):
        self.fake.other_version = b"V1.2"
        s = self.connect()
        _, f = self.cycle(s)
        self.assertEqual(f.result(3).phase, Phase.REJECTED)
        self.assertEqual(self.writes(), [])

if __name__ == "__main__":
    unittest.main()
