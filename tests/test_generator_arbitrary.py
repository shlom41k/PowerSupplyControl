"""Arbitrary waveform model, editor and simulator tests (no hardware I/O)."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from src.power_supply_control.arbitrary import (
    ArbKind, ArbitraryShape, MAX_POINTS, parse_samples, read_samples,
    samples_text, samples_from_points, normalize_samples, preview_cycle,
)
from src.power_supply_control.generator import (
    GeneratorSettings, GeneratorSimulator, SignalMode, Waveform, waveform_preview,
)
from src.power_supply_control.drivers.agilent_33250a import compile_settings, GeneratorControlError


class ArbitraryModelTests(unittest.TestCase):
    def test_builtins_and_limits(self):
        for kind in ArbKind:
            if kind in (ArbKind.CUSTOM, ArbKind.STORED):
                continue
            shape = ArbitraryShape(kind)
            self.assertEqual(len(shape.samples), 512)
            self.assertEqual((min(shape.samples), max(shape.samples)), (-1, 1))
            self.assertTrue(all(np.isfinite(shape.samples)))
        base = GeneratorSettings(waveform=Waveform.ARBITRARY)
        for f in (1e-6, 25e6):
            replace(base, frequency_hz=f).validate()
        with self.assertRaises(ValueError):
            replace(base, frequency_hz=25e6+1).validate()
        for mode in SignalMode:
            replace(base, signal_mode=mode).validate()
        with self.assertRaises(GeneratorControlError):
            compile_settings(base)

    def test_csv_and_validation(self):
        values = (-1., .125, 1., -.75)
        self.assertEqual(parse_samples("sample\n"+samples_text(values)), values)
        with TemporaryDirectory() as folder:
            p = Path(folder)/"shape.csv"
            p.write_text("sample\n"+samples_text(values), encoding="utf-8-sig")
            self.assertEqual(read_samples(p), values)
        for raw in ('1,2\n3,4', '"-1\n1', '0\nNaN', '1\n1', '1', 'a\n1', '-1\n1\n'+'0\n'*MAX_POINTS):
            with self.subTest(raw=raw[:24]), self.assertRaises(ValueError):
                parse_samples(raw)
        for samples in ((-1.,.5),(-2.,1.),(-1.,1.,float('inf')),(-1.,1.)+(0.,)*MAX_POINTS):
            with self.assertRaises(ValueError):
                ArbitraryShape(ArbKind.CUSTOM, samples)
        self.assertEqual(normalize_samples((-10,0,10)), (-1,0,1))
        self.assertEqual(normalize_samples((-1e308,0.,1e308)), (-1,0,1))
        self.assertEqual(normalize_samples((0,2,4)), (-1,0,1))

    def test_control_points(self):
        points = "phase,level\n0,-1\n.5,1\n1,-1\n"
        self.assertEqual(samples_from_points(points,4), (-1,0,1,0))
        for raw in ("0,-1\n.5,1", "0,-1\n.5,1\n.5,0\n1,-1",
                    "0,-2\n1,1", '"0,-1\n1,1'):
            with self.assertRaises(ValueError):
                samples_from_points(raw, 16)

    def test_preview_and_max_size(self):
        shape = ArbitraryShape(ArbKind.CUSTOM, (-1.,0.,1.,0.))
        settings = GeneratorSettings(waveform=Waveform.ARBITRARY, arbitrary=shape,
                                     frequency_hz=1000, amplitude_vpp=4, offset_v=1)
        preview = waveform_preview(settings,cycles=1)
        np.testing.assert_allclose(preview.time_s, [0,.00025,.0005,.00075,.001])
        np.testing.assert_allclose(preview.voltage_v, [-1,1,3,1,-1])
        np.testing.assert_allclose(waveform_preview(replace(settings,inverted=True),cycles=1).voltage_v,
                                   [3,1,-1,1,3])
        huge = [0.]*MAX_POINTS
        huge[7], huge[51333] = -1.,1.
        x,y = preview_cycle(ArbitraryShape(ArbKind.CUSTOM,tuple(huge)),.23)
        self.assertLessEqual(len(x),4100)
        self.assertEqual((x[0],x[-1],min(y),max(y)), (0,1,-1,1))
        self.assertTrue(np.all(np.diff(x)>0))
        self.assertEqual(y[0],y[-1])

    def test_simulator_save_and_transition_safety(self):
        sim = GeneratorSimulator()
        sim.connect()
        original = sim.get()
        s = replace(original,waveform=Waveform.ARBITRARY,
                    arbitrary=ArbitraryShape(ArbKind.CUSTOM,(-1.,1.,.2)))
        sim.set_output(True)
        with self.assertRaises(RuntimeError):
            sim.apply(s)
        self.assertEqual(sim.get(),original)
        sim.set_output(False)
        sim.apply(s)
        sim.save(1)
        sim.set_output(True)
        with self.assertRaises(RuntimeError):
            sim.apply(original)
        sim.set_output(False)
        sim.apply(original)
        self.assertEqual(sim.recall(1),s)


class ArbitraryGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        from src.power_supply_control.gui.theme import apply_theme
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app,"light")

    def test_editor_validation_csv_and_accept(self):
        from src.power_supply_control.gui.arbitrary_editor import ArbitraryEditor
        d = ArbitraryEditor((-1.,1.,0.))
        self.addCleanup(d.deleteLater)
        self.assertTrue(d.use.isEnabled())
        d.text.setPlainText('"-1\n1')
        d.refresh()
        self.assertFalse(d.use.isEnabled())
        d.text.setPlainText("0\n2\n4")
        d.refresh()
        self.assertFalse(d.use.isEnabled())
        d.normalize_values()
        self.assertEqual(d.shape().samples,(-1.,0.,1.))
        d.mode.setCurrentIndex(1)
        d.count.setValue(4)
        d.text.setPlainText("0,-1\n.5,1\n1,-1")
        d.refresh()
        self.assertEqual(d.shape().samples,(-1.,0.,1.,0.))
        with TemporaryDirectory() as folder:
            p = str(Path(folder)/"shape.csv")
            with patch("src.power_supply_control.gui.arbitrary_editor.QFileDialog.getSaveFileName",return_value=(p,"")):
                d.save_csv()
            self.assertEqual(read_samples(p),(-1.,0.,1.,0.))
            d.text.setPlainText("bad")
            with patch("src.power_supply_control.gui.arbitrary_editor.QFileDialog.getOpenFileName",return_value=(p,"")):
                d.load_csv()
            self.assertEqual(d.shape().samples,(-1.,0.,1.,0.))
        d.accept()
        self.assertEqual(d.result_shape.samples,(-1.,0.,1.,0.))

    def test_panel_draft_and_output(self):
        from src.power_supply_control.gui.generator_demo import GeneratorDemoWindow
        w = GeneratorDemoWindow()
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        w.show()
        self.app.processEvents()
        p=w.panel
        p.shape.setCurrentIndex(p.shape.findData(Waveform.ARBITRARY.value))
        p.arb_kind.setCurrentIndex(p.arb_kind.findData(ArbKind.CUSTOM.value))
        self.app.processEvents()
        self.assertTrue(p.arb_edit.isVisible())
        self.assertTrue(p._dirty)
        self.assertTrue(p.set_button.isEnabled())
        self.assertFalse(p.power.isEnabled())
        with patch("src.power_supply_control.gui.generator_demo.ArbitraryEditor") as mock:
            mock.return_value.exec.return_value=0
            old=p._arb_custom
            p.edit_arbitrary()
            self.assertEqual(p._arb_custom,old)
        p.set_button.click()
        self.assertEqual(w.sim.settings.waveform, Waveform.ARBITRARY)
        p.power.click()
        self.assertTrue(w.sim.output_enabled)
        p.arb_kind.setCurrentIndex(p.arb_kind.findData(ArbKind.SINC.value))
        self.assertFalse(p.set_button.isEnabled())
        self.assertTrue(p.power.isEnabled())
        p.power.click()
        self.assertTrue(p.set_button.isEnabled())
        p.get_button.click()
        self.assertEqual(p.arb_kind.currentData(),ArbKind.CUSTOM.value)

    def test_hardware_panel_item_disabled(self):
        from src.power_supply_control.gui.generator_demo import GeneratorPanel
        sim=GeneratorSimulator()
        sim.connect()
        p=GeneratorPanel(sim,allow_arbitrary=False)
        self.addCleanup(p.deleteLater)
        index=p.shape.findData(Waveform.ARBITRARY.value)
        self.assertFalse(p.shape.model().item(index).isEnabled())
        p.shape.setCurrentIndex(index)
        self.assertIsNone(p._valid_draft)
        self.assertFalse(p.set_button.isEnabled())
