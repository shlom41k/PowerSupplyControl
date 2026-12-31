"""Single-period arbitrary waveform drafts for the 33250A simulator.

No SCPI or hardware memory I/O. Built-in shapes are illustrative mathematical
approximations, not OEM data. Custom shapes are immutable, full-span normalized
samples. Uniform spacing is implied; period and voltage are separate settings.
"""
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from math import isfinite
from pathlib import Path
import csv
import io
import re
import numpy as np


MIN_POINTS = 2  # DC is already a separate waveform.
MAX_POINTS = 65_536
MAX_CSV_BYTES = 4 * 1024 * 1024
PREVIEW_POINTS = 4096


class ArbKind(str, Enum):
    EXP_RISE = "Exponential rise"
    EXP_FALL = "Exponential fall"
    NEG_RAMP = "Negative ramp"
    SINC = "Sinc"
    CARDIAC = "Cardiac"
    CUSTOM = "Custom"
    STORED = "Instrument memory"


def validate_samples(values, *, full_span=True):
    if not MIN_POINTS <= len(values) <= MAX_POINTS:
        raise ValueError(f"Expected {MIN_POINTS}–{MAX_POINTS} samples.")
    if not all(isfinite(x) for x in values):
        raise ValueError("Samples must be finite numbers.")
    if max(values) <= min(values):
        raise ValueError("Constant shape: use DC instead.")
    if full_span and (min(values) != -1.0 or max(values) != 1.0):
        raise ValueError("Samples must span -1 to +1. Use Normalize to explicitly rescale.")
    return values


def normalize_samples(values):
    validate_samples(values, full_span=False)
    lo, hi = min(values), max(values)
    # Scale before subtracting to avoid overflow on huge finite inputs.
    scale = max(abs(lo), abs(hi))
    a, b = lo/scale, hi/scale
    if b <= a:
        raise ValueError("Sample span is too small to normalize.")
    return tuple(-1.0 if x == lo else 1.0 if x == hi else
                 2*((x/scale-a)/(b-a))-1 for x in values)


@dataclass(frozen=True, slots=True)
class ArbAttributes:
    name: str
    points: int
    peak_to_peak: float
    average: float

    def __post_init__(self):
        if not isinstance(self.name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,11}", self.name):
            raise ValueError("Invalid ARB memory name.")
        if type(self.points) is not int or not 1 <= self.points <= MAX_POINTS:
            raise ValueError("Invalid ARB memory length.")
        if not (isfinite(self.peak_to_peak) and 0 <= self.peak_to_peak <= 1.000001
                and isfinite(self.average) and -1.000001 <= self.average <= 1.000001):
            raise ValueError("Invalid ARB memory attributes.")


@dataclass(frozen=True, slots=True)
class ArbitraryShape:
    kind: ArbKind = ArbKind.EXP_RISE
    custom: tuple[float, ...] = ()
    reference: ArbAttributes | None = None

    def __post_init__(self):
        if not isinstance(self.kind, ArbKind) or not isinstance(self.custom, tuple):
            raise ValueError("Invalid arbitrary shape.")
        if self.kind == ArbKind.STORED:
            if not isinstance(self.reference, ArbAttributes) or self.custom:
                raise ValueError("Stored waveform requires metadata, not invented samples.")
            return
        if self.reference is not None:
            raise ValueError("Only stored waveforms carry a memory reference.")
        if self.kind == ArbKind.CUSTOM:
            if any(type(x) not in (int, float) for x in self.custom):
                raise ValueError("Samples must be numbers.")
            validate_samples(self.custom)
        elif self.custom:
            raise ValueError("Built-in shape cannot carry custom samples.")

    @property
    def label(self):
        return self.reference.name if self.kind == ArbKind.STORED else self.kind.value

    @property
    def samples(self):
        if self.kind == ArbKind.STORED:
            raise ValueError("Instrument waveform samples cannot be read back.")
        return self.custom if self.kind == ArbKind.CUSTOM else built_in(self.kind)


@lru_cache(maxsize=5)
def built_in(kind):
    p = np.linspace(0, 1, 512, endpoint=False)
    if kind == ArbKind.EXP_RISE:
        y = -np.expm1(-5*p)
    elif kind == ArbKind.EXP_FALL:
        y = np.exp(-5*p)
    elif kind == ArbKind.NEG_RAMP:
        y = -p
    elif kind == ArbKind.SINC:
        y = np.sinc(10*(p-.5))
    elif kind == ArbKind.CARDIAC:
        # An illustrative synthetic ECG-like test pulse, not a recording.
        y = sum(a*np.exp(-((p-c)/w)**2) for a,c,w in
                ((.13,.19,.045),(-.18,.36,.019),(1,.40,.014),
                 (-.31,.435,.022),(.24,.68,.095)))
    else:
        raise ValueError("Unknown built-in shape.")
    return normalize_samples(tuple(float(v) for v in y))


