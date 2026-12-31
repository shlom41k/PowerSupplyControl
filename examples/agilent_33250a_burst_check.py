"""Agilent 33250A Stage 3.5: Burst bench test (dev.7).

Copy to examples/ alongside agilent_33250a_continuous_check.py.
All test configurations use 0.5 Vpp High Z, 0 V offset. Configuration
tests run with main OUTPUT OFF; an optional short BUS trigger test requires
separate authorization. No external signals or memory slots are used.
"""
import argparse
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import sleep, perf_counter
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError,
)
from power_supply_control.generator import (
    SignalMode, BurstType, TriggerSource, TriggerEdge, GatePolarity, Waveform,
)
from power_supply_control.transport.serial_transport import GeneratorSerialSettings
# Reuse the already bench-tested Stage 3.4 diagnostic infrastructure.
from agilent_33250a_continuous_check import (
    BASE, Trace, BenchTransport, apply_case, describe, check_off_snapshot,
)

BURST = replace(BASE, signal_mode=SignalMode.BURST, burst_count=3,
                burst_period_s=0.02, burst_phase_deg=30, trigger_delay_s=0)
BUS_TEST = replace(BURST, trigger_source=TriggerSource.BUS,
                   burst_count=5, burst_phase_deg=0, trigger_delay_s=0.0001)
CASES = (
    ("internal", "N CYCLE / Internal: N=3, 20 ms, 30 deg, Trigger Out rising",
     replace(BURST, trigger_out=True, trigger_out_edge=TriggerEdge.RISING)),
    ("bus", "N CYCLE / BUS: N=5, 100 us delay, Trigger Out falling",
     replace(BUS_TEST, trigger_out=True, trigger_out_edge=TriggerEdge.FALLING)),
    ("external", "N CYCLE / External: N=4, 50 us delay, falling edge",
     replace(BURST, trigger_source=TriggerSource.EXTERNAL, burst_count=4,
             trigger_delay_s=50e-6, trigger_edge=TriggerEdge.FALLING)),
    ("gated", "GATED / normal polarity, 90 deg",
     replace(BURST, burst_type=BurstType.GATED, gate_polarity=GatePolarity.NORMAL,
             burst_phase_deg=90, trigger_out=False)),
    ("gated", "GATED / inverted polarity, 30 deg",
     replace(BURST, burst_type=BurstType.GATED, gate_polarity=GatePolarity.INVERTED,
             trigger_out=False)),
    ("noise", "NOISE / GATED, normal polarity",
     replace(BURST, waveform=Waveform.NOISE, burst_type=BurstType.GATED,
             gate_polarity=GatePolarity.NORMAL, trigger_out=False)),
    ("infinite", "N CYCLE / BUS: infinite count (configuration only)",
     replace(BUS_TEST, burst_count=None, trigger_delay_s=0, trigger_out=False)),
)


class BurstBenchTransport(BenchTransport):
    """Guard the software trigger separately from the output and Set commands."""
    def __init__(self, settings, trace, **kwargs):
        super().__init__(settings, trace, **kwargs)
        self.trigger_authorized = False

    def write(self, command):
        if command != "*TRG":
            return super().write(command)
        if not self.trigger_authorized:
            raise GeneratorControlError("BUS trigger not authorized.")
        self.trigger_authorized = False
        self.allowed_configuration.add(command)
        try:
            return super().write(command)
        finally:
            self.allowed_configuration.discard(command)


def run(args, trace, *, confirm=input, serial_factory=None, dwell=sleep):
    settings = GeneratorSerialSettings(
        port=args.port, baudrate=args.baud, bytesize=int(args.framing[0]),
        parity=args.framing[1], handshake=args.handshake,
        timeout=args.timeout, write_timeout=args.timeout,
        port_settle_ms=args.settle_ms, scpi_delay_ms=args.scpi_delay_ms,
    )
    cases = [(name, s.validate()) for key, name, s in CASES
             if args.only is None or args.only == key]
    if not cases:
        raise ValueError("No selected cases.")
    BUS_TEST.validate()
    BASE.validate()
    transport = BurstBenchTransport(settings, trace, serial_factory=serial_factory)
    driver = Agilent33250ADriver(transport, allow_control=True)
    completed = 0
    success = False
    clean = False
    on_attempted = False
    on_confirmed = False
    off_attempted = False
    bus_verified = False
    try:
        trace(f"IDENTIFIED: {driver.connect()}")
        trace("=== INITIAL ===")
        initial = driver.get()
        describe(initial, trace)
        check_off_snapshot(initial)
        if confirm("Type WRITE to configure Burst with ALL connectors unloaded: ").strip().upper() != "WRITE":
            trace("CANCELLED: No settings changed.")
            return False

        for label, case in cases:
            apply_case(driver, transport, case, label, trace)
            completed += 1

        if args.enable_test:
            apply_case(driver, transport, BUS_TEST, "BUS TRIGGER TEST: 5 cycles, 1 kHz, 0.5 Vpp", trace)
            if confirm("Main output will turn ON and one five-cycle BUS burst will be triggered. "
                       "ALL connectors unloaded? Type ENABLE: ").strip().upper() != "ENABLE":
                trace("BUS trigger test skipped by user; proceeding to Continuous.")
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
                dwell(0.5)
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
        # If ON was confirmed and a trigger failed, OFF remains permitted by
        # the driver even when normal control is blocked. If ON itself failed
        # and the driver already attempted OFF, do not repeat that attempt.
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
    trace(f"PASS: {completed}/{len(cases)} Burst Set/Get cases; Continuous transition verified; "
          f"BUS trigger {'verified at SCPI level' if bus_verified else 'not performed'}; "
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
    parser.add_argument("--only", choices=("internal", "bus", "external", "gated", "noise", "infinite"))
    parser.add_argument("--enable-test", action="store_true",
                        help="Offer one separately authorized BUS-triggered output test.")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    print("Close PowerSupplyControl and any other serial application.")
    print("Disconnect all loads, external sources, and Sync/Trigger/Modulation wiring.")
    print("Verify OUTPUT OFF physically and that the port connects to Agilent 33250A.")
    print("This test changes the working configuration, not saved slots.")
    if args.enable_test:
        print("One optional 5-cycle BUS trigger test requires separate ENABLE confirmation.")
    if input("Type YES to identify the generator: ").strip().upper() != "YES":
        print("Cancelled. No serial port opened.")
        return 0
    path = Path.cwd() / f"agilent_33250a_burst_check_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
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
