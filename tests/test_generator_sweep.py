"""Stage 2.2 Sweep validation, timing, bounded previews and compact Qt UI."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
import unittest

import numpy as np
from src.power_supply_control.generator import (
    GeneratorSettings, GeneratorSimulator, SignalMode, SweepSpacing,
    TriggerSource, TriggerEdge, Waveform, sweep_frequency, sweep_preview,
)


class Clock:
    def __init__(self):
        self.t = 0.

    def __call__(self):
        return self.t


class SweepModelTests(unittest.TestCase):
    def setUp(self):
        self.s = replace(GeneratorSettings(), waveform=Waveform.SINE, signal_mode=SignalMode.SWEEP)
        self.clock = Clock()
        self.sim = GeneratorSimulator(clock=self.clock)
        self.sim.connect()

    def test_frequency_validation_and_marker(self):
        s = self.s
        s.validate()
        for changes in (
            dict(waveform=Waveform.DC), dict(waveform=Waveform.PULSE), dict(waveform=Waveform.NOISE),
            dict(sweep_start_hz=0), dict(sweep_stop_hz=80_000_001), dict(sweep_start_hz=float("nan")),
            dict(waveform=Waveform.RAMP, sweep_stop_hz=1e6+1),
            dict(waveform=Waveform.SQUARE, sweep_stop_hz=80e6, duty_percent=20),
            dict(sweep_time_s=.0009), dict(sweep_time_s=500.01),
            dict(sweep_marker_enabled=True, sweep_marker_hz=1001),
            dict(sweep_marker_enabled=True, sweep_marker_hz=float("nan")),
            dict(trigger_source=TriggerSource.EXTERNAL, trigger_out=True),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(s, **changes).validate()
        for changes in (dict(sweep_start_hz=80e6, sweep_stop_hz=1e-6),
                        dict(sweep_start_hz=100, sweep_stop_hz=100),
                        dict(sweep_time_s=.001), dict(sweep_time_s=500),
                        dict(trigger_source=TriggerSource.EXTERNAL, trigger_edge=TriggerEdge.FALLING),
                        dict(trigger_source=TriggerSource.BUS, trigger_out=True),
                        dict(sweep_marker_enabled=False, sweep_marker_hz=999999999)):
            replace(s, **changes).validate()
        self.assertTrue(replace(s, sweep_marker_enabled=True, sync_enabled=False).effective_sync_enabled)
        self.assertFalse(replace(s, sweep_marker_enabled=False, sync_enabled=False).effective_sync_enabled)

    def test_linear_log_up_down_and_marker_time(self):
        for spacing in SweepSpacing:
            for a,b in ((100.,1000.),(1000.,100.)):
                s = replace(self.s, sweep_spacing=spacing, sweep_start_hz=a, sweep_stop_hz=b,
                            sweep_time_s=2., sweep_marker_enabled=True, sweep_marker_hz=500.)
                p = sweep_preview(s)
                self.assertEqual(p.time_s[0],0)
                self.assertEqual(p.time_s[-1],2)
                self.assertEqual(p.frequency_hz[0],a)
                self.assertEqual(p.frequency_hz[-1],b)
                expected = (a+b)/2 if spacing == SweepSpacing.LINEAR else (a*b)**.5
                self.assertAlmostEqual(float(sweep_frequency(s, 1.)), expected)
                self.assertAlmostEqual(float(sweep_frequency(s, p.marker_time_s)), 500.)
                self.assertAlmostEqual(s.sweep_center_hz,550)
                self.assertEqual(s.sweep_span_hz,b-a)
        same = replace(self.s, sweep_start_hz=500,sweep_stop_hz=500,
                       sweep_marker_enabled=True,sweep_marker_hz=500,sweep_spacing=SweepSpacing.LOG)
        self.assertEqual(sweep_preview(same).marker_time_s,0.)

    def test_phase_sampling_and_extreme_sweeps(self):
        for waveform in (Waveform.SINE, Waveform.SQUARE, Waveform.RAMP):
            s = replace(self.s, waveform=waveform, sweep_start_hz=4., sweep_stop_hz=8., sweep_time_s=1.)
            p = sweep_preview(s)
            self.assertAlmostEqual(p.cycles,6.)
            self.assertFalse(p.truncated)
            self.assertTrue(np.all(np.diff(p.waveform_time_s)>=0))
            self.assertTrue(np.all(p.voltage_v >= s.low_v-1e-10))
            self.assertTrue(np.all(p.voltage_v <= s.high_v+1e-10))
            if waveform == Waveform.SINE:
                np.testing.assert_allclose(p.voltage_v, s.offset_v+s.amplitude_vpp/2*np.sin(
                    2*np.pi*(4*p.waveform_time_s+2*p.waveform_time_s**2)), atol=1e-10)
        for spacing in SweepSpacing:
            for a,b in ((1e-6,80e6),(80e6,1e-6),(80e6,80e6)):
                p = sweep_preview(replace(self.s,sweep_start_hz=a,sweep_stop_hz=b,
                                         sweep_spacing=spacing,sweep_time_s=500))
                self.assertTrue(p.truncated)
                self.assertLess(len(p.waveform_time_s),1000)
                self.assertTrue(np.any(np.isnan(p.voltage_v)))
                self.assertTrue(np.all(np.isfinite(p.waveform_time_s)))
                self.assertTrue(np.all(np.diff(p.waveform_time_s)>=0))
                self.assertEqual(p.waveform_time_s[-1],500.)

    def test_internal_and_triggered_sweep_runtime(self):
        self.sim.apply(self.s)
        self.sim.set_output(True)
        self.clock.t=.5
        self.assertEqual(self.sim.sweep_status(),"SWEEP ACTIVE")
        self.assertAlmostEqual(self.sim.sweep_frequency_hz(),550.)
        self.clock.t=1.25
        self.assertAlmostEqual(self.sim.sweep_position_s(),.25)
        for source in (TriggerSource.BUS,TriggerSource.EXTERNAL):
            self.sim.apply(replace(self.s, trigger_source=source))
            self.assertEqual(self.sim.sweep_status(),"WAIT TRIGGER")
            self.assertEqual(self.sim.sweep_frequency_hz(),100.)
            self.assertTrue(self.sim.trigger(source))
            self.assertFalse(self.sim.trigger(source))
            self.assertEqual(self.sim.sweep_status(),"SWEEP ACTIVE")
            self.clock.t += 1.0005
            self.assertEqual(self.sim.sweep_status(),"REARM")
            self.assertEqual(self.sim.sweep_frequency_hz(),100.)
            self.assertFalse(self.sim.trigger(source))
            self.clock.t += .002
            self.assertEqual(self.sim.sweep_status(),"WAIT TRIGGER")
            self.assertTrue(self.sim.trigger(source))
        self.sim.set_output(False)
        self.assertEqual(self.sim.sweep_status(),"OFF")
        self.assertIsNone(self.sim.sweep_frequency_hz())
        with self.assertRaises(RuntimeError):
            self.sim.trigger(TriggerSource.EXTERNAL)

    def test_memo_and_mode_switch(self):
        s = replace(self.s,sweep_spacing=SweepSpacing.LOG,sweep_start_hz=1234.,
                    sweep_stop_hz=10.,sweep_marker_enabled=True,sweep_marker_hz=100.)
        self.sim.apply(s)
        self.sim.save(3)
        self.sim.apply(GeneratorSettings())
        self.assertEqual(self.sim.recall(3),s)
        self.sim.set_output(True)
        self.sim.apply(GeneratorSettings())
        self.assertEqual(self.sim.sweep_status(),"CONT.")
        self.assertIsNone(self.sim.sweep_position_s())


class SweepGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        from src.power_supply_control.gui.theme import apply_theme
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app, "light")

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

    def test_compact_burst_and_sweep_rows(self):
        p = self.p
        self.w.resize(1050,700)
        p.burst_button.click()
        self.app.processEvents()
        self.assertEqual(p._burst_layout_key[1],7)
        for key in p._burst_layout_key[0]:
            index=p.burst_grid.indexOf(p._burst_fields[key])
            self.assertEqual(p.burst_grid.getItemPosition(index)[0],0)
        self.assertEqual(p.burst_runtime.text(),"OFF")
        self.assertLess(p.burst_runtime.mapTo(p, p.burst_runtime.rect().topLeft()).y(),
                        p.burst_content.mapTo(p, p.burst_content.rect().topLeft()).y())
        p.sweep_button.click()
        self.app.processEvents()
        self.assertEqual(p._burst_layout_key[1],7)
        self.assertFalse(p._groups["frequency"][0].isVisible())
        self.assertFalse(p._groups["period"][0].isVisible())
        self.assertEqual(p.metric_titles["period"].text(),"SWEEP TIME")
        self.assertTrue(p.preview_kind.isVisible())
        self.w.resize(840,550)
        self.app.processEvents()
        self.assertEqual(self.w.scroll.horizontalScrollBar().maximum(),0)
        p.continuous_button.click()
        self.assertTrue(p._groups["frequency"][0].isVisible())
        self.assertFalse(p.preview_kind.isVisible())

    def test_sweep_set_get_marker_preview_and_active_draft(self):
        p, sim = self.p,self.w.sim
        self.choose(p.shape,Waveform.SINE)
        p.sync.setChecked(False)
        p.sweep_button.click()
        p.sweep_marker_enabled.click()
        self.assertTrue(p.sync.isChecked())
        self.assertFalse(p.sync.isEnabled())
        self.assertFalse(p._valid_draft.sync_enabled)
        p.sweep_marker.set_value(2000)
        p.update_draft()
        self.assertFalse(p.set_button.isEnabled())
        self.assertEqual(p.sweep_marker.edit.property("generatorEdit"),"invalid")
        p.sweep_marker.set_value(500)
        p.update_draft()
        p.set_button.click()
        self.assertEqual(sim.settings.signal_mode,SignalMode.SWEEP)
        self.assertFalse(sim.settings.sync_enabled)
        self.assertTrue(sim.settings.effective_sync_enabled)
        self.assertTrue(p.sweep_marker_line.isVisible())
        self.assertAlmostEqual(p.sweep_marker_line.value(),4/9)
        self.assertIn("Frequency",p.plot.getAxis("left").labelText)
        p.preview_kind.setCurrentText("Waveform")
        self.assertIn("Voltage",p.plot.getAxis("left").labelText)
        p.power.click()
        self.assertTrue(p.animation_timer.isActive())
        p.sweep_stop.edit.setText("2")
        self.assertEqual(sim.settings.sweep_stop_hz,1000.)
        self.assertEqual(p._last_preview,sim.settings)
        p.get_button.click()
        self.assertFalse(p._dirty)
        p.preview_toggle.click()
        self.assertFalse(p.animation_timer.isActive())
        p.preview_toggle.click()
        self.assertTrue(p.animation_timer.isActive())
        p.power.click()
        p.sweep_marker_enabled.click()
        self.assertTrue(p.sync.isEnabled())
        self.assertFalse(p.sync.isChecked())

    def test_sweep_trigger_recall_and_mode_isolation(self):
        from PySide6.QtTest import QTest
        p, sim = self.p,self.w.sim
        self.choose(p.shape,Waveform.SINE)
        p.sweep_button.click()
        self.choose(p.trigger_source,TriggerSource.BUS)
        self.choose(p.sweep_spacing,SweepSpacing.LOG)
        p.sweep_time.set_value(.2)
        p.update_draft()
        p.set_button.click()
        p.slot.setCurrentIndex(p.slot.findData(3))
        p.save_button.click()
        saved=sim.settings
        p.power.click()
        self.assertEqual(p.burst_runtime.text(),"WAIT TRIGGER")
        self.assertTrue(p.trigger_button.isEnabled())
        p.trigger_button.click()
        self.assertEqual(p.burst_runtime.text(),"SWEEP ACTIVE")
        self.assertFalse(p.trigger_button.isEnabled())
        from time import monotonic
        deadline = monotonic() + 2.0
        while (p.burst_runtime.text() != "WAIT TRIGGER" or p.animation_timer.isActive()) and monotonic() < deadline:
            QTest.qWait(30)
        self.assertEqual(p.burst_runtime.text(),"WAIT TRIGGER")
        self.assertTrue(p.trigger_button.isEnabled())
        self.assertFalse(p.animation_timer.isActive())
        p.power.click()
        p.burst_button.click()
        p.set_button.click()
        self.assertEqual(sim.settings.signal_mode,SignalMode.BURST)
        p.recall_button.click()
        self.assertEqual(sim.settings,saved)
        self.assertTrue(p.preview_kind.isVisible())
        self.choose(p.trigger_source,TriggerSource.EXTERNAL)
        self.assertTrue(p._burst_fields["edge"].isVisible())
        self.assertFalse(p._burst_fields["out"].isVisible())
        self.assertEqual(p.trigger_button.text(),"Simulate trigger")
        self.w.disconnect_button.click()
        self.assertFalse(p.animation_timer.isActive())
        self.assertFalse(p.burst_status_timer.isActive())


if __name__ == "__main__":
    unittest.main()
