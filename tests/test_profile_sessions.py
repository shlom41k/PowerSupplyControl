"""Production session/queue integration against existing demo SCPI transports."""
from threading import Event
from time import monotonic, sleep
import unittest

from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport
from src.power_supply_control.sessions import DeviceManager, SessionBusy, SessionStatus
from src.power_supply_control.transport.serial_transport import SerialSettings
from src.power_supply_control.transport.ethernet_transport import EthernetSettings
from src.power_supply_control.transport.base import TransportError
from src.power_supply_control.sequencing import Action, Phase, SequenceEngine, Target, Plan, Step
from src.power_supply_control.sequencing.custom import ProfileRow, custom_plan
from src.power_supply_control.sequencing.session_backend import SessionBackend, cycle_plan


class TraceSerial(DemoTransport):
    def __init__(self, settings):
        super().__init__(settings)
        self.writes = []
        self.fail = False
        self.on_entered = Event()
        self.on_gate = Event()
        self.on_gate.set()

    def _check(self):
        super()._check()
        if self.fail:
            raise TransportError("Injected test connection loss")

    def write(self, command):
        self.writes.append(command)
        if command == "OUTP ON":
            self.on_entered.set()
            if not self.on_gate.wait(3):
                raise TransportError("Simulated acknowledgement deadline")
        return super().write(command)


class TraceDual(DemoE3648Transport):
    def __init__(self, settings):
        super().__init__(settings)
        self.writes = []

    def write(self, command):
        self.writes.append(command)
        return super().write(command)


