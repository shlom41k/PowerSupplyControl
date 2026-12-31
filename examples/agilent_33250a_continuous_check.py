"""33250A Stage 3.4: verify Continuous control using the dev.7 driver.

Place in PowerSupplyControl/examples. Disconnect all loads, external
sources and Sync/Trigger/Modulation wiring. Verify the main output OFF.
Configuration writes require WRITE; the optional main-output test also
requires --enable-test and a separate ENABLE confirmation.
No memory writes, reset, recall or automatic restoration.
"""
import argparse
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import perf_counter, sleep
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError, compile_settings,
    relevant_fields,
)
from power_supply_control.generator import GeneratorSettings, Termination, Waveform
from power_supply_control.transport.serial_transport import (
    GeneratorSerialSettings, SerialTransport,
)


# Fixed, low-voltage test configurations; no output enable during Set tests.
BASE = GeneratorSettings(waveform=Waveform.SINE, frequency_hz=1000,
                         amplitude_vpp=0.5, offset_v=0,
                         termination=Termination.HIGH_Z, sync_enabled=False)
CASES = (
    ("SINE: 2 kHz / 0.2 Vpp / +0.1 V / 50 ohm",
     replace(BASE, frequency_hz=2000, amplitude_vpp=0.2, offset_v=0.1,
             termination=Termination.OHM50, sync_enabled=True)),
    ("SINE: 1 kHz / 0.5 Vpp / 0 V / High Z", BASE),
    ("SQUARE: 1 kHz / 40% / inverted / Sync ON",
     replace(BASE, waveform=Waveform.SQUARE, duty_percent=40,
             inverted=True, sync_enabled=True)),
    ("RAMP: 2 kHz / 30% symmetry",
     replace(BASE, waveform=Waveform.RAMP, frequency_hz=2000, symmetry_percent=30)),
    ("PULSE: 1 kHz / 200 us width / 50 ns edge",
     replace(BASE, waveform=Waveform.PULSE, pulse_width_s=200e-6,
             edge_time_s=50e-9)),
    ("NOISE: 0.5 Vpp / -0.1 V offset",
     replace(BASE, waveform=Waveform.NOISE, offset_v=-0.1)),
    ("DC: +0.2 V",
     replace(BASE, waveform=Waveform.DC, offset_v=0.2)),
)
ENABLE_CONFIG = BASE


class Trace:
    def __init__(self, path):
        self.path = Path(path)
        self.start = perf_counter()
        self.file = self.path.open("x", encoding="utf-8")

    def __call__(self, msg):
        line = f"{perf_counter()-self.start:9.3f} s | {msg}"
        print(line, flush=True)
        print(line, file=self.file, flush=True)

    def close(self):
        self.file.close()


class BenchTransport(SerialTransport):
    """Trace the real transport, restricting writes to these bench cases."""
    def __init__(self, settings, trace, **kwargs):
        super().__init__(settings, **kwargs)
        self.trace = trace
        self.allowed_configuration = set()
        self.enable_authorized = False
        self.query_count = 0
        self.write_count = 0

    def connect(self):
        self.trace(f"OPEN {self.settings}")
        super().connect()
        self.trace("OPEN OK")

    def query(self, command):
        start = perf_counter()
        self.trace(f"> {command}")
        try:
            reply = super().query(command)
        except Exception as exc:
            self.trace(f"  FAIL {type(exc).__name__}: {exc}")
            raise
        self.query_count += 1
        self.trace(f"  {reply!r} ({(perf_counter()-start)*1000:.1f} ms incl. pacing)")
        return reply

    def write(self, command):
        if command == "OUTP ON":
            if not self.enable_authorized:
                raise GeneratorControlError("Output enable not authorized.")
            self.enable_authorized = False  # consume permission even on failure
        elif command not in ("SYST:LOC", "OUTP OFF") and command not in self.allowed_configuration:
            raise GeneratorControlError(f"Bench write not authorized: {command!r}")
        start = perf_counter()
        self.trace(f"> {command}")
        try:
            super().write(command)
        except Exception as exc:
            self.trace(f"  FAIL {type(exc).__name__}: {exc}")
            raise
        self.write_count += 1
        self.trace(f"  WRITE OK ({(perf_counter()-start)*1000:.1f} ms incl. pacing)")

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
    if s.period_s is not None:
        trace(f"  period_s (calculated): {s.period_s:g}")
    trace(f"  high_v / low_v (calculated): {s.high_v:g} / {s.low_v:g}")


def check_off_snapshot(state):
    if state.output_enabled:
        raise GeneratorControlError("Output is ON; stop and check the front panel.")


def apply_case(driver, transport, settings, label, trace):
    trace(f"=== {label} ===")
    transport.allowed_configuration = set(compile_settings(settings))
    start = perf_counter()
    q, w = transport.query_count, transport.write_count
    try:
        state = driver.apply(settings)
    finally:
        transport.allowed_configuration.clear()
    check_off_snapshot(state)
    trace(f"VERIFIED: {(perf_counter()-start)*1000:.1f} ms; "
          f"{transport.query_count-q} queries; {transport.write_count-w} writes")
    describe(state, trace)
    return state


