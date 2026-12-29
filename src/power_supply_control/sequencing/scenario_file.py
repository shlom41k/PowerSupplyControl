"""Versioned, portable Power Sequencing scenarios. No transport or device I/O.

Only document-local role IDs and labels are serialized. A different, explicit
runtime binding is required for every load; no device serials, addresses,
models, protection policies, or previous RUN authorization are persisted.
"""
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .editor import ChannelSpec, DraftRow, InstrumentSpec, MAX_DELAY_S, MAX_SEQUENCE_ROWS, compile_draft
from .model import Action, Plan, Step, Target
from .profile_file import _object, _unique_object, _invalid_constant

FORMAT = "PowerSupplyControl.power-sequence"
VERSION = 2
MAX_FILE_BYTES = 256 * 1024
MAX_CYCLES = 1_000_000
MAX_VALUE = 1_000_000  # editor limit, not an instrument's physical range
MAX_ROLE_NAME = 80

_ROLE_IDS = frozenset(f"S{i}" for i in range(1, MAX_SEQUENCE_ROWS+1))


def validate_role_names(names):
    names = tuple(names)
    if any(not isinstance(n, str) or not n or n != n.strip() or
           len(n) > MAX_ROLE_NAME or not n.isprintable() for n in names):
        raise ValueError(f"Use nonempty role names up to {MAX_ROLE_NAME} printable characters.")
    if len(set(n.casefold() for n in names)) != len(names):
        raise ValueError("Role names must be unique.")


@dataclass(frozen=True, slots=True)
class SourceRole:
    identifier: str
    name: str
    channels: tuple[str | None, ...]

    def __post_init__(self):
        if not isinstance(self.identifier, str) or self.identifier not in _ROLE_IDS:
            raise ValueError("Invalid document-local role identifier.")
        validate_role_names((self.name,))
        if not isinstance(self.channels, tuple) or self.channels not in ((None,), ("1", "2")):
            raise ValueError("Unsupported channel layout (single output or shared CH1/CH2).")

    @property
    def layout(self):
        return "Shared CH1 / CH2" if len(self.channels) == 2 else "Single output"


def _draft_rows(steps, mapping):
    """Only fields meaningful for the selected action survive a round trip."""
    return tuple(DraftRow(step.action,
                         Target(mapping[step.target.instrument], step.target.channel) if step.target else None,
                         voltage_v=step.voltage_v if step.voltage_v is not None else 0.,
                         current_limit_a=step.current_limit_a if step.current_limit_a is not None else .1,
                         delay_s=step.duration_s,
                         timeout_s=step.timeout_s if step.timeout_s is not None else 2.)
                 for step in steps)


