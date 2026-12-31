"""33250A Stage 3.8: memory catalog and Save/Recall test (dev.7).

Place in examples/ beside agilent_33250a_continuous_check.py.
Default: read slot validity and names only. --test chooses an empty slot.
--slot N explicitly selects a slot; an occupied slot requires OVERWRITE N.
Only the selected slot is written; its final test state is left in memory.
Disconnect ALL signal cables and verify the main output OFF. No output ON,
reset, delete, power cycle, slot 0 access or automatic recall of user data.
"""
import argparse
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import perf_counter
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.agilent_33250a import (
    Agilent33250ADriver, GeneratorControlError, _differences,
)
from power_supply_control.generator import (
    Waveform, SignalMode, ModulationType, ModulationShape,
)
from power_supply_control.transport.serial_transport import GeneratorSerialSettings
from agilent_33250a_continuous_check import (
    BASE, Trace, BenchTransport, apply_case, describe, check_off_snapshot,
)

# Values taken from the successful Stage 3.4-3.7 hardware test cases.
CASES = (
    ("Continuous / Square", replace(BASE, waveform=Waveform.SQUARE,
                                   duty_percent=40, inverted=True, sync_enabled=True)),
    ("Burst / 3 cycles", replace(BASE, signal_mode=SignalMode.BURST,
                                 burst_count=3, burst_period_s=0.02,
                                 burst_phase_deg=30, trigger_delay_s=0)),
    ("Sweep / 100 Hz to 2 kHz", replace(BASE, signal_mode=SignalMode.SWEEP,
                                       sweep_start_hz=100, sweep_stop_hz=2000,
                                       sweep_time_s=0.25, sync_enabled=True)),
    ("Modulation / AM", replace(BASE, signal_mode=SignalMode.MODULATION,
                               frequency_hz=10000, modulation_type=ModulationType.AM,
                               am_shape=ModulationShape.SINE, am_frequency_hz=100,
                               am_depth_percent=80, sync_enabled=True)),
)


class MemoryBenchTransport(BenchTransport):
    """Restrict the underlying driver to a single explicitly approved slot."""
    def __init__(self, settings, trace, **kwargs):
        super().__init__(settings, trace, **kwargs)
        self.selected_slot = None
        self.memory_authorization = None
        self.recall_attempted = False
        self.off_attempted = False

    def write(self, command):
        if command == "OUTP ON":
            raise GeneratorControlError("OUTPUT ON forbidden in memory diagnostic.")
        if command.startswith(("*SAV", "*RCL")):
            verb = command.split()[0]
            if (self.selected_slot not in range(1, 5) or
                    command != f"{verb} {self.selected_slot}" or
                    command != self.memory_authorization):
                raise GeneratorControlError(f"Unauthorized memory operation: {command!r}")
            self.memory_authorization = None
            if verb == "*RCL":
                self.recall_attempted = True
                self.off_attempted = False
            self.allowed_configuration.add(command)
            try:
                return super().write(command)
            finally:
                self.allowed_configuration.discard(command)
        if command == "OUTP OFF" and self.recall_attempted:
            self.off_attempted = True
        return super().write(command)


def catalog(driver, trace, label):
    trace(f"=== {label} ===")
    slots = driver.refresh_slots()
    for slot in slots:
        trace(f"Slot {slot.number}: " +
              (f"VALID | name={slot.name!r}" if slot.valid else "EMPTY"))
    return slots


def check_other_slots(before, after, chosen):
    if tuple(s for s in before if s.number != chosen) != tuple(
            s for s in after if s.number != chosen):
        raise GeneratorControlError("Unexpected change in another slot's validity/name.")


def compare(expected, observed):
    check_off_snapshot(observed)
    differences = _differences(expected.settings, observed.settings)
    if differences:
        raise GeneratorControlError("Recall mismatch: " + ", ".join(differences))


