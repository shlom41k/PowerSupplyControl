from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from .identity import DeviceIdentity
from .registry import DeviceProfile, DeviceRegistry, UnsupportedDevice
from .transport.base import Transport


@dataclass(frozen=True, slots=True)
class DiscoveredDevice:
    identity: DeviceIdentity
    profile: DeviceProfile


@contextmanager
def open_identified_device(
    transport: Transport, registry: DeviceRegistry
) -> Iterator[DiscoveredDevice]:
    """Own a diagnostic connection for one user-selected known instrument port."""
    transport.connect()
    recognized = False
    completed = False
    try:
        transport.write("SYST:REM")
        identity = DeviceIdentity.parse(transport.query("*IDN?"))
        profile = registry.resolve(identity)
        if profile.family == "N5700":
            raise UnsupportedDevice("N5700 is supported via Ethernet only.")
        recognized = True
        yield DiscoveredDevice(identity, profile)
        completed = True
    finally:
        if recognized:
            if completed:
                # Propagate cleanup errors on successful acquisitions.
                try:
                    transport.write("SYST:LOC")
                finally:
                    transport.close()
            else:
                # Do not mask the original acquisition error during cleanup.
                try:
                    transport.write("SYST:LOC")
                except Exception:
                    pass
                try:
                    transport.close()
                except Exception:
                    pass
        else:
            try:
                transport.close()
            except Exception:
                pass


def identify_device(transport: Transport, registry: DeviceRegistry) -> DiscoveredDevice:
    """Backward-compatible identification-only diagnostic."""
    with open_identified_device(transport, registry) as device:
        return device


@contextmanager
def open_ethernet_identified_device(transport: Transport, registry: DeviceRegistry):
    """Identify first; use N5700-specific remote/local commands only on a known model."""
    transport.connect()
    remote = False
    completed = False
    try:
        identity = DeviceIdentity.parse(transport.query("*IDN?"))
        profile = registry.resolve(identity)
        if profile.family != "N5700":
            raise UnsupportedDevice(f"{profile.model}: no Ethernet control driver.")
        # REM leaves front-panel controls accessible; do not lock the panel.
        remote = True
        transport.write("SYST:COMM:RLST REM")
        if transport.query("SYST:COMM:RLST?").strip().upper() not in ("REM", "REMOTE"):
            raise UnsupportedDevice("N5700 remote state could not be confirmed.")
        yield DiscoveredDevice(identity, profile)
        completed = True
    finally:
        try:
            if remote:
                transport.write("SYST:COMM:RLST LOC")
                if transport.query("SYST:COMM:RLST?").strip().upper() not in ("LOC", "LOCAL"):
                    raise RuntimeError("N5700 LOCAL state not confirmed.")
        except Exception:
            if completed:
                raise
        finally:
            try:
                transport.close()
            except Exception:
                if completed:
                    raise
