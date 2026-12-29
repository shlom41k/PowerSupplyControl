"""Observe the existing sequence and recording paths; no instrument I/O."""
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4

from .model import Action
from .engine import Phase
from .run_recording import SequenceRunRecording


class SequenceCapture:
    """One run: shared UTC markers, ownership-aware capture, existing activity log.

    The coordinator calls this sink after successful preflight and at final
    cleanup, before resolving its Future. A recording already RUNning is
    attached but never stopped; an unrelated instrument is never touched.
    """
    def __init__(self, sessions, plan, *, record_graphs=True, names=None, roles=None,
                 activity_log=None, clock=None):
        owners = {s.session_id: s for s in sessions}
        self.sessions = tuple(owners[key] for key in plan.instruments)
        self.plan = plan
        self.record_graphs = record_graphs
        self.names = dict(names or {})
        self.roles = dict(roles or {})
        self.log = activity_log
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.run_id = uuid4().hex
        self.captures = []
        self.run_recording = SequenceRunRecording(self.run_id, self.sessions, self._name) if record_graphs else None
        # Preflight confirms all participating outputs OFF. None marks a
        # pending enable that might have executed before STOP or failure.
        self.output_states = {key: False for key in owners if key in plan.instruments}

    def _name(self, key):
        actual = self.names.get(key, key)
        role = self.roles.get(key)
        return f"{role} ({actual})" if role and role != actual else actual

    def _marker(self, event):
        p = event.progress
        if event.name == "started":
            return "Sequence started"
        if event.name == "finished":
            off = (" · all OFF confirmed" if p.off_verified else " · OFF NOT VERIFIED"
                   if p.off_results else "")
            return p.phase.value + off
        if event.name == "stopping":
            return "Final shutdown"
        if event.name == "cycle_completed":
            return f"Cycle {p.completed_cycles} completed"
        if p.step is None:
            return None
        step = p.step
        prefix = f"C{p.completed_cycles+1} S{p.step_number}" if p.step_number else "Setup"
        target = ""
        if step.target is not None:
            target = self._name(step.target.instrument)
            if step.target.channel is not None:
                target += f" CH{step.target.channel}"
            target += " · "
        if event.name == "waiting_for_user":
            return f"{prefix} · WAIT USER"
        if event.name == "step_started" and step.action in (Action.WAIT, Action.WAIT_CV):
            return f"{prefix} · {target}{step.action.value}"
        if event.name == "step_confirmed":
            action = "Next step" if step.action == Action.WAIT_USER else step.action.value + " confirmed"
            if step.action == Action.SET_VI:
                action += f" ({step.voltage_v:g} V / {step.current_limit_a:g} A)"
            return f"{prefix} · {target}{action}"
        return None

    def _graph_marker(self, event, label):
        """Only verified ON/OFF commands and failures belong on the graphs."""
        p = event.progress
        step = p.step
        if step and step.action in (Action.OUTPUT_ON, Action.OUTPUT_OFF):
            key = step.target.instrument
            if event.name == "step_started" and step.action == Action.OUTPUT_ON:
                self.output_states[key] = None
            if event.name == "step_confirmed":
                self.output_states[key] = step.action == Action.OUTPUT_ON
                return label
        if event.name == "finished":
            if p.phase == Phase.FAILED:
                details = "; ".join(f"{self._name(r.instrument)}: "
                                    f"{'OFF confirmed' if r.confirmed else 'OFF NOT VERIFIED'}"
                                    for r in p.off_results)
                return " · ".join(part for part in (label, p.error, details) if part)
            # A successful cleanup may switch off several outputs at once.
            # Use one shared marker, only if a prior OFF was not confirmed.
            switched = [self._name(r.instrument) for r in p.off_results
                        if r.confirmed and self.output_states.get(r.instrument) is not False]
            if switched:
                return f"Final shutdown · {', '.join(switched)} · OUTPUT OFF confirmed"
        return None

    def __call__(self, event):
        p = event.progress
        stamp = self.clock()
        epoch = stamp.timestamp()
        terminal = event.name == "finished"
        try:
            if event.name == "started":
                for session in self.sessions:
                    for view in session.channel_views or (session,):
                        recording = view.recording
                        capture = recording.begin_sequence_capture(auto_start=self.record_graphs)
                        if capture is not None:
                            self.captures.append((recording, *capture))
                if self.run_recording is not None:
                    self.run_recording.start(epoch)
            label = self._marker(event)
            if self.run_recording is not None:
                step = p.step
                if event.name == "step_confirmed" and step and step.action in (Action.OUTPUT_ON, Action.OUTPUT_OFF):
                    self.run_recording.mark(epoch, step.target.instrument,
                                           "ON" if step.action == Action.OUTPUT_ON else "OFF", label,
                                           step.target.channel)
                if terminal:
                    for r in p.off_results:
                        if not r.confirmed or self.output_states.get(r.instrument) is not False:
                            caption = "OFF" if r.confirmed else "OFF?"
                            self.run_recording.mark(epoch, r.instrument, caption,
                                f"{self._name(r.instrument)} · Final shutdown · "
                                + ("OFF confirmed" if r.confirmed else "OFF NOT VERIFIED")
                                + (f" · {r.detail}" if r.detail else ""))
                    if p.phase == Phase.FAILED and p.off_verified:
                        # A sequence-level failure may not have a specific source.
                        # Keep its detail separate from per-device protection events.
                        self.run_recording.mark(epoch, None, "FAULT", p.error or "Sequence failed")
            graph_label = self._graph_marker(event, label)
            if graph_label:
                for recording, generation, _ in self.captures:
                    recording.sequence_marker(generation, epoch,
                        f"SEQ {self.run_id[:8]} · {graph_label}", terminal=terminal)
            if self.log is not None:
                step = p.step
                self.log.emit("sequence_" + event.name, sequence_run_id=self.run_id,
                    sequence_name=self.plan.name, event_timestamp_utc=stamp.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                    phase=p.phase.value, step_number=p.step_number, completed_cycles=p.completed_cycles,
                    total_cycles=p.total_cycles, elapsed_s=p.elapsed_s, error=p.error,
                    action=step.action.value if step else None,
                    target=asdict(step.target) if step and step.target else None,
                    target_name=self._name(step.target.instrument) if step and step.target else None,
                    voltage_v=step.voltage_v if step else None, current_limit_a=step.current_limit_a if step else None,
                    duration_s=step.duration_s if step else None, timeout_s=step.timeout_s if step else None,
                    off_results=[asdict(r) for r in p.off_results],
                    record_graphs=self.record_graphs, marker=label,
                    participants=[{"session_id":s.session_id, "name":self._name(s.session_id),
                                   "port":s.settings.port} for s in self.sessions]
                                 if event.name in ("preparing", "started", "finished") else None)
        finally:
            if terminal:
                try:
                    for recording, generation, owned in self.captures:
                        if owned:
                            recording.stop_sequence_capture(generation)
                finally:
                    self.captures.clear()
                    if self.run_recording is not None:
                        self.run_recording.finish(epoch, p.phase.value)
