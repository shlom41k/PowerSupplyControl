"""Pure model and offscreen Qt regression checks for the 33250A prototype."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
import unittest

import numpy as np
from src.power_supply_control.generator import (
    GeneratorSettings, GeneratorSimulator, Termination, Waveform, waveform_preview,
)


class GeneratorModelTests(unittest.TestCase):
    def test_validation_and_load(self):
        s = GeneratorSettings()
        self.assertEqual((s.low_v, s.high_v, s.period_s), (0., 3.3, 1e-6))
        for invalid in (replace(s, frequency_hz=81e6),
                        replace(s, frequency_hz=50e6, duty_percent=20),
                        replace(s, waveform=Waveform.RAMP, frequency_hz=2e6),
                        replace(s, termination=Termination.OHM50, amplitude_vpp=10, offset_v=1),
                        replace(s, frequency_hz=float('nan')),
                        replace(s, waveform=Waveform.PULSE, pulse_width_s=2e-9)):
            with self.assertRaises(ValueError):
                invalid.validate()
        replace(s, waveform=Waveform.SQUARE, frequency_hz=80e6, duty_percent=50).validate()
        replace(s, waveform=Waveform.PULSE, pulse_width_s=250e-9).validate()
        self.assertEqual(s.with_levels(4, -2).amplitude_vpp, 6)

    def test_preview_all_shapes(self):
        base = GeneratorSettings()
        for wave in Waveform:
            s = replace(base, waveform=wave)
            result = waveform_preview(s)
            self.assertGreater(len(result.time_s), 1)
            self.assertEqual(len(result.time_s), len(result.voltage_v))
            self.assertTrue(np.all(np.diff(result.time_s) >= 0))
            self.assertTrue(np.all(result.voltage_v <= s.high_v + 1e-10))
            self.assertTrue(np.all(result.voltage_v >= s.low_v - 1e-10))
            if s.period_s:
                self.assertAlmostEqual(result.time_s[-1], 3*s.period_s)
        # Square transitions have duplicate x coordinates; pulse width and
        # finite edges use explicit vertices instead of undersampled steps.
        square = waveform_preview(base)
        self.assertTrue(np.any(np.diff(square.time_s) == 0))
        pulse = waveform_preview(replace(base, waveform=Waveform.PULSE))
        self.assertTrue(pulse.illustrative)
        self.assertAlmostEqual(pulse.time_s[2], 250e-9)

    def test_animated_preview_preserves_time_and_levels(self):
        base = GeneratorSettings()
        for wave in Waveform:
            settings = replace(base, waveform=wave)
            still = waveform_preview(settings)
            moved = waveform_preview(settings, phase_cycles=.17)
            self.assertEqual(moved.time_s[0], 0)
            self.assertAlmostEqual(moved.time_s[-1], still.time_s[-1])
            self.assertTrue(np.all(np.diff(moved.time_s) >= 0))
            self.assertTrue(np.all(moved.voltage_v >= settings.low_v - 1e-10))
            self.assertTrue(np.all(moved.voltage_v <= settings.high_v + 1e-10))
            if wave == Waveform.DC:
                np.testing.assert_array_equal(moved.voltage_v, still.voltage_v)
            else:
                self.assertFalse(np.array_equal(moved.time_s, still.time_s)
                                 and np.array_equal(moved.voltage_v, still.voltage_v))
        # Sharp steps remain explicit vertices, not interpolated undersampling.
        square = waveform_preview(base, phase_cycles=.4)
        self.assertTrue(np.any(np.diff(square.time_s) == 0))
        with self.assertRaises(ValueError):
            waveform_preview(base, phase_cycles=float("nan"))

    def test_simulator_isolation_and_memory(self):
        sim = GeneratorSimulator()
        with self.assertRaises(RuntimeError):
            sim.get()
        sim.connect()
        new = replace(sim.get(), waveform=Waveform.SINE, frequency_hz=5000.)
        sim.apply(new)
        self.assertFalse(sim.output_enabled)
        sim.save(3)
        sim.set_output(True)
        with self.assertRaises(RuntimeError):
            sim.recall(1)
        sim.set_output(False)
        self.assertEqual(sim.recall(3), new)
        sim.disconnect()
        self.assertFalse(sim.output_enabled)
        self.assertFalse(sim.connected)


class GeneratorGuiTests(unittest.TestCase):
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
        self.panel = self.window.panel

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def select(self, waveform):
        p = self.panel
        p.shape.setCurrentIndex(p.shape.findData(waveform.value))
        self.app.processEvents()

    def test_set_get_output_and_invalid_draft(self):
        p, s = self.panel, self.window.sim
        p.frequency.edit.setText("2")
        self.assertEqual(s.settings.frequency_hz, 1e6)
        self.assertFalse(p.power.isEnabled())
        p.set_button.click()
        self.assertEqual(s.settings.frequency_hz, 2e6)
        self.assertFalse(s.output_enabled)
        p.power.click()
        self.assertTrue(s.output_enabled)
        self.assertEqual(self.window.side_output.text(), "Output ON")
        p.frequency.edit.setText("999")
        self.assertFalse(p.set_button.isEnabled())
        self.assertTrue(p.power.isEnabled())  # OFF remains available
        p.power.click()
        self.assertFalse(s.output_enabled)
        p.get_button.click()
        self.assertEqual(p.frequency.value(), 2e6)
        self.assertTrue(p.power.isEnabled())

    def test_shapes_units_and_level_format(self):
        p = self.panel
        p.frequency.unit.setCurrentText("kHz")
        self.assertAlmostEqual(p.frequency.value(), 1e6)
        self.assertFalse(p._dirty)
        p.level_format.setCurrentIndex(1)
        self.assertAlmostEqual(float(p.voltage_a.text()), 3.3)
        self.assertAlmostEqual(float(p.voltage_b.text()), 0)
        self.assertFalse(p._dirty)
        self.select(Waveform.DC)
        self.assertFalse(p._groups["a"][0].isVisible())
        self.assertAlmostEqual(p._valid_draft.offset_v, 1.65)
        p.set_button.click()
        self.select(Waveform.PULSE)
        self.assertTrue(p._groups["width"][0].isVisible())
        self.assertFalse(p._groups["duty"][0].isVisible())
        p.get_button.click()
        self.assertEqual(p._valid_draft.waveform, Waveform.DC)
        self.assertAlmostEqual(p._valid_draft.offset_v, 1.65)
        self.select(Waveform.RAMP)
        self.assertTrue(p._groups["symmetry"][0].isVisible())
        self.select(Waveform.NOISE)
        self.assertFalse(p._groups["frequency"][0].isVisible())

    def test_frequency_period_link_and_invalid_values(self):
        p, sim = self.panel, self.window.sim
        p.frequency.edit.setText("2")
        self.assertAlmostEqual(p.period.value(), .5e-6)
        p.period.unit.setCurrentText("µs")
        p.period.edit.setText("4")
        self.assertAlmostEqual(p.frequency.value(), 250e3)
        self.assertEqual(sim.settings.frequency_hz, 1e6)
        p.set_button.click()
        self.assertAlmostEqual(sim.settings.frequency_hz, 250e3)
        for invalid in ("0", "-1", "", "nan", "1e-310", "1e309"):
            p.period.edit.setText(invalid)
            self.assertIsNone(p._valid_draft, invalid)
            self.assertFalse(p.set_button.isEnabled())
            self.assertFalse(p.power.isEnabled())
            self.assertTrue(p.validation.isVisible())
        p.get_button.click()
        self.assertAlmostEqual(p.period.value(), 4e-6)
        self.assertFalse(p._dirty)
        p.frequency.unit.setCurrentText("µHz")
        p.frequency.edit.setText("1")
        self.assertAlmostEqual(p.period.value(), 1e6)
        p.set_button.click()
        self.assertAlmostEqual(sim.settings.frequency_hz, 1e-6)
        self.select(Waveform.NOISE)
        self.assertFalse(p._groups["period"][0].isVisible())
        self.select(Waveform.DC)
        self.assertFalse(p._groups["period"][0].isVisible())
        self.select(Waveform.SINE)
        self.assertTrue(p._groups["period"][0].isVisible())
        self.assertAlmostEqual(p.frequency.value(), 1e-6)

    def test_collapse_and_output_animation_lifecycle(self):
        from PySide6.QtTest import QTest
        from PySide6.QtCore import Qt
        p, sim = self.panel, self.window.sim
        self.assertFalse(p.animation_timer.isActive())
        p.mode_toggle.click()
        self.assertTrue(p.mode_content.isHidden())
        self.assertFalse(p.mode_buttons_widget.isHidden())
        self.assertEqual(p.mode_toggle.arrowType(), Qt.ArrowType.RightArrow)
        p.mode_toggle.click()
        self.assertFalse(p.mode_content.isHidden())
        p.power.click()
        self.assertTrue(p.animation_timer.isActive())
        original = p.curve.getData()[0].copy()
        p.plot.setXRange(0, 1.5e-6, padding=0)
        before = p.plot.viewRange()[0]
        # The offscreen Qt timer can be delayed under the full GUI suite.
        # Wait for an actual changed frame (not just a fixed elapsed time).
        from time import monotonic
        deadline = monotonic() + 2.0
        while np.array_equal(original, p.curve.getData()[0]) and monotonic() < deadline:
            QTest.qWait(60)
        self.assertFalse(np.array_equal(original, p.curve.getData()[0]))
        np.testing.assert_allclose(p.plot.viewRange()[0], before)
        p.period.edit.setText("2")
        self.assertTrue(sim.output_enabled)
        self.assertEqual(sim.settings.frequency_hz, 1e6)
        self.assertAlmostEqual(p.curve.getData()[0][-1], 3e-6)
        self.assertIn("applied", p.preview_note.text())
        p.set_button.click()
        self.assertAlmostEqual(sim.settings.frequency_hz, 500e3)
        self.assertAlmostEqual(p.curve.getData()[0][-1], 6e-6)
        p.preview_toggle.click()
        self.assertTrue(p.graph_content.isHidden())
        self.assertFalse(p.animation_timer.isActive())
        p.period.edit.setText("0")
        self.assertTrue(p.validation.isVisible())  # errors stay visible when collapsed
        p.preview_toggle.click()
        self.assertTrue(p.animation_timer.isActive())
        p.power.click()
        self.assertFalse(p.animation_timer.isActive())
        self.assertFalse(sim.output_enabled)
        p.get_button.click()
        self.select(Waveform.DC)
        p.set_button.click()
        p.power.click()
        self.assertTrue(sim.output_enabled)
        self.assertFalse(p.animation_timer.isActive())
        p.power.click()
        self.select(Waveform.SQUARE)
        p.set_button.click()
        p.power.click()
        self.assertTrue(p.animation_timer.isActive())
        self.window.disconnect_button.click()
        self.assertFalse(p.animation_timer.isActive())

    def test_output_layouts_and_compact_memory(self):
        from PySide6.QtWidgets import QBoxLayout
        p, w = self.panel, self.window
        expected = {
            Waveform.SINE: ((2,1,1,2), {"shape", "frequency", "period", "format", "a", "b", "load"}),
            Waveform.SQUARE: ((2,2,1,1), {"shape", "frequency", "period", "format", "a", "b", "load", "duty"}),
            Waveform.RAMP: ((2,2,1,1), {"shape", "frequency", "period", "format", "a", "b", "load", "symmetry"}),
            Waveform.PULSE: ((3,0,1,3), {"shape", "frequency", "period", "format", "a", "b", "load", "width", "edge"}),
            Waveform.NOISE: ((1,2,1,1), {"shape", "load", "format", "a", "b"}),
            Waveform.DC: ((1,0,1,3), {"shape", "load", "b"}),
        }
        for width,height in ((980,700), (840,550), (1050,730)):
            w.resize(width,height)
            for wave, (action_pos, visible) in expected.items():
                self.select(wave)
                self.app.processEvents()
                grid = p.field_grid
                self.assertEqual(grid.getItemPosition(grid.indexOf(p.actions)), action_pos)
                self.assertEqual({k for k,(box,_) in p._groups.items() if not box.isHidden()}, visible)
                if wave == Waveform.NOISE:
                    self.assertEqual(grid.getItemPosition(grid.indexOf(p._groups["format"][0]))[:2], (0,2))
                elif wave == Waveform.DC:
                    self.assertEqual(grid.getItemPosition(grid.indexOf(p._groups["b"][0]))[:2], (0,2))
                elif wave == Waveform.PULSE:
                    self.assertEqual(grid.getItemPosition(grid.indexOf(p._groups["edge"][0]))[:2], (2,2))
                self.assertEqual(w.scroll.horizontalScrollBar().maximum(), 0)
                from PySide6.QtCore import QPoint
                self.assertLess(p.applied.mapTo(p, QPoint(0, 0)).y(), p.power.mapTo(p, QPoint(0, 0)).y())
                if p.control_cards.direction() == QBoxLayout.Direction.LeftToRight:
                    self.assertEqual(p.memory_card.width(), p.memory_card.minimumSizeHint().width())
                    self.assertEqual(p.memory_card.height(), p.output_card.height())
        self.select(Waveform.PULSE)
        p.voltage_a.setText("4")
        self.select(Waveform.NOISE)
        self.assertEqual(p.voltage_a.text(), "4")
        self.select(Waveform.PULSE)
        self.assertEqual(p.voltage_a.text(), "4")

    def test_independent_dirty_and_invalid_field_indicators(self):
        p, sim = self.panel, self.window.sim
        status = lambda w: w.property("generatorEdit")
        self.assertEqual(status(p.frequency.edit), "clean")
        p.frequency.edit.setText("2")
        self.assertEqual(status(p.frequency.edit), "dirty")
        self.assertEqual(status(p.period.edit), "dirty")
        self.assertEqual(status(p.voltage_a), "clean")
        self.assertTrue(p.validation.isHidden())
        p.voltage_a.setText("4")
        self.assertEqual(status(p.voltage_a), "dirty")
        p.frequency.edit.setText("999")
        self.assertEqual(status(p.frequency.edit), "invalid")
        self.assertEqual(status(p.period.edit), "invalid")
        self.assertEqual(status(p.voltage_a), "dirty")
        self.assertTrue(p.validation.isVisible())
        self.assertFalse(p.set_button.isEnabled())
        p.frequency.edit.setText("1")
        self.assertEqual(status(p.period.edit), "clean")
        self.assertEqual(status(p.voltage_a), "dirty")
        self.assertTrue(p.validation.isHidden())
        p.voltage_a.setText("3.3")
        self.assertFalse(p._dirty)
        self.assertEqual(status(p.voltage_a), "clean")
        p.frequency.unit.setCurrentText("kHz")
        self.assertEqual(status(p.frequency.edit), "clean")
        p.level_format.setCurrentIndex(1)
        self.assertFalse(p._dirty)
        self.assertEqual(status(p.voltage_a), "clean")
        p.voltage_a.setText("4")
        self.assertEqual(status(p.voltage_a), "dirty")
        self.assertEqual(status(p.voltage_b), "clean")
        p.voltage_b.setText("5")
        self.assertEqual(status(p.voltage_a), "invalid")
        self.assertEqual(status(p.voltage_b), "invalid")
        p.get_button.click()
        self.assertEqual(status(p.voltage_a), "clean")
        self.assertEqual(status(p.voltage_b), "clean")
        self.select(Waveform.PULSE)
        self.assertEqual(status(p.shape), "dirty")
        p.width_field.edit.setText("0")
        self.assertEqual(status(p.width_field.edit), "invalid")
        self.assertEqual(status(p.shape), "dirty")
        self.select(Waveform.DC)
        self.assertEqual(status(p.width_field.edit), "clean")
        self.assertTrue(p.validation.isHidden())
        p.voltage_b.setText("2")
        self.assertEqual(status(p.voltage_b), "dirty")
        self.window.theme.setCurrentText("Dark")
        self.assertEqual(status(p.voltage_b), "dirty")
        self.assertIn("#d6a365", p.voltage_b.styleSheet())
        self.window.theme.setCurrentText("Light")
        self.assertIn("#b27a28", p.voltage_b.styleSheet())
        p.set_button.click()
        self.assertEqual(sim.settings.waveform, Waveform.DC)
        self.assertAlmostEqual(sim.settings.offset_v, 2)
        self.assertEqual(status(p.shape), "clean")
        self.assertEqual(status(p.voltage_b), "clean")
        self.assertTrue(p.validation.isHidden())

    def test_memory_theme_disconnect_and_layout(self):
        p, w = self.panel, self.window
        p.slot.setCurrentIndex(p.slot.findData(3))
        p.save_button.click()
        self.assertIsNotNone(w.sim.slots[3])
        p.slot.setCurrentIndex(p.slot.findData(2))
        p.recall_button.click()
        self.assertEqual(w.sim.settings.waveform, Waveform.SINE)
        self.assertFalse(w.sim.output_enabled)
        for width, height in ((980, 700), (840, 550), (1050, 730)):
            w.resize(width, height)
            self.app.processEvents()
            self.app.processEvents()
            self.assertEqual(w.scroll.horizontalScrollBar().maximum(), 0)
            self.assertTrue(all(f.height() >= 56 for f in p.metric_frames.values()))
            self.select(Waveform.PULSE)
            self.assertEqual(w.scroll.horizontalScrollBar().maximum(), 0)
        w.theme.setCurrentText("Dark")
        w.disconnect_button.click()
        self.assertFalse(w.sim.connected)
        self.assertFalse(p.isEnabled())
        w.connect_button.click()
        self.assertTrue(w.sim.connected)
        self.assertTrue(p.isEnabled())


if __name__ == "__main__":
    unittest.main()
