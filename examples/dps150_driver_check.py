"""Stage 2B driver validation. Default hardware mode is read-only.

--demo uses the byte-level simulator. On hardware --enable-test requires
three confirmations; no loads connected. Leaves 2 V / 0.05 A working
settings only; no preset or protection writes. Not a production application.
"""
import argparse
from datetime import datetime
from pathlib import Path
import sys
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.drivers.fnirsi_dps150 import FnirsiDPS150Driver
from power_supply_control.drivers.base import ControlRejected, RegulationMode
from power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial

TEST_V, TEST_I = 2.0, 0.05


def run(args):
    if not args.demo:
        print("Close other PSU applications. Disconnect all output-side wiring and external sources.")
        print("Verify OUTPUT OFF at the instrument; keep only its normal input supply and USB data.")
        if args.enable_test:
            print(f"Test will set {TEST_V:g} V / {TEST_I:g} A and briefly enable the unloaded output.")
            print("Setpoints remain changed; no memory or protection writes.")
        if input("Type YES to connect: ").strip() != "YES":
            return 1

    path = Path.cwd() / f"dps150_driver_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
    with path.open("x", encoding="utf-8") as f:
        start = monotonic()

        def log(message):
            line = f"{monotonic()-start:9.3f} s | {message}"
            print(line, flush=True)
            f.write(line + "\n")
            f.flush()

        def step(label, action):
            begin = monotonic()
            s = action()
            log(f"{label}: {(monotonic()-begin)*1000:.1f} ms | "
                f"OUTPUT {'ON' if s.output_enabled else 'OFF'} | "
                f"set {s.voltage_setpoint:.6f} V / {s.current_limit:.6f} A | "
                f"meas {s.measured_voltage:.6f} V / {s.measured_current:.6f} A | "
                f"mode={s.regulation_mode} | faults={s.faults or 'none'}")
            return s

        access = args.demo or args.enable_test
        settings = DPS150Settings("DEMO" if args.demo else args.port)
        transport = DPS150Transport(settings, serial_factory=DPS150SimulatedSerial if args.demo else None,
                                    trace=log)
        driver = FnirsiDPS150Driver(transport, allow_control=access)
        success = False
        # Track only the ON actually requested by this script; no output
        # writes on ordinary read-only connect/disconnect.
        enabled_by_test = False
        off_attempted = False
        try:
            identity = driver.connect()
            log(f"Model {identity.model}; Firmware {identity.firmware_version}; DF {driver.version_df}")
            s = step("INITIAL", driver.read_state)
            snap = driver.last_snapshot
            log(f"Input={snap.input_v:.4f} V; temperature={snap.temperature_c:.3f} C; "
                f"reported limits={snap.limit_v:.4f} V / {snap.limit_i:.4f} A; "
                f"measured power={snap.measured_p:.6f} W")
            log(f"OVP={snap.ovp_v:g} V OCP={snap.ocp_a:g} A OPP={snap.opp_w:g} W "
                f"OTP={snap.otp_c:g} C LVP={snap.lvp_v:g} V")
            for p in snap.presets:
                log(f"Preset {p.number}: {p.voltage:.6f} V / {p.current:.6f} A")
            for _ in range(3):
                s = step("FAST snapshot", lambda: driver.read_fast_state(s))
            if access:
                if s.output_enabled or s.faults:
                    raise ControlRejected("Test requires OUTPUT OFF and no protection fault.")
                if not args.demo and input("Unloaded? Type WRITE: ").strip() != "WRITE":
                    raise ControlRejected("Write test cancelled.")
                step("SET V/I", lambda: driver.set_setpoints(voltage=TEST_V, current=TEST_I,
                                                               expected_output=False))
                if not args.demo and input("Unloaded? Type ENABLE: ").strip() != "ENABLE":
                    raise ControlRejected("Enable cancelled. Setpoints may have changed.")
                # The driver will perform its own best-effort OFF if enabling
                # fails; mark only successfully confirmed ON.
                step("OUTPUT ON", lambda: driver.set_output_state(True, expected_voltage=TEST_V,
                                                                   expected_current=TEST_I))
                enabled_by_test = True
                sleep(1.2)
                s = step("SETTLED", driver.read_state)
                if (not s.output_enabled or s.faults or s.regulation_mode != RegulationMode.CV
                        or abs(s.measured_voltage - TEST_V) > 0.15):
                    raise RuntimeError("Unexpected unloaded settled state.")
                off_attempted = True
                step("OUTPUT OFF", lambda: driver.set_output_state(False))
                enabled_by_test = False
                sleep(0.6)
                s = step("FINAL", driver.read_state)
                if s.output_enabled:
                    raise RuntimeError("Output ON after OFF; check front panel.")
            success = True
        except BaseException as exc:
            log(f"FAILED: {type(exc).__name__}: {exc}")
        finally:
            if enabled_by_test and not off_attempted:
                try:
                    step("CLEANUP OFF", lambda: driver.set_output_state(False))
                except BaseException as exc:
                    log(f"Cleanup not verified: {exc}")
            try:
                driver.close()
            except BaseException as exc:
                success = False
                log(f"Session close failed: {exc}")
            log("RESULT: " + ("PASS" if success else "INCOMPLETE"))
            if not args.demo:
                log("Verify OUTPUT OFF and local control physically; OFF flag does not prove zero volts.")
    print(f"Trace saved to: {path}")
    return 0 if success else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", nargs="?")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--enable-test", action="store_true")
    args = parser.parse_args()
    if not args.demo and not args.port:
        parser.error("Supply explicit DPS-150 COM port or --demo.")
    sys.exit(run(args))
