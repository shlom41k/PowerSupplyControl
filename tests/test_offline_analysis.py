"""Headless tests for exact, original-sample delta and marker values."""
import unittest
from dataclasses import replace

from src.power_supply_control.offline_analysis import CursorPoint, UserMarker, delta_text


class OfflineAnalysisTests(unittest.TestCase):
    def test_signed_delta_uses_original_sample(self):
        a = CursorPoint.from_row([1760000000.125, 12.0000001, .125, 1.5, 1])
        b = CursorPoint.from_row([1760000002.375, 11.75, .25, 2.9375, 2])
        self.assertEqual(delta_text(a,b),
                         "B − A: Δt +2.250 s · ΔU -0.25 V · ΔI +0.125 A · ΔP +1.4375 W")
        self.assertEqual(delta_text(b,a),
                         "B − A: Δt -2.250 s · ΔU +0.25 V · ΔI -0.125 A · ΔP -1.4375 W")
        self.assertIn("ΔI +0 A", delta_text(a,a))

    def test_marker_is_immutable_channel_and_caption(self):
        p = CursorPoint.from_row([1760000000, 5, 1.234567, 6.172835, 1])
        m = UserMarker(p, "current", "  Включение SSD  ")
        self.assertEqual(m.caption, "Включение SSD")
        self.assertEqual(m.value, 1.234567)
        self.assertIn("Current", m.description())
        self.assertIn("Включение SSD", m.description())
        updated = replace(m, caption="Включение DDR")
        self.assertEqual(updated.point, m.point)
        self.assertEqual(updated.channel, m.channel)
        self.assertEqual(m.caption, "Включение SSD")

    def test_invalid_markers(self):
        p = CursorPoint(1760000000, 5, 1, 5)
        for caption in (" ", "a\nb", "x"*121):
            with self.subTest(caption=caption), self.assertRaises(ValueError):
                UserMarker(p, "voltage", caption)
        with self.assertRaises(ValueError):
            UserMarker(p, "frequency", "label")
        with self.assertRaises(ValueError):
            CursorPoint(1760000000, float("nan"), 1, 5)

    def test_millisecond_precision_and_small_signal_delta(self):
        a = CursorPoint(1760000000.001, 0, 1e-6, 0)
        b = CursorPoint(1760000000.005, 0, 2e-6, 0)
        self.assertIn("Δt +0.004 s", delta_text(a,b))
        self.assertIn("ΔI +1e-06 A", delta_text(a,b))
