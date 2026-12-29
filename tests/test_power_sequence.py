"""Stage 1: no physical equipment or Qt; verified multi-session execution."""
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from tempfile import TemporaryDirectory
import runpy
import unittest

from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport, DEMO_DUAL_PORT
from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
from src.power_supply_control.sequencing import Action, Phase, Plan, SequenceEngine, Step, Target
from src.power_supply_control.sequencing.multi_backend import MultiSessionBackend
from src.power_supply_control.sequencing.capture import SequenceCapture
from src.power_supply_control.recording import Recording, marker_caption
from src.power_supply_control.sequencing.simulator import Instrument, Channel, SimulatedBackend
from src.power_supply_control.sessions import DeviceManager, SessionBusy, SessionStatus
from src.power_supply_control.transport.base import TransportError
from src.power_supply_control.transport.ethernet_transport import EthernetSettings
from src.power_supply_control.transport.serial_transport import SerialSettings


def setting(target, voltage=1., current=.1):
    return Step(target, Action.SET_VI, voltage_v=voltage, current_limit_a=current)


def sequence(a, b, *, repeats=1, dwell=.02, second_voltage=1.):
    return Plan((Step(a, Action.OUTPUT_ON), Step(a, Action.WAIT_CV, timeout_s=1),
                 Step(None, Action.WAIT, dwell), Step(b, Action.OUTPUT_ON),
                 Step(b, Action.WAIT_CV, timeout_s=1), Step(b, Action.OUTPUT_OFF),
                 Step(a, Action.OUTPUT_OFF)),
                repeats=repeats, setup=(setting(a), setting(b, second_voltage)))


class VirtualTime:
    def __init__(self):
        self.now = 0.
        self.on_wait = lambda: None

    def clock(self):
        return self.now

    def wait(self, stop, delay):
        if not stop.is_set():
            self.now += delay
            self.on_wait()


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.t = VirtualTime()
        self.a, self.b = Target("A"), Target("B")
        self.backend = SimulatedBackend(Instrument("A"), Instrument("B"))
        self.engine = SequenceEngine(self.backend, clock=self.t.clock, wait=self.t.wait)

    def run_plan(self, plan):
        return self.engine.start(plan).result(3)

    def test_wait_no_device_and_no_command(self):
        p = sequence(self.a, self.b, repeats=3, dwell=.25)
        self.assertEqual(p.instruments, ("A", "B"))
        self.assertAlmostEqual(p.nominal_cycle_s, .25)
        r = self.run_plan(p)
        self.assertEqual((r.phase, r.completed_cycles), (Phase.COMPLETED, 3))
        self.assertTrue(r.off_verified)
        self.assertAlmostEqual(r.elapsed_s, .75)
        self.assertEqual(self.backend.command_count, 2+4*3)

    def test_wait_cv_until_regulated(self):
        self.backend.set_cv_blocked("A")
        self.t.on_wait = lambda: self.backend.set_cv_blocked("A", False) if self.t.now >= .2 else None
        p = self.run_plan(sequence(self.a, self.b))
        self.assertEqual(p.phase, Phase.COMPLETED, p.error)
        self.assertGreaterEqual(p.elapsed_s, .2)
        self.assertTrue(p.off_verified)

    def test_wait_cv_timeout_no_next_enable(self):
        self.backend.set_cv_blocked("A")
        p = self.run_plan(sequence(self.a, self.b))
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertIn("WAIT CV timeout", p.error)
        self.assertTrue(p.off_verified)
        self.assertNotIn((self.b, Action.OUTPUT_ON), [(s.target, s.action) for s in self.backend.recent_commands])

    def test_stop_interrupts_wait_cv(self):
        self.backend.set_cv_blocked("A")
        self.t.on_wait = lambda: self.engine.request_stop()
        p = self.run_plan(sequence(self.a, self.b))
        self.assertEqual(p.phase, Phase.STOPPED)
        self.assertTrue(p.off_verified)

    def test_other_instrument_fault_during_cv_wait(self):
        self.backend.set_cv_blocked("A")
        self.t.on_wait = lambda: self.backend.inject_fault("B", "INJECTED")
        p = self.run_plan(sequence(self.a, self.b))
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertIn("INJECTED", p.error)
        self.assertTrue(p.off_verified)

    def test_wait_cv_before_on_rejected_before_mutation(self):
        plan = sequence(self.a, self.b)
        plan = replace(plan, steps=(Step(self.a, Action.WAIT_CV, timeout_s=1),)+plan.steps)
        p = self.run_plan(plan)
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertEqual(self.backend.command_count, 0)

    def test_invalid_wait_model(self):
        for args, kwargs in [
            ((self.a, Action.WAIT, .1), {}), ((None, Action.WAIT, 0), {}),
            ((None, Action.OUTPUT_ON), {}), ((self.a, Action.WAIT_CV), {}),
            ((self.a, Action.WAIT_CV), {"timeout_s":float("nan")}),
            ((self.a, Action.WAIT_CV), {"timeout_s":True}),
            ((self.a, Action.OUTPUT_OFF), {"timeout_s":1}),
        ]:
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                Step(*args, **kwargs)
        with self.assertRaises(ValueError):
            Plan((Step(None, Action.WAIT, .1),))


class ManualWaitTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = Target("A"), Target("B")
        self.backend = SimulatedBackend(Instrument("A"), Instrument("B"))
        self.engine = SequenceEngine(self.backend)
        self.future = None
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.engine.request_stop()
        if self.future is not None:
            self.future.result(3)

    def plan(self, *, repeats=1, adjacent=False):
        hold = (Step(None, Action.WAIT_USER),) * (2 if adjacent else 1)
        return Plan((Step(self.a, Action.OUTPUT_ON), Step(self.b, Action.OUTPUT_ON))
                    + hold + (Step(self.b, Action.OUTPUT_OFF), Step(self.a, Action.OUTPUT_OFF)),
                    setup=(setting(self.a), setting(self.b)), repeats=repeats)

    def start(self, plan):
        self.future = self.engine.start(plan)
        return self.future

    def wait_for(self, predicate):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            p = self.engine.snapshot
            if predicate(p):
                return p
            if self.future.done():
                self.fail(f"Sequence ended prematurely: {self.future.result()}")
            sleep(.005)
        self.fail("Manual wait not reached")

    def wait_at(self, cycle=0, step=3):
        return self.wait_for(lambda p: p.phase == Phase.WAITING_USER and
                             (p.completed_cycles,p.step_number)==(cycle,step))

    def test_hold_keeps_both_outputs_on_and_advance_preserves_order(self):
        self.assertFalse(self.engine.request_next_step(0,3))  # no early click
        f = self.start(self.plan())
        p = self.wait_at()
        self.assertEqual(p.step.action,Action.WAIT_USER)
        count = self.backend.command_count
        sleep(.16)
        self.assertFalse(f.done())
        self.assertEqual(self.backend.command_count,count)
        self.assertTrue(self.backend.instrument("A").output_enabled)
        self.assertTrue(self.backend.instrument("B").output_enabled)
        self.assertFalse(self.engine.request_next_step(0,4))  # wrong step
        self.assertTrue(self.engine.request_next_step(0,3))
        self.assertFalse(self.engine.request_next_step(0,3))
        r=f.result(3)
        self.assertEqual((r.phase,r.completed_cycles),(Phase.COMPLETED,1))
        self.assertTrue(r.off_verified)
        self.assertEqual([(s.target.instrument,s.action) for s in self.backend.recent_commands
                          if s.action in (Action.OUTPUT_ON,Action.OUTPUT_OFF)],
                         [("A",Action.OUTPUT_ON),("B",Action.OUTPUT_ON),
                          ("B",Action.OUTPUT_OFF),("A",Action.OUTPUT_OFF)])

    def test_each_pause_in_continuous_cycles_needs_its_own_click(self):
        f=self.start(self.plan(repeats=None,adjacent=True))
        self.wait_at()
        self.assertTrue(self.engine.request_next_step(0,3))
        self.wait_at(0,4)
        self.assertFalse(self.engine.request_next_step(0,3))
        self.assertTrue(self.engine.request_next_step(0,4))
        self.wait_at(1,3)
        self.assertFalse(self.engine.request_next_step(0,3))
        self.assertFalse(f.done())
        self.assertTrue(self.engine.request_stop())
        self.assertFalse(self.engine.request_next_step(1,3))
        r=f.result(3)
        self.assertEqual((r.phase,r.completed_cycles),(Phase.STOPPED,1))
        self.assertTrue(r.off_verified)

    def test_fault_during_hold_stops_without_user_click(self):
        f=self.start(self.plan())
        self.wait_at()
        self.backend.inject_fault("B","TEST TRIP",switch_off=False)
        r=f.result(3)
        self.assertEqual(r.phase,Phase.FAILED)
        self.assertIn("TEST TRIP",r.error)
        self.assertTrue(r.off_verified)
        self.assertFalse(self.backend.instrument("A").output_enabled)
        self.assertFalse(self.backend.instrument("B").output_enabled)

    def test_lost_connection_during_hold_attempts_other_output_off(self):
        f=self.start(self.plan())
        self.wait_at()
        self.backend.disconnect("A")
        r=f.result(3)
        self.assertEqual(r.phase,Phase.FAILED)
        self.assertEqual({x.instrument:x.confirmed for x in r.off_results},{"A":False,"B":True})
        self.assertFalse(self.backend.instrument("B").output_enabled)

    def test_timed_wait_and_cv_wait_cannot_be_skipped(self):
        self.backend.set_cv_blocked("A")
        p=sequence(self.a,self.b,dwell=20)
        f=self.start(p)
        self.wait_for(lambda p: p.phase==Phase.RUNNING and p.step_number==2)
        self.assertFalse(self.engine.request_next_step(0,2))
        self.backend.set_cv_blocked("A",False)
        self.wait_for(lambda p: p.phase==Phase.RUNNING and p.step_number==3)
        self.assertFalse(self.engine.request_next_step(0,3))
        self.assertTrue(self.engine.request_stop())
        self.assertTrue(f.result(3).off_verified)

    def test_manual_wait_validation(self):
        for args,kwargs in [((self.a,Action.WAIT_USER),{}),
                            ((None,Action.WAIT_USER,.1),{}),
                            ((None,Action.WAIT_USER),{"timeout_s":1}),
                            ((None,Action.WAIT_USER),{"voltage_v":1})]:
            with self.subTest(args=args,kwargs=kwargs),self.assertRaises(ValueError):
                Step(*args,**kwargs)
        with self.assertRaises(ValueError):
            Plan((Step(None,Action.WAIT_USER),))
        self.assertEqual(self.plan(repeats=None).nominal_cycle_s,0)


