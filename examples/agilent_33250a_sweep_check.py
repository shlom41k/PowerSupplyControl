"""Agilent 33250A Stage 3.6: Sweep bench test (dev.7).

Place in examples/ next to the Continuous and Burst diagnostic scripts.
All Set/Get cases run with OUTPUT OFF. One optional BUS sweep, main output
0.5 Vpp High Z, requires a separate ENABLE confirmation.
No saved configurations are modified; no external signal is supplied.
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
    SignalMode, SweepSpacing, TriggerSource, TriggerEdge, Waveform,
)
from power_supply_control.transport.serial_transport import GeneratorSerialSettings
from agilent_33250a_continuous_check import (
    BASE, Trace, apply_case, describe, check_off_snapshot,
)
from agilent_33250a_burst_check import BurstBenchTransport

SWEEP = replace(BASE, signal_mode=SignalMode.SWEEP, sweep_start_hz=100,
                sweep_stop_hz=2000, sweep_time_s=0.25)
BUS_TEST = replace(SWEEP, sweep_start_hz=3000, sweep_stop_hz=300,
                   sweep_time_s=0.5, trigger_source=TriggerSource.BUS)
CASES = (
    ("linear-up", "SINE / Linear up / 100 Hz -> 2 kHz / 250 ms / Internal",
     replace(SWEEP, sync_enabled=True, trigger_out=True, trigger_out_edge=TriggerEdge.RISING)),
    ("linear-down", "SINE / Linear down / 3 kHz -> 300 Hz / 500 ms / BUS",
     replace(BUS_TEST, trigger_out=True, trigger_out_edge=TriggerEdge.FALLING)),
    ("log-up", "SQUARE / Log up / 100 Hz -> 10 kHz / 500 ms / External falling / Marker 1 kHz",
     replace(SWEEP, waveform=Waveform.SQUARE, duty_percent=40,
             sweep_spacing=SweepSpacing.LOG, sweep_stop_hz=10000, sweep_time_s=0.5,
             sweep_marker_enabled=True, sweep_marker_hz=1000, sync_enabled=False,
             trigger_source=TriggerSource.EXTERNAL, trigger_edge=TriggerEdge.FALLING)),
    ("log-down", "RAMP / Log down / 10 kHz -> 100 Hz / 750 ms / Internal / Marker 1 kHz",
     replace(SWEEP, waveform=Waveform.RAMP, symmetry_percent=35,
             sweep_spacing=SweepSpacing.LOG, sweep_start_hz=10000,
             sweep_stop_hz=100, sweep_time_s=0.75,
             sweep_marker_enabled=True, sweep_marker_hz=1000, sync_enabled=True)),
    ("marker-off", "RAMP / Linear down / 10 kHz -> 100 Hz / Marker OFF / Sync OFF",
     replace(SWEEP, waveform=Waveform.RAMP, symmetry_percent=35,
             sweep_start_hz=10000, sweep_stop_hz=100, sweep_time_s=0.75,
             sweep_marker_enabled=False, sync_enabled=False)),
)


def describe_sweep(state, trace):
    s = state.settings
    if s.signal_mode != SignalMode.SWEEP:
        return describe(state, trace)
    trace(f"OUTPUT = {'ON' if state.output_enabled else 'OFF'}")
    trace("DECODED ACTIVE SETTINGS (not measurements):")
    for key in sorted(relevant_fields(s)):
        value = getattr(s, key)
        trace(f"  {key}: {getattr(value, 'value', value)}")
    trace(f"  effective_sync_enabled: {s.effective_sync_enabled}")
    trace(f"  center_hz / span_hz (calculated): {s.sweep_center_hz:g} / {s.sweep_span_hz:g}")
    trace(f"  high_v / low_v (calculated): {s.high_v:g} / {s.low_v:g}")


def apply_sweep(driver, transport, settings, label, trace):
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
    describe_sweep(observed, trace)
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
    if not cases:
        raise ValueError("No selected cases.")
    BASE.validate()
    BUS_TEST.validate()
    transport = BurstBenchTransport(settings, trace, serial_factory=serial_factory)
    driver = Agilent33250ADriver(transport, allow_control=True)
    completed = 0
    bus_verified = False
    on_attempted = False
    on_confirmed = False
    off_attempted = False
    success = False
    clean = False
    try:
        trace(f"IDENTIFIED: {driver.connect()}")
        trace("=== INITIAL ===")
        initial = driver.get()
        describe_sweep(initial, trace)
        check_off_snapshot(initial)
        if confirm("Type WRITE to configure Sweep with ALL connectors unloaded: ").strip().upper() != "WRITE":
            trace("CANCELLED: No settings changed.")
            return False

        for label, cfg in cases:
            apply_sweep(driver, transport, cfg, label, trace)
            completed += 1

        if args.enable_test:
            apply_sweep(driver, transport, BUS_TEST, "BUS SWEEP TEST: 3 kHz -> 300 Hz / 500 ms", trace)
            if confirm("Main output will turn ON and one 500 ms BUS sweep will be triggered. "
                       "ALL connectors unloaded? Type ENABLE: ").strip().upper() != "ENABLE":
                trace("BUS sweep test skipped by user; proceeding to Continuous.")
            else:
                trace("=== OUTPUT ON (BUS) ===")
                transport.enable_authorized = True
                on_attempted = True
                driver.set_output(True)
                on_confirmed = True
                trace("OUTPUT ON confirmed by instrument status (not an analog measurement).")
                trace("=== BUS TRIGGER ===")
                transport.trigger_authorized = True
                start = perf_counter()
                driver.trigger()
                trace(f"*TRG issued; no SCPI error ({(perf_counter()-start)*1000:.1f} ms).")
                dwell(BUS_TEST.sweep_time_s + 0.25)
                trace("=== OUTPUT OFF ===")
                off_attempted = True
                driver.set_output(False)
                on_confirmed = False
                on_attempted = False
                trace("OUTPUT OFF confirmed by instrument status.")
                bus_verified = True

        apply_case(driver, transport, BASE, "RETURN TO CONTINUOUS: 1 kHz / 0.5 Vpp / OUTPUT OFF", trace)
        trace("=== FINAL ===")
        check_off_snapshot(driver.get())
        error = driver.read_error()
        trace(f"Instrument error: {error.code}, {error.message!r} (one entry read)")
        if error.code:
            raise GeneratorControlError("Unexpected instrument error.")
        success = True
    finally:
        transport.trigger_authorized = False
        transport.enable_authorized = False
        transport.allowed_configuration.clear()
        # OFF after a confirmed ON even if trigger failure blocks control.
        # Avoid repeating ambiguous OFF or the driver's ON-failure cleanup.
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
    trace(f"PASS: {completed}/{len(cases)} Sweep Set/Get cases; Continuous transition verified; "
          f"BUS sweep {'verified at SCPI level' if bus_verified else 'not performed'}; "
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
    parser.add_argument("--only", choices=tuple(key for key, _, _ in CASES))
    parser.add_argument("--enable-test", action="store_true",
                        help="Offer one separately authorized BUS-triggered sweep.")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    print("Close PowerSupplyControl and any other serial application.")
    print("Disconnect all loads, external power sources, and Sync/Trigger/Modulation wiring.")
    print("Verify OUTPUT OFF physically; confirm the port connects to Agilent 33250A.")
    print("Working settings will change, but no memory slots are modified.")
    if args.enable_test:
        print("One optional BUS-sweep output test requires separate ENABLE confirmation.")
    if input("Type YES to identify the generator: ").strip().upper() != "YES":
        print("Cancelled. No serial port opened.")
        return 0
    path = Path.cwd() / f"agilent_33250a_sweep_check_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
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
