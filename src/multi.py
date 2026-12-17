"""Stage 5 CLI: exercise persistent multi-device sessions without Qt."""
import argparse
from dataclasses import replace
from math import isfinite
import shlex
import sys
from time import monotonic, sleep

from power_supply_control.drivers.base import OutputRange
from power_supply_control.sessions import DeviceManager, SessionStatus, canonical_port
from power_supply_control.transport.serial_transport import SerialSettings


def snapshot_line(snapshot) -> str:
    model = snapshot.identity.model if snapshot.identity else "-"
    prefix = f"{snapshot.port:<8} {model:<8} {snapshot.status.value:<14}"
    if snapshot.progress is not None and snapshot.status == SessionStatus.CONNECTING:
        p = snapshot.progress
        return f"{prefix} {p.text} {p.percent}%"
    if not snapshot.state_is_current:
        details = snapshot.error or snapshot.operation or ""
        return f"{prefix} {details} | output/measurements not current"
    s = snapshot.state
    return (
        f"{prefix} #{snapshot.samples:<5} OUT={'ON' if s.output_enabled else 'OFF':<3} "
        f"{s.output_range.value:<4} SET={s.voltage_setpoint:.6g} V / {s.current_limit:.6g} A  "
        f"MEAS={s.measured_voltage:.6g} V / {s.measured_current:.6g} A  "
        f"{s.regulation_mode.value}  {s.measured_power:.6g} W "
        f"| UTC {s.timestamp_utc.strftime('%H:%M:%S.%f')[:-3]}"
        + (f" | faults={','.join(s.faults)}" if s.faults else "")
        + (f" | last command rejected: {snapshot.error}" if snapshot.error else "")
    )


def _status(manager: DeviceManager, *, memory: bool = False) -> None:
    for snapshot in manager.snapshots():
        print(snapshot_line(snapshot), flush=True)
        if memory and snapshot.status == SessionStatus.READY:
            for slot in snapshot.memory:
                name = slot.name or ("<unnamed>" if slot.name_supported else "<not supported>")
                print(f"    Slot {slot.number}: {name}; configuration UNKNOWN", flush=True)


_HELP = """Commands:
  status                        latest snapshots for all ports
  memory PORT                   cached memory names / slot numbers
  set PORT VOLTAGE CURRENT      set both values; only if output OFF
  range PORT LOW|HIGH           change range; only if output OFF
  off PORT                      explicitly disable selected output
  refresh PORT                  request a fresh state
  disconnect PORT               request LOCAL and close selected port
  connect PORT                  explicitly open a port using CLI serial settings
  help                          show commands
  quit                          LOCAL and close all sessions; leaves outputs unchanged
Commands affect one port only. Output ON and actual SAVE/RECALL are not exposed
in this initial multi-device CLI. Use only the already-tested single-device CLI
for those operations after disconnecting the relevant port here."""


