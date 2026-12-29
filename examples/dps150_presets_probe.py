"""Stage 4.4A bench probe: test DPS-150 memory without changing production GUI/driver.

Candidate memory registers C5..D0 from published reverse engineering:
https://habr.com/ru/articles/854460/
https://github.com/cho45/fnirsi-dps-150/blob/main/dps-150.js
Recall uses known C1/C2 working setpoint writes from the freshly read slot,
not an unverified native recall command. No OUTPUT ON is ever transmitted.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite, isclose
from pathlib import Path
import struct
import sys
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.fnirsi_dps150 import FnirsiDPS150Driver
from power_supply_control.drivers.base import ControlRejected
from power_supply_control.transport.dps150_protocol import (
    Register, SET, TX_HEADER, FrameDecoder, encode_frame, PROTECTION_FIELDS,
)
from power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial


class ProbeError(RuntimeError):
    pass


TOL = 0.0005
WORKING = 0
TARGETS = ((1., .05), (2., .1), (3., .15), (.5, .02))


def wire_value(value, maximum):
    if (isinstance(value, bool) or not isinstance(value, (float, int))
            or not isfinite(value) or not 0 <= value <= maximum):
        raise ProbeError(f"Expected finite value in [0, {maximum}].")
    return struct.unpack("<f", struct.pack("<f", value))[0]


def field_register(slot, field):
    if type(slot) is not int or not 0 <= slot <= 6 or field not in ("voltage", "current"):
        raise ProbeError("Only working V/I or memory M1–M6 V/I are allowed.")
    return (0xC1 if slot == WORKING else 0xC5 + 2*(slot-1)) + (field == "current")


def setting_frame(slot, field, value):
    reg = field_register(slot, field)
    v = wire_value(value, 30 if field == "voltage" else 5)
    return encode_frame(TX_HEADER, SET, reg, struct.pack("<f", v))


class PresetProbeTransport(DPS150Transport):
    """Separate, armed diagnostic path. No arbitrary raw writes via public API."""
    def __init__(self, settings, **kwargs):
        super().__init__(settings, **kwargs)
        self.armed = False
        self.mutation_attempted = False

    def write_setting(self, reg, value):
        raise ProbeError("Production write API disabled in memory probe.")

    def write_probe_value(self, slot, field, value):
        if not self.armed:
            raise ProbeError("Memory/working write not authorized.")
        raw = setting_frame(slot, field, value)
        with self._lock:
            self._ensure()
            try:
                self.consume_available()
                self.mutation_attempted = True
                self.write_count += 1
                self._write(raw)
            except BaseException:
                self._poisoned = True
                raise


class PresetDemoSerial(DPS150SimulatedSerial):
    """Synthetic candidate EEPROM write behavior: not proof of hardware semantics."""
    def write(self, data):
        frames = FrameDecoder(TX_HEADER).feed(data)
        if len(frames) == 1 and frames[0].raw == data:
            f = frames[0]
            if f.command == SET and 0xC5 <= f.register <= 0xD0 and len(f.payload) == 4:
                if not self.is_open:
                    raise OSError("Simulated serial closed.")
                self.commands.append(f)
                if self.remote and not self.ignore_writes:
                    idx, field = divmod(f.register-0xC5, 2)
                    pair = list(self.presets[idx])
                    pair[field] = struct.unpack("<f", f.payload)[0]
                    self.presets[idx] = tuple(pair)
                return len(data)
        return super().write(data)


def pair(s, slot):
    if slot == WORKING:
        return (s.set_v, s.set_i)
    p = s.presets[slot-1]
    return (p.voltage, p.current)


def fmt(values):
    return f"{values[0]:.6f} V / {values[1]:.6f} A"


def show(s, log, title):
    log(f"{title}: OUTPUT={'ON' if s.output_enabled else 'OFF'} | "
        f"working {fmt(pair(s, WORKING))} | measured {fmt((s.measured_v, s.measured_i))} | "
        f"input {s.input_v:.3f} V | protection={s.protection} | mode={s.regulation_raw}")
    log(" | ".join(f"M{n}: {fmt(pair(s,n))}" for n in range(1, 7)))


def same(a, b):
    return isclose(a, b, rel_tol=0, abs_tol=TOL)


def require_off(s):
    if s.output_enabled or s.protection_code or s.mode_raw not in (0, 1):
        raise ProbeError("Confirmed healthy OUTPUT OFF required.")
    if abs(s.measured_v) > .1 or abs(s.measured_i) > .05:
        raise ProbeError("Residual output; check output physically and wait for it to settle.")
    validate_pair(s, pair(s, WORKING))


def validate_pair(s, values):
    # The established driver guard checks both rated and actual input, voltage,
    # current, power and protection limits. Also use float32 on both fields.
    v, i = wire_value(values[0], 30), wire_value(values[1], 5)
    try:
        FnirsiDPS150Driver._validate_limits(s, v, i)
    except ControlRejected as exc:
        raise ProbeError(str(exc)) from exc
    return v, i


def ordered_changes(before, target):
    """Lower fields before raising; verify every intermediate pair."""
    result = [(field, target[j], target[j] < before[j])
              for j, field in enumerate(("voltage", "current")) if not same(before[j], target[j])]
    return sorted(result, key=lambda x: (not x[2], x[0] != "current"))


def check_path(s, before, target):
    validate_pair(s, before)
    validate_pair(s, target)
    proposed = list(before)
    for field, value, _ in ordered_changes(before, target):
        proposed[field == "current"] = value
        validate_pair(s, proposed)


@dataclass(frozen=True)
class Plan:
    slot: int
    start: tuple[float, float]
    test: tuple[float, float]


def make_plan(s, slots):
    require_off(s)
    slots = tuple(slots)
    if (not slots or len(set(slots)) != len(slots)
            or any(type(n) is not int or not 1 <= n <= 6 for n in slots)):
        raise ProbeError("Choose unique slots M1–M6.")
    result = []
    working = pair(s, WORKING)
    for n in slots:
        initial = pair(s, n)
        # We will restore exactly what was read; do not start if the
        # restoration pair cannot be written safely at this input voltage.
        validate_pair(s, initial)
        for v, i in TARGETS:
            target = (wire_value(v, 30), wire_value(i, 5))
            if any(same(target[j], old[j]) for old in (initial, working) for j in (0, 1)):
                continue
            try:
                for old in (initial, working):
                    check_path(s, old, target)
                    check_path(s, target, old)
            except ProbeError:
                continue
            result.append(Plan(n, initial, target))
            break
        else:
            raise ProbeError(f"M{n}: no distinct safe test pair; change working settings or select another slot.")
    return tuple(result)


def check_unchanged(before, after, *, changed=None):
    """All decoded configuration fields except exactly one authorized V/I field."""
    require_off(after)
    for p in PROTECTION_FIELDS:
        if getattr(before, p.name) != getattr(after, p.name):
            raise ProbeError(f"Unexpected change of {p.label}.")
    for field in ("brightness_raw", "volume_raw", "metering_raw", "device_index_raw"):
        if getattr(before, field) != getattr(after, field):
            raise ProbeError(f"Unexpected change of {field}.")
    for n in range(7):
        for j, field in enumerate(("voltage", "current")):
            if changed != (n, field) and pair(before, n)[j] != pair(after, n)[j]:
                raise ProbeError(f"Unexpected change of {'working' if n == 0 else f'M{n}'} {field}.")
    # Measurements, limits, elapsed metering and undecoded tail can vary.


def verify_write(driver, transport, before, slot, field, target, log, *,
                 settle=.2, window=.8, sleep_fn=sleep):
    current = driver.read_snapshot()
    check_unchanged(before, current)
    j = field == "current"
    old = pair(current, slot)[j]
    target = wire_value(target, 5 if j else 30)
    proposed = list(pair(current, slot))
    proposed[j] = target
    validate_pair(current, proposed)
    if same(old, target):
        return current
    label = "working" if slot == WORKING else f"M{slot}"
    log(f"WRITE {label} {field} [0x{field_register(slot,field):02X}]: {old:.6f} -> {target:.6f}")
    begin = monotonic()
    transport.write_probe_value(slot, field, target)
    sleep_fn(settle)
    deadline = monotonic() + window
    while True:
        observed = driver.read_snapshot()
        log(f"READBACK {label}: {fmt(pair(observed,slot))} | working {fmt(pair(observed,0))} | "
            f"OUTPUT={'ON' if observed.output_enabled else 'OFF'}")
        check_unchanged(current, observed, changed=(slot, field))
        actual = pair(observed, slot)[j]
        validate_pair(observed, pair(observed, slot))
        if same(actual, target):
            log(f"VERIFIED {label} {field} ({(monotonic()-begin)*1000:.1f} ms)")
            return observed
        if actual != old:
            raise ProbeError(f"{label} {field}: unexpected readback {actual:.6f}.")
        if monotonic() >= deadline:
            raise ProbeError(f"{label} {field}: requested value not confirmed.")
        # Repeat reads only; never retransmit a mutation.
        sleep_fn(.05)


def write_pair(driver, transport, before, slot, target, log, **timing):
    check_path(before, pair(before,slot), target)
    actual = before
    for field, value, _ in ordered_changes(pair(before,slot), target):
        actual = verify_write(driver, transport, actual, slot, field, value, log, **timing)
    if not all(same(a,b) for a,b in zip(pair(actual,slot), target)):
        raise ProbeError("Pair verification failed.")
    return actual


def run_test(driver, transport, baseline, plan, log, **timing):
    for item in plan:
        n = item.slot
        current = driver.read_snapshot()
        check_unchanged(baseline, current)
        log(f"=== M{n}: SAVE -> RECALL -> RESTORE ===")
        changed = write_pair(driver, transport, current, n, item.test, log, **timing)
        # Read the actual saved pair, then copy it to working V/I. This is the
        # proposed GUI Recall operation; no native select-group command guessed.
        fresh = driver.read_snapshot()
        check_unchanged(changed, fresh)
        target = pair(fresh, n)
        log(f"RECALL M{n}: {fmt(target)} (working registers C1/C2)")
        recalled = write_pair(driver, transport, fresh, WORKING, target, log, **timing)
        log(f"RESTORE working: {fmt(pair(baseline,WORKING))}")
        restored_work = write_pair(driver, transport, recalled, WORKING, pair(baseline,WORKING), log, **timing)
        log(f"RESTORE M{n}: {fmt(item.start)}")
        restored = write_pair(driver, transport, restored_work, n, item.start, log, **timing)
        check_unchanged(baseline, restored)
        log(f"PASS M{n}: memory and working values restored; OUTPUT OFF")
    final = driver.read_snapshot()
    check_unchanged(baseline, final)
    return final


def run(args):
    if not args.demo:
        print("Close PowerSupplyControl and all other instrument software.")
        print("Disconnect BOTH output terminals and all external sources. Keep input supply and USB only.")
        print("Physically verify OUTPUT OFF and absence of residual voltage.")
        if args.enable_test:
            print("Selected saved V/I pairs and working V/I will be temporarily changed, then restored on success.")
            print("No OUTPUT ON command; if there is an error, check original values from the log manually.")
        if input("Type YES to connect: ").strip() != "YES":
            return 1

    path = Path.cwd() / f"dps150_presets_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    success = False
    with path.open("x", encoding="utf-8") as file:
        start = monotonic()
        def log(msg):
            line = f"{monotonic()-start:9.3f} s | {msg}"
            print(line, flush=True)
            file.write(line + "\n")
            file.flush()
        transport = PresetProbeTransport(DPS150Settings("DEMO" if args.demo else args.port),
            serial_factory=PresetDemoSerial if args.demo else None, trace=log)
        driver = FnirsiDPS150Driver(transport, allow_control=False)
        baseline = None
        try:
            identity = driver.connect()
            log(f"Model: {identity.model} FW: {identity.firmware_version} DF: {driver.version_df}")
            baseline = driver.read_snapshot()
            show(baseline, log, "ORIGINAL")
            if args.demo or args.enable_test:
                if driver.version_df != "V1.0":
                    raise ProbeError("Candidate writes restricted to the tested DF V1.0.")
                slots = range(1, 7) if args.all_slots or (args.demo and args.slot is None) else (args.slot or 6,)
                plan = make_plan(baseline, slots)
                for p in plan:
                    log(f"PLAN M{p.slot} | V=0x{field_register(p.slot,'voltage'):02X} "
                        f"I=0x{field_register(p.slot,'current'):02X} | "
                        f"{fmt(p.start)} -> {fmt(p.test)} -> {fmt(p.start)}")
                if not args.demo and input("Confirm listed temporary changes and disconnected output. Type WRITE: ").strip() != "WRITE":
                    raise ProbeError("Cancelled before setting writes.")
                fresh = driver.read_snapshot()
                check_unchanged(baseline, fresh)
                transport.armed = True
                final = run_test(driver, transport, baseline, plan, log)
                transport.armed = False
                show(final, log, "FINAL")
                log(f"PASS: {len(plan)}/{len(plan)} slots, {transport.write_count} V/I writes; no OUTPUT ON")
                log("Immediate readback confirmed; storage across a power cycle has not been tested.")
            else:
                log("READ-ONLY PASS: no setting writes.")
            success = True
        except BaseException as exc:
            transport.armed = False
            log(f"FAILED: {type(exc).__name__}: {exc}")
            if baseline is not None:
                show(baseline, log, "ORIGINAL FOR MANUAL CHECK")
            if transport.mutation_attempted:
                log("No blind restore or mutation retry. Check all presets and working settings at the panel.")
                try:
                    transport.emergency_output_off()
                    if not transport.poisoned:
                        observed = driver.read_snapshot()
                        show(observed, log, "POST-FAILURE")
                        log("OFF NOT VERIFIED" if observed.output_enabled else
                            "OUTPUT OFF flag confirmed; physical absence of voltage not verified.")
                    else:
                        log("OFF request sent; communication uncertain, OFF NOT VERIFIED.")
                except BaseException as off_error:
                    log(f"OFF NOT VERIFIED: {off_error}")
        finally:
            transport.armed = False
            try:
                driver.close()
            except BaseException as exc:
                success = False
                log(f"Session close failed: {exc}")
            log("RESULT: " + ("PASS" if success else "INCOMPLETE"))
            if not args.demo:
                log("Physically check OUTPUT OFF/residual voltage, working values, presets and local control.")
    print(f"Trace saved to: {path}")
    return 0 if success else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", nargs="?")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--enable-test", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--slot", type=int, choices=range(1,7), help="Single memory slot (default M6 for hardware)")
    group.add_argument("--all-slots", action="store_true", help="Test all six slots sequentially")
    args = parser.parse_args()
    if args.demo == bool(args.port):
        parser.error("Supply one explicit COM port OR --demo.")
    if (args.slot or args.all_slots) and not (args.demo or args.enable_test):
        parser.error("Slot selection requires --enable-test or --demo.")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
