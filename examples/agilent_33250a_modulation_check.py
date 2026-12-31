"""Agilent 33250A Stage 3.7: AM/FM/FSK bench test (dev.7).

Place in examples/ next to agilent_33250a_continuous_check.py.
Configuration is always written with main OUTPUT OFF. Optional output
checks use ONLY internal modulation and need separate authorization.
Disconnect all loads and external Sync/Trigger/Modulation wiring.
No memory slots, recalls or resets are used.
"""
import argparse
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import sleep, perf_counter
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError, compile_settings, relevant_fields,
)
from power_supply_control.generator import (
    SignalMode, Waveform, ModulationType, ModulationSource, ModulationShape,
)
from power_supply_control.transport.serial_transport import GeneratorSerialSettings
from agilent_33250a_continuous_check import (
    BASE, Trace, BenchTransport, describe, apply_case, check_off_snapshot,
)

MOD = replace(BASE, signal_mode=SignalMode.MODULATION, frequency_hz=10000)
AM = replace(MOD, modulation_type=ModulationType.AM,
             am_shape=ModulationShape.SINE, am_frequency_hz=100,
             am_depth_percent=80, sync_enabled=True)
FM = replace(MOD, modulation_type=ModulationType.FM,
             fm_shape=ModulationShape.NEGATIVE_RAMP, fm_frequency_hz=200,
             fm_deviation_hz=500, sync_enabled=True)
FSK = replace(MOD, modulation_type=ModulationType.FSK,
              fsk_hop_hz=20000, fsk_rate_hz=100, sync_enabled=True)

CASES = (
    ("am", "AM / Internal / Sine carrier / sine modulation 100 Hz / depth 80%", AM),
    ("am", "AM / Internal / Square carrier / square modulation 200 Hz / depth 100%",
     replace(AM, waveform=Waveform.SQUARE, duty_percent=40,
             am_shape=ModulationShape.SQUARE, am_frequency_hz=200, am_depth_percent=100)),
    ("am", "AM / Internal / Ramp carrier / ramp modulation 50 Hz / depth 120%",
     replace(AM, waveform=Waveform.RAMP, symmetry_percent=35,
             am_shape=ModulationShape.RAMP, am_frequency_hz=50, am_depth_percent=120)),
    ("am", "AM / External / depth 60% (configuration only)",
     replace(AM, am_source=ModulationSource.EXTERNAL, am_depth_percent=60, sync_enabled=False)),
    ("fm", "FM / Internal / Sine carrier / negative ramp modulation 200 Hz / deviation 500 Hz", FM),
    ("fm", "FM / Internal / Square carrier / triangle modulation 100 Hz / deviation 1 kHz",
     replace(FM, waveform=Waveform.SQUARE, duty_percent=40,
             fm_shape=ModulationShape.TRIANGLE, fm_frequency_hz=100, fm_deviation_hz=1000)),
    ("fm", "FM / Internal / Ramp carrier / noise modulation 50 Hz / deviation 250 Hz",
     replace(FM, waveform=Waveform.RAMP, symmetry_percent=35,
             fm_shape=ModulationShape.NOISE, fm_frequency_hz=50, fm_deviation_hz=250)),
    ("fm", "FM / External / deviation 250 Hz (configuration only)",
     replace(FM, fm_source=ModulationSource.EXTERNAL, fm_deviation_hz=250, sync_enabled=False)),
    ("fsk", "FSK / Internal / carrier 10 kHz / hop 20 kHz / rate 100 Hz", FSK),
    ("fsk", "FSK / External / Square carrier 10 kHz / hop 5 kHz (configuration only)",
     replace(FSK, waveform=Waveform.SQUARE, duty_percent=40,
             fsk_source=ModulationSource.EXTERNAL, fsk_hop_hz=5000, sync_enabled=False)),
)
ENABLE_CASES = (
    ("am", "AM INTERNAL OUTPUT", AM),
    ("fm", "FM INTERNAL OUTPUT", replace(FM, fm_shape=ModulationShape.SINE)),
    ("fsk", "FSK INTERNAL OUTPUT", FSK),
)


def describe_modulation(state, trace):
    s = state.settings
    if s.signal_mode != SignalMode.MODULATION:
        return describe(state, trace)
    trace(f"OUTPUT = {'ON' if state.output_enabled else 'OFF'}")
    trace("DECODED ACTIVE SETTINGS (not measurements):")
    for key in sorted(relevant_fields(s)):
        value = getattr(s, key)
        trace(f"  {key}: {getattr(value, 'value', value)}")
    if s.modulation_type == ModulationType.AM:
        trace(f"  worst-case high_v / low_v (calculated): {s.output_high_v:g} / {s.output_low_v:g}")
    elif s.modulation_type == ModulationType.FM:
        trace(f"  frequency bounds (calculated): {s.frequency_hz-s.fm_deviation_hz:g} / "
              f"{s.frequency_hz+s.fm_deviation_hz:g} Hz")
    else:
        trace(f"  carrier / hop: {s.frequency_hz:g} / {s.fsk_hop_hz:g} Hz")


