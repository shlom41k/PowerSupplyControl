"""Mixed USB/SCPI sequencing and confirmed per-device CC policy."""
import json
from threading import Event
from time import monotonic, sleep
import unittest

from src.power_supply_control.identity import DeviceIdentity
from src.power_supply_control.protection import DPS150CCPolicy, DPS150CCPolicies
from src.power_supply_control.sessions import DeviceManager, SessionBusy, SessionStatus
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
from src.power_supply_control.sequencing import Action, Phase, SequenceEngine, Step, Target
from src.power_supply_control.sequencing.capture import SequenceCapture
from src.power_supply_control.sequencing.editor import DraftRow, compile_draft, snapshot_specs
from src.power_supply_control.sequencing.multi_backend import MultiSessionBackend
from src.power_supply_control.transport.dps150_protocol import Register, SET
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from src.power_supply_control.transport.ethernet_transport import EthernetSettings
from src.power_supply_control.transport.serial_transport import SerialSettings


class PolicyTests(unittest.TestCase):
    def test_serial_and_endpoint_persistence(self):
        identity = DeviceIdentity("FNIRSI", "DPS-150", "123", "V1.2")
        unknown = DeviceIdentity("FNIRSI", "DPS-150", "0", "V1.2")
        store = DPS150CCPolicies()
        self.assertEqual(store.get(identity, "COM29"), DPS150CCPolicy(True, 50))
        store.set(identity, "COM29", DPS150CCPolicy(False, 80))
        store.set(unknown, "COM7", DPS150CCPolicy(True, 250))
        restored = DPS150CCPolicies(store.serialize())
        self.assertEqual(restored.get(identity, "COM8"), DPS150CCPolicy(False, 80))
        self.assertEqual(restored.get(unknown, "COM7"), DPS150CCPolicy(True, 250))
        self.assertEqual(restored.get(unknown, "COM8"), DPS150CCPolicy(True, 50))

    def test_corrupt_values_default_without_discarding_valid_entries(self):
        good = DeviceIdentity("FNIRSI", "DPS-150", "good", "V1.2")
        bad = DeviceIdentity("FNIRSI", "DPS-150", "bad", "V1.2")
        store = DPS150CCPolicies()
        store.set(good, "COM7", DPS150CCPolicy(False, 25))
        store.set(bad, "COM8", DPS150CCPolicy(False, 25))
        data = json.loads(store.serialize())
        for key in data:
            if "bad" in key:
                data[key] = {"enabled": "false", "timeout_ms": -1}
        restored = DPS150CCPolicies(json.dumps(data))
        self.assertEqual(restored.get(good, "COM7"), DPS150CCPolicy(False, 25))
        self.assertEqual(restored.get(bad, "COM8"), DPS150CCPolicy(True, 50))


