"""Stage 2: read full and short multi-channel snapshots from an unloaded E3648A.

Disconnect the main application, remove both loads and verify OUTPUT OFF.
Only queries, remote/local mode and verified channel-selection commands.
"""
import argparse
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.discovery import open_identified_device
from power_supply_control.drivers.keysight_e3648_readonly import E3648ReadOnlyReader
from power_supply_control.registry import DeviceRegistry
from power_supply_control.transport.serial_transport import SerialSettings, SerialTransport


def describe(snapshot):
    print(f"Shared output: {'ON' if snapshot.common_output_enabled else 'OFF'}"
          f" | Tracking: {snapshot.tracking_enabled} | Trigger coupling: {snapshot.trigger_coupled}")
    for observation in snapshot.channels:
        s, p = observation.state, observation.protection
        print(f"CH{observation.channel_id}: {s.output_range.value} | "
              f"set {s.voltage_setpoint:g} V / {s.current_limit:g} A | "
              f"meas {s.measured_voltage:+.6f} V / {s.measured_current:+.6f} A | "
              f"P {s.measured_power:+.6f} W | mode {s.regulation_mode.value} | "
              f"OVP {'ON' if p.ovp_enabled else 'OFF'} {p.ovp_voltage:g} V")
        print(f"      status {s.condition_register}; faults {s.faults or 'none'}"
              f"; sample {s.timestamp_utc.isoformat(timespec='milliseconds')}"
              f"; settings {observation.settings_timestamp_utc.isoformat(timespec='milliseconds')}")


def run(args):
    settings = SerialSettings(port=args.port, baudrate=args.baud,
                              bytesize=int(args.framing[0]), parity=args.framing[1],
                              timeout=args.timeout, write_timeout=args.timeout,
                              dsrdtr=args.dsrdtr)
    transport = SerialTransport(settings)
    with open_identified_device(transport, DeviceRegistry()) as device:
        print(f"Model: {device.identity.model}; Firmware: {device.identity.firmware_version}")
        reader = E3648ReadOnlyReader(transport, device.profile)
        for index in range(1 + args.fast_samples):
            before_queries, before_writes = reader.query_count, reader.write_count
            started = perf_counter()
            if index == 0:
                observation = reader.read_snapshot()
                title = "FULL"
            else:
                observation = reader.read_fast_snapshot()
                title = f"FAST {index}"
            elapsed = (perf_counter() - started) * 1000
            print(f"\n--- {title}: {elapsed:.1f} ms; "
                  f"{reader.query_count-before_queries} queries, "
                  f"{reader.write_count-before_writes} channel writes ---")
            describe(observation)
    print("\nCompleted. Original channel restored and LOCAL requested.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port")
    parser.add_argument("--baud", type=int, default=9600)
    parser.add_argument("--framing", choices=("8N2", "7E2", "7O2"), default="8N2")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--dsrdtr", action="store_true")
    parser.add_argument("--fast-samples", type=int, choices=range(0, 11), default=3)
    args = parser.parse_args()
    print("Disconnect main application and both loads; physically verify both outputs OFF.")
    if input("Type YES to proceed: ").strip().upper() != "YES":
        parser.exit(0, "Cancelled; no instrument commands sent.\n")
    try:
        run(args)
    except (Exception, KeyboardInterrupt) as exc:
        parser.exit(1, f"Stopped: {type(exc).__name__}: {exc}\n"
                    "Verify selected channel, OUTPUT OFF and LOCAL on the front panel.\n")


if __name__ == "__main__":
    main()
