"""Stage 1: simulated power cycling. NO physical instrument connection."""
import argparse
from pathlib import Path
import sys
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.sequencing import Phase, SequenceEngine, Target, power_cycle
from power_supply_control.sequencing.simulator import Instrument, SimulatedBackend


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--on", type=float, default=0.2, help="simulated ON duration (seconds)")
    parser.add_argument("--off", type=float, default=0.1, help="simulated OFF duration (seconds)")
    parser.add_argument("--trip-cycle", type=int, help="inject a simulated CC trip at this cycle's ON")
    args = parser.parse_args()
    if args.trip_cycle is not None and not 1 <= args.trip_cycle <= args.cycles:
        parser.error("--trip-cycle must identify an existing cycle")
    try:
        plan = power_cycle(Target("SIM-PSU"), voltage_v=12, current_limit_a=1,
                           on_s=args.on, off_s=args.off, repeats=args.cycles)
    except ValueError as exc:
        parser.error(str(exc))
    backend = SimulatedBackend(Instrument("SIM-PSU"))
    print("SIMULATION ONLY — no COM ports or network connections.")
    start = monotonic()

    def events(event):
        p = event.progress
        if event.name == "step_confirmed":
            print(f"{monotonic()-start:8.3f} s | cycle {p.completed_cycles+1} | {p.step.action} confirmed", flush=True)
            if p.step.action.value == "OUTPUT ON" and args.trip_cycle == p.completed_cycles+1:
                backend.inject_fault("SIM-PSU")
        elif event.name == "cycle_completed":
            print(f"Completed cycles: {p.completed_cycles}/{p.total_cycles}", flush=True)

    engine = SequenceEngine(backend, event_sink=events)
    future = engine.start(plan)
    try:
        result = future.result()
    except KeyboardInterrupt:
        engine.request_stop()
        result = future.result()
    print(f"Result: {result.phase}; completed: {result.completed_cycles}/{result.total_cycles}")
    print(f"OUTPUT OFF: {'confirmed' if result.off_verified else 'NOT VERIFIED'}; commands: {backend.command_count}")
    if result.error:
        print(result.error)
    return 0 if result.phase in (Phase.COMPLETED, Phase.STOPPED) else 1


if __name__ == "__main__":
    raise SystemExit(main())