@dataclass(frozen=True, slots=True)
class ScenarioDocument:
    roles: tuple[SourceRole, ...]
    cycles: int
    continuous: bool
    steps: tuple[Step, ...]
    record_graphs: bool = True

    def __post_init__(self):
        if (not isinstance(self.roles, tuple) or not 1 <= len(self.roles) <= MAX_SEQUENCE_ROWS
                or not all(isinstance(role, SourceRole) for role in self.roles)):
            raise ValueError("Scenario requires at least one logical source.")
        ids = tuple(role.identifier for role in self.roles)
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate source role.")
        validate_role_names(role.name for role in self.roles)
        if type(self.cycles) is not int or not 1 <= self.cycles <= MAX_CYCLES:
            raise ValueError("Cycles must be an integer from 1 to 1000000.")
        if type(self.record_graphs) is not bool:
            raise ValueError("Record graphs must be Boolean.")
        if type(self.continuous) is not bool:
            raise ValueError("Continuous must be Boolean.")
        if (not isinstance(self.steps, tuple) or not 1 <= len(self.steps) <= MAX_SEQUENCE_ROWS
                or not all(isinstance(step, Step) for step in self.steps)):
            raise ValueError(f"Scenario requires 1–{MAX_SEQUENCE_ROWS} steps.")
        plan = Plan(self.steps, repeats=self.repeats)
        if set(plan.instruments) != set(ids):
            raise ValueError("Every referenced role must exist, and every role must be used.")
        # Reject values the editor cannot represent; never silently clamp or round.
        for n, step in enumerate(self.steps, 1):
            if step.duration_s > MAX_DELAY_S or step.duration_s != round(step.duration_s, 3):
                raise ValueError(f"Step {n}: delay must be 0–86400 s with at most 3 decimals.")
            if step.timeout_s is not None and step.timeout_s != round(step.timeout_s, 3):
                raise ValueError(f"Step {n}: CV timeout must have at most 3 decimals.")
            for value in (step.voltage_v, step.current_limit_a):
                if value is not None and (value > MAX_VALUE or value != round(value, 6)):
                    raise ValueError(f"Step {n}: V/I exceeds editor range or 6 decimal places.")
        # Validate the entire unbound timeline and channel topology. These are
        # artificial editor ceilings, not actual available output settings.
        virtual = tuple(InstrumentSpec(role.identifier, role.name,
                        tuple(ChannelSpec(ch, "unbound", MAX_VALUE, MAX_VALUE) for ch in role.channels))
                        for role in self.roles)
        compile_draft(_draft_rows(self.steps, {key:key for key in ids}), virtual, self.repeats)

    @property
    def repeats(self):
        return None if self.continuous else self.cycles

    def requirements(self, role):
        values = {ch: [0., 0.] for ch in role.channels}
        for step in self.steps:
            if step.action == Action.SET_VI and step.target.instrument == role.identifier:
                v,i = values[step.target.channel]
                values[step.target.channel] = [max(v,step.voltage_v), max(i,step.current_limit_a)]
        return tuple((ch,*values[ch]) for ch in role.channels)

    def incompatibility(self, role, spec):
        """Explain cached topology, current range and known protection mismatch."""
        if not spec.output_scope_supported or tuple(c.channel for c in spec.channels) != role.channels:
            return f"Requires {role.layout}."
        channels = {c.channel:c for c in spec.channels}
        for n, step in enumerate(self.steps, 1):
            if step.action != Action.SET_VI or step.target.instrument != role.identifier:
                continue
            channel = channels[step.target.channel]
            if step.voltage_v > channel.maximum_v or step.current_limit_a > channel.maximum_a:
                return (f"Step {n}, {channel.label}: exceeds {channel.range_name} range "
                        f"({channel.maximum_v:g} V / {channel.maximum_a:g} A).")
            if channel.protection is not None:
                try:
                    channel.protection.check_setpoints(step.voltage_v, step.current_limit_a)
                except ValueError as exc:
                    return f"Step {n}, {channel.label}: {exc}"
        return ""

    def bind(self, mapping, specs):
        """Validate explicit one-to-one assignments; yield rows, not commands."""
        specs = tuple(specs)
        by_id = {spec.identifier:spec for spec in specs}
        if len(by_id) != len(specs):
            raise ValueError("Duplicate runtime instrument.")
        if not isinstance(mapping, dict) or set(mapping) != {r.identifier for r in self.roles}:
            raise ValueError("Assign every logical source explicitly.")
        if any(not isinstance(key,str) or not key for key in mapping.values()):
            raise ValueError("Choose a connected instrument for every role.")
        if len(set(mapping.values())) != len(mapping):
            raise ValueError("Choose a different physical instrument for each role.")
        for role in self.roles:
            spec = by_id.get(mapping[role.identifier])
            if spec is None:
                raise ValueError(f"{role.name}: selected session is no longer connected.")
            issue = self.incompatibility(role,spec)
            if issue:
                raise ValueError(f"{role.name}: {issue}")
        rows = _draft_rows(self.steps,mapping)
        # Reuse the same runtime-draft validation as manual editing.
        compile_draft(rows,specs,self.repeats)
        return rows


def default_role_names(keys, previous=None):
    """Keep existing labels; new sources get human-readable, address-free names."""
    previous = previous or {}
    keys = tuple(keys)
    names = {key:previous[key] for key in keys if key in previous}
    validate_role_names(names.values())
    used = {name.casefold() for name in names.values()}
    for n,key in enumerate(keys,1):
        if key in names:
            continue
        while f"Source {n}".casefold() in used:
            n += 1
        name = f"Source {n}"
        names[key] = name
        used.add(name.casefold())
    return names


