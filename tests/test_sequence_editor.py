"""Stage 2 planner and timeline; no Qt or physical equipment required."""
from dataclasses import replace
from time import monotonic, sleep
import unittest

from src.power_supply_control.sequencing import Action, Plan, Step, Target
from src.power_supply_control.sequencing.editor import (
    ChannelSpec, InstrumentSpec, DraftRow, compile_draft, targets_for,
    demo_draft, preview_timeline, snapshot_specs,
)
from src.power_supply_control.protection import HardwareProtection
from src.power_supply_control.sessions import DeviceManager, SessionStatus
from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.gui.demo_e3648 import DemoE3648Transport,DEMO_DUAL_PORT
from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
from src.power_supply_control.transport.serial_transport import SerialSettings
from src.power_supply_control.transport.ethernet_transport import EthernetSettings


def channel(ch=None, v=10., a=2.):
    return ChannelSpec(ch,"LOW",v,a,HardwareProtection(True,9.,True,1.))


class EditorTests(unittest.TestCase):
    def setUp(self):
        self.a=InstrumentSpec("a","Core",(channel(),))
        self.d=InstrumentSpec("d","Dual",(channel("1"),channel("2")))
        self.specs=(self.a,self.d)
        self.ta=Target("a")
        self.td=Target("d")
        self.d1=Target("d","1")
        self.d2=Target("d","2")

    def get_rows(self):
        return (
            DraftRow(Action.SET_VI,self.ta,voltage_v=1,delay_s=0),
            DraftRow(Action.SET_VI,self.d1,voltage_v=2,delay_s=0),
            DraftRow(Action.SET_VI,self.d2,voltage_v=3,delay_s=0),
            DraftRow(Action.OUTPUT_ON,self.ta,delay_s=.1),
            DraftRow(Action.OUTPUT_ON,self.td,delay_s=.2),
            DraftRow(Action.WAIT_CV,self.td,delay_s=0,timeout_s=2.),
            DraftRow(delay_s=.5),
            DraftRow(Action.OUTPUT_OFF,self.td,delay_s=.1),
            DraftRow(Action.OUTPUT_OFF,self.ta,delay_s=.1),
        )

    def test_action_specific_targets(self):
        self.assertEqual(tuple(t for t,_ in targets_for(Action.SET_VI,self.specs)),
                         (self.ta,self.d1,self.d2))
        self.assertEqual(tuple(t for t,_ in targets_for(Action.OUTPUT_ON,self.specs)),
                         (self.ta,self.td))
        self.assertEqual(tuple(t for t,_ in targets_for(Action.WAIT_CV,self.specs)),
                         (self.ta,self.td,self.d1,self.d2))
        self.assertEqual(targets_for(Action.WAIT,self.specs),())

    def test_draft_compiles_existing_model_and_timeline(self):
        p=compile_draft(self.get_rows(),self.specs,2)
        self.assertEqual(p.repeats,2)
        self.assertEqual(p.instruments,("a","d"))
        self.assertEqual(p.steps[5].timeout_s,2.)
        t=preview_timeline(p,self.specs)
        self.assertEqual(len(t.rails),3)
        self.assertEqual(len(t.spans),9)
        self.assertAlmostEqual(t.requested_s,1.)
        self.assertAlmostEqual(t.extent,1.)
        self.assertFalse(t.by_step)
        self.assertEqual(t.rails[0].levels[3].voltage,1)
        self.assertFalse(t.rails[1].levels[3].output_on)
        self.assertEqual([t.rails[i].levels[4].voltage for i in range(3)],[1,2,3])
        self.assertFalse(t.rails[1].levels[7].output_on)
        self.assertFalse(t.rails[0].levels[-1].output_on)
        self.assertEqual(t.spans[5].start,t.spans[5].end)

    def test_validation_ranges_protection_missing_session(self):
        rows=self.get_rows()
        for bad in (replace(rows[0],voltage_v=100),replace(rows[0],current_limit_a=1.5),
                    replace(rows[0],voltage_v=9),replace(rows[0],target=Target("disconnected"))):
            with self.subTest(bad=bad),self.assertRaisesRegex(ValueError,"Step 1"):
                compile_draft((bad,)+rows[1:],self.specs)
        with self.assertRaisesRegex(ValueError,"unavailable"):
            compile_draft(rows,(replace(self.a,identifier="a-new"),self.d))

    def test_shared_output_validation_and_cycle_boundary(self):
        rows=self.get_rows()
        with self.assertRaisesRegex(ValueError,"every channel"):
            compile_draft(rows[:2]+rows[3:],self.specs)
        with self.assertRaisesRegex(ValueError,"valid physical"):
            compile_draft(rows[:4]+(replace(rows[4],target=self.d1),)+rows[5:],self.specs)
        with self.assertRaisesRegex(ValueError,"WAIT CV requires OUTPUT ON"):
            compile_draft(rows[:4]+(rows[5],)+rows[4:],self.specs)
        changed=(DraftRow(Action.SET_VI,self.d1,voltage_v=4,delay_s=0),
                 DraftRow(Action.SET_VI,self.d2,voltage_v=3,delay_s=0),
                 DraftRow(Action.OUTPUT_ON,self.td,delay_s=.1),
                 DraftRow(Action.OUTPUT_OFF,self.td,delay_s=0),
                 DraftRow(Action.SET_VI,self.d1,voltage_v=5,delay_s=0),
                 DraftRow(Action.OUTPUT_ON,self.td,delay_s=.1))
        compile_draft(changed,self.specs,1)
        with self.assertRaisesRegex(ValueError,"OFF step"):
            compile_draft(changed,self.specs,2)

    def test_zero_time_preview_uses_steps_not_fake_seconds(self):
        rows=(replace(self.get_rows()[0],delay_s=0),
              DraftRow(Action.OUTPUT_ON,self.ta,delay_s=0),
              DraftRow(Action.OUTPUT_OFF,self.ta,delay_s=0))
        p=compile_draft(rows,self.specs)
        t=preview_timeline(p,self.specs)
        self.assertTrue(t.by_step)
        self.assertEqual((t.requested_s,t.extent),(0,3))
        with self.assertRaisesRegex(ValueError,"continuous"):
            compile_draft(rows,self.specs,None)

    def test_manual_wait_preview_uses_steps_without_invented_seconds(self):
        rows=self.get_rows()
        rows=rows[:6]+(DraftRow(Action.WAIT_USER,delay_s=0),)+rows[7:]
        p=compile_draft(rows,self.specs,None)
        self.assertEqual(targets_for(Action.WAIT_USER,self.specs),())
        self.assertIsNone(p.steps[6].target)
        self.assertEqual(p.steps[6].duration_s,0)
        t=preview_timeline(p,self.specs)
        self.assertTrue(t.by_step)
        self.assertEqual(t.extent,len(rows))
        self.assertAlmostEqual(t.requested_s,.5)
        self.assertEqual(t.spans[6].action,Action.WAIT_USER)
        self.assertEqual(t.spans[6].end-t.spans[6].start,1)
        self.assertEqual([r.levels[6].voltage for r in t.rails],[1,2,3])
        self.assertTrue(all(r.levels[6].output_on for r in t.rails))

    def test_setup_only_not_counted_as_preview_step(self):
        # An identical SET in setup and the cycle must not be lost or doubled.
        setup=(Step(self.ta,Action.SET_VI,voltage_v=1,current_limit_a=.1),)
        plan=Plan((setup[0],Step(self.ta,Action.OUTPUT_ON,.1)),setup=setup)
        t=preview_timeline(plan,self.specs)
        self.assertEqual(len(t.spans),2)
        self.assertAlmostEqual(t.extent,.1)

    def test_demo_example_and_invalid_duration(self):
        rows=demo_draft(self.specs)
        p=compile_draft(rows,self.specs,None)
        self.assertEqual(len(p.steps),10)
        self.assertEqual(p.steps[-1].target,self.ta)
        with self.assertRaises(ValueError):
            compile_draft((DraftRow(),),self.specs)
        with self.assertRaisesRegex(ValueError,"CV timeout"):
            modified=tuple(replace(r,timeout_s=0) if r.action==Action.WAIT_CV else r for r in rows)
            compile_draft(modified,self.specs)


