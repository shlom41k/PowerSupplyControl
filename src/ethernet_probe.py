"""Read-only TCP SCPI connectivity diagnostic. Does not enter REMOTE mode."""
import argparse
import sys

from power_supply_control.ethernet_probe import identify_ethernet
from power_supply_control.transport.base import TransportError
from power_supply_control.transport.ethernet_transport import EthernetSettings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ip", help="Numeric instrument IP address.")
    parser.add_argument("--port", type=int, default=5025, help="SCPI TCP data port (default: 5025).")
    parser.add_argument("--timeout", type=float, default=3.0,
                        help="Connect, write and response timeout per step, in seconds.")
    args = parser.parse_args(argv)
    try:
        settings = EthernetSettings(args.ip, args.port, args.timeout, args.timeout, args.timeout)
        identity = identify_ethernet(settings)
    except (ValueError, TransportError) as exc:
        print(f"Ethernet identification failed: {exc}", file=sys.stderr)
        return 1
    print(f"Endpoint:     {settings.endpoint}")
    print(f"Manufacturer: {identity.manufacturer}")
    print(f"Model:        {identity.model}")
    print(f"Serial:       {identity.serial_number}")
    print(f"Firmware:     {identity.firmware_version}")
    print("Identification complete; socket closed. No control commands sent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
