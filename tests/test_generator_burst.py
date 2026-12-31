"""Stage 2.1 Burst model, simulated timing and GUI regressions."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
import unittest

import numpy as np
from src.power_supply_control.generator import (
    BurstType, GatePolarity, GeneratorSettings, GeneratorSimulator, SignalMode,
    TriggerEdge, TriggerSource, Waveform, burst_preview,
)


class Clock:
    def __init__(self):
        self.t = 0.

    def __call__(self):
        return self.t


class BurstModelTests(unittest.TestCase):
    def setUp(self):
        self.settings = replace(GeneratorSettings(), waveform=Waveform.SINE,
                                signal_mode=SignalMode.BURST)
        self.clock = Clock()
        self.sim = GeneratorSimulator(clock=self.clock)
        self.sim.connect()

    def test_burst_validation(self):
        s = self.settings
        s.validate()
        for changes in (
            dict(waveform=Waveform.DC), dict(waveform=Waveform.NOISE),
            dict(burst_count=0), dict(burst_count=1_000_001), dict(burst_count=3.5),
            dict(burst_period_s=3e-6), dict(burst_period_s=501),
            dict(frequency_hz=.001), dict(frequency_hz=30e6),
            dict(burst_phase_deg=361), dict(trigger_delay_s=86),
            dict(trigger_source=TriggerSource.EXTERNAL, trigger_out=True),
            dict(burst_type=BurstType.GATED, trigger_out=True),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(s, **changes).validate()
        for changes in (
            dict(frequency_hz=80e6, burst_count=None),
            dict(waveform=Waveform.NOISE, burst_type=BurstType.GATED),
            dict(trigger_source=TriggerSource.BUS, burst_period_s=0, trigger_out=True),
            dict(trigger_source=TriggerSource.EXTERNAL, trigger_edge=TriggerEdge.FALLING),
            dict(burst_type=BurstType.GATED, gate_polarity=GatePolarity.INVERTED),
        ):
            with self.subTest(changes=changes):
                replace(s, **changes).validate()

    def test_internal_burst_timing(self):
        s = replace(self.settings, frequency_hz=10, burst_count=2,
                    burst_period_s=1, trigger_delay_s=.1)
        self.sim.apply(s)
        self.assertEqual(self.sim.burst_status(), "OFF")
        self.sim.set_output(True)
        for time, status in ((0, "DELAY"), (.11, "BURST ACTIVE"),
                             (.25, "BURST ACTIVE"), (.31, "INTERVAL"),
                             (1.11, "BURST ACTIVE"), (1.4, "INTERVAL")):
            self.clock.t = time
            self.assertEqual(self.sim.burst_status(), status)
        self.sim.set_output(False)
        self.assertEqual(self.sim.burst_status(), "OFF")

    def test_bus_and_external_trigger(self):
        for source in (TriggerSource.BUS, TriggerSource.EXTERNAL):
            with self.subTest(source=source):
                self.sim.set_output(False)
                self.clock.t = 0
                self.sim.apply(replace(self.settings, frequency_hz=2, burst_count=2,
                                       trigger_source=source, trigger_delay_s=.5))
                self.sim.set_output(True)
                self.assertEqual(self.sim.burst_status(), "WAIT TRIGGER")
                self.assertTrue(self.sim.trigger(source))
                self.assertEqual(self.sim.burst_status(), "DELAY")
                self.assertFalse(self.sim.trigger(source))
                self.clock.t = .6
                self.assertEqual(self.sim.burst_status(), "BURST ACTIVE")
                self.assertFalse(self.sim.trigger(source))
                self.clock.t = 1.6
                self.assertEqual(self.sim.burst_status(), "WAIT TRIGGER")
                self.assertTrue(self.sim.trigger(source))
                with self.assertRaises(RuntimeError):
                    self.sim.trigger(TriggerSource.INTERNAL)

    def test_infinite_reset_and_gate_completion(self):
        s = replace(self.settings, frequency_hz=2, burst_count=None, trigger_source=TriggerSource.BUS)
        self.sim.apply(s)
        self.sim.set_output(True)
        self.assertTrue(self.sim.trigger(TriggerSource.BUS))
        self.clock.t = 100
        self.assertEqual(self.sim.burst_status(), "BURST ACTIVE")
        self.sim.apply(replace(s, burst_type=BurstType.GATED))
        self.assertEqual(self.sim.burst_status(), "WAIT GATE")
        self.sim.set_gate(True)
        self.assertTrue(self.sim.gate_active)
        self.clock.t = 100.61
        self.sim.set_gate(False)
        self.assertFalse(self.sim.gate_active)
        self.assertEqual(self.sim.burst_status(), "FINISH CYCLE")
        self.clock.t = 101.1
        self.assertEqual(self.sim.burst_status(), "WAIT GATE")
        self.sim.set_gate(True)
        self.sim.disconnect()
        self.assertFalse(self.sim.gate_active)
        self.assertEqual(self.sim.burst_status(), "OFF")

    def test_preview_phase_timing_and_bounded_large_counts(self):
        s = replace(self.settings, burst_phase_deg=90, trigger_delay_s=2e-6)
        p = burst_preview(s)
        np.testing.assert_allclose(p.packets, ((2e-6, 5e-6), (12e-6, 15e-6)))
        self.assertAlmostEqual(p.idle_v, s.high_v)
        self.assertAlmostEqual(p.voltage_v[0], s.high_v)
        self.assertTrue(np.all(np.diff(p.time_s) >= 0))
        self.assertTrue(np.all(p.voltage_v <= s.high_v + 1e-10))
        large = burst_preview(replace(s, burst_count=1_000_000, trigger_source=TriggerSource.BUS))
        self.assertTrue(large.truncated)
        self.assertTrue(np.any(np.isnan(large.voltage_v)))
        self.assertLess(len(large.time_s), 20_000)
        self.assertAlmostEqual(large.packets[0][1] - large.packets[0][0], 1.)
        for waveform in (Waveform.SINE, Waveform.SQUARE, Waveform.RAMP, Waveform.PULSE, Waveform.NOISE):
            with self.subTest(waveform=waveform):
                gated = burst_preview(replace(s, waveform=waveform, burst_type=BurstType.GATED))
                self.assertEqual(len(gated.packets), 1)
                self.assertTrue(np.all(np.diff(gated.time_s) >= 0))
                self.assertIn("Illustrative", gated.note)
        infinite = burst_preview(replace(s, burst_count=None, trigger_source=TriggerSource.BUS))
        self.assertIn("Infinite", infinite.note)
        self.assertAlmostEqual(infinite.time_s[-1], 5e-6)

    def test_memory_roundtrip(self):
        s = replace(self.settings, trigger_source=TriggerSource.EXTERNAL,
                    trigger_edge=TriggerEdge.FALLING, burst_count=7, burst_phase_deg=40)
        self.sim.apply(s)
        self.sim.save(3)
        self.sim.apply(GeneratorSettings())
        self.assertEqual(self.sim.recall(3), s)
        self.assertFalse(self.sim.output_enabled)


class BurstGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        from src.power_supply_control.gui.theme import apply_theme
        cls.app = QApplication.instance() or QApplication([])
        apply_theme(cls.app, "light")

    def setUp(self):
        from src.power_supply_control.gui.generator_demo import GeneratorDemoWindow
        self.window = GeneratorDemoWindow()
        self.window.show()
        self.app.processEvents()
        self.p = self.window.panel
        self.sim = self.window.sim

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def choose(self, combo, value):
        combo.setCurrentIndex(combo.findData(value.value))
        self.app.processEvents()

    def test_internal_draft_validation_and_preview(self):
        p = self.p
        p.burst_button.click()
        self.assertTrue(p._dirty)
        self.assertEqual(self.sim.settings.signal_mode, SignalMode.CONTINUOUS)
        self.assertFalse(p.power.isEnabled())
        self.assertEqual(len(p._packet_regions), 2)
        p.burst_count.setText("1000")
        self.assertFalse(p.set_button.isEnabled())
        self.assertEqual(p.burst_count.property("generatorEdit"), "invalid")
        self.assertTrue(p.validation.isVisible())
        p.burst_count.setText("3")
        self.assertTrue(p.set_button.isEnabled())
        p.set_button.click()
        self.assertEqual(self.sim.settings.signal_mode, SignalMode.BURST)
        self.assertFalse(self.sim.output_enabled)
        p.power.click()
        self.assertTrue(p.animation_timer.isActive())
        self.assertTrue(p.burst_status_timer.isActive())
        p.preview_toggle.click()
        self.assertFalse(p.animation_timer.isActive())
        p.preview_toggle.click()
        self.assertTrue(p.animation_timer.isActive())
        p.power.click()
        self.assertFalse(p.animation_timer.isActive())
        self.assertFalse(p.burst_status_timer.isActive())
        p.continuous_button.click()
        p.set_button.click()
        self.assertEqual(self.sim.settings.signal_mode, SignalMode.CONTINUOUS)
        self.assertEqual(len(p._packet_regions), 0)

    def test_bus_and_gated_controls(self):
        from PySide6.QtTest import QTest
        p = self.p
        p.burst_button.click()
        self.choose(p.trigger_source, TriggerSource.BUS)
        self.assertFalse(p._burst_fields["period"].isVisible())
        self.assertTrue(p.trigger_button.isVisible())
        self.assertFalse(p.trigger_button.isEnabled())
        p.set_button.click()
        p.power.click()
        self.assertTrue(p.trigger_button.isEnabled())
        self.assertEqual(self.sim.burst_status(), "WAIT TRIGGER")
        p.trigger_button.click()
        self.assertIsNotNone(p._burst_visual_started)
        QTest.qWait(100)
        self.assertTrue(p.animation_timer.isActive())
        p.power.click()
        self.choose(p.burst_type, BurstType.GATED)
        self.assertTrue(p._burst_fields["gate"].isVisible())
        self.assertFalse(p._burst_fields["source"].isVisible())
        self.assertTrue(p.gate_button.isVisible())
        p.set_button.click()
        p.power.click()
        p.gate_button.click()
        self.assertTrue(self.sim.gate_active)
        self.assertTrue(p.animation_timer.isActive())
        p.gate_button.click()
        self.assertFalse(self.sim.gate_active)
        p.power.click()
        self.assertFalse(p.burst_status_timer.isActive())

    def test_memory_layout_and_pulse_alignment(self):
        from PySide6.QtCore import QPoint
        p = self.p
        self.choose(p.shape, Waveform.PULSE)
        p.set_button.click()
        self.app.processEvents()
        self.assertLessEqual(abs(p.power.mapTo(p, QPoint()).y() - p.shape.mapTo(p, QPoint()).y()), 2)
        self.assertEqual(p.slot.width(), sum(b.width() for b in
                         (p.save_button, p.recall_button, p.refresh_button)) + 2*p.memory_actions.spacing())
        p.burst_button.click()
        self.choose(p.trigger_source, TriggerSource.EXTERNAL)
        self.assertFalse(p._burst_fields["phase"].isVisible())
        self.assertTrue(p._burst_fields["edge"].isVisible())
        p.burst_infinite.setChecked(True)
        p.set_button.click()
        p.slot.setCurrentIndex(p.slot.findData(3))
        p.save_button.click()
        saved = self.sim.settings
        p.continuous_button.click()
        p.set_button.click()
        p.recall_button.click()
        self.assertEqual(self.sim.settings, saved)
        self.assertTrue(p.burst_infinite.isChecked())
        self.assertFalse(self.sim.output_enabled)
        self.window.resize(980, 700)
        self.app.processEvents()
        self.assertEqual(self.window.scroll.horizontalScrollBar().maximum(), 0)


if __name__ == "__main__":
    unittest.main()
