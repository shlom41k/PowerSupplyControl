"""Stage 4.4: extended ARB modes and measured command-count regressions."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
import unittest
import numpy as np
from PySide6.QtWidgets import QApplication
from src.power_supply_control.arbitrary import ArbKind, ArbitraryShape
from src.power_supply_control.generator import (
    Waveform, SignalMode, ModulationType, burst_preview, sweep_preview, modulation_preview,
)
from src.power_supply_control.generator_session import GeneratorSession
from src.power_supply_control.gui.generator_hardware import HardwareGeneratorPanel, HardwareView
from test_generator_arb_bench import ArbFake, SHAPE

class Stage44Tests(unittest.TestCase):
    def setUp(self):
        self.t = ArbFake()
        self.session = GeneratorSession(self.t.settings, transport_factory=lambda _:self.t)
        self.addCleanup(self.session.close)
        self.snap = self.ok("connect")

    def ok(self, *args):
        snap = self.session.submit(*args).result(6)
        self.assertFalse(snap.error, snap.message)
        return snap

    def arb(self, shape=SHAPE, **kw):
        return replace(self.snap.state.settings, waveform=Waveform.ARBITRARY,
                       arbitrary=shape, frequency_hz=1000, amplitude_vpp=.5, burst_period_s=.02, **kw)

    def calls(self, *args):
        n = len(self.t.calls)
        snap = self.ok(*args)
        return snap, self.t.calls[n:]

    def test_custom_all_advanced_modes_no_reupload(self):
        draft = self.arb()
        self.ok("apply", draft)
        cases = [
            dict(signal_mode=SignalMode.BURST, burst_count=3, burst_period_s=.02,burst_phase_deg=45.),
            dict(signal_mode=SignalMode.SWEEP,sweep_start_hz=100.,sweep_stop_hz=2000.,sweep_time_s=.1,
                 sweep_marker_enabled=True,sweep_marker_hz=500.),
            *[dict(signal_mode=SignalMode.MODULATION,modulation_type=kind) for kind in ModulationType],
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                s = replace(draft,**changes)
                got = self.ok("apply",s)
                self.assertEqual(got.state.settings.signal_mode,s.signal_mode)
                self.assertEqual(got.state.settings.arbitrary,SHAPE)
                self.assertEqual(self.ok("get").state.settings,got.state.settings)
                self.assertTrue(self.ok("output",True,got.state.settings).state.output_enabled)
                self.assertFalse(self.ok("output",False,None).state.output_enabled)
        self.assertEqual(sum(op=="upload" for op,c in self.t.calls),1)
        self.assertEqual(set(self.t.nv),{"PREVIOUS"})

    def test_stored_and_builtin_advanced_modes(self):
        for shape in (ArbitraryShape(ArbKind.SINC), ArbitraryShape(ArbKind.STORED,
                      reference=self.snap.arb_inventory.attribute("PREVIOUS"))):
            for mode in (SignalMode.BURST,SignalMode.SWEEP,SignalMode.MODULATION):
                with self.subTest(shape=shape.kind,mode=mode):
                    s = self.arb(shape,signal_mode=mode)
                    got = self.ok("apply",s)
                    self.assertEqual(got.state.settings.arbitrary,shape)
                    self.assertEqual(got.state.settings.signal_mode,mode)
        self.assertEqual(sum(op=="upload" for op,c in self.t.calls),0)

    def test_standard_set_get_save_refresh_recall_counts(self):
        draft = replace(self.snap.state.settings,frequency_hz=2000.)
        snap,calls = self.calls("apply",draft)
        self.assertEqual([c for op,c in calls if op=="write"],["FREQ 2000"])
        self.assertIn(("query","FREQ?"),calls)
        self.assertIn(("query","OUTP?"),calls)
        self.assertIn(("query","SYST:ERR?"),calls)
        snap,calls = self.calls("get")
        self.assertFalse(any(c.startswith("DATA:") for op,c in calls))
        snap,calls = self.calls("save",2,snap.state.settings)
        self.assertEqual([c for op,c in calls if c.startswith("MEM:STAT:")],
                         ["MEM:STAT:VAL? 2","MEM:STAT:NAME? 2"])
        snap,calls = self.calls("recall",2,True)
        self.assertFalse(any(c.startswith("DATA:") for op,c in calls))
        self.assertIn(("write","OUTP OFF"),calls)
        snap,calls = self.calls("refresh")
        self.assertEqual([c for op,c in calls if c.startswith("DATA:ATTR:")],
                  ["DATA:ATTR:POIN? PREVIOUS","DATA:ATTR:PTP? PREVIOUS","DATA:ATTR:AVER? PREVIOUS"])

    def test_delta_detects_out_of_band_change(self):
        self.t.values["VOLT?"]="2"
        result=self.session.submit("apply",replace(self.snap.state.settings,frequency_hz=2000.)).result(6)
        self.assertTrue(result.error)
        self.assertIsNone(result.state)
        self.assertIn("amplitude_vpp",result.message)
        self.assertNotIn("OUTP ON",self.t.writes)

    def test_custom_delta_no_second_full_read(self):
        snap=self.ok("apply",self.arb())
        snap,calls=self.calls("apply",replace(snap.state.settings,frequency_hz=2000.))
        self.assertEqual([c for op,c in calls if op=="write"],["FREQ 2000"])
        self.assertEqual(sum(c=="FUNC?" for op,c in calls),1)
        self.assertEqual(sum(op=="upload" for op,c in calls),0)

    def test_preview_known_and_stored(self):
        s = self.arb()
        for shape in (SHAPE,ArbitraryShape(ArbKind.STORED,reference=self.snap.arb_inventory.attribute("PREVIOUS"))):
            for mode,preview in ((SignalMode.BURST,burst_preview),(SignalMode.SWEEP,sweep_preview),
                                 (SignalMode.MODULATION,modulation_preview)):
                p=preview(replace(s,arbitrary=shape,signal_mode=mode))
                self.assertEqual(bool(np.isfinite(p.voltage_v).any()),shape.kind != ArbKind.STORED)

    def test_gui_stored_preview_all_modes(self):
        app=QApplication.instance() or QApplication([])
        view=HardwareView()
        p=HardwareGeneratorPanel(view, lambda *args:None)
        self.addCleanup(p.deleteLater)
        self.addCleanup(p.close)
        shape=ArbitraryShape(ArbKind.STORED,reference=self.snap.arb_inventory.attribute("PREVIOUS"))
        for mode in (SignalMode.BURST, SignalMode.SWEEP, SignalMode.MODULATION):
            snap=self.ok("apply",self.arb(shape,signal_mode=mode))
            view.update(snap)
            p.render_arb_catalog()
            p.load_settings(view.settings)
            p.set_busy(False)
            app.processEvents()
            self.assertIn("samples unavailable",p.preview_note.text())
            self.assertFalse(p.animation_timer.isActive())
            self.assertTrue(p.preview_kind.isHidden())

if __name__ == "__main__":
    unittest.main()
