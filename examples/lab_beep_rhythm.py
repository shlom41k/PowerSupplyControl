"""Play a short original asymmetric march rhythm using SCPI SYST:BEEP.

Copy into PowerSupplyControl/examples. This is not a melody from an existing
work. It changes no output, voltage, current, waveform or stored configuration.
Close PowerSupplyControl and disconnect bench loads/control wiring first.
"""
import argparse
from pathlib import Path
import sys
from time import monotonic, sleep

# Original asymmetric rhythmic study. Values are onset intervals in eighth notes,
# not pitches or durations. The instrument's built-in sound is fixed.
INTERVALS = (1, 2, 1, 3, 2, 2, 1, 2, 3, 1, 1, 2, 2, 1, 4, 1, 2, 3)
VENDORS = {"agilent", "agilenttechnologies", "keysight", "keysighttechnologies",
           "hewlettpackard", "hp"}
PSU_MODELS = {"E3633A", "E3634A", *(f"E364{i}A" for i in range(10))}


def plan(beat_ms, minimum_ms, repeats):
    offsets = [0.0]
    for _ in range(repeats):
        for units in INTERVALS:
            offsets.append(offsets[-1] + max(beat_ms * units, minimum_ms) / 1000)
    return offsets


def play(transport, offsets, minimum_ms):
    start = monotonic()
    latest = start - minimum_ms / 1000
    for n, offset in enumerate(offsets, 1):
        # Respect both the intended timeline and a minimum gap after the last
        # successful write. Never bunch commands together to catch up.
        due = max(start + offset, latest + minimum_ms / 1000)
        delay = due - monotonic()
        if delay > 0:
            sleep(delay)
        transport.write("SYST:BEEP")
        latest = monotonic()
        print(f"{n:02d}/{len(offsets):02d}  BEEP  {latest-start:6.3f} s", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", nargs="?", help="Instrument COM port, e.g. COM25")
    parser.add_argument("--psu", action="store_true", help="Use Agilent E363x/E364x serial profile")
    parser.add_argument("--dsrdtr", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--baud", type=int)
    parser.add_argument("--beat-ms", type=int, default=340, help="Base onset interval (default 340 ms)")
    parser.add_argument("--min-gap-ms", type=int, default=300, help="Minimum gap between writes")
    parser.add_argument("--scpi-delay-ms", type=int, default=100)
    parser.add_argument("--repeat", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--dry-run", action="store_true", help="Print timing, never open a port")
    args = parser.parse_args(argv)
    if not 100 <= args.beat_ms <= 2000 or not 100 <= args.min_gap_ms <= 2000:
        parser.error("Beat and minimum gap must be 100–2000 ms.")
    if not 0 <= args.scpi_delay_ms <= 1000:
        parser.error("SCPI delay must be 0–1000 ms.")
    offsets = plan(args.beat_ms, max(args.min_gap_ms, args.scpi_delay_ms), args.repeat)
    if args.dry_run:
        print(f"Original rhythm: {len(offsets)} beeps; nominal {offsets[-1]:.2f} s")
        for n, t in enumerate(offsets, 1):
            print(f"{n:02d}: {t:6.3f} s")
        return 0
    if not args.port:
        parser.error("Specify a COM port or --dry-run.")

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from power_supply_control.transport.serial_transport import (
        SerialSettings, GeneratorSerialSettings, SerialTransport)
    from power_supply_control.identity import DeviceIdentity

    dtr = (not args.psu) if args.dsrdtr is None else args.dsrdtr
    if args.psu:
        settings = SerialSettings(args.port, baudrate=args.baud or 9600, dsrdtr=dtr,
                                  port_settle_ms=800, remote_settle_ms=500,
                                  scpi_delay_ms=args.scpi_delay_ms)
    else:
        settings = GeneratorSerialSettings(args.port, baudrate=args.baud or 115200,
                                           handshake="DTR/DSR" if dtr else "None",
                                           port_settle_ms=800,
                                           scpi_delay_ms=args.scpi_delay_ms)
    print(f"{args.port}: {'PSU 8N2' if args.psu else '33250A 8N1'}, {settings.baudrate} baud, DTR/DSR={dtr}")
    print("Close the main application. Disconnect loads and external control wiring.")
    print("Physically verify OUTPUT OFF on the intended instrument.")
    if input("Type YES to run the original beep rhythm: ").strip().upper() != "YES":
        return 0

    transport = SerialTransport(settings)
    identified = False
    result = 0
    try:
        transport.connect()
        if args.psu:
            transport.write("SYST:REM")
        identity = DeviceIdentity.parse(transport.query("*IDN?"))
        vendor = "".join(c for c in identity.manufacturer.casefold() if c.isalnum())
        expected = PSU_MODELS if args.psu else {"33250A"}
        if vendor not in VENDORS or identity.model not in expected:
            raise RuntimeError(f"Unexpected instrument: {identity.manufacturer} {identity.model}")
        identified = True
        print(f"Identified: {identity.manufacturer} {identity.model}")
        if transport.query("OUTP?").strip() not in {"0", "+0", "OFF"}:
            raise RuntimeError("OUTPUT OFF not confirmed. No beeps sent.")
        print("Playing the original rhythm...")
        play(transport, offsets, max(args.min_gap_ms, args.scpi_delay_ms))
        print("Finished. Timing shown is write completion, not measured sound.")
    except KeyboardInterrupt:
        print("\nStopped.")
        result = 130
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        result = 1
    finally:
        try:
            if identified and transport.is_connected:
                transport.write("SYST:LOC")
                print("LOCAL requested.")
        except Exception as exc:
            print(f"LOCAL failed: {exc}", file=sys.stderr)
            result = 1
        finally:
            transport.close()
        print("Verify physical output and LOCAL at the front panel.")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
