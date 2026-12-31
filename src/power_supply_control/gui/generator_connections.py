"""Main-window generator connections.

Workers remain independent of the PSU state/automation model. The common
manager reserves their ports until transport cleanup has actually completed.
All panel/cache operations run on the GUI thread.
"""
from dataclasses import replace
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QScrollArea

from ..generator_session import GeneratorSession, GeneratorSnapshot
from ..sessions import SessionSnapshot, SessionStatus, canonical_port
from .generator_hardware import HardwareGeneratorPanel, HardwareView

GENERATOR_INTERFACE = "Generator"


class GeneratorConnection:
    def __init__(self, hub, settings, token):
        self.hub = hub
        self.settings = settings
        self.token = token
        self.session_id = uuid4().hex
        self.session = hub.factory(settings)
        self.view = HardwareView()
        self.snapshot = GeneratorSnapshot()
        self.future = None
        self.action = None
        self.args = ()
        self.queued = None
        self.closing = False
        self.done = False
        self.next_poll = 0
        self.panel = HardwareGeneratorPanel(self.view, self.request)
        self.panel.notice.connect(lambda message: hub.notify(f"{settings.port} · {message}"))
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        # Unlike standalone preview, retain access to all controls at the
        # narrower common sidebar width.
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setWidget(self.panel)
        self.hub.stack.addWidget(self.scroll)
        self.panel.set_busy(True)

    @property
    def port(self):
        return self.settings.port

    @property
    def busy(self):
        return self.closing or self.queued is not None or (self.future is not None and self.action != "poll")

    @property
    def ready(self):
        return self.view.connected and not self.closing and not self.done

    def task_snapshot(self):
        status = (SessionStatus.ERROR if self.snapshot.error else
                  SessionStatus.DISCONNECTING if self.closing else SessionStatus.CONNECTING)
        return SessionSnapshot(self.port, status, identity=self.snapshot.identity,
                               error=self.snapshot.message if self.snapshot.error else None,
                               operation="Identifying 33250A and reading settings")

    def log(self, event, **fields):
        self.hub.manager.activity_log.emit(event, port=self.port, session_id=self.session_id,
                                          model="33250A", instrument_type="generator", **fields)

    def start(self, action, args=()):
        self.action, self.args = action, args
        self.future = self.session.submit(action, *args)
        if action != "poll":
            self.panel.set_busy(True)
            self.log("generator_command", action=action)
            self.hub.notify(f"{self.port} · {action.capitalize()}…")

    def request(self, action, *args):
        if not self.ready or self.hub.closing:
            return
        if self.future is not None:
            if self.action == "poll" and self.queued is None:
                self.queued = (action, args)
                self.panel.set_busy(True)
            return
        self.start(action, args)

    def disconnect(self):
        if self.done or self.closing:
            return
        self.closing = True
        self.queued = None
        self.panel.set_busy(True)
        if self.future is None:
            self.start("disconnect")

    def tick(self):
        if self.done:
            return
        if self.future is not None:
            if not self.future.done():
                return
            action, args, old = self.action, self.args, self.snapshot
            try:
                snap = self.future.result()
            except Exception as exc:
                snap = GeneratorSnapshot(message=f"{exc}. Check physical output.", error=True)
            self.future = self.action = None
            self.snapshot = snap
            self.view.update(snap)
            if snap.arb_inventory != old.arb_inventory:
                self.panel.render_arb_catalog()
            if snap.message:
                self.hub.notify(f"{self.port} · {snap.message}", snap.error)
            if action != "poll" or snap.message:
                self.log("generator_result", action=action, message=snap.message,
                         error=snap.error, output_enabled=snap.state.output_enabled if snap.state else None)
            if not self.view.connected:
                self.finish()
                return
            if self.closing:
                self.start("disconnect")
                return
            if not snap.error and (action in ("connect", "get", "apply", "recall") or (action in ("poll","refresh","arb_refresh","arb_delete") and snap.state != old.state)):
                self.panel.load_settings(self.view.settings)
            if snap.error:
                self.panel.update_draft()
            if not snap.error and action in ("connect", "refresh", "save", "recall"):
                if action in ("connect", "refresh"):
                    self.panel.slot_details.clear()
                if action in ("save", "recall"):
                    self.panel.slot_details[args[0]] = self.view.settings
                self.panel.render_slots()
            if action == "connect":
                s = self.settings
                self.panel.metadata.setText(
                    f"{snap.identity.manufacturer} · {s.port} · RS-232 · {s.baudrate} {s.framing}\n"
                    f"FW {snap.identity.firmware_version} · Poll {s.polling_delay_ms} ms")
            if action != "poll" or snap.state != old.state or self.queued is not None:
                self.panel.set_busy(False)
            self.next_poll = monotonic() + self.settings.polling_delay_ms/1000
            if self.queued is not None:
                action, args = self.queued
                self.queued = None
                self.start(action, args)
        elif self.ready and monotonic() >= self.next_poll:
            self.start("poll")

    def finish(self):
        if self.done:
            return
        # Called after a completed disconnect/failure, or on external app exit.
        # close waits for any in-flight operation and requests LOCAL once.
        try:
            self.session.close()
        finally:
            self.panel.animation_timer.stop()
            self.panel.burst_status_timer.stop()
            self.hub.stack.removeWidget(self.scroll)
            self.scroll.deleteLater()
            self.hub.manager.release_external_serial(self.port, self.token)
            self.done = True


class GeneratorConnections:
    def __init__(self, manager, stack, notify, factory=GeneratorSession):
        self.manager, self.stack, self.notify, self.factory = manager, stack, notify, factory
        self.entries = {}
        self.errors = {}
        self.closing = False

    def connect(self, settings, width):
        port = canonical_port(settings.port)
        settings = replace(settings, port=port)
        if self.closing or port in self.entries:
            raise RuntimeError("Generator connection already active or closing.")
        token = self.manager.reserve_external_serial(port)
        entry = None
        try:
            entry = GeneratorConnection(self, settings, token)
            entry.panel.fit_width(width)
            entry.start("connect")
            self.entries[port] = entry
            self.errors.pop(port, None)
        except Exception:
            if entry is not None:
                entry.finish()
            self.manager.release_external_serial(port, token)
            raise

    def tick(self):
        for port, entry in tuple(self.entries.items()):
            entry.tick()
            if entry.done:
                self.entries.pop(port)
                if entry.snapshot.error:
                    self.errors[port] = entry.task_snapshot()

    def request_close(self):
        self.closing = True
        for entry in self.entries.values():
            entry.disconnect()

    def finish(self):
        self.closing = True
        for entry in tuple(self.entries.values()):
            entry.finish()
        self.entries.clear()
