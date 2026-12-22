"""Stage 1 regression tests: no hardware, Qt or real timing dependency."""
from dataclasses import replace
from pathlib import Path
from threading import Event
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from power_supply_control.sequencing import Action, Phase, Plan, SequenceEngine, Step, Target, power_cycle
from power_supply_control.sequencing.engine import Confirmation, OffResult, Rejected
from power_supply_control.sequencing.simulator import Channel, Instrument, SimulatedBackend


class VirtualTime:
    def __init__(self):
        self.now = 0.0

    def clock(self):
        return self.now

    def wait(self, stop, seconds):
        if not stop.is_set():
            self.now += seconds


def cycling(repeats=3, device="A"):
    return power_cycle(Target(device), voltage_v=12, current_limit_a=1,
                       on_s=0.25, off_s=0.125, repeats=repeats)


def dual_plan(repeats=2, *, include_ch2=True):
    settings = [Step(Target("D", "1"), Action.SET_VI, voltage_v=3, current_limit_a=0.1)]
    if include_ch2:
        settings.append(Step(Target("D", "2"), Action.SET_VI, voltage_v=5, current_limit_a=0.2))
    return Plan(setup=tuple(settings), steps=(Step(Target("D"), Action.OUTPUT_ON, 0.1),
                                             Step(Target("D"), Action.OUTPUT_OFF, 0.1)), repeats=repeats)


def dual():
    return Instrument("D", (Channel("1", maximum_v=8), Channel("2", maximum_v=20)),
                      allow_live_changes=False)


class ModelTests(unittest.TestCase):
    def test_invalid_numbers(self):
        for value in (True, -1, float("nan"), float("inf"), "1", None, 10**400):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Step(Target("A"), Action.SET_VI, voltage_v=value, current_limit_a=1)
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                cycling(value)

    def test_invalid_duration_and_target(self):
        for duration in (0, -0.1, float("inf"), False, 0.000001):
            with self.assertRaises(ValueError):
                power_cycle(Target("A"), voltage_v=1, current_limit_a=0.1,
                            on_s=duration, off_s=1)
        with self.assertRaises(ValueError):
            Target(" ")
        with self.assertRaises(ValueError):
            Step(Target("A"), Action.OUTPUT_ON, voltage_v=1)
        with self.assertRaises(ValueError):
            Plan(steps=(Step(Target("A"), Action.OUTPUT_OFF),), repeats=None)

    def test_immutable_setup_and_targets(self):
        p = cycling()
        self.assertEqual(p.instruments, ("A",))
        self.assertEqual(p.nominal_cycle_s, 0.375)
        with self.assertRaises(ValueError):
            Plan(steps=p.steps, setup=(p.steps[0],))
        with self.assertRaises(ValueError):
            Plan(steps=list(p.steps))


