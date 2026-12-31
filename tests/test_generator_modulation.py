"""Model and offscreen GUI checks for the 33250A modulation simulator."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
import unittest

import numpy as np
from src.power_supply_control.generator import (
    GeneratorSettings, GeneratorSimulator, ModulationShape, ModulationSource,
    ModulationType, SignalMode, Termination, Waveform, mode_supported,
    modulation_preview,
)


class ModulationModelTests(unittest.TestCase):
    def setUp(self):
        self.s = GeneratorSettings(waveform=Waveform.SINE, frequency_hz=1000,
                                   amplitude_vpp=4, offset_v=0,
                                   signal_mode=SignalMode.MODULATION)

    def test_compatibility_and_internal_limits(self):
        for wave in Waveform:
            for kind in ModulationType:
                s = replace(self.s, waveform=wave, modulation_type=kind)
                if wave in (Waveform.SINE, Waveform.SQUARE, Waveform.RAMP, Waveform.ARBITRARY):
                    s.validate()
                    self.assertTrue(mode_supported(wave, SignalMode.MODULATION))
                else:
                    self.assertFalse(mode_supported(wave, SignalMode.MODULATION))
                    with self.assertRaises(ValueError):
                        s.validate()
        for changes in (
            dict(am_depth_percent=-1), dict(am_depth_percent=120.1),
            dict(am_frequency_hz=.001), dict(am_frequency_hz=20001),
            dict(modulation_type=ModulationType.FM, fm_deviation_hz=4),
            dict(modulation_type=ModulationType.FM, fm_deviation_hz=1001),
            dict(modulation_type=ModulationType.FM, fm_frequency_hz=20001),
            dict(modulation_type=ModulationType.FM, frequency_hz=79e6, fm_deviation_hz=2e6),
            dict(modulation_type=ModulationType.FM, waveform=Waveform.RAMP, frequency_hz=500e3, fm_deviation_hz=550e3),
            dict(modulation_type=ModulationType.FSK, fsk_rate_hz=100001),
            dict(modulation_type=ModulationType.FSK, fsk_hop_hz=80e6+1),
            dict(modulation_type=ModulationType.FSK, waveform=Waveform.RAMP, fsk_hop_hz=1e6+1),
            dict(am_depth_percent=float("nan")),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.s, **changes).validate()
        for changes in (dict(am_depth_percent=120, am_frequency_hz=.002),
                        dict(am_frequency_hz=20e3),
                        dict(modulation_type=ModulationType.FM, fm_deviation_hz=1000),
                        dict(modulation_type=ModulationType.FSK, fsk_rate_hz=100e3)):
            replace(self.s, **changes).validate()

    def test_am_envelope_and_rated_peaks(self):
        for depth in (0., 100., 120.):
            s = replace(self.s, am_depth_percent=depth)
            p = modulation_preview(s)
            envelope = np.abs(1+depth/100*np.sin(2*np.pi*s.am_frequency_hz*p.time_s))
            np.testing.assert_allclose(p.upper_v, envelope, atol=1e-10)
            np.testing.assert_allclose(p.lower_v, -envelope, atol=1e-10)
            self.assertAlmostEqual(max(p.upper_v), s.output_high_v)
            self.assertAlmostEqual(min(p.lower_v), s.output_low_v)
            np.testing.assert_allclose(p.voltage_v, (1+depth/100*np.sin(2*np.pi*s.am_frequency_hz*p.waveform_time_s))*
                                       np.sin(2*np.pi*s.frequency_hz*p.waveform_time_s), atol=1e-10)
        with self.assertRaises(ValueError):
            replace(self.s, termination=Termination.OHM50, amplitude_vpp=10,
                    am_depth_percent=120).validate()

    def test_fm_phase_and_all_shapes(self):
        s = replace(self.s, modulation_type=ModulationType.FM,
                    fm_frequency_hz=100, fm_deviation_hz=400)
        p = modulation_preview(s)
        np.testing.assert_allclose(p.frequency_hz, 1000+400*np.sin(200*np.pi*p.time_s), atol=1e-10)
        t = p.waveform_time_s
        phase = 1000*t + 400*(1-np.cos(200*np.pi*t))/(200*np.pi)
        np.testing.assert_allclose(p.voltage_v, 2*np.sin(2*np.pi*phase), atol=1e-10)
        for kind in (ModulationType.AM, ModulationType.FM):
            for shape in ModulationShape:
                p = modulation_preview(replace(s, modulation_type=kind, am_shape=shape, fm_shape=shape))
                self.assertTrue(np.all(np.isfinite(p.voltage_v)))
                self.assertTrue(np.all(np.abs(p.modulator)<=1.0000001))
                self.assertTrue(np.all(np.abs(p.voltage_v)<=2.0000001))
                self.assertEqual(p.illustrative, shape==ModulationShape.NOISE)

    def test_fsk_frequency_and_continuous_phase(self):
        s = replace(self.s, frequency_hz=13, modulation_type=ModulationType.FSK,
                    fsk_hop_hz=29, fsk_rate_hz=2)
        p = modulation_preview(s)
        self.assertEqual(set(p.frequency_hz), {13.,29.})
        self.assertEqual(p.frequency_hz[0],13.)
        self.assertEqual(p.frequency_hz[-1],13.)
        transitions = np.flatnonzero(np.diff(p.frequency_hz)!=0)
        self.assertTrue(len(transitions)>0)
        np.testing.assert_array_equal(p.time_s[transitions], p.time_s[transitions+1])
        t = p.waveform_time_s
        phase = 13*t+16*(.5*np.floor(2*t)+np.maximum(np.mod(2*t,1.)-.5,0.))/2
        np.testing.assert_allclose(p.voltage_v, 2*np.sin(2*np.pi*phase), atol=1e-10)

    def test_external_preview_and_isolation(self):
        sim = GeneratorSimulator()
        sim.connect()
        for kind, source_field, values in (
            (ModulationType.AM,"am_source",(-5,0,5)),
            (ModulationType.FM,"fm_source",(-5,0,5)),
            (ModulationType.FSK,"fsk_source",(0,1)),
        ):
            s = replace(self.s, modulation_type=kind, **{source_field: ModulationSource.EXTERNAL})
            sim.apply(s)
            self.assertEqual(sim.modulation_input,0.)
            with self.assertRaises(RuntimeError):
                sim.set_modulation_input(0)
            sim.set_output(True)
            self.assertEqual(sim.modulation_status(),kind.value+" EXT")
            for value in values:
                sim.set_modulation_input(value)
                p = modulation_preview(s,sim.modulation_input)
                if kind==ModulationType.AM:
                    np.testing.assert_allclose(p.upper_v,1+value/5)
                else:
                    expect = 1000+value/5*s.fm_deviation_hz if kind==ModulationType.FM else s.fsk_hop_hz if value else 1000
                    np.testing.assert_allclose(p.frequency_hz,expect)
            with self.assertRaises(ValueError):
                sim.set_modulation_input(6)
            sim.set_output(False)
            self.assertEqual(sim.modulation_input,0.)
        sim.disconnect()
        self.assertEqual(sim.modulation_status(),"OFF")

    def test_memory_and_large_ratio(self):
        sim = GeneratorSimulator()
        sim.connect()
        s = replace(self.s, frequency_hz=80e6, am_frequency_hz=.002,
                    am_depth_percent=70, fm_frequency_hz=99, fsk_rate_hz=27)
        p = modulation_preview(s)
        self.assertTrue(p.short_window)
        self.assertEqual(p.time_s[-1],1000)
        self.assertLess(len(p.waveform_time_s),48002)
        sim.apply(s)
        sim.save(3)
        sim.apply(GeneratorSettings())
        self.assertEqual(sim.recall(3),s)
        sim.apply(replace(s,am_source=ModulationSource.EXTERNAL))
        sim.set_output(True)
        sim.set_modulation_input(4)
        sim.apply(replace(sim.settings,am_depth_percent=90))
        self.assertEqual(sim.modulation_input,0.)
        sim.disconnect()
        self.assertEqual(sim.modulation_input,0.)


class ModulationGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        from src.power_supply_control.gui.theme import apply_theme
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app,"light")

    def setUp(self):
        from src.power_supply_control.gui.generator_demo import GeneratorDemoWindow
        self.w = GeneratorDemoWindow()
        self.w.show()
        self.app.processEvents()
        self.p = self.w.panel

    def tearDown(self):
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()

    def choose(self, combo, value):
        combo.setCurrentIndex(combo.findData(value.value))
        self.app.processEvents()

    def enter(self, field, value):
        field.set_value(value)
        self.p.update_draft()

    def test_header_colors_and_compatibility(self):
        p = self.p
        p.set_mode_collapsed(True)
        self.assertTrue(p.mode_buttons_widget.isVisible())
        self.assertTrue(p.modulation_button.isVisible())
        self.assertIn("background",p.continuous_button.styleSheet())
        self.choose(p.shape,Waveform.PULSE)
        self.assertFalse(p.modulation_button.isEnabled())
        self.assertFalse(p.sweep_button.isEnabled())
        self.assertEqual(p.modulation_button.property("generatorEdit"),"invalid")
        self.assertIn("disabled",p.sweep_button.styleSheet())
        self.choose(p.shape,Waveform.SINE)
        p.modulation_button.click()
        self.assertTrue(p.mode_content.isHidden())
        self.assertEqual(p._signal_mode,SignalMode.MODULATION)
        self.assertIn("background",p.modulation_button.styleSheet())
        self.choose(p.shape,Waveform.NOISE)
        self.assertFalse(p.set_button.isEnabled())
        self.assertFalse(p.modulation_button.isEnabled())
        p.continuous_button.click()
        self.assertIsNotNone(p._valid_draft)
        self.assertTrue(p.set_button.isEnabled())

    def test_am_set_get_preview_and_memory(self):
        p,sim = self.p,self.w.sim
        self.choose(p.shape,Waveform.SINE)
        self.enter(p.frequency,1000)
        p.modulation_button.click()
        p.am_depth.setText("121")
        self.assertEqual(p.am_depth.property("generatorEdit"),"invalid")
        self.assertFalse(p.set_button.isEnabled())
        p.am_depth.setText("70")
        self.assertEqual(p.am_depth.property("generatorEdit"),"dirty")
        p.set_button.click()
        self.assertEqual(sim.settings.am_depth_percent,70)
        self.assertEqual(p.preview_kind.currentText(),"Envelope")
        self.assertTrue(p.mod_lower_curve.isVisible())
        p.preview_kind.setCurrentText("Waveform")
        self.assertFalse(p.mod_lower_curve.isVisible())
        p.slot.setCurrentIndex(p.slot.findData(3))
        p.save_button.click()
        saved=sim.settings
        p.power.click()
        self.assertTrue(p.animation_timer.isActive())
        p.am_depth.setText("40")
        self.assertEqual(p._last_preview,saved)
        p.get_button.click()
        self.assertFalse(p._dirty)
        p.preview_toggle.click()
        self.assertFalse(p.animation_timer.isActive())
        p.preview_toggle.click()
        self.assertTrue(p.animation_timer.isActive())
        p.power.click()
        p.continuous_button.click()
        p.set_button.click()
        p.recall_button.click()
        self.assertEqual(sim.settings,saved)
        self.assertEqual(p.am_depth.text(),"70")

    def test_external_fm_fsk_controls_and_compact_layout(self):
        p,sim=self.p,self.w.sim
        self.choose(p.shape,Waveform.SINE)
        self.enter(p.frequency,1000)
        p.modulation_button.click()
        self.choose(p.modulation_type,ModulationType.FM)
        self.choose(p.fm_source,ModulationSource.EXTERNAL)
        self.assertTrue(p.mod_input_box.isVisible())
        self.assertFalse(p._burst_fields["fm_frequency"].isVisible())
        p.set_button.click()
        p.power.click()
        p.mod_input.setValue(5)
        self.assertEqual(sim.modulation_input,5)
        self.assertAlmostEqual(p._mod_preview_data.frequency_hz[0],1100)
        p.power.click()
        self.choose(p.modulation_type,ModulationType.FSK)
        self.choose(p.fsk_source,ModulationSource.EXTERNAL)
        self.assertTrue(p.fsk_input_button.isVisible())
        self.assertFalse(p.mod_input_box.isVisible())
        self.assertFalse(p._burst_fields["fsk_rate"].isVisible())
        p.set_button.click()
        p.power.click()
        p.fsk_input_button.click()
        self.assertEqual(sim.modulation_input,1)
        self.assertAlmostEqual(p._mod_preview_data.frequency_hz[0],100)
        self.assertIn("HIGH",p.fsk_input_button.text())
        self.w.resize(840,550)
        self.app.processEvents()
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(),0)
        self.w.disconnect_button.click()
        self.assertFalse(p.animation_timer.isActive())
        self.assertFalse(p.burst_status_timer.isActive())
        self.assertEqual(sim.modulation_input,0.)


if __name__ == "__main__":
    unittest.main()