class MixedSequenceTests(unittest.TestCase):
    def setUp(self):
        self.usb = DPS150SimulatedSerial()
        self.transports = {}
        self.runs = []
        def factory(cls, key, settings):
            self.transports[key] = cls(settings)
            return self.transports[key]
        self.manager = DeviceManager(
            transport_factory=lambda s: factory(DemoTransport, s.port, s),
            ethernet_transport_factory=lambda s: factory(DemoN5700Transport, s.endpoint, s),
            dps150_transport_factory=lambda s: DPS150Transport(s, serial_factory=lambda **kw: self.usb),
            poll_interval=.1)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for engine, future in self.runs:
            engine.request_stop()
            future.result(10)
        self.assertEqual(self.manager.close(5), ())

    def wait(self, predicate, timeout=5):
        deadline = monotonic()+timeout
        while monotonic()<deadline:
            if predicate():
                return
            sleep(.005)
        self.assertTrue(predicate(), "Timed out")

    def connect(self, settings, **kw):
        s = self.manager.connect(settings, allow_remote=True, protect=True,
                                 display=False, poll_interval=.1, **kw)
        self.wait(lambda: s.snapshot.status != SessionStatus.CONNECTING)
        self.assertEqual(s.snapshot.status, SessionStatus.READY, s.snapshot.error)
        return s

    def connect_usb(self, **kw):
        return self.connect(DPS150Settings("COM29", response_timeout=.1,
            open_settle_s=0, session_settle_s=0), **kw)

    def writes(self):
        return [f for f in self.usb.commands if f.command == SET]

    def output_writes(self):
        return [f.payload for f in self.writes() if f.register == Register.OUTPUT]

    def plan(self, sessions, *, late_invalid=False):
        targets = [Target(s.session_id) for s in sessions]
        rows = [DraftRow(Action.SET_VI, t, 1., .1, delay_s=0) for t in targets]
        for t in targets:
            rows += [DraftRow(Action.OUTPUT_ON, t, delay_s=0),
                     DraftRow(Action.WAIT_CV, t, delay_s=0, timeout_s=2)]
        rows.append(DraftRow(Action.WAIT_USER))
        if late_invalid:
            rows.append(DraftRow(Action.SET_VI, targets[-1], 25., .1, delay_s=0))
        rows.extend(DraftRow(Action.OUTPUT_OFF, t, delay_s=0) for t in reversed(targets))
        return compile_draft(rows, snapshot_specs(self.manager), repeats=1)

    def start(self, sessions, plan):
        reached = Event()
        capture = SequenceCapture(sessions, plan, names={s.session_id: s.snapshot.identity.model for s in sessions})
        def sink(event):
            capture(event)
            if event.name == "waiting_for_user":
                reached.set()
        engine = SequenceEngine(MultiSessionBackend(sessions, record=False), event_sink=sink)
        future = engine.start(plan)
        self.runs.append((engine, future))
        return engine, future, reached, capture

    def test_default_50_and_restored_disabled_policy(self):
        store = DPS150CCPolicies()
        s = self.connect_usb(dps150_cc_lookup=store.get)
        self.assertTrue(s.snapshot.protection.cc_enabled)
        self.assertEqual(s.snapshot.protection.cc_timeout_ms, 50)
        s.set_software_protection(enabled=False, timeout_ms=75).result(3)
        p = s.snapshot.protection
        store.set(s.snapshot.identity, s.settings.port, DPS150CCPolicy(p.cc_enabled, p.cc_timeout_ms))
        self.manager.disconnect("COM29")
        self.assertTrue(s.join(3))
        self.usb = DPS150SimulatedSerial()
        restored = DPS150CCPolicies(store.serialize())
        s = self.connect_usb(dps150_cc_lookup=restored.get)
        self.assertFalse(s.snapshot.protection.cc_enabled)
        self.assertEqual(s.snapshot.protection.cc_timeout_ms, 75)
        s.set_output(True, confirm_output_on=True, expected_voltage=5, expected_current=.3).result(3)
        self.usb.mode = 0
        n = s.snapshot.samples
        self.wait(lambda: s.snapshot.samples >= n+3)
        self.assertTrue(s.snapshot.state.output_enabled)
        self.assertIsNone(s.snapshot.protection.trip_reason)
        # Hardware fault supervision is independent from the disabled CC timer.
        self.usb.protection = 2
        self.wait(lambda: s.snapshot.protection.off_verified and s.snapshot.protection.trip_reason == "OCP")
        self.assertFalse(self.usb.output)

    def test_mixed_usb_rs232_ethernet_wait_user_and_common_archive(self):
        a, b, u = (self.connect(SerialSettings("COM35")),
                   self.connect(EthernetSettings("192.0.2.1")), self.connect_usb())
        sessions = (a,b,u)
        self.assertEqual({s.identifier for s in snapshot_specs(self.manager)}, {s.session_id for s in sessions})
        plan = self.plan(sessions)
        e, f, reached, capture = self.start(sessions, plan)
        self.assertTrue(reached.wait(5), str(f.result(0)) if f.done() else "WAIT USER not reached")
        self.assertTrue(all(s.profile_reserved and s.snapshot.state.output_enabled for s in sessions))
        with self.assertRaises(SessionBusy):
            u.set_software_protection(enabled=False, timeout_ms=50)
        sleep(.25)
        p = e.snapshot
        self.assertTrue(e.request_next_step(p.completed_cycles, p.step_number))
        r = f.result(5)
        self.assertEqual(r.phase, Phase.COMPLETED, r.error)
        self.assertTrue(r.off_verified)
        self.assertTrue(all(not s.profile_reserved and not s.snapshot.state.output_enabled for s in sessions))
        self.assertEqual(self.output_writes(), [b"\x01", b"\x00"])
        archived = capture.run_recording.archive("Power Sequencing")
        self.assertEqual(len(archived.series), 3)
        self.assertTrue(all(series.view.count > 0 for series in archived.series))

    def test_invalid_late_binary_step_rejects_entire_sequence_before_writes(self):
        a, u = self.connect(SerialSettings("COM35")), self.connect_usb()
        initial = a.snapshot.state
        _, f, _, _ = self.start((a,u), self.plan((a,u), late_invalid=True))
        r = f.result(5)
        self.assertEqual(r.phase, Phase.REJECTED, r.error)
        self.assertIn("dynamic limit", r.error)
        self.assertEqual(self.writes(), [])
        self.assertEqual(a.snapshot.state.voltage_setpoint, initial.voltage_setpoint)
        self.assertFalse(a.snapshot.state.output_enabled)
        self.assertFalse(a.profile_reserved or u.profile_reserved)

    def test_default_usb_cc_trip_stops_all_outputs_during_manual_wait(self):
        a, u = self.connect(SerialSettings("COM35")), self.connect_usb()
        _, f, reached, _ = self.start((a,u), self.plan((a,u)))
        self.assertTrue(reached.wait(5))
        self.usb.mode = 0
        r = f.result(5)
        self.assertEqual(r.phase, Phase.FAILED, r.error)
        self.assertIn("CC TIMEOUT", r.error)
        self.assertTrue(r.off_verified)
        self.assertFalse(self.transports["COM35"].output)
        self.assertFalse(self.usb.output)

    def test_stop_and_other_device_trip_shut_down_usb(self):
        for trip in (False, True):
            with self.subTest(trip=trip):
                a = (self.connect(SerialSettings("COM35")) if not trip
                     else self.manager.get("COM35"))
                u = self.connect_usb() if not trip else self.manager.get("COM29")
                e, f, reached, _ = self.start((a,u), self.plan((a,u)))
                self.assertTrue(reached.wait(5))
                if trip:
                    self.transports["COM35"].resistance_override = 1.
                else:
                    self.assertTrue(e.request_stop())
                r = f.result(5)
                self.assertEqual(r.phase, Phase.FAILED if trip else Phase.STOPPED, r.error)
                self.assertTrue(r.off_verified)
                self.assertFalse(self.usb.output)
                self.assertFalse(self.transports["COM35"].output)
                self.assertFalse(a.profile_reserved or u.profile_reserved)

    def test_usb_loss_stops_other_output_and_never_claims_usb_off(self):
        a, u = self.connect(SerialSettings("COM35")), self.connect_usb()
        _, f, reached, _ = self.start((a,u), self.plan((a,u)))
        self.assertTrue(reached.wait(5))
        self.usb.drop_next_reply = True
        r = f.result(5)
        self.assertEqual(r.phase, Phase.FAILED, r.error)
        self.assertFalse(r.off_verified)
        self.assertEqual({off.instrument: off.confirmed for off in r.off_results},
                         {a.session_id: True, u.session_id: False})
        self.assertFalse(self.transports["COM35"].output)

    def test_unverified_firmware_excluded(self):
        self.usb.other_version = b"V1.2"
        u = self.connect_usb()
        self.assertEqual(snapshot_specs(self.manager), ())
        from src.power_supply_control.sequencing.session_backend import cycle_plan
        _, f, _, _ = self.start((u,), cycle_plan(u, [(None,1.,.1)], on_s=.1, off_s=.1, repeats=1))
        self.assertEqual(f.result(3).phase, Phase.REJECTED)
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
