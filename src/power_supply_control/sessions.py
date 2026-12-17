"""Persistent, independent device sessions; no Qt dependency."""

from concurrent.futures import Future
from dataclasses import dataclass, replace
from enum import StrEnum
from math import isfinite
from threading import Condition, RLock, Thread
from time import monotonic, sleep
from typing import Callable, Sequence
import os
import re

from .discovery import open_identified_device
from .drivers.base import (
    ControlRejected, DeviceState, MemorySlotInfo,
    OutputRange, PowerSupplyDriver,
)
from .drivers.factory import create_driver
from .identity import DeviceIdentity
from .memory import ConfigurationObservation, RecalledSlot, list_memory, recall_slots
from .progress import MemoryProgress, ReadingProgress
from .recording import Recording
from .registry import DeviceProfile, DeviceRegistry
from .state_reader import acquire_state
from .transport.base import Transport
from .transport.serial_transport import SerialSettings, SerialTransport


class SessionStatus(StrEnum):
    CONNECTING = "CONNECTING"
    READY = "READY"
    DISCONNECTING = "DISCONNECTING"
    DISCONNECTED = "DISCONNECTED"
    ERROR = "ERROR"


class SessionUnavailable(RuntimeError):
    """No session is available for the requested operation."""


class SessionBusy(SessionUnavailable):
    """One user operation is already scheduled or running."""


@dataclass(frozen=True, slots=True)
class SessionSnapshot:
    port: str
    status: SessionStatus
    identity: DeviceIdentity | None = None
    profile: DeviceProfile | None = None
    state: DeviceState | None = None
    memory: tuple[MemorySlotInfo, ...] = ()
    progress: ReadingProgress | MemoryProgress | None = None
    operation: str | None = None
    error: str | None = None
    samples: int = 0
    configurations: tuple[ConfigurationObservation, ...] = ()

    @property
    def state_is_current(self) -> bool:
        # A busy, disconnected, or failed session must not present old values
        # as a current output state. Timestamps also tell the UI how old a sample is.
        return self.status == SessionStatus.READY and self.operation is None and self.state is not None


def canonical_port(port: str) -> str:
    port = port.strip()
    if not port:
        raise ValueError("Port must not be empty.")
    # Treat COM35, com35, and the Windows device-path form as the same port.
    prefix = "\\\\.\\"
    candidate = port[len(prefix):] if port.startswith(prefix) else port
    match = re.fullmatch(r"COM([0-9]+)", candidate, flags=re.IGNORECASE)
    if match:
        number = int(match[1])
        if number == 0:
            raise ValueError("COM port number must be positive.")
        return f"COM{number}"
    return os.path.realpath(port) if os.path.isabs(port) else port


@dataclass(slots=True)
class _Result:
    value: object = None
    state: DeviceState | None = None
    memory: tuple[MemorySlotInfo, ...] | None = None


@dataclass(slots=True)
class _Request:
    name: str
    run: Callable[[PowerSupplyDriver], _Result]
    future: Future


