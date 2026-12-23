"""Value objects for offline measurement cursors and user-only annotations."""
from dataclasses import dataclass
from datetime import datetime
from math import isfinite

CHANNEL_UNITS = {"voltage": "V", "current": "A", "power": "W"}
MAX_MARKER_CAPTION = 120


@dataclass(frozen=True, slots=True)
class CursorPoint:
    timestamp: float
    voltage: float
    current: float
    power: float

    @classmethod
    def from_row(cls, row):
        return cls(*(float(row[i]) for i in range(4)))

    def __post_init__(self):
        if not all(isfinite(v) for v in (self.timestamp, self.voltage, self.current, self.power)):
            raise ValueError("Non-finite measurement point.")

    def value(self, channel):
        if channel not in CHANNEL_UNITS:
            raise ValueError("Unknown signal.")
        return getattr(self, channel)

    def local_time(self):
        return datetime.fromtimestamp(self.timestamp).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    def reading_text(self, name):
        return (f"Cursor {name} · {self.local_time()} · "
                f"{self.voltage:.3f} V · {self.current:.3f} A · {self.power:.3f} W")


def delta_text(a, b):
    """Signed B minus A, using the recorded values, not rounded display readings."""
    return (f"B − A: Δt {b.timestamp-a.timestamp:+.3f} s · "
            f"ΔU {b.voltage-a.voltage:+.6g} V · "
            f"ΔI {b.current-a.current:+.6g} A · "
            f"ΔP {b.power-a.power:+.6g} W")


@dataclass(frozen=True, slots=True)
class UserMarker:
    point: CursorPoint
    channel: str
    caption: str

    def __post_init__(self):
        if self.channel not in CHANNEL_UNITS:
            raise ValueError("Unknown signal.")
        caption = self.caption.strip()
        if not caption or len(caption) > MAX_MARKER_CAPTION or any(c in caption for c in "\r\n"):
            raise ValueError(f"Enter a single-line marker caption (1–{MAX_MARKER_CAPTION} characters).")
        object.__setattr__(self, "caption", caption)

    @property
    def value(self):
        return self.point.value(self.channel)

    def description(self):
        return (f"{self.caption} · {self.channel.title()} · {self.point.local_time()} · "
                f"{self.value:.6g} {CHANNEL_UNITS[self.channel]}")