def run(args, trace, *, confirm=input, serial_factory=None):
    settings = GeneratorSerialSettings(
        port=args.port, baudrate=args.baud, bytesize=int(args.framing[0]),
        parity=args.framing[1], handshake=args.handshake,
        timeout=args.timeout, write_timeout=args.timeout,
        port_settle_ms=args.settle_ms, scpi_delay_ms=args.scpi_delay_ms,
    )
    cases = [(name, cfg.validate()) for name, cfg in CASES]
    BASE.validate()
    transport = MemoryBenchTransport(settings, trace, serial_factory=serial_factory)
    driver = Agilent33250ADriver(transport, allow_control=bool(args.test or args.slot))
    completed = 0
    chosen = None
    clean = False
    success = False
    try:
        trace(f"IDENTIFIED: {driver.connect()}")
        trace("=== INITIAL WORKING SETTINGS ===")
        initial = driver.get()
        describe(initial, trace)
        check_off_snapshot(initial)
        before = catalog(driver, trace, "INITIAL MEMORY CATALOG (no recalls)")
        compare(initial, driver.get())
        error = driver.read_error()
        if error.code:
            raise GeneratorControlError(f"Instrument error {error.code}: {error.message}")
        trace("Refresh verified: working settings unchanged; no Save/Recall writes.")

        if args.test:
            chosen = next((slot.number for slot in before if not slot.valid), None)
            if chosen is None:
                trace("All user slots occupied. No writes. Use --slot N only if that slot can be overwritten.")
        elif args.slot:
            chosen = args.slot

        if chosen is not None:
            entry = next(slot for slot in before if slot.number == chosen)
            token = f"OVERWRITE {chosen}" if entry.valid else f"TEST {chosen}"
            trace(f"Selected slot {chosen}; existing state: " +
                  (f"VALID {entry.name!r} (will be LOST)" if entry.valid else "EMPTY"))
            trace("Four saves and recalls will target only this slot. The last AM test stays saved.")
            if confirm(f"ALL signal cables disconnected? Type {token} to approve: ").strip().upper() != token:
                trace("CANCELLED: no configuration or memory writes.")
                return False
            # Verify the catalog did not change during the user's confirmation.
            if catalog(driver, trace, "RECHECK CATALOG") != before:
                raise GeneratorControlError("Memory changed during confirmation; abort without writes.")
            transport.selected_slot = chosen

            for label, cfg in cases:
                saved = apply_case(driver, transport, cfg, f"SET {label}", trace)
                trace(f"=== SAVE SLOT {chosen}: {label} ===")
                transport.memory_authorization = f"*SAV {chosen}"
                start = perf_counter()
                try:
                    driver.save(chosen)
                finally:
                    transport.memory_authorization = None
                trace(f"SAVE confirmed valid; {(perf_counter()-start)*1000:.1f} ms")
                current = catalog(driver, trace, "CATALOG AFTER SAVE")
                check_other_slots(before, current, chosen)
                if not next(s for s in current if s.number == chosen).valid:
                    raise GeneratorControlError("Saved slot is not valid.")
                changed = apply_case(driver, transport, BASE, "CHANGE TO BASELINE SINE", trace)
                if not _differences(saved.settings, changed.settings):
                    raise GeneratorControlError("Test baseline does not differ from saved configuration.")
                trace(f"=== RECALL SLOT {chosen}: {label} ===")
                transport.recall_attempted = transport.off_attempted = False
                transport.memory_authorization = f"*RCL {chosen}"
                start = perf_counter()
                try:
                    observed = driver.recall(chosen, confirm_disconnected=True)
                except KeyboardInterrupt:
                    if (transport.recall_attempted and not transport.off_attempted
                            and transport.is_connected):
                        try:
                            trace("Interrupted recall: attempting OUTPUT OFF once.")
                            driver.set_output(False)
                            trace("Cleanup OUTPUT OFF confirmed.")
                        except (Exception, KeyboardInterrupt) as exc:
                            trace(f"Cleanup OUTPUT OFF NOT confirmed: {exc}")
                    raise
                finally:
                    transport.memory_authorization = None
                compare(saved, observed)
                trace(f"RECALL verified; all active parameters restored; OUTPUT OFF; "
                      f"{(perf_counter()-start)*1000:.1f} ms")
                describe(observed, trace)
                completed += 1

            final_slots = catalog(driver, trace, "FINAL MEMORY CATALOG")
            check_other_slots(before, final_slots, chosen)
            if not next(s for s in final_slots if s.number == chosen).valid:
                raise GeneratorControlError("Final saved slot is not valid.")
            final = apply_case(driver, transport, BASE, "RETURN TO CONTINUOUS", trace)
            check_off_snapshot(final)

        error = driver.read_error()
        trace(f"Instrument error: {error.code}, {error.message!r} (one entry read)")
        if error.code:
            raise GeneratorControlError("Unexpected instrument error.")
        success = True
    finally:
        transport.memory_authorization = None
        transport.allowed_configuration.clear()
        try:
            if driver.identity is not None and transport.is_connected:
                driver.close()
                clean = True
                trace("LOCAL requested; verify at the front panel.")
            else:
                transport.close()
        except (Exception, KeyboardInterrupt) as exc:
            trace(f"CLEAN-UP FAILED: {type(exc).__name__}: {exc}")
        trace("Physically verify OUTPUT OFF and LOCAL. No automatic restoration or memory deletion.")
    if not success or not clean:
        raise GeneratorControlError("Diagnostic did not complete cleanly.")
    if chosen is None:
        trace(f"PASS: read-only catalog, no configuration or memory writes; "
              f"{transport.query_count} queries; {transport.write_count} writes (LOCAL only).")
    else:
        trace(f"PASS: {completed}/{len(cases)} Save/Recall cases; slot {chosen} retains AM; "
              "other slots' validity/names unchanged; no output enable; "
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
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--test", action="store_true", help="Test the first empty user slot.")
    group.add_argument("--slot", type=int, choices=range(1, 5),
                       help="Test a specific slot; occupied slots require explicit overwrite confirmation.")
    return parser.parse_args(argv)


def main():
    args = parse_args()
    print("Close PowerSupplyControl and other serial applications.")
    print("Disconnect loads, external power sources and ALL Sync/Trigger/Modulation cables.")
    print("Verify OUTPUT OFF physically; confirm the port connects to Agilent 33250A.")
    print("Only an explicitly confirmed user slot may be changed; slot 0 is excluded.")
    print("Save/Recall may alter output state; never connect a load during this test.")
    if input("Type YES to identify the generator: ").strip().upper() != "YES":
        print("Cancelled. No serial port opened.")
        return 0
    path = Path.cwd() / f"agilent_33250a_memory_check_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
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
