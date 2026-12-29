"""Read-only sequence draft compilation and nominal first-cycle preview.

Draft compilation and rendering use copied observations, never driver I/O. Actual
reservation and fresh hardware/protection validation belong to the backend.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from .model import Action, Plan, Step, Target
from .custom import validate_transitions
from ..protection import HardwareProtection
from ..drivers.base import RegulationMode
from ..registry import OutputControlScope
from ..sessions import SessionStatus

MAX_SEQUENCE_ROWS = 100
MAX_DELAY_S = 86400


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    channel: str | None
    range_name: str
    maximum_v: float
    maximum_a: float
    protection: HardwareProtection | None = None

    @property
    def label(self):
        return "Output" if self.channel is None else "CH" + self.channel


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    identifier: str
    title: str
    channels: tuple[ChannelSpec, ...]
    output_scope_supported: bool = True
    start_issue: str = ""

    @property
    def group(self):
        return Target(self.identifier)

    @property
    def shared(self):
        return len(self.channels) > 1

    def target_title(self, target):
        if target.channel is not None:
            return f"{self.title} / CH{target.channel}"
        return self.title + (" / BOTH" if self.shared else "")


@dataclass(frozen=True, slots=True)
class DraftRow:
    action: Action = Action.WAIT
    target: Target | None = None
    voltage_v: float = 0.
    current_limit_a: float = .1
    delay_s: float = .1
    timeout_s: float = 2.

    def to_step(self):
        if self.delay_s > MAX_DELAY_S:
            raise ValueError("Delay must not exceed 86400 s.")
        return Step(None if self.action in (Action.WAIT, Action.WAIT_USER) else self.target,
                    self.action, 0. if self.action == Action.WAIT_USER else self.delay_s,
                    voltage_v=self.voltage_v if self.action == Action.SET_VI else None,
                    current_limit_a=self.current_limit_a if self.action == Action.SET_VI else None,
                    timeout_s=self.timeout_s if self.action == Action.WAIT_CV else None)


def targets_for(action, instruments):
    """Return explicit target/label pairs; shared OUTPUT is group only."""
    result = []
    if action in (Action.WAIT, Action.WAIT_USER):
        return ()
    for spec in instruments:
        if not spec.output_scope_supported:
            continue
        group = spec.group
        if action in (Action.OUTPUT_ON, Action.OUTPUT_OFF, Action.WAIT_CV):
            result.append((group, spec.target_title(group)))
        if action == Action.SET_VI or (action == Action.WAIT_CV and spec.shared):
            for channel in spec.channels:
                target = Target(spec.identifier, channel.channel)
                result.append((target, spec.target_title(target)))
    return tuple(result)


def compile_draft(rows, instruments, repeats=1):
    """Return a validated runtime-bound Plan without any hardware accesses."""
    rows, instruments = tuple(rows), tuple(instruments)
    if not 1 <= len(rows) <= MAX_SEQUENCE_ROWS:
        raise ValueError(f"Add 1–{MAX_SEQUENCE_ROWS} steps.")
    specs = {d.identifier: d for d in instruments}
    if len(specs) != len(instruments):
        raise ValueError("Duplicate physical instrument.")
    steps = []
    for n, row in enumerate(rows, 1):
        try:
            step = row.to_step()
            if step.target is not None:
                spec = specs.get(step.target.instrument)
                if spec is None:
                    raise ValueError("Select a connected instrument; original session is unavailable.")
                if not spec.output_scope_supported:
                    raise ValueError("Unsupported output control scope.")
                if not any(target == step.target for target, _ in targets_for(step.action, (spec,))):
                    raise ValueError("Select a valid physical output or channel.")
                if step.action == Action.SET_VI:
                    channel = next(c for c in spec.channels if c.channel == step.target.channel)
                    if step.voltage_v > channel.maximum_v or step.current_limit_a > channel.maximum_a:
                        raise ValueError(f"{channel.label} {channel.range_name}: maximum "
                                         f"{channel.maximum_v:g} V / {channel.maximum_a:g} A.")
                    if channel.protection is not None:
                        channel.protection.check_setpoints(step.voltage_v, step.current_limit_a)
            steps.append(step)
        except ValueError as exc:
            raise ValueError(f"Step {n}: {exc}") from exc
    plan = Plan(tuple(steps), repeats=repeats, name="Power Sequencing")
    for key in plan.instruments:
        spec = specs[key]
        # Project the timeline but preserve the existing transition rules,
        # including the boundary between two successive cycles.
        local_steps = tuple(s for s in plan.steps if s.target is not None and s.target.instrument == key)
        local = Plan(local_steps, repeats=1 if repeats == 1 else 2)
        try:
            validate_transitions(local, tuple(c.channel for c in spec.channels),
                                 allow_live=not spec.shared)
        except ValueError as exc:
            raise ValueError(f"{spec.title}: {exc}") from exc
    return plan


@dataclass(frozen=True, slots=True)
class Span:
    start: float
    end: float
    action: Action


@dataclass(frozen=True, slots=True)
class Level:
    start: float
    end: float
    voltage: float
    output_on: bool


@dataclass(frozen=True, slots=True)
class Rail:
    target: Target
    title: str
    levels: tuple[Level, ...]


@dataclass(frozen=True, slots=True)
class Timeline:
    rails: tuple[Rail, ...]
    spans: tuple[Span, ...]
    extent: float
    requested_s: float
    by_step: bool


def preview_timeline(plan, instruments):
    """First cycle from OFF; unknown latency and final cleanup excluded.

    Manual waits have unbounded duration; use step-index width for the whole
    preview rather than fabricating elapsed time. Also use this view when all
    fixed dwells are zero.
    """
    specs = {d.identifier: d for d in instruments}
    targets = tuple(Target(key, c.channel) for key in plan.instruments
                    for c in specs[key].channels)
    values = dict.fromkeys(targets, 0.)
    enabled = dict.fromkeys(plan.instruments, False)
    levels = {target: [] for target in targets}
    spans = []
    requested = plan.nominal_cycle_s
    by_step = requested == 0 or any(s.action == Action.WAIT_USER for s in plan.steps)
    t = 0.
    for step in plan.setup:
        values[step.target] = step.voltage_v
    for step in plan.steps:
        target = step.target
        if step.action == Action.SET_VI:
            values[target] = step.voltage_v
        elif step.action in (Action.OUTPUT_ON, Action.OUTPUT_OFF):
            enabled[target.instrument] = step.action == Action.OUTPUT_ON
        duration = 1. if by_step else step.duration_s
        spans.append(Span(t, t+duration, step.action))
        for channel in targets:
            on = enabled[channel.instrument]
            levels[channel].append(Level(t, t+duration, values[channel] if on else 0., on))
        t += duration
    rails = tuple(Rail(target, specs[target.instrument].target_title(target),
                       tuple(levels[target])) for target in targets)
    return Timeline(rails, tuple(spans), t, requested, by_step)


def demo_draft(instruments):
    """Create a conservative, editable template from connected demo specs.

    No output or session is touched. First configure all channels, then
    turn physical groups on sequentially and turn them off in reverse order.
    """
    devices = tuple(d for d in instruments if d.output_scope_supported and d.channels)
    # 100-row editor budget. Never silently truncate participants.
    if not devices or sum(len(d.channels)+3 for d in devices)+1 > MAX_SEQUENCE_ROWS:
        raise ValueError("Connect a supported demo instrument or reduce the number of devices.")
    rows = []
    for d in devices:
        for c in d.channels:
            v, i = min(1., c.maximum_v), min(.1, c.maximum_a)
            hw = c.protection
            if hw is not None and hw.ovp_enabled:
                v = min(v, hw.ovp_voltage*.5)
            if hw is not None and hw.ocp_enabled and hw.ocp_current is not None:
                i = min(i, hw.ocp_current)
            rows.append(DraftRow(Action.SET_VI, Target(d.identifier, c.channel),
                                 voltage_v=v, current_limit_a=i, delay_s=0))
    for d in devices:
        rows.append(DraftRow(Action.OUTPUT_ON, d.group, delay_s=.1))
        rows.append(DraftRow(Action.WAIT_CV, d.group, delay_s=0))
    rows.append(DraftRow(delay_s=.5))
    for d in reversed(devices):
        rows.append(DraftRow(Action.OUTPUT_OFF, d.group, delay_s=.1))
    return tuple(rows)

def snapshot_specs(manager):
    """Convert currently available session snapshots to immutable editor data."""
    result = []
    for s in manager.snapshots():
        if s.status != SessionStatus.READY or s.identity is None or s.state is None or s.profile is None:
            continue
        try:
            session = manager.get(s.port)
            # Read the actual selected runtime session, not metadata from
            # an earlier snapshot if that port was reconnected.
            s = session.snapshot
            if (not session.alive or s.status != SessionStatus.READY or s.identity is None
                    or s.state is None or s.profile is None):
                continue
            binary = s.profile.family == "FNIRSI_DPS150"
            if binary and not s.profile.capabilities.binary_thresholds:
                continue
            views = session.channel_views or (session,)
            channels, issues = [], []
            if session.profile_reserved:
                issues.append("reserved by an active profile")
            for view in views:
                snap = view.snapshot
                ch = getattr(view, "channel_id", None)
                if snap.status != SessionStatus.READY or snap.state is None or snap.profile is None:
                    channels = []
                    break
                pr = snap.profile.primary_channel if ch is None else snap.profile.channel(ch)
                v, i = pr.limits(snap.state.output_range)
                hw = snap.protection.hardware if snap.protection is not None else None
                channels.append(ChannelSpec(ch, snap.state.output_range.value, v, i, hw))
                if snap.operation or snap.verification_pending:
                    issues.append("waiting for confirmed state")
                if snap.state.output_enabled is not False or snap.state.regulation_mode != RegulationMode.OFF:
                    issues.append("initial OUTPUT OFF not confirmed")
                if snap.state.faults or snap.protection is None or snap.protection.trip_reason:
                    issues.append("fault or protection state not ready")
                if binary:
                    # Do not represent binary thresholds as SCPI enable flags.
                    # The lease checks real limits and all transitions at RUN.
                    if snap.dps150 is None or snap.dps150.received_utc != snap.state.timestamp_utc:
                        issues.append("full binary snapshot not confirmed")
                elif hw is None:
                    issues.append("hardware protection not read")
                elif len(views)>1 and not hw.ovp_enabled:
                    issues.append("shared-output channel OVP not enabled")
                age = (datetime.now(timezone.utc)-snap.state.timestamp_utc).total_seconds()
                if age > max(10., session.poll_interval*3 + 2*session.settings.timeout) or age < -2:
                    issues.append("stale state")
            if not channels:
                continue
            supported = len(channels)==1 or s.profile.output_scope==OutputControlScope.INSTRUMENT
            if len(channels)>1:
                obs = session.instrument_observation
                if obs is None or obs.tracking_enabled is not False or obs.trigger_coupled is not False:
                    issues.append("disable Tracking and Trigger coupling")
            title = f"{s.device_name} · {s.port}"
            result.append(InstrumentSpec(session.session_id, title, tuple(channels),
                                         supported, ", ".join(dict.fromkeys(issues))))
        except (KeyError, ValueError, RuntimeError):
            # Session changed while taking a snapshot. Never bind a draft to
            # a replacement implicitly; another refresh will discover it.
            continue
    return tuple(result)