class TraceSerial(DemoTransport):
    def __init__(self, settings):
        super().__init__(settings)
        self.writes = []
        self.lost = False
        self.enable_entered = Event()
        self.enable_gate = Event()
        self.enable_gate.set()

    def _check(self):
        super()._check()
        if self.lost:
            raise TransportError("Injected disconnected transport")

    def write(self, command):
        self.writes.append(command)
        if command == "OUTP ON":
            self.enable_entered.set()
            if not self.enable_gate.wait(3):
                raise TransportError("Injected enable timeout")
        return super().write(command)


class MultiSessionTests(unittest.TestCase):
    def setUp(self):
        self.transports = {}
        self.runs = []
        def serial(settings):
            factory = DemoE3648Transport if settings.port == DEMO_DUAL_PORT else TraceSerial
            self.transports[settings.port] = factory(settings)
            return self.transports[settings.port]

        def ethernet(settings):
            self.transports[settings.endpoint] = DemoN5700Transport(settings)
            return self.transports[settings.endpoint]

        self.manager = DeviceManager(transport_factory=serial,
                                     ethernet_transport_factory=ethernet, poll_interval=.1)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for t in self.transports.values():
            if isinstance(t, TraceSerial):
                t.enable_gate.set()
        for engine, future in self.runs:
            engine.request_stop()
            future.result(10)
        self.assertEqual(self.manager.close(10), ())

    def connect(self, port):
        settings = EthernetSettings("192.0.2.1") if port == "LAN" else SerialSettings(port)
        s = self.manager.connect(settings, allow_remote=True, protect=True, display=False)
        deadline = monotonic()+5
        while monotonic() < deadline:
            snap = s.snapshot
            if snap.status == SessionStatus.READY and not snap.verification_pending and snap.operation is None:
                return s
            if snap.status == SessionStatus.ERROR:
                break
            sleep(.01)
        self.fail(f"Demo not READY: {s.snapshot}")

    def start(self, sessions, plan, sink=None):
        engine = SequenceEngine(MultiSessionBackend(sessions, record=False), event_sink=sink)
        future = engine.start(plan)
        self.runs.append((engine, future))
        return engine, future

    def test_capture_all_channels_manual_hold_and_shared_timestamps(self):
        a,d,c=self.connect("COM35"),self.connect(DEMO_DUAL_PORT),self.connect("LAN")
        ta,td=Target(a.session_id),Target(d.session_id)
        a.start_recording()
        a.recording.append(1,0,0)
        c.start_recording()
        plan=Plan((Step(ta,Action.OUTPUT_ON),Step(td,Action.OUTPUT_ON),
                   Step(None,Action.WAIT_USER),Step(td,Action.OUTPUT_OFF),Step(ta,Action.OUTPUT_OFF)),
                  setup=(setting(ta),setting(Target(td.instrument,"1")),setting(Target(td.instrument,"2"),2)))
        logs=[]
        class Log:
            def emit(self,event,**fields): logs.append((event,fields))
        capture=SequenceCapture((a,d,c),plan,names={ta.instrument:"COM35",td.instrument:"Dual"},
                                roles={ta.instrument:"Core"},activity_log=Log())
        reached=Event()
        recordings=[a.recording,*(v.recording for v in d.channel_views)]
        initial=[]
        def sink(event):
            capture(event)
            if event.name=="started":
                initial.extend(r.status()[0] for r in recordings)
            if event.name=="waiting_for_user":
                reached.set()
        engine,f=self.start((a,d,c),plan,sink)
        self.assertTrue(reached.wait(5))
        self.assertEqual(initial,[True]*3)
        group = capture.run_recording.state()
        self.assertEqual(len(group.series),3)
        self.assertEqual([s.color_index for s in group.series],[0,1,1])
        group_counts = [s.recording.status()[1] for s in group.series]
        counts=[r.status()[1] for r in recordings]
        deadline=monotonic()+3
        while monotonic()<deadline and not all(r.status()[1]>n for r,n in zip(recordings,counts)):
            sleep(.02)
        self.assertTrue(all(r.status()[1]>n for r,n in zip(recordings,counts)))
        self.assertTrue(all(s.recording.status()[1]>n for s,n in zip(group.series,group_counts)))
        self.assertTrue(engine.request_next_step(0,3))
        result=f.result(8)
        self.assertEqual(result.phase,Phase.COMPLETED,result.error)
        self.assertEqual(result.event_errors,0)
        self.assertEqual([r.status()[0] for r in recordings],[True,False,False])
        self.assertTrue(c.recording.status()[0])
        self.assertFalse(c.recording.snapshot().events)
        self.assertEqual(next(a.recording.snapshot().rows())[0],1)
        events=[[(e.timestamp,e.reason) for e in r.snapshot().events if e.kind=="sequence"] for r in recordings]
        self.assertEqual(events[0],events[1])
        self.assertEqual(events[0],events[2])
        labels=[label for _,label in events[0]]
        self.assertEqual(len(labels),4)
        self.assertEqual([marker_caption(e) for e in a.recording.snapshot().events],
                         ["ON", "ON", "OFF", "OFF"])
        self.assertTrue(any(kind=="sequence_waiting_for_user" for kind,_ in logs))
        self.assertTrue(any(kind=="sequence_step_confirmed" and fields["action"]=="WAIT USER"
                            for kind,fields in logs))
        self.assertTrue(all(fields["sequence_run_id"]==capture.run_id for _,fields in logs))
        self.assertEqual(logs[-1][0],"sequence_finished")
        self.assertTrue(all(r["confirmed"] for r in logs[-1][1]["off_results"]))
        group = capture.run_recording.state()
        archived = capture.run_recording.archive(plan.name)
        self.assertGreater(archived.count, 0)
        self.assertEqual(len(archived.series),3)
        self.assertEqual(len(archived.markers),4)
        self.assertEqual(group.phase,"COMPLETED")
        self.assertEqual([(m.instrument,m.caption) for m in group.markers],
                         [(ta.instrument,"ON"),(td.instrument,"ON"),(td.instrument,"OFF"),(ta.instrument,"OFF")])
        self.assertTrue(all(not s.recording.status()[0] and s.recording.view().first >= group.started_at
                            for s in group.series))
        before = tuple(s.recording.status() for s in group.series)
        a.recording.clear()
        a.recording.append(group.finished_at+1,1,1)
        self.assertEqual(tuple(s.recording.status() for s in group.series),before)

    def test_capture_stop_failure_and_rejection(self):
        a,b=self.connect("COM35"),self.connect("COM37")
        ta,tb=Target(a.session_id),Target(b.session_id)
        invalid=sequence(ta,tb,second_voltage=1000)
        _,f=self.start((a,b),invalid,SequenceCapture((a,b),invalid))
        self.assertEqual(f.result(8).phase,Phase.REJECTED)
        self.assertFalse(any(s.recording.event_count() or s.recording.status()[0] for s in (a,b)))
        plan=Plan((Step(ta,Action.OUTPUT_ON),Step(tb,Action.OUTPUT_ON),
                   Step(None,Action.WAIT_USER),Step(tb,Action.OUTPUT_OFF),Step(ta,Action.OUTPUT_OFF)),
                  setup=(setting(ta),setting(tb)))
        for failure in (False,True):
            reached=Event()
            capture=SequenceCapture((a,b),plan)
            def sink(event):
                capture(event)
                if event.name=="waiting_for_user":
                    reached.set()
            engine,f=self.start((a,b),plan,sink)
            self.assertTrue(reached.wait(5))
            if failure:
                self.transports["COM35"].lost=True
            else:
                engine.request_stop()
            result=f.result(8)
            self.assertEqual(result.phase,Phase.FAILED if failure else Phase.STOPPED,result.error)
            self.assertFalse(any(s.recording.status()[0] for s in (a,b)))
            self.assertEqual(result.event_errors,0)
            group = capture.run_recording.state()
            self.assertEqual(group.phase,result.phase.value)
            self.assertEqual(len(group.markers),4)
            self.assertEqual([m.caption for m in group.markers[:2]],["ON","ON"])
            self.assertEqual({m.instrument for m in group.markers[2:]},{a.session_id,b.session_id})
            self.assertTrue(all(not s.recording.status()[0] for s in group.series))
            for s in (a,b):
                markers=[e for e in s.recording.snapshot().events if e.kind=="sequence"
                         and e.reason.startswith(f"SEQ {capture.run_id[:8]} · ")]
                self.assertEqual(len(markers),3)
                self.assertEqual([marker_caption(e) for e in markers[:2]],["ON","ON"])
                self.assertEqual(marker_caption(markers[-1]),"OFF?" if failure else "OFF")
                self.assertIn("FAILED · OFF NOT VERIFIED" if failure else "Final shutdown",markers[-1].reason)

    def test_disabled_auto_capture_and_manual_restart(self):
        a,b=self.connect("COM35"),self.connect("COM37")
        a.start_recording()
        plan=sequence(Target(a.session_id),Target(b.session_id))
        capture=SequenceCapture((a,b),plan,record_graphs=False)
        _,f=self.start((a,b),plan,capture)
        self.assertEqual(f.result(8).phase,Phase.COMPLETED)
        self.assertIsNone(capture.run_recording)
        self.assertTrue(a.recording.status()[0])
        self.assertTrue(a.recording.event_count())
        self.assertFalse(b.recording.status()[0] or b.recording.event_count())
        rec=Recording()
        generation,owned=rec.begin_sequence_capture(auto_start=True)
        self.assertTrue(owned)
        rec.stop()
        rec.start()
        rec.stop_sequence_capture(generation)
        self.assertTrue(rec.status()[0])

    def test_mixed_serial_ethernet_and_unrelated_live_instrument(self):
        a, b, c = self.connect("COM35"), self.connect("LAN"), self.connect("COM37")
        c.set_setpoints(voltage=1, current=.1).result(3)
        c.set_output(True, confirm_output_on=True, expected_voltage=1, expected_current=.1).result(3)
        p = sequence(Target(a.session_id), Target(b.session_id), repeats=2)
        observed = []
        def sink(e):
            if e.name == "step_confirmed":
                observed.append((e.progress.step.action, a.snapshot.state.output_enabled,
                                 b.snapshot.state.output_enabled))
        _, f = self.start((a,b,c), p, sink)
        r = f.result(8)
        self.assertEqual((r.phase, r.completed_cycles), (Phase.COMPLETED, 2), r.error)
        self.assertTrue(r.off_verified)
        self.assertEqual({v.instrument for v in r.off_results}, {a.session_id,b.session_id})
        on = [(x,y) for action,x,y in observed if action == Action.OUTPUT_ON]
        self.assertEqual(on, [(True, False), (True, True)]*2)
        self.assertTrue(c.snapshot.state.output_enabled)
        self.assertFalse(any(s.profile_reserved for s in (a,b,c)))

    def test_late_invalid_setting_rejected_without_set_or_enable(self):
        a,b = self.connect("COM35"), self.connect("COM37")
        plan = sequence(Target(a.session_id), Target(b.session_id), second_voltage=1000)
        _, f = self.start((a,b), plan)
        r = f.result(8)
        self.assertEqual(r.phase, Phase.REJECTED, r.error)
        for t in self.transports.values():
            self.assertFalse(any(x.startswith("APPL ") or x == "OUTP ON" for x in t.writes))
        self.assertFalse(r.off_results)
        self.assertFalse(a.profile_reserved or b.profile_reserved)

    def test_conflict_rolls_back_partial_acquisition(self):
        a,b = self.connect("COM35"), self.connect("COM37")
        first,second = sorted((a,b), key=lambda s:s.session_id)
        token = second.reserve_profile()
        try:
            p = sequence(Target(first.session_id), Target(second.session_id))
            _, f = self.start((first,second), p)
            self.assertEqual(f.result(8).phase, Phase.REJECTED)
            self.assertFalse(first.profile_reserved)
            self.assertTrue(second.profile_reserved)
            for t in self.transports.values():
                self.assertFalse(any(x.startswith("APPL ") or x == "OUTP ON" for x in t.writes))
        finally:
            second.release_profile(token)

    def test_group_ownership_and_shared_output(self):
        a,d = self.connect("COM35"), self.connect(DEMO_DUAL_PORT)
        ta,td = Target(a.session_id),Target(d.session_id)
        setup = (setting(ta), setting(Target(td.instrument,"1")), setting(Target(td.instrument,"2"),2))
        p = Plan((Step(ta,Action.OUTPUT_ON), Step(td,Action.OUTPUT_ON),
                  Step(Target(td.instrument,"2"),Action.WAIT_CV,timeout_s=1),
                  Step(td,Action.WAIT_CV,timeout_s=1), Step(None,Action.WAIT,.2),
                  Step(td,Action.OUTPUT_OFF), Step(ta,Action.OUTPUT_OFF)), setup=setup)
        reached,gate = Event(),Event()
        def sink(e):
            if e.name=="step_confirmed" and e.progress.step.action==Action.WAIT_CV and e.progress.step.target==td:
                reached.set()
                gate.wait(3)
        engine,f = self.start((a,d),p,sink)
        try:
            self.assertTrue(reached.wait(5))
            self.assertTrue(all(v.snapshot.state.output_enabled for v in d.channel_views))
            self.assertTrue(a.profile_reserved and d.profile_reserved)
            with self.assertRaises(SessionBusy):
                d.channel_views[0].set_output(False)
            with self.assertRaises(SessionBusy):
                a.set_setpoints(voltage=2,current=.1)
        finally:
            gate.set()
        r=f.result(8)
        self.assertEqual(r.phase,Phase.COMPLETED,r.error)
        self.assertTrue(r.off_verified)
        self.assertTrue(all(not v.snapshot.state.output_enabled for v in d.channel_views))

    def test_independent_dual_on_and_missing_channel_rejected(self):
        a,d=self.connect("COM35"),self.connect(DEMO_DUAL_PORT)
        ta,td=Target(a.session_id),Target(d.session_id)
        set1=setting(Target(td.instrument,"1"))
        set2=setting(Target(td.instrument,"2"))
        for setup, target in [((setting(ta),set1),td),
                              ((setting(ta),set1,set2),Target(td.instrument,"1"))]:
            with self.subTest(target=target):
                p=Plan((Step(ta,Action.OUTPUT_ON),Step(target,Action.OUTPUT_ON)),setup=setup)
                _,f=self.start((a,d),p)
                r=f.result(8)
                self.assertEqual(r.phase,Phase.REJECTED,r.error)
                self.assertFalse(a.profile_reserved or d.profile_reserved)
                self.assertFalse(a.snapshot.state.output_enabled)

    def test_stop_in_flight_drains_enable_before_off_for_all(self):
        a,b=self.connect("COM35"),self.connect("COM37")
        ta,tb=Target(a.session_id),Target(b.session_id)
        t=self.transports["COM37"]
        t.enable_gate.clear()
        e,f=self.start((a,b),sequence(ta,tb))
        try:
            self.assertTrue(t.enable_entered.wait(5))
            self.assertTrue(e.request_stop())
        finally:
            t.enable_gate.set()
        r=f.result(8)
        self.assertEqual(r.phase,Phase.STOPPED,r.error)
        self.assertTrue(r.off_verified)
        self.assertEqual([x for x in t.writes if x.startswith("OUTP ")][-2:],["OUTP ON","OUTP OFF"])
        self.assertFalse(a.snapshot.state.output_enabled or b.snapshot.state.output_enabled)

    def test_lost_session_off_not_verified_other_output_is_off(self):
        a,b=self.connect("COM35"),self.connect("COM37")
        ta,tb=Target(a.session_id),Target(b.session_id)
        def sink(e):
            if e.name=="step_confirmed" and e.progress.step.target==tb and e.progress.step.action==Action.OUTPUT_ON:
                self.transports["COM35"].lost=True
        p=sequence(ta,tb)
        # Let normal asynchronous sampling observe the loss before a new action.
        p=replace(p,steps=p.steps[:4]+(Step(None,Action.WAIT,.5),)+p.steps[4:])
        _,f=self.start((a,b),p,sink)
        r=f.result(8)
        self.assertEqual(r.phase,Phase.FAILED,r.error)
        self.assertEqual({v.instrument:v.confirmed for v in r.off_results},
                         {a.session_id:False,b.session_id:True})
        self.assertFalse(b.snapshot.state.output_enabled)
        self.assertFalse(a.profile_reserved or b.profile_reserved)


    def test_manual_wait_keeps_demo_sessions_polling_and_stops_in_order(self):
        a,b=self.connect("COM35"),self.connect("LAN")
        ta,tb=Target(a.session_id),Target(b.session_id)
        p=Plan((Step(ta,Action.OUTPUT_ON),Step(tb,Action.OUTPUT_ON),
                Step(None,Action.WAIT_USER),Step(tb,Action.OUTPUT_OFF),Step(ta,Action.OUTPUT_OFF)),
               setup=(setting(ta),setting(tb)))
        reached=Event()
        ordered=[]
        def sink(event):
            if event.name=="waiting_for_user":
                reached.set()
            if event.name=="step_confirmed" and event.progress.step.action==Action.OUTPUT_OFF:
                ordered.append(event.progress.step.target)
        engine,f=self.start((a,b),p,sink)
        self.assertTrue(reached.wait(5))
        self.assertTrue(a.profile_reserved and b.profile_reserved)
        self.assertTrue(a.snapshot.state.output_enabled and b.snapshot.state.output_enabled)
        stamps=[s.snapshot.state.timestamp_utc for s in (a,b)]
        deadline=monotonic()+3
        while monotonic()<deadline:
            if all(s.snapshot.state.timestamp_utc>t for s,t in zip((a,b),stamps)):
                break
            sleep(.02)
        self.assertTrue(all(s.snapshot.state.timestamp_utc>t for s,t in zip((a,b),stamps)))
        self.assertFalse(f.done())
        self.assertTrue(a.snapshot.state.output_enabled and b.snapshot.state.output_enabled)
        with self.assertRaises(SessionBusy):
            a.set_setpoints(voltage=2,current=.1)
        self.assertTrue(engine.request_next_step(0,3))
        r=f.result(8)
        self.assertEqual(r.phase,Phase.COMPLETED,r.error)
        self.assertTrue(r.off_verified)
        self.assertEqual(ordered,[tb,ta])
        self.assertFalse(a.profile_reserved or b.profile_reserved)

    def test_demo_connection_failure_during_manual_hold(self):
        a,b=self.connect("COM35"),self.connect("COM37")
        ta,tb=Target(a.session_id),Target(b.session_id)
        reached=Event()
        p=Plan((Step(ta,Action.OUTPUT_ON),Step(tb,Action.OUTPUT_ON),
                Step(None,Action.WAIT_USER),Step(tb,Action.OUTPUT_OFF),Step(ta,Action.OUTPUT_OFF)),
               setup=(setting(ta),setting(tb)))
        engine,f=self.start((a,b),p,lambda e: reached.set() if e.name=="waiting_for_user" else None)
        self.assertTrue(reached.wait(5))
        self.transports["COM35"].lost=True
        r=f.result(8)
        self.assertEqual(r.phase,Phase.FAILED,r.error)
        self.assertEqual({v.instrument:v.confirmed for v in r.off_results},
                         {a.session_id:False,b.session_id:True})
        self.assertFalse(b.snapshot.state.output_enabled)
        self.assertFalse(a.profile_reserved or b.profile_reserved)
        self.assertFalse(engine.request_next_step(0,3))


