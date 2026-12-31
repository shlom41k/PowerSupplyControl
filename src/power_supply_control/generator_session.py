"""Independent asynchronous 33250A session; never enters PSU automation."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from threading import Lock
import logging
from time import perf_counter

from .drivers.agilent_33250a import (
    GeneratorControlError, GeneratorState, GeneratorMemorySlot,
    _differences,
)
from .identity import DeviceIdentity
from .transport.serial_transport import GeneratorSerialSettings, SerialTransport


LOG = logging.getLogger(__name__)


class GeneratorTraceTransport(SerialTransport):
    """Optional diagnostic SCPI trace; no change to the shared PSU transport."""
    def connect(self):
        LOG.info("OPEN %s", self.settings)
        super().connect()
        LOG.info("OPEN OK")

    def query(self, command):
        start = perf_counter()
        LOG.info("%s > %s", self.settings.port, command)
        try:
            reply = super().query(command)
        except Exception:
            LOG.exception("%s QUERY FAILED", self.settings.port)
            raise
        LOG.info("%s < %r (%.1f ms)", self.settings.port, reply, (perf_counter()-start)*1000)
        return reply

    def write(self, command):
        start = perf_counter()
        LOG.info("%s > %s", self.settings.port, command)
        try:
            super().write(command)
        except Exception:
            LOG.exception("%s WRITE FAILED", self.settings.port)
            raise
        LOG.info("%s WRITE OK (%.1f ms)", self.settings.port, (perf_counter()-start)*1000)


@dataclass(frozen=True, slots=True)
class GeneratorSnapshot:
    identity: DeviceIdentity | None = None
    state: GeneratorState | None = None
    slots: tuple[GeneratorMemorySlot, ...] = ()
    message: str = "Disconnected"
    error: bool = False
    arb_inventory: object | None = None


class GeneratorSession:
    """One driver and one worker thread. No I/O on the Qt thread.

    Requests are deliberately not queued here. The caller may defer one user
    action behind polling, but a pending operation cannot be preempted.
    On an unverified operation, release the port and expose unknown output.
    """
    ACTIONS = frozenset(("connect", "disconnect", "get", "apply", "output", "poll",
                         "refresh", "save", "recall", "trigger", "read_error", "beep", "arb_copy", "arb_delete", "arb_refresh"))

    def __init__(self, settings: GeneratorSerialSettings, *, transport_factory=None):
        self.settings = settings
        from .drivers.agilent_33250a_arb import ArbProductionTransport
        self._factory = transport_factory or ArbProductionTransport
        self._driver = None
        self._snapshot = GeneratorSnapshot()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="33250A")
        self._lock = Lock()
        self._future = None
        self._closed = False

    def submit(self, action, *args):
        if action not in self.ACTIONS:
            raise ValueError("Unknown generator operation.")
        with self._lock:
            if self._closed:
                raise RuntimeError("Generator session closed.")
            if self._future is not None and not self._future.done():
                raise RuntimeError("Generator session is busy.")
            self._future = self._executor.submit(self._execute, action, args)
            return self._future

    def _disconnect(self):
        d, self._driver = self._driver, None
        if d is not None:
            if d.identity is not None and d.transport.is_connected:
                d.close()
            else:
                d.transport.close()
        self._snapshot = GeneratorSnapshot(
            message="Disconnected; output was not changed. Verify at the instrument.")

    def _execute(self, action, args):
        from .drivers.agilent_33250a_integrated import Integrated33250ADriver, ArbRejected
        try:
            if action == "disconnect":
                self._disconnect()
                return self._snapshot
            if action == "connect":
                if self._driver is not None:
                    raise GeneratorControlError("Already connected.")
                self._driver = d = Integrated33250ADriver(self._factory(self.settings), allow_control=True)
                identity = d.connect()
                d.refresh_inventory()
                state = d.get()
                slots = d.refresh_slots()
                self._snapshot = GeneratorSnapshot(identity, state, slots, "Connected and read back.", arb_inventory=d.inventory)
                return self._snapshot
            d = self._driver
            if d is None:
                raise GeneratorControlError("Not connected.")
            s = replace(self._snapshot, error=False)
            if action == "poll":
                enabled = d.read_output()
                # If the physical output changed, read fresh settings rather
                # than presenting a newly enabled output with old parameters.
                if enabled != s.state.output_enabled:
                    self._snapshot = replace(s, state=d.get(), message="Output state changed on instrument.")
                else:
                    self._snapshot = replace(s, message="")
                self._snapshot = replace(self._snapshot, arb_inventory=d.inventory)
                return self._snapshot
            if action == "get":
                self._snapshot = replace(s, state=d.get(), message="Settings read back.")
            elif action == "apply":
                self._snapshot = replace(s, state=d.apply(args[0], replace_volatile=args[1] if len(args)>1 else False), message="Settings applied and verified.")
            elif action == "output":
                enabled, expected = args
                d.set_output(enabled, expected_settings=expected if enabled else None)
                self._snapshot = replace(s, state=d.last_state or replace(s.state, output_enabled=enabled),
                                         message=f"OUTPUT {'ON' if enabled else 'OFF'} confirmed.")
            elif action == "refresh":
                d.refresh_inventory()
                self._snapshot = replace(s, state=d.get(), slots=d.refresh_slots(), message="Configuration and ARB catalogs read without recall.")
            elif action == "save":
                slot, expected = args
                actual = d.get()
                if actual.output_enabled or _differences(expected, actual.settings):
                    raise GeneratorControlError("Settings/output changed; use Get before Save.")
                updated = d.save(slot)
                slots = tuple(updated if entry.number == slot else entry for entry in s.slots)
                self._snapshot = replace(s, state=actual, slots=slots, message=f"Slot {slot} saved.")
            elif action == "recall":
                slot, confirmed = args
                self._snapshot = replace(s, state=d.recall(slot, confirm_disconnected=confirmed),
                                         message=f"Slot {slot} recalled; OUTPUT OFF confirmed.")
            elif action == "arb_copy":
                attr = d.store_volatile(args[0])
                self._snapshot = replace(s, message=f"ARB {attr.name} stored and verified; select it with Set.")
            elif action == "arb_delete":
                state = d.delete_stored(*args)
                self._snapshot = replace(s, state=state, message=f"ARB {args[0]} deleted and verified.")
            elif action == "arb_refresh":
                d.refresh_inventory()
                self._snapshot = replace(s, state=d.get(), message="ARB catalog read; saved configurations unchanged.")
            elif action == "trigger":
                d.trigger()
                self._snapshot = replace(s, state=d.last_state, message="BUS trigger sent; timing is not measured.")
            elif action == "beep":
                d.say_beep()
                self._snapshot = replace(s, message="BEEP sent; listen at the instrument.")
            elif action == "read_error":
                error = d.read_error()
                self._snapshot = replace(s, message=f"SCPI {error.code}: {error.message}")
            self._snapshot = replace(self._snapshot, arb_inventory=d.inventory)
            return self._snapshot
        except ArbRejected as exc:
            # A preflight did not write any settings. Re-read to handle a
            # front-panel/catalog change without hiding stale output or data.
            try:
                d = self._driver
                d.refresh_inventory(full=False)
                state = d.get()
                self._snapshot = replace(self._snapshot, state=state, message=str(exc),
                                         error=True, arb_inventory=d.inventory)
                return self._snapshot
            except Exception as read_exc:
                return self._failed(action, read_exc)
        except Exception as exc:
            return self._failed(action, exc)

    def _failed(self, action, exc):
        # No automatic reconnect or speculative OFF on a failed link.
        # The tested driver performs its own best-effort OFF where appropriate.
        detail = f"{type(exc).__name__}: {exc}"
        LOG.info("Operation %s failed: %s", action, detail)
        try:
            self._disconnect()
        except Exception as close_exc:
            detail += f"; cleanup: {close_exc}"
        self._snapshot = GeneratorSnapshot(message=detail + ". Check physical output and LOCAL.", error=True)
        return self._snapshot

    def close(self):
        """External event-loop termination: settle active I/O then return LOCAL."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            future = self._executor.submit(self._execute, "disconnect", ())
        try:
            return future.result()
        finally:
            self._executor.shutdown(wait=True)
