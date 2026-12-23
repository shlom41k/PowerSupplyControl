"""Raw RS-232 identification probe for Agilent E363xA / E364xA.

Run with the main application closed, only on a known instrument port.
Physically verify OUTPUT OFF and disconnect all loads and external sources.
No output, range, setpoint, protection, or memory commands are sent.
"""
from __future__ import annotations

import argparse
import math
import sys
from time import monotonic, sleep


def modem_status(ser, label):
    fields = []
    for name in ("dtr", "rts", "dsr", "cts", "cd", "ri"):
        try:
            fields.append(f"{name.upper()}={int(bool(getattr(ser, name)))}")
        except Exception as exc:
            fields.append(f"{name.upper()}=N/A ({exc})")
    print(f"{label}: " + " ".join(fields), flush=True)


def send(ser, command, eol):
    if command not in ("SYST:REM", "*IDN?", "SYST:LOC"):
        raise ValueError("Command is not allowed in this probe.")
    payload = command.encode("ascii") + eol
    start = monotonic()
    count = ser.write(payload)
    print(f"TX {payload!r}: {count}/{len(payload)} bytes accepted by driver "
          f"({(monotonic() - start)*1000:.1f} ms)", flush=True)
    if count != len(payload):
        raise RuntimeError("Incomplete write")


def capture(ser, timeout):
    start = monotonic()
    received = bytearray()
    first_byte_ms = None
    deadline = start + timeout
    while monotonic() < deadline and len(received) < 4096:
        chunk = ser.read(1)
        if chunk:
            if first_byte_ms is None:
                first_byte_ms = (monotonic() - start) * 1000
            received.extend(chunk)
    print(f"RX: {len(received)} bytes", flush=True)
    print(f"RAW: {bytes(received)!r}", flush=True)
    print(f"HEX: {received.hex(' ')}", flush=True)
    print("First byte: " + ("none" if first_byte_ms is None
                             else f"{first_byte_ms:.1f} ms"), flush=True)
    print(f"Contains LF: {10 in received}; contains CR: {13 in received}", flush=True)
    return bytes(received)


def known_idn(raw):
    for line in raw.splitlines():
        parts = line.decode("ascii", errors="replace").strip().split(",")
        if len(parts) >= 4 and parts[1].strip().upper() in {
            "E3632A", "E3633A", "E3634A", "E3640A", "E3641A", "E3642A",
            "E3643A", "E3644A", "E3645A", "E3648A",
        }:
            return line.decode("ascii", errors="replace").strip()
    return None


def probe(args, factory):
    eol = b"\n" if args.eol == "lf" else b"\r\n"
    ser = factory(port=None, baudrate=args.baud, bytesize=int(args.framing[0]),
                  parity=args.framing[1], stopbits=2, timeout=0.05,
                  write_timeout=args.timeout, dsrdtr=args.dsrdtr,
                  rtscts=False, xonxoff=False)
    ser.port = args.port
    # pySerial's usual initial levels; dsrdtr=True may make the driver
    # control DTR automatically instead of holding the requested level.
    ser.dtr = True
    ser.rts = True
    remote_attempted = False
    identity = None
    success = False
    try:
        ser.open()
        print(f"OPEN OK: {args.port}, {args.baud} {args.framing}, "
              f"DSR/DTR flow={args.dsrdtr}, EOL={args.eol.upper()}", flush=True)
        ser.reset_input_buffer()
        if args.settle_ms:
            sleep(args.settle_ms / 1000)
        modem_status(ser, "Before SYST:REM")
        remote_attempted = True
        send(ser, "SYST:REM", eol)
        if args.remote_delay_ms:
            sleep(args.remote_delay_ms / 1000)
        send(ser, "*IDN?", eol)
        data = capture(ser, args.timeout)
        modem_status(ser, "After *IDN?")
        identity = known_idn(data)
        if identity:
            print(f"IDN: {identity}", flush=True)
            success = True
        else:
            print("No recognizable instrument IDN. Check cable and physical REM status.", flush=True)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", flush=True)
    finally:
        if ser.is_open:
            if identity:
                try:
                    send(ser, "SYST:LOC", eol)
                    sleep(0.15)
                    print("LOCAL requested; verify it at the front panel.", flush=True)
                except Exception as exc:
                    success = False
                    print(f"LOCAL request failed: {exc}", flush=True)
            elif remote_attempted:
                print("No further commands; if REM is lit, return to LOCAL at panel.", flush=True)
            ser.close()
            print("PORT CLOSED", flush=True)
    return 0 if success else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="Confirmed instrument COM port, e.g. COM8")
    parser.add_argument("--baud", type=int, default=9600,
                        choices=(300, 600, 1200, 2400, 4800, 9600))
    parser.add_argument("--framing", choices=("8N2", "7E2", "7O2"), default="8N2")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--dsrdtr", action="store_true")
    parser.add_argument("--settle-ms", type=int, default=0, choices=range(0, 1001),
                        metavar="0..1000", help="Delay after opening the port")
    parser.add_argument("--remote-delay-ms", type=int, default=0, choices=range(0, 1001),
                        metavar="0..1000", help="Delay after SYST:REM")
    parser.add_argument("--eol", choices=("lf", "crlf"), default="lf")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 15:
        parser.error("Timeout must be in (0, 15] seconds.")
    from serial import Serial
    print("Close PowerSupplyControl; disconnect loads and external sources; "
          "physically verify OUTPUT OFF.")
    if input(f"Confirm {args.port} is connected to the intended instrument. Type YES: ").strip().upper() != "YES":
        print("Cancelled.")
        return 2
    return probe(args, Serial)


if __name__ == "__main__":
    sys.exit(main())
