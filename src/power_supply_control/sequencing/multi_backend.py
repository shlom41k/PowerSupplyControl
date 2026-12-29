"""Multiple physical DeviceSessions, one coordinator, no new SCPI paths.

Stage 1 is exercised against isolated demo transports. Every participating
session is reserved before any preflight I/O; partial acquisition is rolled
back without OFF writes. No UI or hardware connection is opened here.
"""
from concurrent.futures import ThreadPoolExecutor

from .custom import validate_transitions
from .engine import OffResult, Rejected, SequenceFault
from .model import Action, Plan, Step
from .session_backend import _SessionLease


def _local_plan(plan, key):
    """Project the global timeline onto a single physical instrument.

    A setup-only instrument has no per-cycle action; a purely logical WAIT
    placeholder makes the projection a valid Plan without any extra I/O.
    Only preflight uses this projection, never the execution engine.
    """
    setup = tuple(s for s in plan.setup if s.target.instrument == key)
    steps = tuple(s for s in plan.steps if s.target is not None and s.target.instrument == key)
    return Plan(steps or (Step(None, Action.WAIT, .001),),
                repeats=1 if plan.repeats == 1 else 2, setup=setup, name=plan.name)


class MultiSessionBackend:
    """Composes the same protected session leases used by Output Profiles.

    Bind an immutable list of already-connected sessions using their runtime
    IDs, not aliases or COM/IP strings. The class never opens a connection.
    """
    def __init__(self, sessions, *, record=True):
        sessions = tuple(sessions)
        self._sessions = {s.session_id: s for s in sessions}
        if len(self._sessions) != len(sessions):
            raise ValueError("Duplicate physical session.")
        self.record = record

    def reserve(self, plan):
        if any(key not in self._sessions for key in plan.instruments):
            raise Rejected("Unknown or disconnected sequence session.")
        leases = {}
        try:
            # Validate every local timeline before touching any session.
            projections = {}
            for key in plan.instruments:
                session = self._sessions[key]
                channels = tuple(v.channel_id for v in session.channel_views) or (None,)
                local = _local_plan(plan, key)
                validate_transitions(local, channels, allow_live=len(channels) == 1)
                projections[key] = local
            # Deterministic ordering and non-blocking acquisitions; two
            # coordinators cannot deadlock or acquire overlapping ownership.
            for key in sorted(plan.instruments):
                session = self._sessions[key]
                profile = session.snapshot.profile
                token = (session.reserve_profile(allow_binary=True)
                         if profile is not None and profile.family == "FNIRSI_DPS150"
                         else session.reserve_profile())
                try:
                    leases[key] = _SessionLease(session, token, record=self.record)
                except BaseException:
                    session.release_profile(token)
                    raise
            for key, lease in leases.items():
                lease.prepare(projections[key])
            result = _MultiLease(leases, plan.instruments)
            result.check_health()
            return result
        except BaseException as exc:
            errors = []
            for key, lease in reversed(tuple(leases.items())):
                try:
                    lease.release()
                except BaseException as error:
                    errors.append(f"{key}: {error}")
            detail = str(exc) or type(exc).__name__
            if errors:
                detail += "; reservation release errors: " + "; ".join(errors)
            raise Rejected(detail) from exc


class _MultiLease:
    def __init__(self, leases, keys):
        self.leases = leases
        self.keys = keys

    def _lease(self, target):
        try:
            return self.leases[target.instrument]
        except KeyError as exc:
            raise SequenceFault("Instrument outside reservation.") from exc

    def check_health(self):
        for key in self.keys:
            try:
                self.leases[key].check_health()
            except Exception as exc:
                raise SequenceFault(f"{self.leases[key].session.settings.port}: {exc}") from exc

    def cv_ready(self, target):
        self.check_health()
        return self._lease(target).cv_ready(target)

    def apply(self, step, stop):
        self.check_health()
        receipt = self._lease(step.target).apply(step, stop)
        # Each underlying command is dispatched/drained by the existing
        # session. No further command may start if another device has failed.
        if not stop.is_set():
            self.check_health()
        return receipt

    def force_off(self):
        # Different physical sessions own separate queues. Start OFF attempts
        # independently so one slow/failing session does not delay the others.
        def off(key):
            try:
                reports = tuple(self.leases[key].force_off())
                if len(reports) == 1 and isinstance(reports[0], OffResult) and reports[0].instrument == key:
                    return reports[0]
                return OffResult(key, False, "Invalid OFF result")
            except BaseException as exc:
                return OffResult(key, False, str(exc) or type(exc).__name__)

        with ThreadPoolExecutor(max_workers=len(self.keys), thread_name_prefix="PSC-Off") as pool:
            futures = {key: pool.submit(off, key) for key in self.keys}
            return tuple(futures[key].result() for key in self.keys)

    def release(self):
        errors = []
        for key in reversed(self.keys):
            try:
                self.leases[key].release()
            except BaseException as exc:
                errors.append(f"{key}: {exc}")
        if errors:
            raise SequenceFault("; ".join(errors))