def apply_modulation(driver, transport, settings, label, trace):
    trace(f"=== {label} ===")
    transport.allowed_configuration = set(compile_settings(settings))
    start = perf_counter()
    q, w = transport.query_count, transport.write_count
    try:
        observed = driver.apply(settings)
    finally:
        transport.allowed_configuration.clear()
    check_off_snapshot(observed)
    trace(f"VERIFIED: {(perf_counter()-start)*1000:.1f} ms; "
          f"{transport.query_count-q} queries; {transport.write_count-w} writes")
    describe_modulation(observed, trace)
    return observed


def run(args, trace, *, confirm=input, serial_factory=None, dwell=sleep):
    settings = GeneratorSerialSettings(
        port=args.port, baudrate=args.baud, bytesize=int(args.framing[0]),
        parity=args.framing[1], handshake=args.handshake,
        timeout=args.timeout, write_timeout=args.timeout,
        port_settle_ms=args.settle_ms, scpi_delay_ms=args.scpi_delay_ms,
    )
    cases = [(label, cfg.validate()) for key, label, cfg in CASES
             if args.only is None or key == args.only]
    output_cases = [(label, cfg.validate()) for key, label, cfg in ENABLE_CASES
                    if args.only is None or key == args.only]
    BASE.validate()
    transport = BenchTransport(settings, trace, serial_factory=serial_factory)
    driver = Agilent33250ADriver(transport, allow_control=True)
    completed = 0
    enabled_count = 0
    on_attempted = False
    on_confirmed = False
    off_attempted = False
    success = False
    clean = False
    try:
        trace(f"IDENTIFIED: {driver.connect()}")
        trace("=== INITIAL ===")
        initial = driver.get()
        describe_modulation(initial, trace)
        check_off_snapshot(initial)
        if confirm("Type WRITE to configure modulation with ALL connectors unloaded: ").strip().upper() != "WRITE":
            trace("CANCELLED: No settings changed.")
            return False

        for label, cfg in cases:
            apply_modulation(driver, transport, cfg, label, trace)
            completed += 1

        if args.enable_test:
            if confirm(f"Main output will be switched ON/OFF for {len(output_cases)} "
                       "internal modulation cases. ALL connectors unloaded? Type ENABLE: ").strip().upper() != "ENABLE":
                trace("Output tests skipped by user; proceeding to Continuous.")
            else:
                for label, cfg in output_cases:
                    # Each case begins and ends with verified OFF. No external
                    # modulation is enabled during this part of the diagnostic.
                    on_attempted = on_confirmed = off_attempted = False
                    apply_modulation(driver, transport, cfg, label, trace)
                    trace(f"=== {label}: OUTPUT ON ===")
                    transport.enable_authorized = True
                    on_attempted = True
                    driver.set_output(True)
                    on_confirmed = True
                    trace("OUTPUT ON confirmed by instrument status (not an analog measurement).")
                    dwell(1)
                    trace(f"=== {label}: OUTPUT OFF ===")
                    off_attempted = True
                    driver.set_output(False)
                    on_confirmed = on_attempted = False
                    trace("OUTPUT OFF confirmed by instrument status.")
                    enabled_count += 1

        apply_case(driver, transport, BASE, "RETURN TO CONTINUOUS: 1 kHz / 0.5 Vpp / OUTPUT OFF", trace)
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
        # On interruption or a subsequent failure after confirmed ON, attempt
        # OFF once on a live link; do not repeat ambiguous OFF or the driver's
        # own ON-failure cleanup. Never reconnect automatically.
        if (not off_attempted and transport.is_connected and
                (on_confirmed or (on_attempted and not driver.control_blocked))):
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
        trace("Physically verify OUTPUT OFF and LOCAL. No automatic restoration of initial settings.")
    if not success or not clean:
        raise GeneratorControlError("Diagnostic did not complete cleanly.")
    trace(f"PASS: {completed}/{len(cases)} Modulation Set/Get cases; Continuous transition verified; "
          f"{enabled_count}/{len(output_cases)} internal output tests verified at SCPI level "
          f"({'requested' if args.enable_test else 'not requested'}); "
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
    parser.add_argument("--only", choices=("am", "fm", "fsk"))
    parser.add_argument("--enable-test", action="store_true",
                        help="Offer separately authorized output ON/OFF tests for internal modulation only.")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    print("Close PowerSupplyControl and any other serial application.")
    print("Disconnect all loads, external power sources, and Sync/Trigger/Modulation wiring.")
    print("Verify OUTPUT OFF physically; confirm the port connects to Agilent 33250A.")
    print("Working settings will change, but no memory slots are modified.")
    if args.enable_test:
        print("Optional internal modulation output tests require separate ENABLE confirmation.")
    if input("Type YES to identify the generator: ").strip().upper() != "YES":
        print("Cancelled. No serial port opened.")
        return 0
    path = Path.cwd() / f"agilent_33250a_modulation_check_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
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