def document_from_plan(plan, specs, cycles, continuous, role_names=None, *, record_graphs=True):
    """Replace all runtime IDs with document-local S1, S2, ... identifiers."""
    if plan.setup or plan.repeats != (None if continuous else cycles):
        raise ValueError("Expected a Power Sequencing draft with matching cycle settings.")
    by_id = {s.identifier:s for s in specs}
    keys = plan.instruments
    if any(key not in by_id for key in keys):
        raise ValueError("All source roles must have a valid connected instrument to save.")
    names = default_role_names(keys) if role_names is None else role_names
    if set(names) != set(keys):
        raise ValueError("Name every source role.")
    local = {key:f"S{n}" for n,key in enumerate(keys,1)}
    roles = tuple(SourceRole(local[key],names[key],tuple(c.channel for c in by_id[key].channels))
                  for key in keys)
    steps = tuple(replace(step,target=Target(local[step.target.instrument],step.target.channel))
                  if step.target is not None else step for step in plan.steps)
    document = ScenarioDocument(roles,cycles,continuous,steps,record_graphs)
    document.bind({role_id:key for key,role_id in local.items()},specs)
    return document


def encode_scenario(document):
    if not isinstance(document, ScenarioDocument):
        raise TypeError("Expected a validated ScenarioDocument.")
    data = {
        "format":FORMAT, "version":VERSION, "cycles":document.cycles,
        "continuous":document.continuous, "record_graphs":document.record_graphs,
        "sources":[{"id":r.identifier,"name":r.name,"channels":list(r.channels)} for r in document.roles],
        "steps":[{"action":s.action.value,
                  "target":{"source":s.target.instrument,"channel":s.target.channel} if s.target else None,
                  "delay_s":s.duration_s,"voltage_v":s.voltage_v,"current_limit_a":s.current_limit_a,
                  "timeout_s":s.timeout_s} for s in document.steps],
    }
    payload = (json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+"\n").encode("utf-8")
    if len(payload)>MAX_FILE_BYTES:
        raise ValueError("Scenario file must be no larger than 256 KiB.")
    return payload


def decode_scenario(data):
    if not isinstance(data,bytes) or len(data)>MAX_FILE_BYTES:
        raise ValueError("Scenario file must be no larger than 256 KiB.")
    try:
        payload=json.loads(data.decode("utf-8-sig"),object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
    except (UnicodeError,json.JSONDecodeError,RecursionError) as exc:
        raise ValueError("Invalid scenario JSON.") from exc
    if not isinstance(payload,dict) or payload.get("format")!=FORMAT:
        raise ValueError("Not a PowerSupplyControl power sequence.")
    if type(payload.get("version")) is not int or payload["version"] not in (1,VERSION):
        raise ValueError("Unsupported scenario file version.")
    fields=("format","version","cycles","continuous","sources","steps")
    _object(payload,fields+("record_graphs",) if payload["version"]==VERSION else fields,"scenario")
    sources,raw_steps=payload["sources"],payload["steps"]
    if not isinstance(sources,list) or not 1<=len(sources)<=MAX_SEQUENCE_ROWS:
        raise ValueError("Invalid logical sources.")
    if not isinstance(raw_steps,list) or not 1<=len(raw_steps)<=MAX_SEQUENCE_ROWS:
        raise ValueError("Invalid scenario steps.")
    roles=[]
    for entry in sources:
        _object(entry,("id","name","channels"),"source")
        if not isinstance(entry["channels"],list):
            raise ValueError("Invalid channel layout.")
        roles.append(SourceRole(entry["id"],entry["name"],tuple(entry["channels"])))
    steps=[]
    for n,entry in enumerate(raw_steps,1):
        try:
            _object(entry,("action","target","delay_s","voltage_v","current_limit_a","timeout_s"),"step")
            target=entry["target"]
            if target is not None:
                _object(target,("source","channel"),"target")
                target=Target(target["source"],target["channel"])
            steps.append(Step(target,Action(entry["action"]),entry["delay_s"],entry["voltage_v"],
                              entry["current_limit_a"],entry["timeout_s"]))
        except (TypeError,ValueError) as exc:
            raise ValueError(f"Step {n}: {exc}") from exc
    return ScenarioDocument(tuple(roles),payload["cycles"],payload["continuous"],tuple(steps),payload.get("record_graphs",True))


def read_scenario(path):
    with Path(path).open("rb") as stream:
        return decode_scenario(stream.read(MAX_FILE_BYTES+1))


def write_scenario(path,document):
    """Write atomically in the destination directory, including on Windows."""
    path=Path(path)
    payload=encode_scenario(document)
    temporary=None
    try:
        with NamedTemporaryFile(mode="wb",dir=path.parent,prefix=".psc-sequence-",
                                suffix=".tmp",delete=False) as stream:
            temporary=Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary,path)
        temporary=None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path
