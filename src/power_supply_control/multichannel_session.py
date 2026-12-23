"""Channel views and one shared command queue on the existing serial worker."""
from concurrent.futures import Future
from dataclasses import asdict, replace
from datetime import datetime, timezone
from time import monotonic
from types import SimpleNamespace

from .drivers.base import ControlRejected, MemorySlotInfo, RegulationMode
from .protection import ProtectionStatus, CCMonitor, validate_timeout
from .memory import ConfigurationObservation
from .progress import MemoryProgress
from .recording import Recording
from .sessions import SessionStatus, SessionUnavailable, SessionBusy, PollingMode, FULL_POLL_SECONDS
from .device_names import normalize_name

class _PollInterrupted(Exception):
    """Commands interrupt regular polls; only OFF interrupts deferred verification."""


class _ProtectionInterrupted(Exception):
    """Shared OFF already verified; restart acquisition."""


class ChannelView:
    """GUI-facing view; no thread, transport or second connection of its own."""
    def __init__(self, owner, channel):
        self.physical_session = owner
        self.channel_id = channel
        self.settings = owner.settings
        self.recording = Recording(gap_seconds=max(5.0, owner.poll_interval * 3))
        self.channel_alias = None

    @property
    def snapshot(self):
        return self.physical_session.channel_snapshot(self.channel_id)

    @property
    def channel_name(self):
        return f"CH{self.channel_id}" + (f" · {self.channel_alias}" if self.channel_alias else "")

    @property
    def alive(self):
        return self.physical_session.alive

    @property
    def poll_mode(self):
        return self.physical_session.poll_mode

    @property
    def poll_interval(self):
        return self.physical_session.poll_interval

    def start_recording(self):
        with self.physical_session._condition:
            if self.physical_session._stop or self.snapshot.status != SessionStatus.READY:
                raise SessionUnavailable("Recording requires a connected instrument.")
            self.recording.start()
            self.physical_session._dual.log("graph_run", channel=self.channel_id)

    def stop_recording(self):
        self.recording.stop()
        self.physical_session._dual.log("graph_stop", channel=self.channel_id)

    def clear_recording(self):
        self.recording.clear()
        self.physical_session._dual.log("graph_clear", channel=self.channel_id)

    def _submit(self, name, operation, result="state", *, expected=None):
        return self.physical_session._dual.submit(self.channel_id, name, operation, result, expected=expected)

    def get_setpoints(self):
        return self._submit("Get setpoints", lambda d, before: d.read_controls_quick(before, controls="setpoints"))

    def get_hardware_protection(self):
        return self._submit("Get hardware protection", lambda d, before: d.read_controls_quick(before, controls="protection"), "protection")

    def set_setpoints(self, *, voltage, current, allow_live=False, expected_output=None, expected_range=None):
        def set_values(d, before):
            s = before.channel(self.channel_id).state
            if s.output_enabled or (expected_output is not None and s.output_enabled != expected_output):
                raise ControlRejected("Both outputs must be OFF.")
            if expected_range is not None and s.output_range != expected_range:
                raise ControlRejected("Selected channel range changed.")
            return d.set_channel_setpoints_quick(before, self.channel_id, voltage=voltage, current=current)
        return self._submit("Set setpoints", set_values)

    def set_range(self, output_range):
        return self._submit("Range", lambda d, before: d.set_channel_range_quick(before, self.channel_id, output_range))

    def set_hardware_protection(self, hardware, *, auto_thresholds):
        if hardware.ocp_enabled or hardware.ocp_current is not None:
            raise ControlRejected("E3648A OCP not supported.")
        return self._submit("Set hardware protection",
                            lambda d, before: d.set_channel_ovp_quick(before, self.channel_id,
                                enabled=hardware.ovp_enabled, voltage=hardware.ovp_voltage), "protection")

    def set_output(self, enabled, *, confirm_output_on=False, expected_voltage=None,
                   expected_current=None, expected_range=None, auto_record=False, expected_instrument=None):
        if type(enabled) is not bool:
            raise ControlRejected("Output state must be Boolean.")
        if enabled and confirm_output_on is not True:
            raise ControlRejected("Explicit shared OUTPUT ON confirmation required.")
        if enabled and not self.physical_session._dual.simulated and expected_instrument is None:
            raise ControlRejected("Confirm the verified settings of BOTH channels first.")
        def output(d, before):
            if enabled:
                s = before.channel(self.channel_id).state
                if (s.voltage_setpoint != expected_voltage or s.current_limit != expected_current
                        or s.output_range != expected_range):
                    raise ControlRejected("Selected channel settings changed.")
                for monitor in self.physical_session._dual._cc_monitors.values():
                    monitor.reset()
                after = d.set_output_quick(True, before, expected=expected_instrument or before)
                if auto_record:
                    with self.physical_session._condition:
                        if not self.physical_session._stop:
                            self.recording.start()
                return after
            # Use the most recent verified observation (the queued snapshot
            # may predate completion of an interrupted background read).
            return d.set_output_quick(False, self.physical_session.instrument_observation or before)
        return self._submit("Output ON" if enabled else "Output OFF", output, expected=expected_instrument)

    def set_software_protection(self, *, enabled, timeout_ms, unr_policy=None):
        validate_timeout(timeout_ms)
        if type(enabled) is not bool or unr_policy is not None:
            raise ControlRejected("Invalid E3648A software protection settings.")
        return self._submit("Set CC protection",
            lambda d, before: self.physical_session._dual.set_cc_policy(self.channel_id, enabled, timeout_ms, before))

    def reset_trip(self):
        return self._submit("Reset trip", self.physical_session._dual.reset_trip)

    def save_slot(self, slot, *, confirm_overwrite=False, expected_instrument=None):
        if confirm_overwrite is not True:
            raise ControlRejected("Confirm overwriting the whole instrument slot.")
        def save(d, before):
            owner = self.physical_session._dual
            owner.forget_slots((slot,))
            after = d.save_shared_slot(before, slot, confirm_overwrite=True, expected=expected_instrument or before)
            owner.remember_slot(slot, after, "save")
            owner.update_memory_name(d.read_memory_slot(slot))
            return after
        return self._submit("Save slot", save, expected=expected_instrument)

    def recall_slots(self, slots, *, confirm_unloaded=False, display=False):
        slots = tuple(slots)
        if confirm_unloaded is not True:
            raise ControlRejected("Explicit unloaded confirmation for BOTH channels required.")
        return self._submit("Recall slots",
            lambda d, before: self.physical_session._dual.scan_slots(d, before, slots, refresh=False))

    def refresh_configurations(self, *, confirm_unloaded=False, display=True):
        if confirm_unloaded is not True:
            raise ControlRejected("Explicit unloaded confirmation for BOTH channels required.")
        return self._submit("Refresh configurations",
            lambda d, before: self.physical_session._dual.scan_slots(
                d, before, tuple(range(1, d.profile.memory_locations+1)), refresh=True))

    def read_error(self):
        def read(d, before):
            entry = d.read_error()
            # One queue for the physical supply, not one per channel.
            self.physical_session._dual.log("instrument_error_read", code=entry.code,
                                            message=entry.message)
            return entry
        return self._submit("Read error", read, "error")

    def say_hello(self):
        def hello(d, before):
            if before.common_output_enabled:
                raise ControlRejected("Switch both outputs OFF before displaying HELLO.")
            if not d._bool("DISP?"):
                raise ControlRejected("Display is OFF.")
            d.transport.write('DISP:TEXT "HELLO WORLD"')
            try:
                self.physical_session._dual.wait_display()
            finally:
                d.transport.write("DISP:TEXT:CLE")
            return d.read_snapshot()
        return self._submit("Say Hello", hello)

    def say_beep(self):
        def beep(d, before):
            d.transport.write("SYST:BEEP")
            d.write_count += 1
            return before
        return self._submit("Say BEEP", beep)