class CachedDemoTests(unittest.TestCase):
    def test_snapshot_demo_specs_and_read_only_preview(self):
        writes={}
        class Trace(DemoTransport):
            def write(self,command):
                writes.setdefault(self.model,[]).append(command)
                return super().write(command)
        manager=DeviceManager(
            transport_factory=lambda s: DemoE3648Transport(s) if s.port==DEMO_DUAL_PORT else Trace(s),
            ethernet_transport_factory=DemoN5700Transport,poll_interval=.1)
        try:
            sessions=tuple(manager.connect(s,allow_remote=True,protect=True,display=False)
                           for s in (SerialSettings("COM35"),SerialSettings("COM37"),SerialSettings(DEMO_DUAL_PORT),
                                     EthernetSettings("192.0.2.1")))
            deadline=monotonic()+5
            while monotonic()<deadline:
                if all(s.snapshot.status==SessionStatus.READY and not s.snapshot.verification_pending
                       for s in sessions):
                    break
                sleep(.01)
            specs=snapshot_specs(manager)
            self.assertEqual(len(specs),4)
            self.assertEqual([len(d.channels) for d in specs],[1,1,2,1])
            before={key:tuple(value) for key,value in writes.items()}
            rows=demo_draft(specs)
            p=compile_draft(rows,specs,3)
            t=preview_timeline(p,specs)
            self.assertEqual(len(t.rails),5)
            self.assertEqual({key:tuple(value) for key,value in writes.items()},before)
            self.assertFalse(any(s.profile_reserved or s.snapshot.state.output_enabled for s in sessions))
            manager.disconnect("COM35")
            sessions[0].join(3)
            self.assertNotIn(sessions[0].session_id,{d.identifier for d in snapshot_specs(manager)})
            with self.assertRaisesRegex(ValueError,"unavailable"):
                compile_draft(rows,snapshot_specs(manager))
        finally:
            self.assertEqual(manager.close(5),())