class EngineTests(unittest.TestCase):
    def run_plan(self, backend, plan, sink=None):
        t = VirtualTime()
        engine = SequenceEngine(backend, clock=t.clock, wait=t.wait, event_sink=sink)
        return engine.start(plan).result(timeout=3)

    def test_multicycle_one_set_and_no_extra_off_write(self):
        backend = SimulatedBackend(Instrument("A"))
        p = self.run_plan(backend, cycling(3))
        self.assertEqual(p.phase, Phase.COMPLETED)
        self.assertEqual(p.completed_cycles, 3)
        self.assertTrue(p.off_verified)
        self.assertAlmostEqual(p.elapsed_s, 1.125, places=9)
        self.assertEqual(backend.command_count, 7)
        self.assertEqual([s.action for s in backend.recent_commands],
                         [Action.SET_VI] + [Action.OUTPUT_ON, Action.OUTPUT_OFF]*3)
        self.assertFalse(backend.instrument("A").output_enabled)

    def test_1000_cycles_bounded_trace(self):
        backend = SimulatedBackend(Instrument("A"))
        p = self.run_plan(backend, cycling(1000))
        self.assertEqual((p.completed_cycles, p.phase), (1000, Phase.COMPLETED))
        self.assertEqual(backend.command_count, 2001)
        self.assertEqual(len(backend.recent_commands), 256)

    def test_dwell_starts_after_verified_command(self):
        backend = SimulatedBackend(Instrument("A"))
        time = VirtualTime()
        events = []
        class Delayed:
            def reserve(self, p):
                lease = backend.reserve(p)
                original = lease.apply
                def apply(step, stop):
                    time.now += 0.2
                    return original(step, stop)
                lease.apply = apply
                return lease
        engine = SequenceEngine(Delayed(), clock=time.clock, wait=time.wait, event_sink=events.append)
        result = engine.start(cycling(1)).result(timeout=3)
        self.assertAlmostEqual(result.elapsed_s, 0.6+0.375, places=9)
        confirmed = [e.progress.elapsed_s for e in events if e.name == "step_confirmed"]
        self.assertAlmostEqual(confirmed[2]-confirmed[1], 0.25+0.2, places=9)

    def test_fault_during_second_on_stops_after_one_complete_cycle(self):
        backend = SimulatedBackend(Instrument("A"))
        def event(e):
            p = e.progress
            if e.name == "step_confirmed" and p.step.action == Action.OUTPUT_ON and p.completed_cycles == 1:
                backend.inject_fault("A", switch_off=False)
        p = self.run_plan(backend, cycling(3), event)
        self.assertEqual((p.completed_cycles, p.phase), (1, Phase.FAILED))
        self.assertIn("CC TIMEOUT", p.error)
        self.assertTrue(p.off_verified)
        self.assertEqual(backend.recent_commands[-1].action, Action.OUTPUT_OFF)
        self.assertFalse(backend.instrument("A").output_enabled)

    def test_trip_during_off_dwell_does_not_count_cycle(self):
        backend = SimulatedBackend(Instrument("A"))
        def event(e):
            if e.name == "step_confirmed" and e.progress.step.action == Action.OUTPUT_OFF:
                backend.inject_fault("A")
        p = self.run_plan(backend, cycling(), event)
        self.assertEqual((p.completed_cycles, p.phase), (0, Phase.FAILED))
        self.assertTrue(p.off_verified)

    def test_disconnect_unknown_shutdown(self):
        backend = SimulatedBackend(Instrument("A"))
        def event(e):
            if e.name == "step_confirmed" and e.progress.step.action == Action.OUTPUT_ON:
                backend.disconnect("A")
        p = self.run_plan(backend, cycling(), event)
        self.assertEqual((p.completed_cycles, p.phase), (0, Phase.FAILED))
        self.assertFalse(p.off_verified)
        self.assertIn("OUTPUT OFF NOT VERIFIED", p.error)
        # Do not claim disconnected virtual output OFF.
        self.assertTrue(backend.instrument("A").output_enabled)

    def test_failed_off_readback(self):
        backend = SimulatedBackend(Instrument("A"))
        def event(e):
            if e.name == "step_confirmed" and e.progress.step.action == Action.OUTPUT_ON:
                backend.inject_off_failure("A")
        p = self.run_plan(backend, cycling(), event)
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertFalse(p.off_verified)
        self.assertEqual(p.completed_cycles, 0)

    def test_stop_continuous_during_on(self):
        backend = SimulatedBackend(Instrument("A"))
        time = VirtualTime()
        def event(e):
            if e.name == "step_confirmed" and e.progress.step.action == Action.OUTPUT_ON:
                self.assertTrue(engine.request_stop())
        engine = SequenceEngine(backend, clock=time.clock, wait=time.wait, event_sink=event)
        p = engine.start(cycling(None)).result(timeout=3)
        self.assertEqual((p.phase, p.completed_cycles), (Phase.STOPPED, 0))
        self.assertTrue(p.off_verified)
        self.assertFalse(engine.request_stop())
        self.assertEqual(backend.recent_commands[-1].action, Action.OUTPUT_OFF)

    def test_stop_after_two_continuous_cycles(self):
        backend = SimulatedBackend(Instrument("A"))
        time = VirtualTime()
        def event(e):
            if e.name == "cycle_completed" and e.progress.completed_cycles == 2:
                engine.request_stop()
        engine = SequenceEngine(backend, clock=time.clock, wait=time.wait, event_sink=event)
        p = engine.start(cycling(None)).result(timeout=3)
        self.assertEqual((p.phase, p.completed_cycles), (Phase.STOPPED, 2))
        self.assertTrue(p.off_verified)

    def test_active_stop_interrupts_long_dwell(self):
        backend = SimulatedBackend(Instrument("A"))
        on = Event()
        def event(e):
            if e.name == "step_confirmed" and e.progress.step.action == Action.OUTPUT_ON:
                on.set()
        engine = SequenceEngine(backend, event_sink=event)
        p = power_cycle(Target("A"), voltage_v=12, current_limit_a=1, on_s=60, off_s=60)
        future = engine.start(p)
        self.addCleanup(lambda: (engine.request_stop(), future.result(timeout=3)))
        self.assertTrue(on.wait(2))
        self.assertFalse(future.cancel())
        with self.assertRaises(RuntimeError):
            engine.start(p)
        self.assertTrue(engine.request_stop())
        result = future.result(timeout=2)
        self.assertEqual(result.phase, Phase.STOPPED)
        self.assertTrue(result.off_verified)

    def test_stop_during_inflight_on_awaits_settlement_then_off(self):
        backend = SimulatedBackend(Instrument("A"))
        entered, resume = Event(), Event()
        class InFlight:
            def reserve(self, p):
                lease = backend.reserve(p)
                original = lease.apply
                def apply(step, stop):
                    r = original(step, stop)  # simulate ON accepted, ack delayed
                    if step.action == Action.OUTPUT_ON:
                        entered.set()
                        if not resume.wait(2):
                            raise RuntimeError("test acknowledgement timeout")
                    return r
                lease.apply = apply
                return lease
        engine = SequenceEngine(InFlight())
        future = engine.start(cycling(None))
        self.addCleanup(lambda: (engine.request_stop(), resume.set(), future.result(timeout=3)))
        self.assertTrue(entered.wait(2))
        self.assertTrue(engine.request_stop())
        self.assertFalse(future.done())
        resume.set()
        p = future.result(timeout=2)
        self.assertEqual((p.phase, p.completed_cycles), (Phase.STOPPED, 0))
        self.assertTrue(p.off_verified)
        self.assertEqual([s.action for s in backend.recent_commands],
                         [Action.SET_VI, Action.OUTPUT_ON, Action.OUTPUT_OFF])

    def test_fault_at_end_of_last_cycle_is_not_success(self):
        backend = SimulatedBackend(Instrument("A"))
        def event(e):
            if e.name == "cycle_completed":
                backend.inject_fault("A")
        p = self.run_plan(backend, cycling(1), event)
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertTrue(p.off_verified)

    def test_rejection_does_not_modify_initially_energized_instrument(self):
        backend = SimulatedBackend(Instrument("A", output_enabled=True))
        p = self.run_plan(backend, cycling())
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertFalse(p.off_verified)
        self.assertTrue(backend.instrument("A").output_enabled)
        self.assertEqual(backend.command_count, 0)

    def test_preflight_entire_plan_and_protection_before_any_write(self):
        backend = SimulatedBackend(Instrument("A"))
        plan = Plan(setup=cycling().setup, steps=cycling().steps+(
            Step(Target("A"), Action.SET_VI, voltage_v=18, current_limit_a=1),))
        p = self.run_plan(backend, plan)
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertIn("OVP", p.error)
        self.assertEqual(backend.command_count, 0)

    def test_preflight_needs_explicit_setpoints(self):
        backend = SimulatedBackend(Instrument("A"))
        p = self.run_plan(backend, Plan(steps=cycling().steps))
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertEqual(backend.command_count, 0)

    def test_custom_live_setpoints_and_final_cleanup(self):
        backend = SimulatedBackend(Instrument("A"))
        p = Plan(setup=cycling().setup, steps=(Step(Target("A"), Action.OUTPUT_ON, 0.1),
                         Step(Target("A"), Action.SET_VI, 0.1, voltage_v=10, current_limit_a=0.5)))
        result = self.run_plan(backend, p)
        self.assertEqual(result.phase, Phase.COMPLETED)
        self.assertTrue(result.off_verified)
        self.assertEqual(backend.instrument("A").channels[0].voltage_v, 10)
        self.assertFalse(backend.instrument("A").output_enabled)

    def test_wrong_readback_triggers_cleanup(self):
        backend = SimulatedBackend(Instrument("A"))
        class Wrong:
            def reserve(self, p):
                lease = backend.reserve(p)
                original = lease.apply
                def apply(step, stop):
                    r = original(step, stop)
                    return replace(r, output_enabled=False) if step.action == Action.OUTPUT_ON else r
                lease.apply = apply
                return lease
        p = self.run_plan(Wrong(), cycling())
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertTrue(p.off_verified)
        self.assertIn("readback", p.error)

    def test_missing_off_receipt_never_reported_as_confirmed(self):
        backend = SimulatedBackend(Instrument("A"))
        class Missing:
            def reserve(self, p):
                lease = backend.reserve(p)
                lease.force_off = lambda: ()
                return lease
        result = self.run_plan(Missing(), cycling(1))
        self.assertEqual(result.phase, Phase.FAILED)
        self.assertFalse(result.off_verified)

    def test_event_sink_failure_does_not_bypass_cleanup(self):
        backend = SimulatedBackend(Instrument("A"))
        def sink(e):
            raise RuntimeError("event sink unavailable")
        p = self.run_plan(backend, cycling(1), sink)
        self.assertEqual(p.phase, Phase.COMPLETED)
        self.assertGreater(p.event_errors, 0)
        self.assertTrue(p.off_verified)


