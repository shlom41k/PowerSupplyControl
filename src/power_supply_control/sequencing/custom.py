"""User-editable timed levels, compiled to the existing sequence engine.

No transport, GUI or persistent instrument identities in this layer.
OFF rows leave programmed setpoints unchanged. The final OFF is guaranteed
as an attempt by the engine; confirmation depends on device communication.
"""
from dataclasses import dataclass

from .model import Action, Plan, Step, Target, _number

MAX_ROWS = 100


@dataclass(frozen=True, slots=True)
class ProfileRow:
    enabled: bool
    duration_s: float
    values: tuple[tuple[str | None, float, float], ...] = ()

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("Expected ON or OFF.")
        duration = _number(self.duration_s, "Step duration", positive=True)
        if not .001 <= duration <= 86400:
            raise ValueError("Step duration must be 0.001–86400 s.")
        object.__setattr__(self, "duration_s", duration)
        if not isinstance(self.values, tuple):
            raise ValueError("Expected immutable channel settings.")
        if not self.enabled and self.values:
            raise ValueError("OFF rows cannot change V/I.")
        if self.enabled and not self.values:
            raise ValueError("ON rows must specify V/I.")
        normalized = []
        for item in self.values:
            if not isinstance(item, tuple) or len(item) != 3:
                raise ValueError("Expected channel, voltage and current limit.")
            channel, v, i = item
            Target("profile", channel)
            normalized.append((channel, _number(v, "Voltage"), _number(i, "Current limit")))
        if len({v[0] for v in normalized}) != len(normalized):
            raise ValueError("Duplicate channel in row.")
        object.__setattr__(self, "values", tuple(normalized))


def custom_plan(target: Target, channels: tuple[str | None, ...],
                rows: tuple[ProfileRow, ...], repeats: int | None = 1) -> Plan:
    """All ON rows explicitly define every channel; output is physical/shared.

    Single-output supplies support verified live setpoints. A shared-output
    supply cannot change a programmed value while ON, including at a repeat
    boundary. The user must add an explicit OFF row, rather than silently
    introducing extra power interruptions.
    """
    if target.channel is not None:
        raise ValueError("Custom Profile target must be a physical instrument.")
    if (not isinstance(channels, tuple) or not channels or len(set(channels)) != len(channels)
            or (len(channels) != 1 and None in channels)):
        raise ValueError("Invalid channel layout.")
    if (not isinstance(rows, tuple) or not 1 <= len(rows) <= MAX_ROWS
            or not all(isinstance(row, ProfileRow) for row in rows)):
        raise ValueError(f"Profile requires 1–{MAX_ROWS} rows.")
    if not any(row.enabled for row in rows):
        raise ValueError("Profile requires at least one ON row.")
    steps = []
    for n, row in enumerate(rows, 1):
        if row.enabled:
            settings = {ch: (v, i) for ch, v, i in row.values}
            if set(settings) != set(channels):
                raise ValueError(f"Step {n}: set V/I for every channel.")
            for ch in channels:
                v, i = settings[ch]
                steps.append(Step(Target(target.instrument, ch), Action.SET_VI,
                                  voltage_v=v, current_limit_a=i))
        steps.append(Step(target, Action.OUTPUT_ON if row.enabled else Action.OUTPUT_OFF,
                          row.duration_s))
    plan = Plan(tuple(steps), repeats=repeats, name="Custom Profile")
    if len(channels) > 1:
        validate_transitions(plan, channels, allow_live=False)
    return plan


def validate_transitions(plan: Plan, channels, *, allow_live: bool):
    """Check the initial cycle AND its repeat boundary without hardware writes.

    A SET of an identical previously requested value is only a logical step:
    the backend must skip it after checking confirmed state. Every ON needs
    explicitly configured settings for every channel, never cached defaults.
    """
    group = Target(plan.instruments[0])
    channels = set(channels)
    configured = {}
    enabled = False
    sequence = plan.setup + plan.steps
    if plan.repeats is None or plan.repeats > 1:
        sequence += plan.steps
    for step in sequence:
        if step.action in (Action.WAIT, Action.WAIT_USER):
            continue
        if step.target.instrument != group.instrument:
            raise ValueError("Unexpected physical instrument.")
        if step.action == Action.WAIT_CV:
            if not enabled:
                raise ValueError("WAIT CV requires OUTPUT ON.")
            if step.target.channel is not None and step.target.channel not in channels:
                raise ValueError(f"{step.target}: unknown channel.")
            continue
        if step.action == Action.SET_VI:
            key = step.target.channel
            if key not in channels:
                raise ValueError(f"{step.target}: unknown channel.")
            desired = (step.voltage_v, step.current_limit_a)
            if enabled and not allow_live and configured.get(key) != desired:
                raise ValueError("Shared OUTPUT: add an OFF step before changing V/I (also between repeated cycles).")
            configured[key] = desired
        else:
            if step.target != group:
                raise ValueError("OUTPUT must address the whole physical instrument.")
            if step.action == Action.OUTPUT_ON and set(configured) != channels:
                raise ValueError("Explicit V/I settings required for every channel before OUTPUT ON.")
            enabled = step.action == Action.OUTPUT_ON
