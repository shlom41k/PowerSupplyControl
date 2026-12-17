from dataclasses import dataclass
from typing import Callable


READ_STEPS = (
    "Starting state acquisition",
    "Output state and range read",
    "Voltage and current setpoints read",
    "Voltage and current measurements read",
    "Condition register read",
    "Snapshot consistency checked",
)


@dataclass(frozen=True, slots=True)
class ReadingProgress:
    """One completed acquisition milestone; suitable for a queued Qt signal."""

    completed: int

    def __post_init__(self) -> None:
        if not 0 <= self.completed <= self.total:
            raise ValueError("Invalid progress milestone.")

    @property
    def total(self) -> int:
        return len(READ_STEPS) - 1

    @property
    def percent(self) -> int:
        return self.completed * 100 // self.total

    @property
    def text(self) -> str:
        return "READING" + "." * self.completed

    @property
    def description(self) -> str:
        return READ_STEPS[self.completed]


ProgressCallback = Callable[[ReadingProgress], None]


@dataclass(frozen=True, slots=True)
class MemoryProgress:
    """A completed memory inspection/recall milestone."""

    completed: int
    total: int
    description: str

    def __post_init__(self) -> None:
        if not 1 <= self.total <= 5 or not 0 <= self.completed <= self.total:
            raise ValueError("Invalid memory progress milestone.")

    @property
    def percent(self) -> int:
        return self.completed * 100 // self.total

    @property
    def text(self) -> str:
        return "LOADING" + "." * self.completed
