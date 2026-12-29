"""Background sequence coordinator. No Qt, transport or SCPI dependencies.

The backend owns reservations and verified I/O. Waits are coordinated here
so every participant is checked throughout a delay or regulation wait.
"""
from concurrent.futures import Future
from dataclasses import dataclass, replace
from enum import StrEnum
from threading import Event, RLock, Thread
from time import monotonic
from typing import Callable, Protocol

from .model import Action, Plan, Step, Target


class Rejected(ValueError):
    """Preflight refused; no instrument writes were performed."""


class SequenceFault(RuntimeError):
    """Execution cannot continue safely."""


class _Stopped(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Confirmation:
    target: Target
    action: Action
    verified: bool
    output_enabled: bool | None


@dataclass(frozen=True, slots=True)
class OffResult:
    instrument: str
    confirmed: bool
    detail: str = ""


class Lease(Protocol):
    """Exclusive ownership of every instrument touched by a plan.

    Calls must be bounded. apply checks cancellation before submission and
    returns only after verified readback (using instrument-specific tolerance).
    check_health is non-mutating and detects faults, trips, lost sessions or
    invalid/contradictory state, including faults on other channels.
    force_off cancels/drains pending enables, then attempts/verifies shutdown
    for EVERY reserved instrument independently, even if some fail.
    """
    def apply(self, step: Step, stop: Event) -> Confirmation: ...
    def check_health(self) -> None: ...
    def cv_ready(self, target: Target) -> bool: ...
    def force_off(self) -> tuple[OffResult, ...]: ...
    def release(self) -> None: ...


class Backend(Protocol):
    def reserve(self, plan: Plan) -> Lease:
        """Atomically reserve and preflight ALL steps before any mutation.
        On exception, release any partial reservation; no writes."""
        ...


class Phase(StrEnum):
    IDLE = "IDLE"
    PREPARING = "PREPARING"
    RUNNING = "RUNNING"
    WAITING_USER = "WAITING FOR USER"
    STOPPING = "STOPPING"
    COMPLETED = "COMPLETED"
    STOPPED = "STOPPED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"


@dataclass(frozen=True, slots=True)
class Progress:
    phase: Phase = Phase.IDLE
    total_cycles: int | None = 0
    completed_cycles: int = 0
    step: Step | None = None
    step_number: int = 0  # one-based inside a cycle; zero for setup
    elapsed_s: float = 0.0
    error: str = ""
    off_results: tuple[OffResult, ...] = ()
    event_errors: int = 0

    @property
    def off_verified(self) -> bool:
        return bool(self.off_results) and all(r.confirmed is True for r in self.off_results)


@dataclass(frozen=True, slots=True)
class SequenceEvent:
    name: str
    progress: Progress


class SequenceEngine:
    """One run at a time. UI code may read snapshots and request STOP.
    Use the returned Future for completion, not blocking waits on a GUI thread.
    Event sink runs on the coordinator; keep it non-blocking. No event history
    is retained (continuous profiles do not accumulate cycle objects).
    """
    def __init__(self, backend: Backend, *, event_sink: Callable[[SequenceEvent], None] | None = None,
                 clock=monotonic, wait=None):
        self._backend = backend
        self._sink = event_sink
        self._clock = clock
        self._wait = wait or (lambda stop, seconds: stop.wait(seconds))
        self._lock = RLock()
        self._stop = Event()
        self._advance = Event()
        self._progress = Progress()
        self._active = False
        self._start_time = 0.0

    @property
    def snapshot(self) -> Progress:
        with self._lock:
            if self._active:
                return replace(self._progress, elapsed_s=max(0.0, self._clock()-self._start_time))
            return self._progress

    def start(self, plan: Plan) -> Future[Progress]:
        if not isinstance(plan, Plan):
            raise TypeError("Expected a validated Plan.")
        with self._lock:
            if self._active:
                raise RuntimeError("A sequence is already running.")
            self._active = True
            self._stop = Event()
            self._advance = Event()
            self._start_time = self._clock()
            self._progress = Progress(phase=Phase.PREPARING, total_cycles=plan.repeats)
            result = Future()
            # The Future cannot cancel an already-started profile. STOP is the
            # only supported cancellation, so cleanup always runs.
            result.set_running_or_notify_cancel()
            worker = Thread(target=self._run, args=(plan, result), name="PSC-Sequence", daemon=False)
            try:
                worker.start()
            except BaseException:
                self._active = False
                self._progress = Progress(phase=Phase.FAILED, error="Could not start sequence worker.")
                raise
            return result

    def request_stop(self) -> bool:
        with self._lock:
            if not self._active or self._progress.phase not in (Phase.PREPARING, Phase.RUNNING, Phase.WAITING_USER):
                return False
            self._stop.set()
            self._advance.set()  # wake an indefinite manual wait immediately
            return True

    def request_next_step(self, completed_cycles: int, step_number: int) -> bool:
        """Consume one explicit WAIT USER at the cycle/row displayed to the caller.

        No early, repeated or stale click can be queued for the next wait.
        Timed dwell, CV checks and already dispatched commands cannot be skipped.
        """
        with self._lock:
            p = self._progress
            if (not self._active or self._stop.is_set()
                    or p.phase != Phase.WAITING_USER
                    or (p.completed_cycles, p.step_number) != (completed_cycles, step_number)
                    or self._advance.is_set()):
                return False
            # Close the acceptance window before waking the coordinator.
            self._progress = replace(p, phase=Phase.RUNNING)
            self._advance.set()
            return True

    def _publish(self, event=None, **changes):
        with self._lock:
            self._progress = replace(self._progress,
                elapsed_s=max(0.0, self._clock()-self._start_time), **changes)
            snapshot = self._progress
        if event and self._sink:
            try:
                self._sink(SequenceEvent(event, snapshot))
            except Exception:
                with self._lock:
                    self._progress = replace(self._progress, event_errors=self._progress.event_errors+1)

    def _check(self, lease):
        if self._stop.is_set():
            raise _Stopped()
        lease.check_health()
        if self._stop.is_set():
            raise _Stopped()

    def _dwell(self, lease, seconds):
        deadline = self._clock() + seconds
        while True:
            self._check(lease)
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            self._wait(self._stop, min(remaining, 0.05))

    def _wait_for_user(self, lease):
        # Open a new, non-queued acceptance window. STOP wins even if it
        # arrives concurrently with Continue or between two manual waits.
        with self._lock:
            if self._stop.is_set():
                raise _Stopped()
            self._advance.clear()
        self._publish("waiting_for_user", phase=Phase.WAITING_USER)
        while True:
            self._check(lease)
            if self._advance.is_set():
                self._check(lease)
                self._publish("step_confirmed", phase=Phase.RUNNING)
                return
            # Device polling stays active; health is checked throughout the
            # hold. Either Next step or STOP wakes this event immediately.
            self._wait(self._advance, 0.05)

    def _step(self, lease, step, number):
        self._check(lease)
        self._publish("step_started", step=step, step_number=number)
        self._check(lease)
        if step.action == Action.WAIT:
            self._dwell(lease, step.duration_s)
            self._publish("step_confirmed")
            return
        if step.action == Action.WAIT_USER:
            self._wait_for_user(lease)
            return
        if step.action == Action.WAIT_CV:
            deadline = self._clock() + step.timeout_s
            while True:
                self._check(lease)
                # Backends inspect verified, current observations without I/O.
                if lease.cv_ready(step.target) is True:
                    self._check(lease)
                    if self._clock() > deadline:
                        raise SequenceFault(f"{step.target}: WAIT CV timeout.")
                    self._publish("step_confirmed")
                    self._dwell(lease, step.duration_s)
                    return
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise SequenceFault(f"{step.target}: WAIT CV timeout.")
                self._wait(self._stop, min(remaining, 0.05))
        receipt = lease.apply(step, self._stop)
        if self._stop.is_set():
            raise _Stopped()
        if (not isinstance(receipt, Confirmation) or receipt.verified is not True or
                receipt.target != step.target or receipt.action != step.action):
            raise SequenceFault(f"{step.target}: {step.action} not verified.")
        if step.action in (Action.OUTPUT_ON, Action.OUTPUT_OFF):
            if receipt.output_enabled is not (step.action == Action.OUTPUT_ON):
                raise SequenceFault(f"{step.target}: wrong or unknown output readback.")
        self._publish("step_confirmed")
        self._dwell(lease, step.duration_s)

    def _run(self, plan, future):
        lease = None
        phase, error = Phase.COMPLETED, ""
        off = ()
        try:
            self._publish("preparing")
            if self._stop.is_set():
                raise _Stopped()
            lease = self._backend.reserve(plan)
            self._check(lease)
            self._publish("started", phase=Phase.RUNNING)
            for step in plan.setup:
                self._step(lease, step, 0)
            while plan.repeats is None or self.snapshot.completed_cycles < plan.repeats:
                for i, step in enumerate(plan.steps, 1):
                    self._step(lease, step, i)
                self._check(lease)
                self._publish("cycle_completed", completed_cycles=self.snapshot.completed_cycles+1)
            self._check(lease)
        except _Stopped:
            phase = Phase.STOPPED
        except BaseException as exc:
            phase = Phase.REJECTED if lease is None and isinstance(exc, Rejected) else Phase.FAILED
            error = str(exc) or type(exc).__name__
        finally:
            # A STOP before reservation cannot cause an OFF write to some
            # unrelated or previously energized instrument.
            with self._lock:
                if self._stop.is_set() and phase == Phase.COMPLETED:
                    phase = Phase.STOPPED
                # Atomically close the cancellation window before cleanup.
                self._progress = replace(self._progress, phase=Phase.STOPPING)
            if lease is not None:
                self._publish("stopping")
                reports = {}
                try:
                    for r in lease.force_off():
                        if isinstance(r, OffResult) and r.instrument in plan.instruments:
                            if r.instrument in reports:
                                reports[r.instrument] = OffResult(r.instrument, False, "Duplicate shutdown result.")
                            else:
                                reports[r.instrument] = r
                except BaseException as exc:
                    error = (error + "; " if error else "") + f"Shutdown error: {exc}"
                    phase = Phase.FAILED
                off = tuple(reports.get(key, OffResult(key, False, "OFF not verified"))
                            for key in plan.instruments)
                if not all(r.confirmed is True for r in off):
                    phase = Phase.FAILED
                    error = (error + "; " if error else "") + "OUTPUT OFF NOT VERIFIED"
                try:
                    lease.release()
                except BaseException as exc:
                    phase = Phase.FAILED
                    error = (error + "; " if error else "") + f"Release error: {exc}"
            self._publish("finished", phase=phase, error=error, off_results=off, step=None, step_number=0)
            with self._lock:
                self._active = False
                final = self._progress
            future.set_result(final)
