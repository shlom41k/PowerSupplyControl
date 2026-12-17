from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from .identity import DeviceIdentity
from .registry import DeviceProfile, DeviceRegistry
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
