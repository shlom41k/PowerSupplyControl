"""Immutable, transport-independent definitions of output profiles.

An instrument ID is a runtime binding (not a user alias or a serial port
discovery instruction). Channel=None addresses the physical instrument.
"""
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite


class Action(StrEnum):
    SET_VI = "SET V/I"
    OUTPUT_ON = "OUTPUT ON"
    OUTPUT_OFF = "OUTPUT OFF"
    WAIT = "WAIT"
    WAIT_CV = "WAIT CV"
    WAIT_USER = "WAIT USER"


def _number(value, name, *, positive=False):
    try:
        if type(value) in (int, float):
            number = float(value)
            if isfinite(number) and number >= 0 and (not positive or number > 0):
                return number
    except OverflowError:
        pass
    raise ValueError(f"{name} must be a finite {'positive' if positive else 'non-negative'} number.")


@dataclass(frozen=True, slots=True)
class Target:
    instrument: str
    channel: str | None = None

    def __post_init__(self):
        for value, name in ((self.instrument, "instrument"), (self.channel, "channel")):
            if name == "channel" and value is None:
                continue
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError(f"Invalid {name} identifier.")

    def __str__(self):
        return self.instrument if self.channel is None else f"{self.instrument}/{self.channel}"


@dataclass(frozen=True, slots=True)
class Step:
    target: Target | None
    action: Action
    duration_s: float = 0.0
    voltage_v: float | None = None
    current_limit_a: float | None = None
    timeout_s: float | None = None

    def __post_init__(self):
        if not isinstance(self.action, Action):
            raise ValueError("A step requires an Action.")
        if self.action in (Action.WAIT, Action.WAIT_USER):
            if self.target is not None:
                raise ValueError(f"{self.action.value} is global and must not identify an instrument.")
        elif not isinstance(self.target, Target):
            raise ValueError("A device action requires a Target.")
        duration = _number(self.duration_s, "Duration")
        if 0 < duration < 0.001:
            raise ValueError("Nonzero duration must be at least 1 ms (requested, not guaranteed).")
        object.__setattr__(self, "duration_s", duration)
        if self.action == Action.WAIT and duration <= 0:
            raise ValueError("WAIT requires a positive duration.")
        if self.action == Action.WAIT_USER and duration != 0:
            raise ValueError("WAIT USER has no fixed duration.")
        if self.action == Action.WAIT_CV:
            timeout = _number(self.timeout_s, "CV timeout", positive=True)
            if not 0.001 <= timeout <= 86400:
                raise ValueError("CV timeout must be 0.001–86400 s.")
            object.__setattr__(self, "timeout_s", timeout)
        elif self.timeout_s is not None:
            raise ValueError("Only WAIT CV accepts a timeout.")
        if self.action == Action.SET_VI:
            object.__setattr__(self, "voltage_v", _number(self.voltage_v, "Voltage"))
            object.__setattr__(self, "current_limit_a", _number(self.current_limit_a, "Current limit"))
        elif self.voltage_v is not None or self.current_limit_a is not None:
            raise ValueError("Only SET V/I can change setpoints.")


@dataclass(frozen=True, slots=True)
class Plan:
    steps: tuple[Step, ...]
    repeats: int | None = 1  # None means repeat until STOP
    setup: tuple[Step, ...] = ()
    name: str = "Output profile"

    def __post_init__(self):
        if (not isinstance(self.steps, tuple) or not self.steps or
                not isinstance(self.setup, tuple) or
                not all(isinstance(s, Step) for s in self.setup + self.steps)):
            raise ValueError("A plan needs an immutable, nonempty tuple of steps.")
        if self.repeats is not None and (type(self.repeats) is not int or self.repeats < 1):
            raise ValueError("Cycle count must be a positive integer or None (continuous).")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Plan name cannot be empty.")
        if any(s.action != Action.SET_VI for s in self.setup):
            raise ValueError("Setup may only configure V/I while outputs are OFF.")
        if not self.instruments:
            raise ValueError("A plan must address at least one instrument.")
        if self.repeats is None and not any(s.duration_s > 0 or s.action == Action.WAIT_USER for s in self.steps):
            raise ValueError("A continuous plan requires at least one nonzero duration or WAIT USER.")

    @property
    def instruments(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(s.target.instrument for s in self.setup + self.steps if s.target is not None))

    @property
    def nominal_cycle_s(self) -> float:
        # Requested dwell only, excluding device latency, WAIT CV and WAIT USER time.
        return sum(s.duration_s for s in self.steps)


def power_cycle(target: Target, *, voltage_v: float, current_limit_a: float,
                on_s: float, off_s: float, repeats: int | None = 1) -> Plan:
    """Single-output convenience builder. Shared multi-channel instruments
    require an explicit Plan configuring every channel and grouped OUTPUT."""
    if target.channel is not None:
        raise ValueError("Use explicit grouped steps for a multi-channel instrument.")
    return Plan(
        setup=(Step(target, Action.SET_VI, voltage_v=voltage_v, current_limit_a=current_limit_a),),
        steps=(Step(target, Action.OUTPUT_ON, _number(on_s, "ON time", positive=True)),
               Step(target, Action.OUTPUT_OFF, _number(off_s, "OFF time", positive=True))),
        repeats=repeats, name="Power Cycling")