class DualChannelController:
    """Runs inline on DeviceSession._thread, using its already-open transport."""
    def __init__(self, owner, identity, profile, *, simulated=False):
        self.owner = owner
        self.condition = owner._condition
        self.simulated = simulated
        self._request = None
        self._running = False
        self._observed = None
        # DeviceSession carries the previous connection's protection latch,
        # as for single-output instruments. Do not recall over a latched trip.
        previous = owner._snapshot.protection
        self._trip = previous.trip_reason if previous is not None else None
        self._off_verified = False
        self.views = tuple(ChannelView(owner, ch.identifier) for ch in profile.channels)
        self._cc_monitors = {v.channel_id: CCMonitor() for v in self.views}
        memory = tuple(MemorySlotInfo(n, False)
                       for n in range(1, profile.capabilities.memory_slots + 1))
        self.snapshots = {v.channel_id: replace(owner._snapshot, identity=identity, profile=profile,
                           protection=ProtectionStatus(trip_reason=self._trip), memory=memory)
                          for v in self.views}

    @property
    def observed(self):
        with self.condition:
            return self._observed

    def snapshot(self, channel="1"):
        with self.condition:
            return self.snapshots[channel]

    def status(self, **changes):
        with self.condition:
            self.snapshots = {k: replace(s, **changes) for k, s in self.snapshots.items()}
            self.condition.notify_all()

    def log(self, event, *, channel=None, **fields):
        s = self.snapshot()
        log = self.owner.activity_log
        if log is not None:
            session_id = self.owner.session_id
            if channel:
                # Separate throttling of Standard measurements per channel.
                fields.update(channel=channel, instrument_session_id=session_id)
                session_id += f"-CH{channel}"
            log.emit(event, port=s.port, model=s.identity.model, device_name=s.device_name,
                     interface=s.interface.value, session_id=session_id, **fields)

    def log_context(self):
        self.log("session_context", identity=asdict(self.snapshot().identity),
                 status=self.snapshot().status.value, channels=list(self.snapshots),
                 polling_mode=self.owner.poll_mode.value,
                 polling_delay_ms=self.owner.poll_interval*1000,
                 cc_protection_available=True, memory_control_available=True,
                 dsrdtr=self.owner.settings.dsrdtr,
                 port_settle_ms=self.owner.settings.port_settle_ms,
                 remote_settle_ms=self.owner.settings.remote_settle_ms,
                 scpi_delay_ms=self.owner.settings.scpi_delay_ms)

    def set_alias(self, alias):
        with self.condition:
            if self.owner._stop or self.snapshot().status != SessionStatus.READY:
                raise SessionUnavailable("Instrument disconnected.")
            self.status(alias=normalize_name(alias))
        self.log("device_renamed", alias=alias)

    def publish(self, obs, *, warning=None):
        with self.condition:
            # Record the internal verification obligation even if a Disconnect
            # arrived during the command. The UI stays DISCONNECTING, but the
            # worker must finish the deferred readback before returning LOCAL.
            self._observed = obs
            if self.owner._stop:
                return
            updated = {}
            for v in self.views:
                k = v.channel_id
                item = obs.channel(k)
                state = item.state
                old = self.snapshots[k]
                policy = replace(old.protection, hardware=item.protection,
                                 trip_reason=self._trip, off_verified=self._off_verified)
                # The GUI can queue work while a poll is in flight. Preserve
                # its busy flag and prevent a second command until it completes.
                pending = self._request
                operation = f"{pending[1]} · CH{pending[0]}" if pending else None
                updated[k] = replace(old, state=state, protection=policy, status=SessionStatus.READY,
                                     samples=old.samples+int(obs.measurements_fresh),
                                     full_state_timestamp=item.settings_timestamp_utc,
                                     verification_pending=not obs.measurements_fresh,
                                     operation=operation, progress=old.progress if pending else None,
                                     # A fast poll must not erase a skipped-startup warning
                                     # before the GUI observes READY and revokes authorization.
                                     error=warning or (old.error if old.error and
                                                       old.error.startswith("Auto-refresh skipped") else None))
                if obs.measurements_fresh:
                    v.recording.append(state.timestamp_utc.timestamp(), state.measured_voltage, state.measured_current)
                fields = dict(voltage_setpoint_v=state.voltage_setpoint, current_limit_a=state.current_limit,
                              output_range=state.output_range.value, output_enabled=state.output_enabled,
                              regulation_mode=state.regulation_mode.value, faults=state.faults,
                              condition_register=state.condition_register)
                if old.state is None or any((getattr(old.state, key) != getattr(state, key))
                          for key in ("voltage_setpoint", "current_limit", "output_range",
                                      "output_enabled", "regulation_mode", "faults", "condition_register")):
                    self.log("state_changed", channel=k, **fields)
                if old.protection.hardware != item.protection:
                    self.log("hardware_protection", channel=k, hardware=asdict(item.protection))
                log = self.owner.activity_log
                if obs.measurements_fresh and log and log.wants_measurement(self.owner.session_id+f"-CH{k}"):
                    self.log("measurement", channel=k, sample=updated[k].samples,
                             sampled_at_local=state.timestamp_utc.astimezone().isoformat(),
                             voltage_v=state.measured_voltage, current_a=state.measured_current,
                             power_w=state.measured_power, **fields)
            self.snapshots = updated

    def submit(self, channel, name, operation, result, *, expected=None):
        with self.condition:
            self.owner._check_profile_access()
            if self.owner._stop or self.snapshot().status != SessionStatus.READY:
                raise SessionUnavailable("Instrument is not READY.")
            if self._request is not None or self._running:
                raise SessionBusy("Another command is running on this instrument.")
            if self._trip and name not in ("Output OFF", "Get setpoints", "Get hardware protection", "Reset trip", "Read error"):
                raise ControlRejected("Shared protection tripped; reset trip first.")
            f = Future()
            self._request = (channel, name, operation, result, f, expected or self._observed, monotonic())
            self.status(operation=f"{name} · CH{channel}", error=None)
            self.log("command_requested", channel=channel, command=name)
            return f

    def request_disconnect(self):
        with self.condition:
            self.owner._check_profile_access()
            if self.owner._stop or self.snapshot().status in (SessionStatus.ERROR, SessionStatus.DISCONNECTED):
                return
            self.owner._stop = True
            pending, self._request = self._request, None
            self.status(status=SessionStatus.DISCONNECTING)
            for v in self.views:
                v.recording.stop()
            self.log("disconnect_requested")
        if pending:
            pending[4].cancel()

    def wait_display(self):
        with self.condition:
            self.condition.wait_for(lambda: self.owner._stop, timeout=1.0)

    def set_cc_policy(self, channel, enabled, timeout_ms, before):
        with self.condition:
            old = self.snapshots[channel]
            if (old.protection.cc_enabled, old.protection.cc_timeout_ms) != (enabled, timeout_ms):
                self._cc_monitors[channel].reset()
            self.snapshots[channel] = replace(old, protection=replace(
                old.protection, cc_enabled=enabled, cc_timeout_ms=timeout_ms))
        self.log("software_protection", channel=channel, enabled=enabled, timeout_ms=timeout_ms)
        return before

    def forget_slots(self, slots):
        with self.condition:
            self.snapshots = {k: replace(s, configurations=tuple(c for c in s.configurations if c.number not in slots))
                              for k, s in self.snapshots.items()}

    def remember_slot(self, slot, obs, source):
        with self.condition:
            for k, old in self.snapshots.items():
                item = obs.channel(k)
                state = replace(item.state, timestamp_utc=item.settings_timestamp_utc)
                records = {c.number: c for c in old.configurations}
                records[slot] = ConfigurationObservation.from_state(slot, state, source)
                self.snapshots[k] = replace(old, configurations=tuple(records[n] for n in sorted(records)))
                self.log("memory_observation", channel=k, slot=slot, source=source,
                         voltage_setpoint_v=state.voltage_setpoint, current_limit_a=state.current_limit,
                         output_range=state.output_range.value)

    def update_memory_name(self, item):
        with self.condition:
            names = {n.number: n for n in self.snapshot().memory}
            names[item.number] = item
            self.status(memory=tuple(names[n] for n in sorted(names)))

    def scan_slots(self, driver, before, slots, *, refresh, initializing=False):
        if not slots or len(set(slots)) != len(slots):
            raise ControlRejected("Select distinct shared memory slots.")
        for slot in slots:
            driver._validate_memory_slot(slot)
        self.forget_slots(slots)
        self.status(progress=MemoryProgress(0, len(slots), "Recall both channels and verify OFF"))
        after = before
        for count, slot in enumerate(slots, 1):
            if self.owner._stop:
                raise ControlRejected("Configuration recall cancelled.")
            after = driver.recall_shared_slot(after, slot, confirm_unloaded=True)
            self.remember_slot(slot, after, "recall")
            if any(c.state.faults or c.state.regulation_mode == RegulationMode.UNKNOWN for c in after.channels):
                self._observe(driver, after, publish=not initializing)
                raise ControlRejected("Recall stopped: protection tripped.")
            driver._independent(after)
            self.status(progress=MemoryProgress(count, len(slots), f"Slot {slot} read"))
        if self.owner._stop:
            raise ControlRejected("Configuration recall cancelled.")
        if refresh:
            self.status(operation="Set both channels to 0 V / 0.1 A", progress=None)
            after = driver.reset_both_after_refresh(after)
            self.status(memory=driver.read_memory_names())
        else:
            for slot in slots:
                self.update_memory_name(driver.read_memory_slot(slot))
        return after

    def reset_trip(self, driver, before):
        if not self._trip:
            raise ControlRejected("No shared trip to reset.")
        after = driver.reset_shared_trip(before)
        self._trip = None
        self._off_verified = False
        for monitor in self._cc_monitors.values():
            monitor.reset()
        self.log("protection_reset")
        return after

    def _status_reason(self, channel, output, mode, faults):
        if faults or mode == RegulationMode.UNKNOWN:
            return f"CH{channel}: {', '.join(faults) or mode.value}"
        if self._trip:
            return self._trip if output else None
        reason = self._cc_monitors[channel].observe(
            SimpleNamespace(faults=faults, output_enabled=output, regulation_mode=mode),
            self.snapshot(channel).protection, monotonic())
        return f"CH{channel}: {reason}" if reason else None

    def _poll_status(self, driver, channel, output, mode, faults):
        reason = self._status_reason(channel, output, mode, faults)
        if reason and (not self._trip or output):
            checkpoint = driver.poll_checkpoint
            driver.poll_checkpoint = None
            try:
                self._trip_shutdown(driver, reason)
            finally:
                driver.poll_checkpoint = checkpoint
            raise _ProtectionInterrupted()

    def _trip_shutdown(self, driver, reason, obs=None):
        new_trip = self._trip is None or self._trip != reason
        self._trip = reason
        for monitor in self._cc_monitors.values():
            monitor.reset()
        stamp = datetime.now(timezone.utc).timestamp()
        events = []
        for v in self.views:
            if obs is not None and obs.measurements_fresh:
                sample = obs.channel(v.channel_id).state
                v.recording.append(sample.timestamp_utc.timestamp(), sample.measured_voltage, sample.measured_current)
            if new_trip:
                events.append((v, v.recording.add_event(stamp, reason)))
        self._off_verified = False
        # Never rely on a stale observation to claim shutdown.
        try:
            driver.set_output(False)
        except Exception:
            self.log("protection_shutdown", reason=reason, output_off_verified=False)
            raise
        else:
            self._off_verified = True
            self.log("protection_shutdown", reason=reason, output_off_verified=True)
        finally:
            for view, eid in events:
                view.recording.confirm_event(eid, off_verified=self._off_verified)
            with self.condition:
                self.snapshots = {k: replace(s, protection=replace(s.protection,
                    trip_reason=reason, off_verified=self._off_verified)) for k,s in self.snapshots.items()}

    def _observe(self, driver, obs, *, evaluate_cc=True, publish=True):
        reasons = []
        for c in obs.channels:
            st = c.state
            if evaluate_cc:
                reason = self._status_reason(c.channel_id, st.output_enabled, st.regulation_mode, st.faults)
            else:
                reason = (f"CH{c.channel_id}: {', '.join(st.faults) or st.regulation_mode.value}"
                          if st.faults or st.regulation_mode == RegulationMode.UNKNOWN else None)
            if reason:
                reasons.append(reason)
        if reasons and (not self._trip or obs.common_output_enabled):
            self._trip_shutdown(driver, "; ".join(reasons), obs)
            obs = driver.read_snapshot()
        elif self._trip and obs.common_output_enabled:
            self._trip_shutdown(driver, self._trip, obs)
            obs = driver.read_snapshot()
        if self._trip and obs.common_output_enabled is False:
            # A verified fresh OFF observation also confirms a restored latch.
            self._off_verified = True
        if publish:
            self.publish(obs)
        return obs

    def _initialise(self, driver):
        """Use the same opt-in automatic memory refresh as single outputs.

        A stored slot may restore OUTPUT ON, so the Connect flag is the
        caller's unloaded-bench authorization, not just a metadata request.
        Keep CONNECTING until all slots and both final setpoints are verified.
        """
        self.status(operation="Reading instrument state", progress=None)
        initial = self._observe(driver, driver.read_snapshot(), publish=False)
        if self.owner._stop:
            return False

        warning = None
        auto_refresh = self.owner._refresh_on_connect
        if auto_refresh and self._trip:
            warning = "Auto-refresh skipped: protection tripped. Reset trip first."
        elif auto_refresh and initial.common_output_enabled:
            warning = "Auto-refresh skipped: output already ON. Switch OFF before refresh."
        elif auto_refresh and (initial.tracking_enabled or initial.trigger_coupled):
            warning = "Auto-refresh skipped: disable Tracking and trigger coupling before refresh."

        if auto_refresh and warning is None:
            self.status(operation="Refresh configurations", progress=None)
            self.log("auto_refresh_started", slots=driver.profile.memory_locations)
            try:
                expected = self.scan_slots(
                    driver, initial, tuple(range(1, driver.profile.memory_locations+1)),
                    refresh=True, initializing=True)
            except ControlRejected as exc:
                if self.owner._stop and str(exc) == "Configuration recall cancelled.":
                    self.log("auto_refresh_cancelled")
                    return False
                raise
            if self.owner._stop:
                return False
            self.status(operation="Verify both outputs OFF", progress=None)
            final = driver.read_snapshot()
            driver.verify_deferred(expected, final)
            initial = self._observe(driver, final, publish=False)
            self.log("auto_refresh_completed")
        else:
            self.status(operation="Read memory names", progress=None)
            self.status(memory=driver.read_memory_names())
            if warning:
                self.log("auto_refresh_skipped", reason=warning)

        with self.condition:
            if self.owner._stop:
                return False
            self.publish(initial, warning=warning)
        return True

    def run(self, driver):
        """Command readback first; real measurements and deferred checks next."""
        try:
            if self.owner._stop or not self._initialise(driver):
                return
            next_full = monotonic() + FULL_POLL_SECONDS
            self.log_context()
            due = monotonic() + self.owner.poll_interval
            while True:
                with self.condition:
                    partial = self._observed is not None and not self._observed.measurements_fresh
                    while not self.owner._stop and self._request is None and not partial and monotonic() < due:
                        self.condition.wait(max(0., due-monotonic()))
                    # A pending verification must finish even during a normal
                    # disconnect, before releasing the exclusive connection.
                    if self.owner._stop and not partial:
                        return
                    energized_due = (self._observed is not None and self._observed.common_output_enabled
                                      and monotonic() >= due)
                    if (partial or energized_due) and (self._request is None or self._request[1] != "Output OFF"):
                        req = None
                    else:
                        req, self._request = self._request, None
                    self._running = req is not None
                if req:
                    channel, name, operation, result, future, before, submitted = req
                    if not future.set_running_or_notify_cancel():
                        with self.condition:
                            self._running = False
                            self.status(operation=None)
                        continue
                    started = monotonic()
                    q0, w0 = driver.query_count, driver.write_count
                    try:
                        if self._trip and name not in ("Output OFF", "Get setpoints", "Get hardware protection", "Reset trip", "Read error"):
                            raise ControlRejected("Shared protection tripped; reset trip first.")
                        raw = operation(driver, before)
                        if name in ("Set CC protection", "Say BEEP", "Read error"):
                            # No synthetic sample or redundant readback for a local policy or beep.
                            after = self._observed
                            self.status(operation=None, progress=None)
                        elif name == "Output OFF" and not raw.measurements_fresh:
                            for monitor in self._cc_monitors.values():
                                monitor.reset()
                            # OUTP? already confirmed OFF. Do not interpret
                            # cached per-channel regulation/fault data as new.
                            self.publish(raw)
                            after = raw
                        else:
                            after = self._observe(driver, raw)
                        if name == "Output ON" and (self._trip or not after.common_output_enabled):
                            raise ControlRejected("Shared output did not remain ON.")
                        if result == "error":
                            value = raw
                        else:
                            value = after.channel(channel)
                            value = value.protection if result == "protection" else value.state
                    except ControlRejected as exc:
                        # ControlRejected normally precedes a write. A rejection
                        # with cleanup failure notes must invalidate the session.
                        if getattr(exc, "__notes__", ()):
                            with self.condition:
                                self.status(status=SessionStatus.DISCONNECTING, state=None, operation=None)
                            future.set_exception(exc)
                            raise
                        try:
                            self._observe(driver, driver.read_snapshot())
                        except Exception as refresh:
                            with self.condition:
                                self.status(status=SessionStatus.DISCONNECTING, state=None, operation=None)
                            future.set_exception(refresh)
                            raise
                        with self.condition:
                            self._running = False
                        future.set_exception(exc)
                        self.log("command_result", channel=channel, command=name, outcome="rejected", error=str(exc))
                    except Exception as exc:
                        # Unexpected verification/I/O failure invalidates the whole session.
                        with self.condition:
                            self.status(status=SessionStatus.DISCONNECTING, state=None, operation=None)
                        future.set_exception(exc)
                        self.log("command_result", channel=channel, command=name, outcome="failed", error=str(exc))
                        raise
                    else:
                        with self.condition:
                            self._running = False
                        future.set_result(value)
                        self.log("command_result", channel=channel, command=name, outcome="completed",
                                 scpi_queries=driver.query_count-q0, scpi_writes=driver.write_count-w0,
                                 duration_ms=round((monotonic()-started)*1000, 1),
                                 queue_ms=round((started-submitted)*1000, 1),
                                 background_verification=not after.measurements_fresh)
                    finally:
                        with self.condition:
                            self._running = False
                else:
                    expected = self._observed
                    def checkpoint():
                        with self.condition:
                            # When energised, complete protection checks for both
                            # channels before ordinary queued operations.
                            if self._request is not None and (self._request[1] == "Output OFF"
                                    or (not partial and not expected.common_output_enabled)):
                                raise _PollInterrupted()
                    driver.poll_checkpoint = checkpoint
                    driver.status_observer = lambda *args: self._poll_status(driver, *args)
                    poll_started = monotonic()
                    pq0, pw0 = driver.query_count, driver.write_count
                    try:
                        # For a simple GET/no-op or confirmed OFF, existing
                        # controls are verified and a short measurement refresh
                        # suffices; write/enable cross-checks still require FULL.
                        full = (driver._last_snapshot is None
                                or (partial and expected.settings_verification_pending)
                                or (not partial and (self.owner.poll_mode != PollingMode.FAST
                                                     or monotonic() >= next_full)))
                        obs = driver.read_snapshot() if full else driver.read_fast_snapshot()
                    except _ProtectionInterrupted:
                        obs = None
                    except _PollInterrupted:
                        # Driver restored selected channel and invalidated its
                        # cached acquisition. The next iteration handles the queued command.
                        continue
                    finally:
                        driver.poll_checkpoint = None
                        driver.status_observer = None
                    if obs is None:
                        obs = driver.read_snapshot()
                        full = True
                    if (expected and expected.settings_verification_pending and not self._trip
                            and not any(c.state.faults or c.state.regulation_mode == RegulationMode.UNKNOWN
                                        for c in obs.channels)):
                        driver.verify_deferred(expected, obs)
                    self._observe(driver, obs, evaluate_cc=False)
                    if partial:
                        self.log("background_verification", outcome="completed",
                                 full_settings=full, scpi_queries=driver.query_count-pq0,
                                 scpi_writes=driver.write_count-pw0,
                                 duration_ms=round((monotonic()-poll_started)*1000, 1))
                    if full:
                        next_full = monotonic() + FULL_POLL_SECONDS
                    if self.owner._stop:
                        return
                due = monotonic() + (0 if req and req[1] in ("Set CC protection", "Say BEEP", "Read error") else self.owner.poll_interval)
        except Exception as exc:
            with self.condition:
                self.status(status=SessionStatus.DISCONNECTING, state=None, operation=None)
            try:
                self._trip_shutdown(driver, "COMMUNICATION / VERIFICATION FAILURE")
            except Exception:
                raise RuntimeError(f"{exc} · shared OUTPUT OFF NOT VERIFIED; check instrument.") from exc
            raise RuntimeError(f"{exc} · shared OUTPUT OFF verified.") from exc

    def finish(self, error):
        with self.condition:
            self.owner._stop = True
            pending, self._request = self._request, None
            self._running = False
            for v in self.views:
                v.recording.stop()
            self.status(status=SessionStatus.ERROR if error else SessionStatus.DISCONNECTED,
                        state=None, operation=None, error=error, verification_pending=False)
            self.log("session_status", status=self.snapshot().status.value, error=error)
        if pending and pending[4].set_running_or_notify_cancel():
            pending[4].set_exception(SessionUnavailable(error or "Session closed before command execution."))