def _csv_rows(text):
    try:
        yield from csv.reader(io.StringIO(text), strict=True)
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV: {exc}") from exc


def parse_samples(text):
    """Read exactly one normalized sample per row, optional 'sample' header.

    Parsing does not normalize or silently discard invalid data.
    """
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError("CSV exceeds 4 MiB.")
    values = []
    for row_no, row in enumerate(_csv_rows(text), 1):
        if not row or (len(row) == 1 and not row[0].strip()):
            continue
        if not values and row_no == 1 and len(row) == 1 and row[0].strip().lower() == "sample":
            continue
        if len(row) != 1:
            raise ValueError(f"Row {row_no}: expected one sample column.")
        try:
            value = float(row[0].strip())
        except ValueError as exc:
            raise ValueError(f"Row {row_no}: invalid numeric sample.") from exc
        values.append(value)
        if len(values) > MAX_POINTS:
            raise ValueError(f"Maximum {MAX_POINTS} samples.")
    return validate_samples(tuple(values), full_span=False)


def read_samples(path):
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_CSV_BYTES+1)
    if len(data) > MAX_CSV_BYTES:
        raise ValueError("CSV exceeds 4 MiB.")
    return parse_samples(data.decode("utf-8-sig"))


def samples_text(values):
    return "".join(f"{v!r}\n" for v in values)


def samples_from_points(text, count):
    """Piecewise-linear phase,level control points with explicit 0 and 1.

    The final endpoint defines the interpolation to the period boundary;
    it is not a duplicate sample. Normalize afterwards if needed.
    """
    if type(count) is not int or not MIN_POINTS <= count <= MAX_POINTS:
        raise ValueError("Invalid sample count.")
    if len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError("Point table too large.")
    points = []
    for row_no, row in enumerate(_csv_rows(text), 1):
        if not row or (len(row) == 1 and not row[0].strip()):
            continue
        if row_no == 1 and [v.strip().lower() for v in row] == ["phase", "level"]:
            continue
        if len(row) != 2:
            raise ValueError(f"Row {row_no}: expected phase,level.")
        try:
            x, y = map(float, row)
        except ValueError as exc:
            raise ValueError(f"Row {row_no}: invalid numeric point.") from exc
        if not isfinite(x) or not isfinite(y) or not 0 <= x <= 1 or not -1 <= y <= 1:
            raise ValueError(f"Row {row_no}: phase 0–1, level -1–1 required.")
        if points and x <= points[-1][0]:
            raise ValueError("Phases must be strictly increasing.")
        points.append((x,y))
        if len(points) > MAX_POINTS:
            raise ValueError("Too many control points.")
    if len(points) < 2 or points[0][0] != 0 or points[-1][0] != 1:
        raise ValueError("Control points must start at phase 0 and end at 1.")
    x, y = zip(*points)
    values = tuple(float(v) for v in np.interp(np.arange(count)/count, x, y))
    return validate_samples(values, full_span=False)


@lru_cache(maxsize=8)
def _plot_samples(shape):
    y = np.asarray(shape.samples, dtype=float)
    n = len(y)
    x = np.arange(n, dtype=float)/n
    if n > PREVIEW_POINTS:
        edges = np.linspace(0, n, PREVIEW_POINTS//2+1, dtype=int)
        keep = {0,n-1}
        for a,b in zip(edges[:-1],edges[1:]):
            group = y[a:b]
            keep.update((a+int(group.argmin()),a+int(group.argmax())))
        indices = np.array(sorted(keep), dtype=int)
        x,y = x[indices],y[indices]
    return x,y


def preview_cycle(shape, shift=0.0):
    """Bound preview size while retaining extrema; close the period boundary."""
    x,y = _plot_samples(shape)
    shift %= 1.0
    boundary = float(np.interp(shift, x, y, period=1.0))
    translated = (x-shift) % 1.0
    order = np.argsort(translated)
    translated, y = translated[order], y[order]
    inside = (translated>0.) & (translated<1.)
    return (np.concatenate(([0.],translated[inside],[1.])),
            np.concatenate(([boundary],y[inside],[boundary])))