def wait_ready(session, timeout=5):
    deadline = monotonic()+timeout
    while monotonic() < deadline:
        if session.snapshot.status == SessionStatus.READY and not session.snapshot.verification_pending:
            return
        if session.snapshot.status == SessionStatus.ERROR:
            break
        sleep(.01)
    raise AssertionError(f"Session not READY: {session.snapshot}")


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.transports = {}
        def serial(settings):
            t = TraceDual(settings) if settings.port == "COM39" else TraceSerial(settings)
            self.transports[settings.port] = t
            return t
        def lan(settings):
            t = DemoN5700Transport(settings)
            self.transports[settings.endpoint] = t
            return t
        self.manager = DeviceManager(transport_factory=serial, ethernet_transport_factory=lan, poll_interval=.1)
        self.engines = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for t in self.transports.values():
            if hasattr(t, "on_gate"):
                t.on_gate.set()
        for engine, future in self.engines:
            engine.request_stop()
            future.result(timeout=8)
        self.assertEqual(self.manager.close(8), ())

    def connect(self, port):
        if port == "LAN":
            session = self.manager.connect(EthernetSettings("192.0.2.1"), protect=True, display=False, allow_remote=True)
        else:
            session = self.manager.connect(SerialSettings(port), protect=True, display=False, allow_remote=True)
        wait_ready(session)
        return session

    def start(self, session, *, values=None, repeats=3, on=.04, off=.04, sink=None, record=True):
        if values is None:
            values = [(None, 1., .1)]
        plan = cycle_plan(session, values, on_s=on, off_s=off, repeats=repeats)
        engine = SequenceEngine(SessionBackend(session, record=record), event_sink=sink)
        future = engine.start(plan)
        self.engines.append((engine, future))
        return engine, future

    def start_custom(self, session, rows, *, repeats=1, sink=None, record=True):
        channels = tuple(v.channel_id for v in session.channel_views) or (None,)
        plan = custom_plan(Target(session.session_id), channels, tuple(rows), repeats)
        engine = SequenceEngine(SessionBackend(session, record=record), event_sink=sink)
        future = engine.start(plan)
        self.engines.append((engine, future))
        return engine, future

    def test_saved_custom_profile_portable_between_serial_and_ethernet(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from src.power_supply_control.sequencing.profile_file import (
            ProfileDocument, CUSTOM_PROFILE, write_profile, read_profile,
        )
        rows = (ProfileRow(True, .04, ((None, 1., .1),)),
                ProfileRow(True, .04, ((None, 2., .1),)), ProfileRow(False, .04))
        document = ProfileDocument(CUSTOM_PROFILE, (None,), 2, False, False, rows)
        with TemporaryDirectory() as root:
            path = Path(root) / "portable.json"
            write_profile(path, document)
            for port in ("COM35", "LAN"):
                with self.subTest(port=port):
                    session = self.connect(port)
                    loaded = read_profile(path)
                    limits = session.snapshot.profile.primary_channel.limits(session.snapshot.state.output_range)
                    loaded.check_limits({None: limits})
                    _, f = self.start_custom(session, loaded.rows, repeats=loaded.cycles,
                                             record=loaded.record_graphs)
                    p = f.result(timeout=8)
                    self.assertEqual((p.phase, p.completed_cycles), (Phase.COMPLETED, 2), p.error)
                    self.assertTrue(p.off_verified)
                    self.assertFalse(session.recording.status()[0])

    def test_custom_live_steps_and_repeat_no_redundant_writes(self):
        for port in ("COM35", "COM37"):
            with self.subTest(port=port):
                s = self.connect(port)
                rows = [ProfileRow(True, .04, ((None, 1., .1),)),
                        ProfileRow(True, .04, ((None, 2., .15),)),
                        ProfileRow(True, .04, ((None, 2., .15),)),
                        ProfileRow(False, .04), ProfileRow(False, .04)]
                samples = []
                def sink(event):
                    p = event.progress
                    if event.name == "step_confirmed" and p.step.action == Action.OUTPUT_ON:
                        samples.append((s.snapshot.state.voltage_setpoint,
                                        s.snapshot.state.current_limit,
                                        s.snapshot.state.output_enabled))
                _, f = self.start_custom(s, rows, repeats=2, sink=sink)
                p = f.result(timeout=8)
                self.assertEqual((p.phase, p.completed_cycles), (Phase.COMPLETED, 2), p.error)
                self.assertTrue(p.off_verified)
                trace = self.transports[port].writes
                self.assertEqual([x for x in trace if x.startswith("APPL ") or x.startswith("OUTP ")],
                                 ["APPL 1,0.1", "OUTP ON", "APPL 2,0.15", "OUTP OFF"]*2)
                self.assertEqual(samples, [(1., .1, True), (2., .15, True), (2., .15, True)]*2)

    def test_custom_last_on_is_turned_off_after_final_dwell(self):
        s = self.connect("COM35")
        _, f = self.start_custom(s, [ProfileRow(False, .04), ProfileRow(True, .04, ((None, 1., .1),))])
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.COMPLETED, p.error)
        self.assertTrue(p.off_verified)
        self.assertEqual([x for x in self.transports["COM35"].writes if x.startswith("OUTP ")],
                         ["OUTP ON", "OUTP OFF"])

    def test_custom_later_overrange_rejected_before_any_write(self):
        s = self.connect("COM35")
        rows = [ProfileRow(True, .04, ((None, 1., .1),)),
                ProfileRow(True, .04, ((None, 1000., .1),))]
        _, f = self.start_custom(s, rows)
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.REJECTED, p.error)
        self.assertIn("Step 2", p.error)
        self.assertFalse(any(x.startswith("APPL ") or x == "OUTP ON" for x in self.transports["COM35"].writes))
        self.assertFalse(s.profile_reserved)

    def test_custom_dual_separate_levels_and_shared_output(self):
        s = self.connect("COM39")
        rows = [ProfileRow(True, .04, (("1", .5, .1), ("2", 1.5, .15))),
                ProfileRow(False, .04),
                ProfileRow(True, .04, (("1", 1., .1), ("2", 2., .15))),
                ProfileRow(False, .04)]
        _, f = self.start_custom(s, rows, repeats=2)
        p = f.result(timeout=8)
        self.assertEqual((p.phase, p.completed_cycles), (Phase.COMPLETED, 2), p.error)
        self.assertTrue(p.off_verified)
        trace = self.transports["COM39"].writes
        self.assertEqual([x for x in trace if x.startswith("OUTP ")], ["OUTP ON", "OUTP OFF"]*4)
        self.assertEqual(sum(x.startswith("APPL ") for x in trace), 8)

    def test_custom_backend_rejects_unvalidated_dual_live_change(self):
        s = self.connect("COM39")
        target = Target(s.session_id)
        # Intentionally bypass the editor/compiler.
        plan = Plan(steps=(Step(Target(s.session_id, "1"), Action.SET_VI, voltage_v=1, current_limit_a=.1),
                           Step(Target(s.session_id, "2"), Action.SET_VI, voltage_v=2, current_limit_a=.1),
                           Step(target, Action.OUTPUT_ON, .04),
                           Step(Target(s.session_id, "1"), Action.SET_VI, voltage_v=2, current_limit_a=.1)))
        engine = SequenceEngine(SessionBackend(s))
        f = engine.start(plan)
        self.engines.append((engine, f))
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertIn("OFF step", p.error)
        self.assertFalse(any(x.startswith("APPL ") or x == "OUTP ON" for x in self.transports["COM39"].writes))

    def test_custom_n5700_live_change(self):
        s = self.connect("LAN")
        rows = [ProfileRow(True, .04, ((None, 1., .1),)),
                ProfileRow(True, .04, ((None, 2., .2),)),
                ProfileRow(False, .04)]
        _, f = self.start_custom(s, rows)
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.COMPLETED, p.error)
        self.assertTrue(p.off_verified)
        trace = self.transports[EthernetSettings("192.0.2.1").endpoint].commands
        self.assertEqual([x for x in trace if x.startswith("OUTP ")], ["OUTP ON", "OUTP OFF"])
        self.assertEqual([x for x in trace if x.startswith("VOLT ")], ["VOLT 1", "VOLT 2"])

    def test_custom_n5700_later_invalid_window_preflight(self):
        s = self.connect("LAN")
        t = self.transports[EthernetSettings("192.0.2.1").endpoint]
        t.uvl = .95
        for invalid in (.5, 14.9):  # below UVL/0.95 or above OVP/1.05
            t.commands.clear()
            rows = [ProfileRow(True, .04, ((None, 2., .1),)),
                    ProfileRow(True, .04, ((None, invalid, .1),))]
            _, f = self.start_custom(s, rows)
            p = f.result(timeout=8)
            self.assertEqual(p.phase, Phase.REJECTED, p.error)
            self.assertIn("UVL", p.error)
            self.assertFalse(any(x.startswith(("VOLT ", "CURR ", "OUTP ")) for x in t.commands))
            self.assertEqual(t.commands.count("VOLT:LIM:LOW?"), 1)
            self.assertFalse(s.profile_reserved)

    def test_custom_stop_during_live_level_change(self):
        s = self.connect("COM35")
        t = self.transports["COM35"]
        gate, entered = Event(), Event()
        original = t.write
        def write(command):
            if command == "APPL 2,0.1":
                entered.set()
                if not gate.wait(3):
                    raise TransportError("Simulated live write deadline")
            original(command)
        t.write = write
        self.addCleanup(gate.set)
        rows = [ProfileRow(True, .04, ((None, 1., .1),)),
                ProfileRow(True, .04, ((None, 2., .1),)),
                ProfileRow(True, 60., ((None, 3., .1),))]
        engine, f = self.start_custom(s, rows, repeats=None)
        self.assertTrue(entered.wait(4))
        self.assertTrue(engine.request_stop())
        self.assertFalse(f.done())
        gate.set()
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.STOPPED, p.error)
        self.assertTrue(p.off_verified)
        self.assertNotIn("APPL 3,0.1", t.writes)
        self.assertEqual([x for x in t.writes if x.startswith("OUTP ")], ["OUTP ON", "OUTP OFF"])

    def test_custom_cc_trip_during_changed_level(self):
        s = self.connect("COM35")
        t = self.transports["COM35"]
        def sink(event):
            if event.name == "step_started" and event.progress.step.action == Action.SET_VI and event.progress.step.voltage_v == 2:
                t.resistance_override = 1.
        rows = [ProfileRow(True, .04, ((None, 1., .1),)),
                ProfileRow(True, .5, ((None, 2., .1),)),
                ProfileRow(True, .04, ((None, 3., .1),))]
        _, f = self.start_custom(s, rows, sink=sink)
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.FAILED, p.error)
        self.assertIn("CC", p.error)
        self.assertTrue(p.off_verified)
        self.assertNotIn("APPL 3,0.1", t.writes)

    def test_serial_three_cycles_no_redundant_on_off_or_vi(self):
        for port in ("COM35", "COM37"):
            with self.subTest(port=port):
                s = self.connect(port)
                _, f = self.start(s)
                p = f.result(timeout=8)
                self.assertEqual((p.phase, p.completed_cycles), (Phase.COMPLETED, 3), p.error)
                self.assertTrue(p.off_verified)
                trace = self.transports[port].writes
                self.assertEqual([x for x in trace if x in ("OUTP ON", "OUTP OFF")],
                                 ["OUTP ON", "OUTP OFF"]*3)
                self.assertEqual(sum(x.startswith("APPL ") for x in trace), 1)
                self.assertFalse(s.profile_reserved)
                self.assertFalse(s.recording.status()[0])

    def test_n5700(self):
        s = self.connect("LAN")
        _, f = self.start(s)
        p = f.result(timeout=8)
        self.assertEqual((p.phase, p.completed_cycles), (Phase.COMPLETED, 3), p.error)
        self.assertTrue(p.off_verified)

    def test_dual_common_output_and_recording_both(self):
        s = self.connect("COM39")
        _, f = self.start(s, values=[("1", .5, .1), ("2", 1.5, .15)])
        p = f.result(timeout=8)
        self.assertEqual((p.phase, p.completed_cycles), (Phase.COMPLETED, 3), p.error)
        trace = self.transports["COM39"].writes
        self.assertEqual([x for x in trace if x in ("OUTP ON", "OUTP OFF")], ["OUTP ON", "OUTP OFF"]*3)
        self.assertEqual(sum(x.startswith("APPL ") for x in trace), 2)
        self.assertTrue(p.off_verified)
        self.assertTrue(all(not ch.snapshot.state.output_enabled for ch in s.channel_views))
        self.assertTrue(all(ch.recording.status()[1] > 0 for ch in s.channel_views))
        self.assertTrue(all(not ch.recording.status()[0] for ch in s.channel_views))

    def test_ovp_rejection_without_setpoints_or_on(self):
        s = self.connect("COM39")
        _, f = self.start(s, values=[("1", .5, .1), ("2", 5., .2)])
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.REJECTED, p.error)
        self.assertIn("OVP", p.error)
        self.assertFalse(any(x.startswith("APPL ") or x == "OUTP ON" for x in self.transports["COM39"].writes))
        self.assertFalse(s.profile_reserved)

    def test_shared_reservation_blocks_other_channel(self):
        s = self.connect("COM39")
        on = Event()
        def sink(event):
            if event.name == "step_confirmed" and event.progress.step.action == Action.OUTPUT_ON:
                on.set()
        engine, f = self.start(s, values=[("1", .5, .1), ("2", 1.5, .15)], repeats=None, on=60, sink=sink)
        self.assertTrue(on.wait(4))
        for view in s.channel_views:
            with self.assertRaises(SessionBusy):
                view.set_setpoints(voltage=1, current=.1)
            with self.assertRaises(SessionBusy):
                view.set_output(False)
            with self.assertRaises(SessionBusy):
                view.reset_trip()
        with self.assertRaises(SessionBusy):
            self.manager.disconnect("COM39")
        self.assertTrue(engine.request_stop())
        p = f.result(timeout=8)
        self.assertEqual((p.phase, p.completed_cycles), (Phase.STOPPED, 0), p.error)
        self.assertTrue(p.off_verified)
        self.assertFalse(s.profile_reserved)

    def test_stop_does_not_follow_inflight_on_with_another_on(self):
        s = self.connect("COM35")
        t = self.transports["COM35"]
        t.on_gate.clear()
        engine, f = self.start(s, repeats=None, on=60)
        self.assertTrue(t.on_entered.wait(4))
        with self.assertRaises(SessionBusy):
            s.set_output(False)
        self.assertTrue(engine.request_stop())
        self.assertFalse(f.done())
        t.on_gate.set()
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.STOPPED, p.error)
        self.assertTrue(p.off_verified, p.error)
        self.assertEqual([x for x in t.writes if x in ("OUTP ON", "OUTP OFF")], ["OUTP ON", "OUTP OFF"])

    def test_actual_session_cc_trip_aborts(self):
        s = self.connect("COM35")
        t = self.transports["COM35"]
        # Existing protection monitor, not the isolated Stage 1 simulator.
        t.resistance_override = .1
        _, f = self.start(s, values=[(None, 2., .1)], on=.5)
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertIn("CC", p.error)
        self.assertEqual(p.completed_cycles, 0)
        self.assertTrue(p.off_verified, p.error)
        self.assertTrue(s.snapshot.protection.trip_reason)
        self.assertFalse(s.snapshot.state.output_enabled)

    def test_communication_loss_never_claims_off(self):
        s = self.connect("COM35")
        t = self.transports["COM35"]
        def sink(event):
            if event.name == "step_confirmed" and event.progress.step.action == Action.OUTPUT_ON:
                t.fail = True
        _, f = self.start(s, on=.5, sink=sink)
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertFalse(p.off_verified)
        self.assertIn("OUTPUT OFF NOT VERIFIED", p.error)

    def test_unrelated_instrument_stays_available(self):
        a, b = self.connect("COM35"), self.connect("COM37")
        on = Event()
        def sink(event):
            if event.name == "step_confirmed" and event.progress.step.action == Action.OUTPUT_ON:
                on.set()
        engine, f = self.start(a, repeats=None, on=60, sink=sink)
        self.assertTrue(on.wait(4))
        self.assertFalse(b.profile_reserved)
        b.set_setpoints(voltage=1., current=.1).result(timeout=4)
        engine.request_stop()
        self.assertTrue(f.result(timeout=8).off_verified)

    def test_already_running_graph_remains_running(self):
        s = self.connect("COM35")
        s.start_recording()
        _, f = self.start(s, repeats=1)
        p = f.result(timeout=8)
        self.assertEqual(p.phase, Phase.COMPLETED, p.error)
        self.assertTrue(s.recording.status()[0])


if __name__ == "__main__":
    unittest.main()