def run(args, trace, *, confirm=input, serial_factory=None, dwell=sleep):
    serial_settings = GeneratorSerialSettings(
        port=args.port, baudrate=args.baud, bytesize=int(args.framing[0]),
        parity=args.framing[1], handshake=args.handshake,
        timeout=args.timeout, write_timeout=args.timeout,
        port_settle_ms=args.settle_ms, scpi_delay_ms=args.scpi_delay_ms,
    )
    # Validate all fixed cases before opening the port.
    cases = tuple((label, s.validate()) for label, s in CASES
                  if args.only is None or s.waveform.value.lower() == args.only)
    if not cases:
        raise ValueError("No cases selected.")
    ENABLE_CONFIG.validate()
    transport = BenchTransport(serial_settings, trace, serial_factory=serial_factory)
    driver = Agilent33250ADriver(transport, allow_control=True)
    completed = 0
    success = False
    clean = False
    output_may_be_on = False
    off_attempted = False
    try:
        trace(f"IDENTIFIED: {driver.connect()}")
        trace("=== INITIAL ===")
        initial = driver.get()
        describe(initial, trace)
        check_off_snapshot(initial)
        if confirm("Type WRITE to change settings with ALL connectors unloaded: ").strip().upper() != "WRITE":
            trace("CANCELLED: No settings changed.")
            return False
        for label, settings in cases:
            apply_case(driver, transport, settings, label, trace)
            completed += 1
        if args.enable_test:
            apply_case(driver, transport, ENABLE_CONFIG, "ENABLE TEST: 1 kHz / 0.5 Vpp / High Z", trace)
            if confirm("Main output will turn ON briefly. Still unloaded? Type ENABLE: ").strip().upper() != "ENABLE":
                trace("ENABLE skipped by user.")
                return False
            transport.enable_authorized = True
            output_may_be_on = True
            trace("=== OUTPUT ON ===")
            driver.set_output(True)
            trace("OUTPUT ON confirmed by instrument status (not analog measurement).")
            dwell(2)
            trace("=== OUTPUT OFF ===")
            off_attempted = True
            driver.set_output(False)
            output_may_be_on = False
            trace("OUTPUT OFF confirmed by instrument status.")
        trace("=== FINAL ===")
        check_off_snapshot(driver.get())
        error = driver.read_error()
        trace(f"Instrument error: {error.code}, {error.message!r} (one entry read)")
        if error.code:
            raise GeneratorControlError("Unexpected instrument error.")
        success = True
    finally:
        transport.enable_authorized = False
        transport.allowed_configuration.clear()
        # If interrupted while ON, make one OFF attempt only on a live port.
        # After a failed ON the driver already handles OFF (control_blocked);
        # after ambiguous OFF do not retry it; never reconnect automatically.
        if (output_may_be_on and not off_attempted and
                not driver.control_blocked and transport.is_connected):
            try:
                trace("Cleanup: attempting OUTPUT OFF once.")
                driver.set_output(False)
                trace("Cleanup OUTPUT OFF confirmed.")
            except (Exception, KeyboardInterrupt) as exc:
                trace(f"Cleanup OUTPUT OFF NOT confirmed: {exc}")
        try:
            if driver.identity is not None and transport.is_connected:
                driver.close()
                clean = True
                trace("LOCAL requested; verify at the front panel.")
            else:
                transport.close()
        except (Exception, KeyboardInterrupt) as exc:
            trace(f"CLEAN-UP FAILED: {type(exc).__name__}: {exc}")
        trace("Physically verify OUTPUT OFF and LOCAL. Working settings remain changed; no automatic restoration.")
    if not success or not clean:
        raise GeneratorControlError("Diagnostic did not complete cleanly.")
    trace(f"PASS: {completed}/{len(cases)} Continuous Set/Get cases; "
          f"output test {'verified' if args.enable_test else 'not requested'}; "
          f"{transport.query_count} queries; {transport.write_count} writes.")
    return True


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--framing", choices=("8N1", "7E1", "7O1"), default="8N1")
    parser.add_argument("--handshake", choices=GeneratorSerialSettings.HANDSHAKES, default="DTR/DSR")
    parser.add_argument("--timeout", type=float, default=3)
    parser.add_argument("--settle-ms", type=int, default=800)
    parser.add_argument("--scpi-delay-ms", type=int, default=100)
    parser.add_argument("--only", choices=tuple(w.value.lower() for w in Waveform))
    parser.add_argument("--enable-test", action="store_true",
                        help="After successful Set/Get tests, offer separate brief output enable.")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    print("Close PowerSupplyControl and all other serial applications.")
    print("Disconnect loads, external power sources and all Sync/Trigger/Modulation wiring.")
    print("Verify OUTPUT OFF physically. Confirm COM port connects to Agilent 33250A.")
    print("This test changes working configuration; no memory slots are changed.")
    if args.enable_test:
        print("Optional output ON will require a separate ENABLE confirmation.")
    if input("Type YES to identify the generator: ").strip().upper() != "YES":
        print("Cancelled; port not opened.")
        return 0
    path = Path.cwd() / f"agilent_33250a_continuous_check_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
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
