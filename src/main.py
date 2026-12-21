import argparse
import sys

from power_supply_control.discovery import open_identified_device
from power_supply_control.drivers.factory import create_driver
from power_supply_control.drivers.base import OutputRange
from power_supply_control.state_reader import acquire_state
from power_supply_control.progress import ReadingProgress, MemoryProgress
from power_supply_control.memory import list_memory, recall_slots
from power_supply_control.registry import DeviceRegistry
from power_supply_control.transport.base import TransportError
from power_supply_control.transport.serial_transport import (
    SerialSettings, SerialTransport, list_ports,
)


def print_progress(event: ReadingProgress | MemoryProgress) -> None:
    bar = "#" * event.completed + "-" * (event.total - event.completed)
    print(f"{event.text:<12} [{bar}] {event.percent:3d}%  {event.description}", flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="PowerSupplyControl — RS-232 identification, control and state memory")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", action="store_true", help="List serial ports without opening them")
    action.add_argument("--port", help="Explicitly selected compatible instrument port, e.g. COM4")
    parser.add_argument("--remote", action="store_true",
                        help="Allow changing the instrument's control mode (REMOTE, then LOCAL on success)")
    parser.add_argument("--baudrate", type=int, default=9600)
    parser.add_argument("--parity", choices=("N", "E", "O"), default="N")
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--dsrdtr", action="store_true", help="Enable DTR/DSR flow control if supported")
    parser.add_argument("--state", action="store_true", help="Read the actual device state after identification")
    parser.add_argument("--display", action="store_true", help="Show acquisition progress on the instrument display during --state")
    parser.add_argument("--set-voltage", type=float, metavar="V", help="Set voltage (output must be OFF)")
    parser.add_argument("--set-current", type=float, metavar="A", help="Set current limit (output must be OFF)")
    parser.add_argument("--range", dest="output_range", choices=("LOW", "HIGH"),
                        type=str.upper, help="Change range (output must be OFF)")
    parser.add_argument("--output", choices=("on", "off"), help="Explicit output control")
    parser.add_argument("--confirm-output-on", action="store_true", help="Authorize enabling the selected instrument")
    parser.add_argument("--expect-voltage", type=float, metavar="V", help="Required expected setpoint for output ON")
    parser.add_argument("--expect-current", type=float, metavar="A", help="Required expected limit for output ON")
    parser.add_argument("--memory", action="store_true", help="List slots and names when supported; never recalls")
    parser.add_argument("--save-slot", type=int, metavar="N", help="Save current OFF state to a selected slot")
    parser.add_argument("--confirm-overwrite", action="store_true", help="Authorize overwriting the selected slot")
    parser.add_argument("--recall-slot", type=int, nargs="+", metavar="N",
                        help="Explicitly restore one or more specified slots; potentially enables output")
    parser.add_argument("--confirm-unloaded", action="store_true",
                        help="Authorize actual recall after physically disconnecting external loads and relay/trigger connections")
    args = parser.parse_args(argv)
    setpoints = args.set_voltage is not None or args.set_current is not None
    mutation = setpoints or args.output_range is not None or args.output is not None
    memory_action = args.memory or args.save_slot is not None or args.recall_slot is not None
    if sum((setpoints, args.output_range is not None, args.output is not None,
            args.memory, args.save_slot is not None, args.recall_slot is not None)) > 1:
        parser.error("Choose one action: setpoints, range, output, memory list, save, or recall.")
    if args.save_slot is not None and not args.confirm_overwrite:
        parser.error("--save-slot requires --confirm-overwrite.")
    if args.confirm_overwrite and args.save_slot is None:
        parser.error("--confirm-overwrite requires --save-slot.")
    if args.recall_slot is not None and not args.confirm_unloaded:
        parser.error("--recall-slot requires --confirm-unloaded; physically disconnect load and relay/trigger connections.")
    if args.confirm_unloaded and args.recall_slot is None:
        parser.error("--confirm-unloaded requires --recall-slot.")
    if args.output == "on":
        if not args.confirm_output_on or args.expect_voltage is None or args.expect_current is None:
            parser.error("--output on requires --confirm-output-on, --expect-voltage and --expect-current.")
    elif args.confirm_output_on or args.expect_voltage is not None or args.expect_current is not None:
        parser.error("Output confirmation and expected values require --output on.")
    if args.list and (mutation or memory_action):
        parser.error("--list cannot change settings.")
    if args.display and not (args.state or mutation or memory_action):
        parser.error("--display requires --state, control operation or memory operation.")
    if args.list and (args.state or args.display or args.remote):
        parser.error("--list does not open a device.")

    try:
        if args.list:
            ports = list_ports()
            if not ports:
                print("No serial ports found.")
            for port, description in ports:
                print(f"{port}: {description}")
            return 0

        if not args.remote:
            parser.error("--port requires --remote to authorize REMOTE/LOCAL mode changes.")

        settings = SerialSettings(
            port=args.port, baudrate=args.baudrate, parity=args.parity,
            bytesize=8 if args.parity == "N" else 7, timeout=args.timeout,
            write_timeout=args.timeout, dsrdtr=args.dsrdtr,
        )
        registry = DeviceRegistry()
        print(f"Connecting to {settings.port} ({settings.baudrate}, "
              f"{settings.bytesize}{settings.parity}{settings.stopbits})...")
        print("DTR/DSR flow control:", "ON" if settings.dsrdtr else "OFF")
        transport = SerialTransport(settings)
        state = None
        locations = None
        recalled = None
        with open_identified_device(transport, registry) as result:
            identity, profile = result.identity, result.profile
            if args.state or mutation or memory_action:
                driver = create_driver(transport, profile)
                if args.memory:
                    locations = list_memory(driver, display=args.display, on_progress=print_progress)
                elif args.save_slot is not None:
                    state = driver.save_memory_slot(args.save_slot, confirm_overwrite=args.confirm_overwrite)
                    print(f"SAVE slot {args.save_slot}: command completed; no SCPI error. "
                          "Stored content is not independently readable.")
                elif args.recall_slot is not None:
                    print("RECALL may restore OUTP ON, protections, relay and trigger settings. "
                          "Output OFF will be requested immediately. Load must be disconnected.", flush=True)
                    recalled = recall_slots(driver, args.recall_slot,
                                            confirm_unloaded=args.confirm_unloaded,
                                            display=args.display, on_progress=print_progress)
                    state = recalled[-1].state
                elif setpoints:
                    state = driver.set_setpoints(voltage=args.set_voltage, current=args.set_current)
                    print("Setpoints verified by readback.")
                elif args.output_range is not None:
                    state = driver.set_range(OutputRange(args.output_range))
                    print("Range verified by readback.")
                elif args.output is not None:
                    enabled = driver.set_output(
                        args.output == "on", expected_voltage=args.expect_voltage,
                        expected_current=args.expect_current,
                    )
                    print(f"Output {'ON' if enabled else 'OFF'} verified by readback.", flush=True)
                if args.state or (args.display and not (args.memory or args.recall_slot is not None)):
                    state = acquire_state(driver, display=args.display, on_progress=print_progress)
        print("\n========== DEVICE IDENTIFIED ==========")
        print(f"Manufacturer: {identity.manufacturer}")
        print(f"Model:        {identity.model}")
        print(f"Serial:       {identity.serial_number}")
        print(f"Firmware:     {identity.firmware_version}")
        print(f"Family:       {profile.family}")
        for channel in profile.channels:
            if profile.channel_count > 1:
                print(f"Channel:      {channel.identifier}")
            for limits in channel.ranges:
                print(f"{(limits.name + ' range:'):<14}{limits.voltage_max:g} V / {limits.current_max:g} A")
        print(f"Memory slots: {profile.memory_locations}")
        if locations is not None:
            print("\n========== MEMORY LOCATIONS ==========")
            print("Slot | Name | Stored configuration")
            for loc in locations:
                name = loc.name if loc.name else ("<unnamed>" if loc.name_supported else "<not supported>")
                print(f"{loc.number:>4} | {name} | UNKNOWN (no non-destructive readback)")
            print("An unnamed slot is not necessarily empty.")
        if recalled is not None:
            print("\n========== RECALLED STATES ==========")
            print("Slot | Range | Voltage (V) | Current (A) | Output after OFF")
            for entry in recalled:
                observed = entry.state
                print(f"{entry.number:>4} | {observed.output_range.value} | "
                      f"{observed.voltage_setpoint:.9g} | {observed.current_limit:.9g} | "
                      f"{'ON' if observed.output_enabled else 'OFF'}")
            print("Observed post-recall states only; original stored OUTP state not read.")
            print("Last recalled settings remain active; original settings were not restored.")
        if state is not None:
            print("\n========== DEVICE STATE ==========")
            print(f"Output:            {'ON' if state.output_enabled else 'OFF'}")
            print(f"Range:             {state.output_range.value}")
            print(f"Voltage setpoint:  {state.voltage_setpoint:.9g} V")
            print(f"Current limit:     {state.current_limit:.9g} A")
            print(f"Measured voltage:  {state.measured_voltage:.9g} V")
            print(f"Measured current:  {state.measured_current:.9g} A")
            print(f"Calculated power:  {state.measured_power:.9g} W")
            print(f"Regulation mode:   {state.regulation_mode.value}")
            print(f"Condition register: {state.condition_register}")
            print(f"Faults:            {', '.join(state.faults) or 'None reported'}")
            print(f"Timestamp (UTC):   {state.timestamp_utc.isoformat()}")
        print("LOCAL command sent; serial connection closed.")
        return 0
    except (TransportError, ValueError, OSError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if args.port:
            print("Instrument state may be unknown. Check the front panel and actual output; "
                  "no automatic retry or setting rollback is performed.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted. Check actual output and control mode on the front panel.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
