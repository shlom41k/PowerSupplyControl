"""Stage 3.3: bench check of the real dev.7 33250A driver, read-only.

Copy to examples/ in PowerSupplyControl 1.6.0-dev.7.
No setting changes, recall/reset, output enable, retry or error clearing.
Only SCPI queries and SYST:LOC on clean-up (if still connected).
"""
import argparse
from datetime import datetime
from pathlib import Path
from time import perf_counter, sleep
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError, relevant_fields,
)
from power_supply_control.transport.serial_transport import (
    GeneratorSerialSettings, SerialTransport,
)


class Trace:
    def __init__(self, path):
        self.path = Path(path)
        self.start = perf_counter()
        self.file = self.path.open("x", encoding="utf-8")

    def __call__(self, msg):
        line = f"{perf_counter() - self.start:9.3f} s | {msg}"
        print(line, flush=True)
        print(line, file=self.file, flush=True)

    def close(self):
        self.file.close()


class ReadOnlyTraceTransport(SerialTransport):
    """Extra write guard for this particular diagnostic, with per-query trace."""
    def __init__(self, settings, trace, **kwargs):
        super().__init__(settings, **kwargs)
        self.trace = trace
        self.successful_queries = 0

    def connect(self):
        self.trace(f"OPEN {self.settings}")
        super().connect()
        self.trace("OPEN OK")

    def query(self, command):
        if "?" not in command:
            raise ValueError("Only queries permitted")
        start = perf_counter()
        self.trace(f"> {command}")
        try:
            reply = super().query(command)
        except Exception as exc:
            self.trace(f"  FAIL {type(exc).__name__}: {exc}")
            raise
        self.successful_queries += 1
        self.trace(f"  {reply!r} ({(perf_counter() - start)*1000:.1f} ms incl. pacing)")
        return reply

    def write(self, command):
        if command != "SYST:LOC":
            raise ValueError(f"Read-only diagnostic blocked write: {command!r}")
        self.trace(f"> {command}")
        super().write(command)
        self.trace("  LOCAL requested; verify at the front panel.")

    def close(self):
        was_open = self.is_connected
        super().close()
        if was_open:
            self.trace("PORT CLOSED")


def describe(state, trace):
    s = state.settings
    trace(f"OUTPUT = {'ON' if state.output_enabled else 'OFF'}")
    trace("DECODED ACTIVE SETTINGS (not measurements):")
    for key in sorted(relevant_fields(s)):
        value = getattr(s, key)
        trace(f"  {key}: {getattr(value, 'value', value)}")
    if s.signal_mode.value == "Continuous":
        if s.period_s is not None:
            trace(f"  period_s (calculated): {s.period_s:g}")
        trace(f"  high_v / low_v (calculated): {s.high_v:g} / {s.low_v:g}")
    trace(f"  effective_sync_enabled: {s.effective_sync_enabled}")


def run(args, trace, *, serial_factory=None):
    settings = GeneratorSerialSettings(
        port=args.port, baudrate=args.baud,
        bytesize=int(args.framing[0]), parity=args.framing[1],
        handshake=args.handshake,
        timeout=args.timeout, write_timeout=args.timeout,
        port_settle_ms=args.settle_ms,
        scpi_delay_ms=args.scpi_delay_ms,
        polling_delay_ms=args.poll_ms,
    )
    transport = ReadOnlyTraceTransport(settings, trace, serial_factory=serial_factory)
    driver = Agilent33250ADriver(transport, allow_control=False)
    previous = None
    success = False
    clean = False
    try:
        identity = driver.connect()
        trace(f"IDENTIFIED: {identity}")
        for i in range(args.samples):
            before = transport.successful_queries
            start = perf_counter()
            state = driver.get()
            elapsed = (perf_counter() - start) * 1000
            trace(f"=== SAMPLE {i+1}/{args.samples}: {elapsed:.1f} ms; "
                  f"{transport.successful_queries - before} queries ===")
            describe(state, trace)
            if state.output_enabled:
                raise GeneratorControlError("OUTPUT ON reported. Stop and check the front panel.")
            if previous is not None:
                old = previous.settings
                new = state.settings
                changed = sorted(key for key in relevant_fields(old) | relevant_fields(new)
                                 if getattr(old, key) != getattr(new, key))
                trace(f"Compared to previous snapshot: {changed or 'unchanged'}")
            previous = state
            if i+1 < args.samples:
                sleep(settings.polling_delay_ms/1000)
        trace("Checking operation-complete query (no output commands sent).")
        if transport.query("*OPC?").strip() != "1":
            raise GeneratorControlError("Unexpected *OPC? response.")
        if args.read_error:
            error = driver.read_error()
            trace(f"Instrument error: {error.code} {error.message!r} (one queue entry read)")
            if error.code:
                raise GeneratorControlError("Instrument reported an error; investigate before any control.")
        success = True
    finally:
        # Never reconnect or try to send more data after a transport failure.
        try:
            if driver.identity is not None and transport.is_connected:
                driver.close()
                clean = True
            else:
                transport.close()
        except Exception as exc:
            trace(f"CLEAN-UP FAILED: {type(exc).__name__}: {exc}")
        trace("Physically verify OUTPUT OFF and LOCAL.")
    if not success or not clean:
        raise GeneratorControlError("Read-only diagnostic did not complete cleanly.")
    trace(f"PASS: {args.samples} fully decoded snapshots; "
          f"{transport.successful_queries} successful queries total.")
    return previous


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--framing", choices=("8N1", "7E1", "7O1"), default="8N1")
    parser.add_argument("--handshake", choices=GeneratorSerialSettings.HANDSHAKES, default="DTR/DSR")
    parser.add_argument("--timeout", type=float, default=3)
    parser.add_argument("--settle-ms", type=int, default=800)
    parser.add_argument("--scpi-delay-ms", type=int, default=100)
    parser.add_argument("--poll-ms", type=int, default=500)
    parser.add_argument("--samples", type=int, choices=range(1, 21), default=5)
    parser.add_argument("--read-error", action="store_true",
                        help="Also read and consume one entry from the instrument error queue.")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    print("Close PowerSupplyControl and any other serial application.")
    print("Disconnect output load and external control/trigger wiring; verify OUTPUT OFF.")
    print("Confirm the port is connected to Agilent 33250A.")
    print("No configuration/output changes. SYST:LOC requested on clean-up.")
    if args.read_error:
        print("One error queue entry will be consumed after the snapshots.")
    if input("Type YES to proceed: ").strip().upper() != "YES":
        print("Cancelled. No serial port opened.")
        return 0
    path = Path.cwd() / f"agilent_33250a_driver_check_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    trace = Trace(path)
    try:
        run(args, trace)
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        trace(f"STOPPED: {type(exc).__name__}: {exc}")
        return 1
    finally:
        trace(f"Trace saved to: {path}")
        trace.close()


if __name__ == "__main__":
    raise SystemExit(main())
