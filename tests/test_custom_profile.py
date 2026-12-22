"""Timed-level model and cycle-boundary validation, independent of Qt."""
import unittest

from src.power_supply_control.sequencing import Action, Target
from src.power_supply_control.sequencing.custom import ProfileRow, custom_plan


def on(v, a=.1, seconds=1.):
    return ProfileRow(True, seconds, ((None, v, a),))


def dual(v1, v2):
    return ProfileRow(True, 1., (("1", v1, .1), ("2", v2, .2)))


OFF = ProfileRow(False, .5)


class CustomPlanTests(unittest.TestCase):
    def test_single_output_levels_compile_with_exact_durations(self):
        plan = custom_plan(Target("bench"), (None,), (on(2), on(3, .2, 2), OFF), 5)
        self.assertEqual(plan.repeats, 5)
        self.assertEqual(plan.nominal_cycle_s, 3.5)
        self.assertEqual([s.action for s in plan.steps],
                         [Action.SET_VI, Action.OUTPUT_ON, Action.SET_VI, Action.OUTPUT_ON, Action.OUTPUT_OFF])
        self.assertEqual([s.duration_s for s in plan.steps], [0, 1, 0, 2, .5])
        self.assertEqual(plan.steps[2].voltage_v, 3)
        self.assertEqual(plan.steps[2].current_limit_a, .2)

    def test_off_has_no_v_i_and_can_be_first(self):
        plan = custom_plan(Target("bench"), (None,), (OFF, on(2)), 1)
        self.assertEqual(plan.steps[0].action, Action.OUTPUT_OFF)
        self.assertIsNone(plan.steps[0].voltage_v)
        self.assertEqual(plan.nominal_cycle_s, 1.5)

    def test_requires_all_channels_and_at_least_one_on(self):
        for rows in ((OFF,), (on(1),), (ProfileRow(True, 1, (("1", 1, .1),)),)):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                custom_plan(Target("bench"), ("1", "2"), rows)

    def test_dual_changed_values_require_explicit_off(self):
        with self.assertRaisesRegex(ValueError, "OFF step"):
            custom_plan(Target("bench"), ("1", "2"), (dual(1, 2), dual(1, 3), OFF))
        p = custom_plan(Target("bench"), ("1", "2"), (dual(1, 2), OFF, dual(1, 3), OFF), None)
        self.assertEqual(p.nominal_cycle_s, 3)

    def test_dual_repeat_boundary_and_continuous_checked(self):
        rows = (dual(1, 2), OFF, dual(2, 3))
        self.assertEqual(custom_plan(Target("bench"), ("1", "2"), rows, 1).repeats, 1)
        for repeats in (2, None):
            with self.assertRaisesRegex(ValueError, "OFF step"):
                custom_plan(Target("bench"), ("1", "2"), rows, repeats)

    def test_dual_equal_adjacent_rows_allowed(self):
        p = custom_plan(Target("bench"), ("1", "2"), (dual(1, 2), dual(1, 2)), 10)
        self.assertEqual(p.nominal_cycle_s, 2)

    def test_duration_and_values_validation(self):
        for duration in (0., .0009, 86401, float("nan"), float("inf"), True):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                ProfileRow(False, duration)
        for values in (((None, -1, .1),), ((None, 1, float("nan")),),
                       ((None, 1, .1), (None, 2, .1)), ()):
            with self.subTest(values=values), self.assertRaises(ValueError):
                ProfileRow(True, 1, values)
        with self.assertRaises(ValueError):
            ProfileRow(False, 1, ((None, 1, .1),))
        with self.assertRaises(ValueError):
            custom_plan(Target("bench"), (None,), (on(1),)*101)