class ScopeTests(unittest.TestCase):
    run_plan = EngineTests.run_plan

    def test_shared_output_two_channels_set_before_common_on(self):
        backend = SimulatedBackend(dual())
        p = self.run_plan(backend, dual_plan())
        self.assertEqual((p.phase, p.completed_cycles), (Phase.COMPLETED, 2))
        self.assertTrue(p.off_verified)
        self.assertEqual(backend.command_count, 6)
        self.assertEqual([c.voltage_v for c in backend.instrument("D").channels], [3, 5])

    def test_missing_second_channel_rejected_without_mutation(self):
        backend = SimulatedBackend(dual())
        p = self.run_plan(backend, dual_plan(include_ch2=False))
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertEqual(backend.command_count, 0)

    def test_independent_output_on_shared_device_rejected(self):
        backend = SimulatedBackend(dual())
        plan = dual_plan()
        p = self.run_plan(backend, replace(plan, steps=(Step(Target("D", "1"), Action.OUTPUT_ON),)))
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertEqual(backend.command_count, 0)

    def test_dual_live_setpoints_rejected_before_any_write(self):
        backend = SimulatedBackend(dual())
        plan = dual_plan()
        p = self.run_plan(backend, replace(plan, steps=(plan.steps[0], plan.setup[0], plan.steps[1])))
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertEqual(backend.command_count, 0)

    def test_repeat_boundary_preflight(self):
        backend = SimulatedBackend(dual())
        plan = dual_plan()
        # First iteration starts OFF and sets a channel, then enables. The
        # second iteration cannot start by setting the channel while ON.
        p = self.run_plan(backend, replace(plan, steps=(plan.setup[0], plan.steps[0])))
        self.assertEqual(p.phase, Phase.REJECTED)
        self.assertEqual(backend.command_count, 0)

    def test_multi_instrument_abort_scoped_and_isolated_failed_off(self):
        backend = SimulatedBackend(Instrument("A"), Instrument("B"), Instrument("C", output_enabled=True))
        plan = Plan(setup=cycling(device="A").setup + cycling(device="B").setup,
                    steps=(Step(Target("A"), Action.OUTPUT_ON), Step(Target("B"), Action.OUTPUT_ON, 1)))
        def event(e):
            if e.name == "step_confirmed" and e.progress.step.target == Target("B") and e.progress.step.action == Action.OUTPUT_ON:
                backend.disconnect("A")
        p = self.run_plan(backend, plan, event)
        self.assertEqual(p.phase, Phase.FAILED)
        self.assertEqual([(r.instrument, r.confirmed) for r in p.off_results], [("A", False), ("B", True)])
        self.assertFalse(backend.instrument("B").output_enabled)
        self.assertTrue(backend.instrument("C").output_enabled)

    def test_physical_lease_conflict_and_release(self):
        backend = SimulatedBackend(dual(), Instrument("A"))
        lease = backend.reserve(dual_plan())
        try:
            with self.assertRaises(Rejected):
                backend.reserve(dual_plan())
            other = backend.reserve(cycling())
            other.release()
            self.assertEqual(backend.command_count, 0)
        finally:
            lease.release()
        result = self.run_plan(backend, dual_plan())
        self.assertEqual(result.phase, Phase.COMPLETED)

    def test_preflight_releases_nothing_on_multi_target_rejection(self):
        backend = SimulatedBackend(Instrument("A"), Instrument("B", output_enabled=True))
        combined = Plan(setup=cycling(device="A").setup + cycling(device="B").setup,
                        steps=cycling(device="A").steps + cycling(device="B").steps)
        result = self.run_plan(backend, combined)
        self.assertEqual(result.phase, Phase.REJECTED)
        self.assertEqual(backend.command_count, 0)
        self.assertEqual(self.run_plan(backend, cycling(device="A")).phase, Phase.COMPLETED)


if __name__ == "__main__":
    unittest.main()
