"""Stage 1 demonstration through production session queues, simulated I/O only."""
import argparse
from pathlib import Path
import sys
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.gui.demo import DemoTransport
from power_supply_control.gui.demo_e3648 import DemoE3648Transport, DEMO_DUAL_PORT
from power_supply_control.gui.demo_n5700 import DemoN5700Transport
from power_supply_control.sequencing import Action, Phase, Plan, SequenceEngine, Step, Target
from power_supply_control.sequencing.multi_backend import MultiSessionBackend
from power_supply_control.sessions import DeviceManager, SessionStatus
from power_supply_control.transport.ethernet_transport import EthernetSettings
from power_supply_control.transport.serial_transport import SerialSettings


def demo_manager():
    """Every factory is explicitly simulated. No serial or socket connection."""
    transports = {}
    def serial(settings):
        transport = DemoE3648Transport(settings) if settings.port == DEMO_DUAL_PORT else DemoTransport(settings)
        transports[settings.port] = transport
        return transport

    def ethernet(settings):
        transport = DemoN5700Transport(settings)
        transports[settings.endpoint] = transport
        return transport

    return (DeviceManager(transport_factory=serial, ethernet_transport_factory=ethernet,
                          poll_interval=.1), transports)


def connect_demo(manager):
    settings = (SerialSettings("COM35"), SerialSettings("COM37"),
                SerialSettings(DEMO_DUAL_PORT), EthernetSettings("192.0.2.1"))
    sessions = tuple(manager.connect(s, allow_remote=True, protect=True, display=False)
                     for s in settings)
    deadline = monotonic()+15
    while monotonic() < deadline:
        if any(s.snapshot.status == SessionStatus.ERROR for s in sessions):
            raise RuntimeError("Demo session failed: " + str([s.snapshot for s in sessions]))
        if all(s.snapshot.status == SessionStatus.READY and not s.snapshot.verification_pending
               and s.snapshot.operation is None for s in sessions):
            return sessions
        sleep(.02)
    raise RuntimeError("Demo connection timeout.")


def create_plan(sessions, cycles):
    a, b, dual, lan = (Target(s.session_id) for s in sessions)
    d1, d2 = Target(dual.instrument, "1"), Target(dual.instrument, "2")
    values = ((a, .85, .1), (b, 1.8, .1), (d1, 1.2, .1), (d2, 2.5, .1), (lan, 5., .2))
    setup = tuple(Step(t, Action.SET_VI, voltage_v=v, current_limit_a=i) for t,v,i in values)
    steps = []
    for t in (a, b, dual, lan):
        steps.extend((Step(t, Action.OUTPUT_ON), Step(t, Action.WAIT_CV, timeout_s=2),
                      Step(None, Action.WAIT, .1)))
    steps.append(Step(None, Action.WAIT, .3))
    for t in (lan, dual, b, a):
        steps.append(Step(t, Action.OUTPUT_OFF, .1))
    return Plan(tuple(steps), repeats=cycles, setup=setup, name="Virtual bench power sequence")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=3)
    injection = parser.add_mutually_exclusive_group()
    injection.add_argument("--stop-cycle", type=int, help="request STOP after LAN turns ON in this cycle")
    injection.add_argument("--disconnect-cycle", type=int,
                           help="simulate COM35 losing communication after LAN turns ON in this cycle")
    parser.add_argument("--continuous", action="store_true", help="run until Ctrl+C or --stop-cycle")
    args = parser.parse_args()
    trigger = args.stop_cycle if args.stop_cycle is not None else args.disconnect_cycle
    if args.cycles < 1 or (trigger is not None and
                          (trigger < 1 or (not args.continuous and trigger > args.cycles))):
        parser.error("Invalid cycle count or injection cycle.")
    manager, transports = demo_manager()
    engine = future = None
    try:
        print("SIMULATION ONLY: virtual RS-232/Ethernet; no physical connections.", flush=True)
        sessions = connect_demo(manager)
        names = {s.session_id: s.snapshot.identity.model + " " + s.settings.port for s in sessions}
        for label in names.values():
            print("READY:", label, flush=True)
        plan = create_plan(sessions, None if args.continuous else args.cycles)

        def events(event):
            p = event.progress
            if event.name == "step_confirmed":
                step = p.step
                target = "ALL" if step.target is None else names[step.target.instrument] + (
                    "/CH" + step.target.channel if step.target.channel else "")
                print(f"{p.elapsed_s:7.3f}s | cycle {p.completed_cycles+1} | {target:32} | {step.action} verified",
                      flush=True)
                if step.action == Action.OUTPUT_ON and step.target.instrument == sessions[-1].session_id:
                    if args.stop_cycle == p.completed_cycles+1:
                        print("Injected STOP", flush=True)
                        engine.request_stop()
                    elif args.disconnect_cycle == p.completed_cycles+1:
                        print("Injected virtual COM35 communication loss", flush=True)
                        transports["COM35"].close()
            elif event.name == "cycle_completed":
                print(f"Completed cycles: {p.completed_cycles}", flush=True)

        engine = SequenceEngine(MultiSessionBackend(sessions, record=False), event_sink=events)
        future = engine.start(plan)
        try:
            result = future.result()
        except KeyboardInterrupt:
            engine.request_stop()
            result = future.result()
        print(f"Result: {result.phase}; cycles={result.completed_cycles}; elapsed={result.elapsed_s:.3f}s")
        for r in result.off_results:
            print(f"{names[r.instrument]}: OUTPUT OFF {'verified' if r.confirmed else 'NOT VERIFIED'} ({r.detail})")
        if result.error:
            print(result.error)
        return 0 if result.phase in (Phase.COMPLETED, Phase.STOPPED) and result.off_verified else 1
    finally:
        if future is not None and not future.done():
            engine.request_stop()
            future.result()
        if manager.close(10):
            raise RuntimeError("Demo session shutdown did not finish.")


if __name__ == "__main__":
    raise SystemExit(main())
