"""Production ARB session/panel tests with the stateful bench fake."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
from dataclasses import replace
from PySide6.QtWidgets import QApplication
from src.power_supply_control.arbitrary import ArbKind, ArbitraryShape
from src.power_supply_control.generator import Waveform, waveform_preview
from src.power_supply_control.generator_session import GeneratorSession
from src.power_supply_control.gui.generator_hardware import HardwareView, HardwareGeneratorPanel
from test_generator_arb_bench import ArbFake, SHAPE


class ArbSessionTests(unittest.TestCase):
    def setUp(self):
        self.t = ArbFake()
        self.session = GeneratorSession(self.t.settings, transport_factory=lambda _: self.t)
        self.addCleanup(self.session.close)

    def run_action(self, *args):
        return self.session.submit(*args).result(6)

    def assert_ok(self, snap):
        self.assertFalse(snap.error, snap.message)
        self.assertIsNotNone(snap.state, snap.message)
        return snap

    def connect(self):
        return self.assert_ok(self.run_action("connect"))

    def draft(self, snap, shape):
        return replace(snap.state.settings, waveform=Waveform.ARBITRARY, arbitrary=shape,
                       frequency_hz=1000, amplitude_vpp=.5, offset_v=0)

    def test_builtin_named_and_output(self):
        snap = self.connect()
        self.assertEqual(snap.arb_inventory.catalog.nonvolatile, ("PREVIOUS",))
        self.assertEqual(self.t.writes, [])
        s = self.draft(snap, ArbitraryShape(ArbKind.SINC))
        snap = self.assert_ok(self.run_action("apply", s))
        self.assertEqual(snap.state.settings.arbitrary, s.arbitrary)
        ref = snap.arb_inventory.attribute("PREVIOUS")
        s = self.draft(snap, ArbitraryShape(ArbKind.STORED, reference=ref))
        snap = self.assert_ok(self.run_action("apply", s))
        self.assertEqual(snap.state.settings.arbitrary.reference, ref)
        self.assertEqual(len(waveform_preview(snap.state.settings).time_s),0)
        self.assertTrue(self.assert_ok(self.run_action("output",True,snap.state.settings)).state.output_enabled)
        self.assertFalse(self.assert_ok(self.run_action("output",False,None)).state.output_enabled)
        self.assert_ok(self.run_action("save",2,snap.state.settings))
        self.assertEqual(self.assert_ok(self.run_action("recall",2,True)).state.settings.arbitrary.reference,ref)
        self.assertFalse(any(op=="upload" for op,c in self.t.calls))

    def test_custom_upload_frequency_delta_and_copy(self):
        snap = self.connect()
        s = self.draft(snap,SHAPE)
        snap = self.assert_ok(self.run_action("apply",s))
        self.assertEqual(snap.state.settings.arbitrary,SHAPE)
        self.assertTrue(snap.arb_inventory.catalog.volatile)
        self.assertEqual(len([c for op,c in self.t.calls if op=="upload"]),1)
        self.assertTrue([c for op,c in self.t.calls if op=="upload"][0][1])
        before = len(self.t.writes)
        s = replace(snap.state.settings,frequency_hz=2000)
        snap = self.assert_ok(self.run_action("apply",s))
        self.assertEqual(self.t.writes[before:],["FREQ 2000"])
        self.assertEqual(len([c for op,c in self.t.calls if op=="upload"]),1)
        rejected = self.run_action("save",2,snap.state.settings)
        self.assertTrue(rejected.error)
        self.assertIsNotNone(rejected.state)
        self.assertNotIn("*SAV 2",self.t.writes)
        snap = self.assert_ok(self.run_action("arb_copy","NEW_ARB"))
        self.assertEqual(snap.arb_inventory.catalog.free,2)
        self.assertEqual(snap.arb_inventory.attribute("NEW_ARB").points,snap.arb_inventory.attribute("VOLATILE").points)
        self.assertIn("PREVIOUS",self.t.nv)
        self.assertTrue(self.run_action("arb_copy","PREVIOUS").error)
        self.assertEqual(len(self.t.nv),2)
        self.assert_ok(self.run_action("get"))
        self.run_action("disconnect")
        snap = self.connect()
        self.assertEqual(snap.state.settings.arbitrary.kind,ArbKind.STORED)
        self.assertEqual(snap.state.settings.arbitrary.reference.name,"VOLATILE")

    def test_existing_volatile_and_full_memory_never_overwritten(self):
        self.t.nv.update({"OTHER1":(19,1.,0.),"OTHER2":(21,1.,0.),"OTHER3":(65536,1.,0.)})
        self.t.volatile = (16,.5,.1)
        snap = self.connect()
        s = self.draft(snap,SHAPE)
        bad = self.run_action("apply",s)
        self.assertTrue(bad.error)
        self.assertIsNotNone(bad.state)
        self.assertEqual(self.t.writes,[])
        snap = self.assert_ok(self.run_action("apply",s,True))
        self.assertEqual(snap.state.settings.arbitrary,SHAPE)
        self.assertTrue(self.run_action("arb_copy","NEW_ARB").error)
        self.assertFalse(any(c.startswith("DATA:COPY") for c in self.t.writes))
        self.assertEqual(set(self.t.nv),{"PREVIOUS","OTHER1","OTHER2","OTHER3"})

    def test_upload_failure_ends_session(self):
        snap = self.connect()
        self.t.upload_failure=True
        bad = self.run_action("apply",self.draft(snap,SHAPE))
        self.assertTrue(bad.error)
        self.assertIsNone(bad.state)
        self.assertNotIn("OUTP ON",self.t.writes)

    def test_span_check_before_any_writes(self):
        snap = self.connect()
        s = replace(self.draft(snap,ArbitraryShape(ArbKind.SINC)),amplitude_vpp=19.)
        bad = self.run_action("apply",s)
        self.assertTrue(bad.error)
        self.assertIsNotNone(bad.state)
        self.assertEqual(self.t.writes,[])


class ArbPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_catalog_stored_preview_and_full_memory(self):
        t = ArbFake()
        t.nv.update({"OTHER1":(19,1.,0.),"OTHER2":(21,1.,0.),"OTHER3":(65536,1.,0.)})
        t.values.update({"FUNC?":"USER","FUNC:USER?":"PREVIOUS"})
        s = GeneratorSession(t.settings,transport_factory=lambda _:t)
        self.addCleanup(s.close)
        snap = s.submit("connect").result(5)
        self.assertIsNotNone(snap.state,snap.message)
        view=HardwareView()
        view.update(snap)
        calls=[]
        p=HardwareGeneratorPanel(view,lambda *args:calls.append(args))
        self.addCleanup(p.deleteLater)
        self.addCleanup(p.close)
        p.render_arb_catalog()
        p.load_settings(view.settings)
        p.set_busy(False)
        p.show()
        self.app.processEvents()
        self.assertEqual(p.arb_kind.currentData(),"stored:PREVIOUS")
        self.assertIn("samples unavailable",p.preview_note.text())
        self.assertFalse(p.animation_timer.isActive())
        self.assertFalse(p.arb_copy.isEnabled())
        self.assertEqual(p.arb_free.text(),"0 / 4 free")
        self.assertFalse(p._dirty)
        p.arb_kind.setCurrentIndex(p.arb_kind.findData("stored:OTHER2"))
        p.set_button.click()
        self.assertEqual(calls[-1][1].arbitrary.reference.name,"OTHER2")