class DeviceSession:
    """One owner thread for the transport, driver and all instrument operations.

    Snapshot reads and command submission do not perform serial I/O. A Future can
    be polled by a GUI timer; completion callbacks may run on the worker and must
    not block or call join(). At most one user command is outstanding per device.
    """

    def __init__(self, settings: SerialSettings, registry: DeviceRegistry,
                 transport_factory: Callable[[SerialSettings], Transport],
                 *, poll_interval: float, display: bool, refresh_on_connect: bool = False):
        self.settings = settings
        self._registry = registry
        self._transport_factory = transport_factory
        self._interval = poll_interval
        self._display = display
        self._refresh_on_connect = refresh_on_connect
        self._condition = Condition(RLock())
        self.recording = Recording(gap_seconds=max(5.0, poll_interval*3))
        self._snapshot = SessionSnapshot(settings.port, SessionStatus.CONNECTING,
                                         operation="Connect")
        self._stop = False
        self._request: _Request | None = None
        self._running = False
        self._thread = Thread(target=self._worker, name=f"PowerSupply-{settings.port}", daemon=False)

    @property
    def snapshot(self) -> SessionSnapshot:
        with self._condition:
            return self._snapshot

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def _start(self) -> None:
        self._thread.start()

    def _publish(self, **changes) -> None:
        with self._condition:
            previous = self._snapshot
            self._snapshot = replace(previous, **changes)
            current = self._snapshot
            if current.status != SessionStatus.READY:
                self.recording.stop()
            elif current.samples > previous.samples and current.state is not None:
                state = current.state
                self.recording.append(state.timestamp_utc.timestamp(),
                                      state.measured_voltage, state.measured_current)
            self._condition.notify_all()

    def start_recording(self) -> None:
        with self._condition:
            if self._stop or self._snapshot.status != SessionStatus.READY:
                raise SessionUnavailable("Recording requires a connected device.")
            self.recording.start()

    def stop_recording(self) -> None:
        self.recording.stop()

    def clear_recording(self) -> None:
        self.recording.clear()

    def _progress(self, event: ReadingProgress | MemoryProgress) -> None:
        self._publish(progress=event)

    def request_disconnect(self) -> None:
        """Stop after the currently executing bounded operation; cancel queued work."""
        pending = None
        with self._condition:
            if self._snapshot.status in (SessionStatus.ERROR, SessionStatus.DISCONNECTED):
                return
            self._stop = True
            pending, self._request = self._request, None
            self._publish(status=SessionStatus.DISCONNECTING, progress=None)
        if pending is not None:
            pending.future.cancel()

    def join(self, timeout: float | None = None) -> bool:
        """Wait for worker exit (and serial close). Not for use on the GUI thread."""
        self._thread.join(timeout)
        return not self.alive

    def _submit(self, name: str, fn: Callable[[PowerSupplyDriver], _Result]) -> Future:
        with self._condition:
            if self._stop or self._snapshot.status != SessionStatus.READY:
                raise SessionUnavailable(f"{self.settings.port}: session is not READY.")
            if self._request is not None or self._running:
                raise SessionBusy(f"{self.settings.port}: another command is in progress.")
            future = Future()
            self._request = _Request(name, fn, future)
            self._publish(operation=name, error=None, progress=None)
            return future

    @staticmethod
    def _state_result(state: DeviceState) -> _Result:
        return _Result(value=state, state=state)

    def refresh(self) -> Future[DeviceState]:
        return self._submit("Read state", lambda d: self._state_result(d.read_state()))

    def set_setpoints(self, *, voltage: float | None = None,
                      current: float | None = None, allow_live: bool = False,
                      expected_output: bool | None = None,
                      expected_range: OutputRange | None = None) -> Future[DeviceState]:
        return self._submit("Setpoints", lambda d: self._state_result(
            d.set_setpoints(voltage=voltage, current=current, allow_live=allow_live,
                            expected_output=expected_output, expected_range=expected_range)))

    def set_range(self, output_range: OutputRange) -> Future[DeviceState]:
        return self._submit("Range", lambda d: self._state_result(d.set_range(output_range)))

    def set_output(self, enabled: bool, *, confirm_output_on: bool = False,
                   expected_voltage: float | None = None,
                   expected_current: float | None = None,
                   expected_range: OutputRange | None = None) -> Future[DeviceState]:
        if not isinstance(enabled, bool):
            raise ControlRejected("Output state must be a Boolean.")
        if enabled and confirm_output_on is not True:
            raise ControlRejected("Enabling output requires explicit confirmation.")
        return self._submit("Output ON" if enabled else "Output OFF",
                            lambda d: self._state_result(d.set_output_state(
                                enabled, expected_voltage=expected_voltage,
                                expected_current=expected_current, expected_range=expected_range)))

    def read_memory(self, *, display: bool = False) -> Future[tuple[MemorySlotInfo, ...]]:
        def run(d: PowerSupplyDriver) -> _Result:
            slots = tuple(list_memory(d, display=display, on_progress=self._progress))
            return _Result(value=slots, memory=slots)
        return self._submit("Read memory names", run)

    def _forget_observations(self, slots: Sequence[int]) -> None:
        with self._condition:
            remaining = tuple(item for item in self._snapshot.configurations
                              if item.number not in slots)
            self._publish(configurations=remaining)

    def _remember_observation(self, slot: int, state: DeviceState, source: str) -> None:
        with self._condition:
            records = {item.number: item for item in self._snapshot.configurations}
            records[slot] = ConfigurationObservation.from_state(slot, state, source)
            self._publish(configurations=tuple(records[n] for n in sorted(records)))

    def save_slot(self, slot: int, *, confirm_overwrite: bool = False) -> Future[DeviceState]:
        def run(d: PowerSupplyDriver) -> _Result:
            # A failed overwrite can leave content uncertain. Drop previous observation.
            if confirm_overwrite is True:
                self._forget_observations((slot,))
            state = d.save_memory_slot(slot, confirm_overwrite=confirm_overwrite)
            self._remember_observation(slot, state, "save")
            return self._state_result(state)
        return self._submit("Save slot", run)

    def recall_slots(self, slots: Sequence[int], *, confirm_unloaded: bool = False,
                     display: bool = False) -> Future[tuple[RecalledSlot, ...]]:
        selected = tuple(slots)
        def run(d: PowerSupplyDriver) -> _Result:
            if confirm_unloaded is True:
                self._forget_observations(selected)
            result = tuple(recall_slots(d, selected, confirm_unloaded=confirm_unloaded,
                                        display=display, on_progress=self._progress,
                                        on_slot=lambda r: self._remember_observation(
                                            r.number, r.state, "recall")))
            return _Result(value=result, state=result[-1].state)
        return self._submit("Recall slots", run)

    def _scan_configurations(self, d: PowerSupplyDriver, *, display: bool) -> _Result:
        slots = tuple(range(1, d.profile.memory_locations + 1))
        self._forget_observations(slots)

        def before_slot(slot: int) -> None:
            with self._condition:
                if self._stop:
                    raise ControlRejected("Configuration refresh cancelled.")

        def completed(r: RecalledSlot) -> None:
            self._remember_observation(r.number, r.state, "recall")
            info = d.read_memory_slot(r.number)
            with self._condition:
                names = {item.number: item for item in self._snapshot.memory}
                names[info.number] = info
                self._publish(memory=tuple(names[n] for n in sorted(names)))

        result = tuple(recall_slots(d, slots, confirm_unloaded=True,
                                    display=display, on_progress=self._progress,
                                    on_slot=completed, before_slot=before_slot))
        # Every recalled slot was verified OFF. Do not enable the output.
        self._publish(operation="Set voltage to zero", progress=None)
        state = d.set_setpoints(voltage=0.0, expected_output=False,
                                expected_range=result[-1].state.output_range)
        return _Result(value=result, state=state)

    def refresh_configurations(self, *, confirm_unloaded: bool = False,
                               display: bool = True) -> Future[tuple[RecalledSlot, ...]]:
        if confirm_unloaded is not True:
            raise ControlRejected("Explicit unloaded-bench confirmation required.")
        return self._submit("Refresh configurations",
                            lambda d: self._scan_configurations(d, display=display))

    def say_hello(self) -> Future[bool]:
        def run(d: PowerSupplyDriver) -> _Result:
            if not d.show_message("HELLO WORLD"):
                raise ControlRejected("Instrument display is OFF; it was not enabled automatically.")
            try:
                sleep(1.0)
            finally:
                d.clear_message()
            return _Result(value=True, state=d.read_state())
        return self._submit("Say Hello", run)

    def say_beep(self) -> Future[None]:
        def run(d: PowerSupplyDriver) -> _Result:
            shown = d.show_message("BEEP")
            try:
                d.beep()
                if shown:
                    sleep(1.0)
            finally:
                if shown:
                    d.clear_message()
            return _Result(state=d.read_state())
        return self._submit("Say BEEP", run)

    def _finish_request(self, req: _Request, result: _Result | None,
                        error: Exception | None) -> None:
        with self._condition:
            self._running = False
            updates = dict(operation=None, progress=None)
            if error is not None:
                updates["error"] = str(error)
            if result is not None:
                if result.state is not None:
                    updates["state"] = result.state
                    updates["samples"] = self._snapshot.samples + 1
                if result.memory is not None:
                    updates["memory"] = result.memory
            self._publish(**updates)
        # Completing a Future may invoke arbitrary callbacks; never hold locks.
        if error is None:
            req.future.set_result(result.value)
        else:
            req.future.set_exception(error)

    def _initialise(self, driver: PowerSupplyDriver) -> None:
        self._publish(operation="Read initial state")
        state = acquire_state(driver, display=self._display, on_progress=self._progress)
        with self._condition:
            if self._stop:
                return
        warning = None
        if self._refresh_on_connect and not state.output_enabled:
            self._publish(operation="Refresh configurations", progress=None)
            try:
                result = self._scan_configurations(driver, display=self._display)
            except ControlRejected:
                with self._condition:
                    if self._stop:
                        return
                raise
            state = result.state
            slots = self.snapshot.memory
        else:
            # An ordinary connection is non-destructive. Never scan an already ON supply.
            self._publish(operation="Read memory names", progress=None)
            slots = tuple(list_memory(driver, display=self._display, on_progress=self._progress))
            if self._refresh_on_connect:
                warning = "Auto-refresh skipped: output already ON. Switch OFF before refresh."
        with self._condition:
            if not self._stop:
                self._publish(status=SessionStatus.READY, state=state, memory=slots,
                              samples=1, operation=None, progress=None, error=warning)

    def _process(self, driver: PowerSupplyDriver) -> None:
        next_poll = monotonic() + self._interval
        while True:
            with self._condition:
                while not self._stop and self._request is None:
                    remaining = next_poll - monotonic()
                    if remaining <= 0:
                        break
                    self._condition.wait(remaining)
                if self._stop:
                    return
                request, self._request = self._request, None
                if request is not None:
                    # This transition is atomic with respect to request_disconnect.
                    if not request.future.set_running_or_notify_cancel():
                        self._publish(operation=None, progress=None)
                        continue
                    self._running = True

            if request is None:
                # Poll without display messages or artificial timing delays.
                # User commands submitted during this read run after it completes.
                state = driver.read_state()
                self._publish(state=state, samples=self.snapshot.samples + 1)
            else:
                try:
                    result = request.run(driver)
                except ControlRejected as exc:
                    # A guard rejected a command; refresh actual state before exposing
                    # controls again. If refresh fails, transition to a fatal error.
                    try:
                        state = driver.read_state()
                    except Exception as refresh_error:
                        self._fatal_request(request, refresh_error)
                        raise
                    self._finish_request(request, self._state_result(state), exc)
                except Exception as exc:
                    self._fatal_request(request, exc)
                    raise
                else:
                    self._finish_request(request, result, None)
            # No catch-up burst / overlapping polling when an operation takes longer.
            next_poll = monotonic() + self._interval

    def _fatal_request(self, request: _Request, exc: Exception) -> None:
        # Block new work before notifying the failing Future.
        with self._condition:
            self._stop = True
            self._running = False
            self._publish(status=SessionStatus.DISCONNECTING, state=None, operation=None,
                          progress=None, error=str(exc))
        request.future.set_exception(exc)

    def _worker(self) -> None:
        error = None
        try:
            transport = self._transport_factory(self.settings)
            with self._condition:
                if self._stop:
                    return
            with open_identified_device(transport, self._registry) as device:
                self._publish(identity=device.identity, profile=device.profile)
                with self._condition:
                    if self._stop:
                        return
                try:
                    driver = create_driver(transport, device.profile)
                    self._initialise(driver)
                    self._process(driver)
                except Exception as exc:
                    with self._condition:
                        self._stop = True
                        self._publish(status=SessionStatus.DISCONNECTING, state=None,
                                      operation=None, progress=None, error=str(exc))
                    raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            # A poll can fail with a user command pending. Fail/cancel that Future
            # without executing it; no automatic reconnect or deferred replay.
            with self._condition:
                self._stop = True
                pending, self._request = self._request, None
                self._running = False
                self._publish(status=SessionStatus.ERROR if error else SessionStatus.DISCONNECTED,
                              state=None, operation=None, progress=None, error=error)
            if pending is not None and pending.future.set_running_or_notify_cancel():
                pending.future.set_exception(SessionUnavailable(
                    error or "Session closed before command execution."))


