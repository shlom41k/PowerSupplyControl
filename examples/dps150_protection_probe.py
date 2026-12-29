"""Stage 4.1 bench probe. Only this example knows candidate protection writes.

Requires the Stage 3 DPS-150 driver. No production driver or GUI changes.
Real device is read-only unless --enable-test and explicit confirmations.
No OUTPUT ON or voltage/current/preset commands are issued.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import datetime
from math import isclose, isfinite
from pathlib import Path
import struct
import sys
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.fnirsi_dps150 import FnirsiDPS150Driver
from power_supply_control.transport.dps150_protocol import (
    DPS150Snapshot, Register, TX_HEADER, SET, FrameDecoder, encode_frame,
)
from power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial


class ProbeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Threshold:
    label: str
    reg: int
    field: str
    sim_field: str
    unit: str
    maximum: float
    delta: float
    digits: int
    tolerance: float = .0005


# Candidate registers, not yet validated on the user's V1.2:
# https://github.com/cho45/fnirsi-dps-150/blob/main/dps-150.js
# https://github.com/cho45/fnirsi-dps-150/blob/main/script.js
# The published implementation uses SET + little-endian float32 for all five.
# Bounds below are the documented protection setting ranges, not output ratings.
THRESHOLDS = (
    Threshold("OVP", 0xD1, "ovp_v", "ovp", "V", 30.0, -.5, 2),
    Threshold("OCP", 0xD2, "ocp_a", "ocp", "A", 5.1, -.1, 3),
    Threshold("OPP", 0xD3, "opp_w", "opp", "W", 150.0, -5., 2),
    Threshold("OTP", 0xD4, "otp_c", "otp", "C", 99.0, -1., 0),
    Threshold("LVP", 0xD5, "lvp_v", "lvp", "V", 30.0, .5, 2),
)
BY_REGISTER = {p.reg: p for p in THRESHOLDS}


def equal(p, a, b):
    return isclose(a, b, rel_tol=0, abs_tol=p.tolerance)


def threshold_values(s):
    return {p.label: getattr(s, p.field) for p in THRESHOLDS}


def show_thresholds(s):
    return " | ".join(f"{p.label}={getattr(s, p.field):.6f} {p.unit}" for p in THRESHOLDS)


def show_state(s):
    return (f"OUTPUT={'ON' if s.output_enabled else 'OFF'} | "
            f"set={s.set_v:.6f} V / {s.set_i:.6f} A | "
            f"meas={s.measured_v:.6f} V / {s.measured_i:.6f} A | "
            f"input={s.input_v:.3f} V | T={s.temperature_c:.2f} C | "
            f"protection={s.protection} (raw={s.protection_code})")


def protection_frame(p, value):
    if p not in THRESHOLDS:
        raise ProbeError("Unknown protection register.")
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not isfinite(value) or not 0 < value <= p.maximum):
        raise ProbeError(f"{p.label}: positive value within the documented range required.")
    return encode_frame(TX_HEADER, SET, p.reg, struct.pack("<f", value))


class ProtectionProbeTransport(DPS150Transport):
    """Isolated, explicitly armed bench-only extension of the Stage 3 transport."""
    def __init__(self, settings, *, serial_factory=None, trace=None):
        super().__init__(settings, serial_factory=serial_factory, trace=trace)
        self.armed = False

    def write_threshold(self, p, value):
        if not self.armed:
            raise ProbeError("Protection write not authorized.")
        raw = protection_frame(p, value)
        with self._lock:
            self._ensure()
            try:
                self.consume_available()
                self.write_count += 1
                self._write(raw)
            except BaseException:
                self._poisoned = True
                raise


class ProtectionDemoSerial(DPS150SimulatedSerial):
    """Simulates candidate register writes only for Stage 4.1, not production."""
    def write(self, data):
        # Stage 3 transport sends each frame as a single write. For these
        # additional candidate frames, intercept only complete valid frames.
        frames = FrameDecoder(TX_HEADER).feed(data)
        if len(frames) == 1 and frames[0].raw == data:
            f = frames[0]
            p = BY_REGISTER.get(f.register)
            if f.command == SET and p is not None:
                if not self.is_open:
                    raise OSError("Simulated serial port closed.")
                self.commands.append(f)
                if self.remote and not self.ignore_writes and len(f.payload) == 4:
                    setattr(self, p.sim_field, struct.unpack("<f", f.payload)[0])
                return len(data)
        return super().write(data)


def require_unloaded_state(s: DPS150Snapshot):
    # Software checks supplement, not replace, physical confirmation.
    if s.output_enabled or s.protection_code != 0 or s.mode_raw not in (0, 1):
        raise ProbeError("OUTPUT OFF and normal known regulation/protection state required.")
    if abs(s.measured_v) > .1 or abs(s.measured_i) > .05:
        raise ProbeError("Wait for the unloaded output to settle and physically verify it.")
    if not (5 <= s.input_v <= 30 and 0 <= s.set_v <= 30 and 0 <= s.set_i <= 5):
        raise ProbeError("Input/setpoint outside Stage 3 validated operating bounds.")
    # Check the current limits and leave headroom for all test values. The
    # choice of margins is a conservative bench policy, not a device spec.
    for p in THRESHOLDS:
        value = getattr(s, p.field)
        if not 0 < value <= p.maximum:
            raise ProbeError(f"{p.label} outside allowed positive range: {value}.")
    if not (s.set_v + .1 < s.ovp_v and s.set_i + .01 < s.ocp_a
            and s.set_v * s.set_i + .5 < s.opp_w
            and s.temperature_c + 5 < s.otp_c and s.lvp_v + 1 < s.input_v):
        raise ProbeError("Insufficient margin to existing thresholds; set low unloaded working V/I at front panel and recheck.")


def make_plan(s):
    require_unloaded_state(s)
    result = []
    for p in THRESHOLDS:
        old = getattr(s, p.field)
        new = round(old + p.delta, p.digits)
        # Never test zero or relax an existing protection. The reverse write
        # later may only restore the exact starting value after verification.
        protection_frame(p, new)
        if equal(p, old, new) or (p.delta < 0 and new >= old) or (p.delta > 0 and new <= old):
            raise ProbeError(f"No strict test change for {p.label}.")
        if ((p.label == "OVP" and new <= s.set_v + .1)
            or (p.label == "OCP" and new <= s.set_i + .01)
            or (p.label == "OPP" and new <= s.set_v * s.set_i + .5)
            or (p.label == "OTP" and new <= s.temperature_c + 5)
            or (p.label == "LVP" and new >= s.input_v - 1)):
            raise ProbeError(f"Not enough margin for {p.label} test; no threshold writes made.")
        result.append((p, old, new))
    return tuple(result)


def check_unchanged(reference, actual, *, changed=None):
    """Check all known settings except the one authorized threshold."""
    require_unloaded_state(actual)
    for p in THRESHOLDS:
        if p != changed and not equal(p, getattr(reference, p.field), getattr(actual, p.field)):
            raise ProbeError(f"Unexpected change of {p.label} while testing {getattr(changed, 'label', 'none')}.")
    if (not isclose(reference.set_v, actual.set_v, rel_tol=0, abs_tol=.0005)
            or not isclose(reference.set_i, actual.set_i, rel_tol=0, abs_tol=.0005)
            or reference.presets != actual.presets
            or reference.brightness_raw != actual.brightness_raw
            or reference.volume_raw != actual.volume_raw
            or reference.metering_raw != actual.metering_raw
            or reference.device_index_raw != actual.device_index_raw):
        raise ProbeError("An unrelated working setting, preset, display/meter or device index changed.")
    # Measurements and reserved_tail intentionally not constrained: the latter
    # is not fully decoded and may mirror protection data on some firmware.


def verify_write(driver, transport, p, target, before, log, *, settle=.2, window=.8, sleep_fn=sleep):
    """One write; only GET retries. On uncertainty stop, never blindly write again."""
    # Check margins again immediately before the write using the current snapshot.
    current = driver.read_snapshot()
    check_unchanged(before, current)
    old = getattr(current, p.field)
    # Readback after the write plus preflight margin against live input/temp.
    # Both the test target and original restoration must satisfy these margins.
    require_unloaded_state(replace(current, **{p.field: target}))
    log(f"WRITE {p.label}: {old:.6f} -> {target:.6f} {p.unit}")
    begin = monotonic()
    transport.write_threshold(p, target)
    sleep_fn(settle)
    deadline = monotonic() + window
    while True:
        observed = driver.read_snapshot()
        log(f"READBACK {p.label}: {getattr(observed, p.field):.6f} {p.unit}; {show_state(observed)}")
        log(show_thresholds(observed))
        check_unchanged(current, observed, changed=p)
        actual = getattr(observed, p.field)
        if equal(p, actual, target):
            log(f"VERIFIED {p.label} ({(monotonic()-begin)*1000:.1f} ms)")
            return observed
        if not equal(p, actual, old):
            raise ProbeError(f"{p.label}: unexpected value {actual:.6f}. No further threshold writes.")
        if monotonic() >= deadline:
            raise ProbeError(f"{p.label}: requested value not confirmed. No further threshold writes.")
        sleep_fn(.05)


def run_test(driver, transport, baseline, plan, log, *, sleep_fn=sleep):
    completed = 0
    for p, original, target in plan:
        current = driver.read_snapshot()
        check_unchanged(baseline, current)
        log(f"=== {p.label}: test and restore ===")
        changed = verify_write(driver, transport, p, target, current, log, sleep_fn=sleep_fn)
        restored = verify_write(driver, transport, p, original, changed, log, sleep_fn=sleep_fn)
        check_unchanged(baseline, restored)
        completed += 1
        log(f"PASS {p.label} — original confirmed, {completed}/{len(plan)}")
    final = driver.read_snapshot()
    check_unchanged(baseline, final)
    return final


def run(args):
    if not args.demo:
        print("Close PowerSupplyControl and all other instrument software.")
        print("Disconnect all output wiring and external sources. Keep normal input supply and USB data only.")
        print("Physically verify OUTPUT OFF and absence of residual output voltage.")
        if args.enable_test:
            print("This test will temporarily tighten each protection threshold and restore its original value.")
            print("No OUTPUT ON, working setpoint or preset commands are used.")
            print("If a write/readback fails, stop and check the logged original values at the panel.")
        if input("Type YES to connect: ").strip() != "YES":
            return 1

    path = Path.cwd() / f"dps150_protection_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    success = False
    with path.open("x", encoding="utf-8") as file:
        start = monotonic()

        def log(msg):
            line = f"{monotonic()-start:9.3f} s | {msg}"
            print(line, flush=True)
            file.write(line + "\n")
            file.flush()

        settings = DPS150Settings("DEMO" if args.demo else args.port)
        transport = ProtectionProbeTransport(settings,
            serial_factory=ProtectionDemoSerial if args.demo else None, trace=log)
        # The normal driver is read-only, independent of the isolated probe.
        driver = FnirsiDPS150Driver(transport, allow_control=False)
        baseline = None
        try:
            identity = driver.connect()
            log(f"Model: {identity.model} FW: {identity.firmware_version} DF: {driver.version_df}")
            baseline = driver.read_snapshot()
            log("INITIAL: " + show_state(baseline))
            log("ORIGINAL THRESHOLDS — " + show_thresholds(baseline))
            if args.demo or args.enable_test:
                plan = make_plan(baseline)
                for p, original, target in plan:
                    log(f"PLAN {p.label} [0x{p.reg:02X}]: {original:.6f} -> {target:.6f} -> {original:.6f} {p.unit}")
                if not args.demo and input("Both output terminals disconnected? Type WRITE to authorize plan: ").strip() != "WRITE":
                    raise ProbeError("Cancelled before writes.")
                fresh = driver.read_snapshot()
                check_unchanged(baseline, fresh)
                transport.armed = True
                final = run_test(driver, transport, baseline, plan, log)
                transport.armed = False
                log("FINAL: " + show_state(final))
                log("RESTORED THRESHOLDS — " + show_thresholds(final))
                log(f"PASS: {len(plan)}/{len(plan)} thresholds; {transport.write_count} threshold writes; no OUTPUT ON")
            else:
                log("READ-ONLY PASS: no threshold writes requested.")
            success = True
        except BaseException as exc:
            transport.armed = False
            log(f"FAILED: {type(exc).__name__}: {exc}")
            if baseline is not None:
                log("ORIGINAL THRESHOLDS FOR MANUAL CHECK — " + show_thresholds(baseline))
            if transport.write_count:
                log("No blind restore or threshold retry. Do not reconnect a load until settings are verified.")
                # Best effort only, no ON and no threshold mutation after error.
                try:
                    transport.emergency_output_off()
                    if not transport.poisoned:
                        s = driver.read_snapshot()
                        log("POST-FAILURE: " + show_state(s))
                        log("OBSERVED THRESHOLDS — " + show_thresholds(s))
                        log("OFF NOT VERIFIED: output flag remains ON." if s.output_enabled else
                            "OUTPUT OFF flag confirmed; physical absence of voltage not verified.")
                    else:
                        log("OFF request sent; response stream invalid, OFF NOT VERIFIED.")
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
                log("Physically check OUTPUT OFF, residual voltage, original thresholds and local control.")
    print(f"Trace saved to: {path}")
    return 0 if success else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", nargs="?")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--enable-test", action="store_true")
    args = parser.parse_args()
    if args.demo and args.port:
        parser.error("Use --demo without a physical COM port.")
    if not args.demo and not args.port:
        parser.error("Supply explicit DPS-150 COM port or --demo.")
    sys.exit(run(args))
