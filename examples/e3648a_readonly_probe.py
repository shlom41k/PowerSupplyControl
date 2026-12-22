"""E3648A RS-232 bench probe for PowerSupplyControl 1.2.

Place in the existing project's examples/ directory. Disconnect the
application, disconnect all loads and physically verify both outputs OFF.

Only read queries, remote/local mode and channel selection are used.
No output, setpoint, protection, recall, reset or event-clearing commands.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from time import perf_counter
import sys

# Reuse the serial transport of the known-working 1.1.0 release.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.identity import DeviceIdentity
from power_supply_control.transport.serial_transport import (
    SerialSettings, SerialTransport,
)

CHANNEL_QUERIES = (
    "VOLT:RANG?", "VOLT?", "CURR?", "VOLT? MAX", "CURR? MAX",
    "VOLT:PROT:STAT?", "VOLT:PROT?", "VOLT:PROT? MIN",
    "VOLT:PROT? MAX", "VOLT:PROT:TRIP?", "MEAS:VOLT?", "MEAS:CURR?",
)

QUERY_ALLOWLIST = frozenset((
    "*IDN?", "OUTP?", "INST:NSEL?", "OUTP:TRAC?",
    "INST:COUP:TRIG?", "STAT:QUES:INST:ISUM1:COND?",
    "STAT:QUES:INST:ISUM2:COND?", *CHANNEL_QUERIES,
))
WRITE_ALLOWLIST = frozenset((
    "SYST:REM", "SYST:LOC", "INST:NSEL 1", "INST:NSEL 2",
))


def probe(transport):
    def write(command):
        if command not in WRITE_ALLOWLIST:
            raise ValueError("Command is not allowed in this probe")
        print(f"> {command}", flush=True)
        transport.write(command)

    def query(command):
        if command not in QUERY_ALLOWLIST:
            raise ValueError("Query is not allowed in this probe")
        started = perf_counter()
        reply = transport.query(command).strip()
        ms = (perf_counter() - started) * 1000
        print(f"{command:30s} -> {reply!r} ({ms:.1f} ms)", flush=True)
        return reply

    def require_off():
        reply = query("OUTP?")
        if reply not in ("0", "+0", "OFF"):
            raise RuntimeError("Output OFF not confirmed; probe stopped.")

    original = None
    attempted_selection = False
    remote_requested = False
    cleanup_errors = []
    transport.connect()
    try:
        remote_requested = True
        write("SYST:REM")
        device = DeviceIdentity.parse(query("*IDN?"))
        if device.model != "E3648A":
            raise RuntimeError(f"Expected E3648A, got {device.model}")
        require_off()
        original = int(query("INST:NSEL?"))
        if original not in (1, 2):
            raise RuntimeError("Invalid selected output")
        print("\n--- Instrument-wide settings ---", flush=True)
        query("OUTP:TRAC?")
        query("INST:COUP:TRIG?")
        for channel in (1, 2):
            print(f"\n--- OUTP{channel} ---", flush=True)
            require_off()
            attempted_selection = True
            write(f"INST:NSEL {channel}")
            if int(query("INST:NSEL?")) != channel:
                raise RuntimeError("Channel selection not verified")
            for command in CHANNEL_QUERIES:
                query(command)
            query(f"STAT:QUES:INST:ISUM{channel}:COND?")
        require_off()
    finally:
        # Transport 1.1.0 closes on timeout/framing errors. Do not reopen a
        # failed connection or send commands into an uncertain response stream.
        if attempted_selection and original is not None:
            if transport.is_connected:
                try:
                    write(f"INST:NSEL {original}")
                    if int(query("INST:NSEL?")) != original:
                        raise RuntimeError("Channel restoration not verified")
                    print("Original channel restored.", flush=True)
                except Exception as exc:
                    cleanup_errors.append(f"Channel restoration failed: {exc}")
            else:
                cleanup_errors.append("Connection lost; check selected channel on front panel.")
        if remote_requested:
            if transport.is_connected:
                try:
                    write("SYST:LOC")
                    print("Return to LOCAL requested.", flush=True)
                except Exception as exc:
                    cleanup_errors.append(f"LOCAL command failed: {exc}")
            else:
                cleanup_errors.append("Connection lost; return to LOCAL on front panel.")
        try:
            transport.close()
        except Exception as exc:
            cleanup_errors.append(f"Close failed: {exc}")
        for error in cleanup_errors:
            print(f"WARNING: {error}", file=sys.stderr, flush=True)
        if cleanup_errors and sys.exc_info()[0] is None:
            raise RuntimeError("Probe finished with cleanup warnings.")
    print("\nProbe complete.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="RS-232 port, e.g. COM35")
    parser.add_argument("--baud", type=int, default=9600,
                        choices=(300, 600, 1200, 2400, 4800, 9600))
    parser.add_argument("--framing", choices=("8N2", "7E2", "7O2"), default="8N2")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--dsrdtr", action="store_true")
    args = parser.parse_args()
    print("Disconnect main application and loads; physically verify both outputs OFF.")
    if input("Type YES to proceed: ").strip().upper() != "YES":
        parser.exit(0, "Cancelled. No instrument commands were sent.\n")
    try:
        settings = SerialSettings(
            port=args.port, baudrate=args.baud, bytesize=int(args.framing[0]),
            parity=args.framing[1], stopbits=2, timeout=args.timeout,
            write_timeout=args.timeout, dsrdtr=args.dsrdtr,
        )
        print(f"{settings.port}: {settings.baudrate} {args.framing}, DTR/DSR={settings.dsrdtr}")
        probe(SerialTransport(settings))
    except (Exception, KeyboardInterrupt) as exc:
        parser.exit(1, f"Probe stopped: {type(exc).__name__}: {exc}\n")


if __name__ == "__main__":
    main()