class DeviceManager:
    """Reserve COM ports, start independent sessions and coordinate shutdown."""

    def __init__(self, *, registry: DeviceRegistry | None = None,
                 transport_factory: Callable[[SerialSettings], Transport] = SerialTransport,
                 poll_interval: float = 1.0):
        if not isfinite(poll_interval) or poll_interval < 0.1:
            raise ValueError("Poll interval must be finite and at least 0.1 s.")
        self._registry = registry or DeviceRegistry()
        self._transport_factory = transport_factory
        self._interval = poll_interval
        self._lock = RLock()
        self._sessions: dict[str, DeviceSession] = {}
        self._closed = False

    def connect(self, settings: SerialSettings, *, allow_remote: bool = False,
                display: bool = True, refresh_on_connect: bool = False) -> DeviceSession:
        if allow_remote is not True:
            raise ControlRejected("Connection requires permission to switch REMOTE/LOCAL mode.")
        port = canonical_port(settings.port)
        with self._lock:
            if self._closed:
                raise SessionUnavailable("Device manager is closed.")
            previous = self._sessions.get(port)
            if previous is not None and previous.alive:
                raise SessionUnavailable(f"{port}: a session already owns this port.")
            session = DeviceSession(replace(settings, port=port), self._registry,
                                    self._transport_factory, poll_interval=self._interval,
                                    display=display, refresh_on_connect=refresh_on_connect)
            self._sessions[port] = session
            session._start()
            return session

    def get(self, port: str) -> DeviceSession:
        with self._lock:
            key = canonical_port(port)
            try:
                return self._sessions[key]
            except KeyError as exc:
                raise SessionUnavailable(f"{key}: no session.") from exc

    def snapshots(self) -> tuple[SessionSnapshot, ...]:
        with self._lock:
            sessions = tuple(self._sessions.values())
        return tuple(s.snapshot for s in sessions)

    def disconnect(self, port: str) -> None:
        self.get(port).request_disconnect()

    def request_close(self) -> None:
        """Non-blocking shutdown initiation; GUI may poll snapshots/alive thereafter."""
        with self._lock:
            self._closed = True
            sessions = tuple(self._sessions.values())
        for session in sessions:
            session.request_disconnect()

    def close(self, timeout: float | None = None) -> tuple[str, ...]:
        """Wait for all workers after requesting stop on all first.

        Returns still-running ports on timeout; never force-terminates threads.
        Disconnect sends LOCAL on a recognized healthy connection, not OUTP OFF.
        """
        self.request_close()
        with self._lock:
            sessions = tuple(self._sessions.values())
        deadline = None if timeout is None else monotonic() + timeout
        for session in sessions:
            remaining = None if deadline is None else max(0.0, deadline - monotonic())
            session.join(remaining)
        return tuple(s.settings.port for s in sessions if s.alive)