class VersionTests(unittest.TestCase):
    def test_release_and_prerelease_windows_metadata(self):
        # Running the function does not invoke PyInstaller.
        from src.power_supply_control import __version__
        builder=runpy.run_path(str(Path(__file__).resolve().parents[1] / "build.py"))
        with TemporaryDirectory() as folder:
            resource=Path(folder)/"version.txt"
            builder["windows_version_resource"](resource,"test","20261226")
            text=resource.read_text(encoding="utf-8")
            self.assertIn(__version__,text)
            version_tuple=(*map(int,__version__.split("-")[0].split(".")),0)
            self.assertIn(f"filevers={version_tuple!r}",text)
            self.assertIn("flags=0x2" if "-" in __version__ else "flags=0x0",text)
            self.assertIn(f"ProductVersion', '{__version__}'",text)
            write_resource=builder["windows_version_resource"]
            write_resource.__globals__["VERSION"]="1.4.0"
            write_resource(resource,"test","20261226")
            release=resource.read_text(encoding="utf-8")
            self.assertIn("flags=0x0",release)
            self.assertIn("filevers=(1, 4, 0, 0)",release)
            write_resource.__globals__["VERSION"]="1.4.0-dev.11"
            write_resource(resource,"test","20261226")
            prerelease=resource.read_text(encoding="utf-8")
            self.assertIn("1.4.0-dev.11",prerelease)
            self.assertIn("flags=0x2",prerelease)


if __name__ == "__main__":
    unittest.main()
