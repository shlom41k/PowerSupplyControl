"""Identification-only network diagnostic, independent of legacy RS-232 discovery."""
from .identity import DeviceIdentity
from .transport.ethernet_transport import EthernetSettings, EthernetTransport


def identify_ethernet(settings: EthernetSettings) -> DeviceIdentity:
    """Read *IDN? only and close the data socket, including on failure.

    Do not use open_identified_device(): it sends model-specific REMOTE/LOCAL
    commands and requires a registered driver. A probe is NOT a control session.
    """
    transport = EthernetTransport(settings)
    transport.connect()
    try:
        identity = DeviceIdentity.parse(transport.query("*IDN?"))
    except BaseException:
        try:
            transport.close()
        except Exception:
            pass
        raise
    transport.close()
    return identity


def identify_demo_ethernet(settings: EthernetSettings) -> DeviceIdentity:
    """Deterministic simulated identity; never opens a real network connection."""
    return DeviceIdentity("Keysight Technologies", "N5767A", f"DEMO-LAN-{settings.endpoint}", "DEMO")
