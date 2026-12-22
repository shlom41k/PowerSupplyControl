"""Stage 3 unloaded bench: channel settings, OVP and optional common output.

This changes saved working settings on the instrument. It does not restore
previous setpoints/ranges/OVP. Never connect loads or external control sources
during testing. No software protection loop is active in this diagnostic.
"""
import argparse
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.discovery import open_identified_device
from power_supply_control.drivers.keysight_e3648 import KeysightE3648Driver
from power_supply_control.drivers.base import OutputRange, RegulationMode, ControlRejected
from power_supply_control.registry import DeviceRegistry
from power_supply_control.transport.serial_transport import SerialSettings, SerialTransport
from e3648a_channels import describe


def step(title, operation):
    print(f"\n--- {title} ---", flush=True)
    begin = perf_counter()
    snapshot = operation()
    print(f"Verified ({(perf_counter()-begin)*1000:.1f} ms)", flush=True)
    describe(snapshot)
    return snapshot


def run(args):
    settings = SerialSettings(port=args.port, baudrate=args.baud,
                              bytesize=int(args.framing[0]), parity=args.framing[1],
                              timeout=args.timeout, write_timeout=args.timeout,
                              dsrdtr=args.dsrdtr)
    transport = SerialTransport(settings)
    with open_identified_device(transport, DeviceRegistry()) as instrument:
        print(f"Model: {instrument.identity.model}; Firmware: {instrument.identity.firmware_version}")
        driver = KeysightE3648Driver(transport, instrument.profile)
        original = step("INITIAL", driver.read_snapshot)
        if original.common_output_enabled is not False:
            raise ControlRejected("Both outputs must be OFF.")
        if original.tracking_enabled or original.trigger_coupled:
            raise ControlRejected("Disable Tracking and trigger coupling first.")
        if any(ch.state.faults or ch.state.regulation_mode != RegulationMode.OFF
               for ch in original.channels):
            raise ControlRejected("Resolve the active condition at the instrument first.")
        # Check all initial conditions before any mutation, with the intended
        # low-voltage test values. Both nominal ranges accept these setpoints.
        for channel, voltage in (("1", 1.0), ("2", 2.0)):
            original.channel(channel).protection.check_setpoints(voltage, 0.1)
        if input("\nBoth loads and external sources disconnected? Type WRITE to change settings: ").strip() != "WRITE":
            print("Cancelled; no settings changed.")
            return
        try:
            step("CH1 set 1 V / 0.1 A",
                 lambda: driver.set_channel_setpoints("1", voltage=1, current=0.1))
            step("CH2 set 2 V / 0.1 A",
                 lambda: driver.set_channel_setpoints("2", voltage=2, current=0.1))
            step("CH1 LOW", lambda: driver.set_channel_range("1", OutputRange.LOW))
            step("CH2 HIGH", lambda: driver.set_channel_range("2", OutputRange.HIGH))
            step("CH1 OVP ON 3 V",
                 lambda: driver.set_channel_ovp("1", enabled=True, voltage=3))
            configured = step("CH2 OVP ON 4 V",
                              lambda: driver.set_channel_ovp("2", enabled=True, voltage=4))
            if args.enable_test:
                print("\nBoth outputs will energize together (CH1 1 V, CH2 2 V).")
                if input("With BOTH outputs unloaded, type ENABLE to test: ").strip() == "ENABLE":
                    enabled = step("COMMON OUTPUT ON", lambda: driver.set_output(True, expected=configured))
                    if any(ch.state.regulation_mode != RegulationMode.CV for ch in enabled.channels):
                        raise ControlRejected("Expected CV on both unloaded channels.")
                else:
                    print("Output ON skipped.")
        finally:
            # Do not keep the outputs energized while waiting for another input.
            print("\n--- COMMON OUTPUT OFF ---", flush=True)
            try:
                begin = perf_counter()
                driver.set_output(False)
                print(f"Shared OUTPUT OFF verified ({(perf_counter()-begin)*1000:.1f} ms).", flush=True)
            except BaseException as cleanup:
                print(f"WARNING: OUTPUT OFF NOT VERIFIED: {cleanup}. Use front panel immediately.",
                      file=sys.stderr, flush=True)
                raise
        final = step("FINAL", driver.read_snapshot)
        if final.common_output_enabled is not False:
            raise ControlRejected("Final shared OUTPUT OFF not confirmed; check front panel.")
    print("\nCompleted. Working settings remain changed; LOCAL requested.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port")
    parser.add_argument("--baud", type=int, default=9600)
    parser.add_argument("--framing", choices=("8N2", "7E2", "7O2"), default="8N2")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--dsrdtr", action="store_true")
    parser.add_argument("--enable-test", action="store_true", help="Offer brief common ON/OFF test")
    args = parser.parse_args()
    print("Close PowerSupplyControl, disconnect BOTH loads and external sources, verify OUTPUT OFF.")
    if input("Type YES to identify and read settings: ").strip().upper() != "YES":
        parser.exit(0, "Cancelled. No commands sent.\n")
    try:
        run(args)
    except (Exception, KeyboardInterrupt) as exc:
        for note in getattr(exc, "__notes__", ()):
            print(note, file=sys.stderr)
        parser.exit(1, f"Stopped: {type(exc).__name__}: {exc}\n"
                    "Check both output states, channel settings and LOCAL at the instrument.\n")


if __name__ == "__main__":
    main()