def _interactive(manager: DeviceManager, settings: SerialSettings, display: bool) -> bool:
    """A blocking console shell, while all background workers keep polling."""
    print(_HELP)
    while True:
        try:
            words = shlex.split(input("PSC> "), posix=False)
        except EOFError:
            return True
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            continue
        if not words:
            continue
        cmd = words[0].lower()
        try:
            if cmd == "quit" and len(words) == 1:
                return True
            if cmd == "help" and len(words) == 1:
                print(_HELP)
                continue
            if cmd == "status" and len(words) == 1:
                _status(manager)
                continue
            if cmd == "connect" and len(words) == 2:
                session = manager.connect(replace(settings, port=words[1]), allow_remote=True,
                                          display=display)
                print(f"{session.settings.port}: connection scheduled.")
                continue
            if cmd == "disconnect" and len(words) == 2:
                manager.disconnect(words[1])
                print(f"{canonical_port(words[1])}: disconnection requested.")
                continue
            if len(words) < 2:
                raise ValueError("Unknown command or missing port; type help.")
            session = manager.get(words[1])
            if cmd == "memory" and len(words) == 2:
                snapshot = session.snapshot
                if snapshot.status != SessionStatus.READY:
                    raise ValueError("Device is not ready.")
                for slot in snapshot.memory:
                    name = slot.name or ("<unnamed>" if slot.name_supported else "<not supported>")
                    print(f"Slot {slot.number}: {name}; configuration UNKNOWN")
                continue
            if cmd == "set" and len(words) == 4:
                future = session.set_setpoints(voltage=float(words[2]), current=float(words[3]))
            elif cmd == "range" and len(words) == 3:
                future = session.set_range(OutputRange(words[2].upper()))
            elif cmd == "off" and len(words) == 2:
                future = session.set_output(False)
            elif cmd == "refresh" and len(words) == 2:
                future = session.refresh()
            else:
                raise ValueError("Unknown command or incorrect arguments; type help.")
            # Console waits, not workers for other ports. The API itself is asynchronous.
            future.result()
            print("Command completed and verified.")
            print(snapshot_line(session.snapshot))
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="PowerSupplyControl — simultaneous RS-232 sessions")
    parser.add_argument("--ports", nargs="+", required=True, help="Selected instrument ports, e.g. COM35 COM37")
    parser.add_argument("--remote", action="store_true", help="Authorize REMOTE/LOCAL changes on selected ports")
    parser.add_argument("--display", action="store_true", help="Show real READING/LOADING progress during initial acquisition")
    parser.add_argument("--interval", type=float, default=1.0, help="Per-device delay between completed operations and next poll (seconds)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--duration", type=float, default=30.0, help="Monitoring duration in seconds after scheduling connections (default 30)")
    mode.add_argument("--interactive", action="store_true", help="Interactive shell with independent background monitoring")
    parser.add_argument("--baudrate", type=int, default=9600)
    parser.add_argument("--parity", choices=("N", "E", "O"), default="N")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--dsrdtr", action="store_true")
    args = parser.parse_args(argv)
    if not args.remote:
        parser.error("--ports requires --remote.")
    if not isfinite(args.duration) or args.duration <= 0:
        parser.error("--duration must be finite and positive.")
    try:
        ports = [canonical_port(port) for port in args.ports]
        if len(set(ports)) != len(ports):
            raise ValueError("Choose distinct ports.")
        settings = SerialSettings(port=ports[0], baudrate=args.baudrate,
                                  parity=args.parity, bytesize=8 if args.parity == "N" else 7,
                                  timeout=args.timeout, write_timeout=args.timeout, dsrdtr=args.dsrdtr)
        manager = DeviceManager(poll_interval=args.interval)
    except ValueError as exc:
        parser.error(str(exc))

    exit_code = 0
    print("Persistent sessions. No automatic output changes or memory recalls.")
    print("Disconnect returns control to LOCAL on healthy links; output is NOT automatically disabled.")
    try:
        for port in ports:
            manager.connect(replace(settings, port=port), allow_remote=True, display=args.display)
        if args.interactive:
            _interactive(manager, settings, args.display)
        else:
            deadline = monotonic() + args.duration
            seen = {}
            while monotonic() < deadline:
                snapshots = manager.snapshots()
                for snapshot in snapshots:
                    line = snapshot_line(snapshot)
                    if seen.get(snapshot.port) != line:
                        print(line, flush=True)
                        seen[snapshot.port] = line
                if all(s.status in (SessionStatus.ERROR, SessionStatus.DISCONNECTED) for s in snapshots):
                    break
                sleep(0.15)
        if any(s.status != SessionStatus.READY and s.status != SessionStatus.DISCONNECTED
               for s in manager.snapshots()) and not args.interactive:
            exit_code = 1
    except KeyboardInterrupt:
        print("\nStopping sessions...")
        exit_code = 130
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        # Request stop on all ports first; wait for actual cleanup before exit.
        manager.request_close()
        print("Waiting for in-progress operations and closing ports...", flush=True)
        manager.close()
        _status(manager)
        if any(s.status == SessionStatus.ERROR for s in manager.snapshots()):
            if exit_code != 130:
                exit_code = 1
            print("Failed session(s): check physical output and LOCAL/REMOTE mode. "
                  "No automatic retry or setting rollback.", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
