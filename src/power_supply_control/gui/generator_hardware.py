"""Stage 4.1: real generator panel, isolated from the PSU manager."""
from dataclasses import asdict
import json
from time import monotonic

from PySide6.QtCore import Qt, QSettings, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QMainWindow, QMessageBox,
    QScrollArea, QVBoxLayout, QWidget, QInputDialog, QSizePolicy, QComboBox,
)

from .. import __version__
from ..arbitrary import ArbKind
from ..drivers.agilent_33250a_integrated import shape_name, volatile_shape, Integrated33250ADriver
from ..drivers.agilent_33250a_arb import BUILTINS, RESERVED, arb_name
from ..generator import Waveform, GeneratorValidationError, GeneratorSettings, SignalMode, BurstType, TriggerSource, ModulationSource
from ..generator_session import GeneratorSession, GeneratorSnapshot
from ..transport.serial_transport import GeneratorSerialSettings, list_ports
from .generator_demo import GeneratorPanel, NoWheelCombo, button, card, label, describe
from .theme import apply_theme, current_theme
from .widgets import OutputIndicator


class HardwareView:
    """GUI-thread cache only, not a simulator and never a transport."""
    def __init__(self):
        self.settings = GeneratorSettings().validate()
        self.connected = False
        self.output_enabled = False
        self.slots = {}
        self.arb_inventory = None
        self.gate_active = False
        self.modulation_input = 0.0  # illustrative external preview, not acquired

    def update(self, snapshot):
        self.connected = snapshot.state is not None
        self.output_enabled = snapshot.state.output_enabled if self.connected else False
        if self.connected:
            self.settings = snapshot.state.settings
        self.slots = {s.number: s for s in snapshot.slots}
        self.arb_inventory = snapshot.arb_inventory

    def burst_status(self):
        return "Timing not measured"

    sweep_status = burst_status
    modulation_status = burst_status


class HardwareGeneratorPanel(GeneratorPanel):
    """Reuse the exact draft editor and drawing code; actions submit to worker."""
    def __init__(self, view, request):
        self.request = request
        self.busy = False
        self._constructing = True
        self.slot_details = {}
        super().__init__(view, allow_arbitrary=True)
        self._constructing = False
        header = self.body.itemAt(0).layout()
        self.error_button = button("Read error", lambda: self.request("read_error"))
        self.beep_button = button("Say BEEP", lambda: self.request("beep"))
        header.insertWidget(header.count()-1, self.beep_button)
        header.insertWidget(header.count()-1, self.error_button)
        self.arb_mem = QWidget()
        memory = QVBoxLayout(self.arb_mem)
        memory.setContentsMargins(0, 3, 0, 0)
        memory.setSpacing(4)
        row = QHBoxLayout()
        row.addWidget(label("ARB memory", "section"), 1)
        self.arb_free = label("Not read", "muted")
        row.addWidget(self.arb_free)
        memory.addLayout(row)
        self.arb_slot = NoWheelCombo()
        self.arb_slot.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.arb_slot.setMinimumContentsLength(12)
        self.arb_slot.addItem("Select stored ARB", None)
        self.arb_slot.currentIndexChanged.connect(lambda _: self.update_arb_actions())
        memory.addWidget(self.arb_slot)
        row = QHBoxLayout()
        row.setSpacing(5)
        self.arb_copy = button("Copy…", self.copy_arb)
        self.arb_delete = button("Delete", self.delete_arb)
        self.arb_refresh = button("Refresh", lambda: self.request("arb_refresh"))
        for b in (self.arb_copy, self.arb_delete, self.arb_refresh):
            b.setStyleSheet("QPushButton { padding-left: 4px; padding-right: 4px; }")
            row.addWidget(b)
        row.addStretch()
        memory.addLayout(row)
        self.arb_detail = label("", "muted", True)
        self.arb_detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        memory.addWidget(self.arb_detail)
        layout = self.memory_card.layout()
        layout.insertWidget(layout.count()-1, self.arb_mem)
        self.render_slots()
        self.update_state()

    def set_busy(self, busy):
        self.busy = busy
        # Prevent losing edits or issuing two mutations during verification.
        self.setEnabled(self.simulator.connected and not busy)
        self.update_state()

    def update_state(self):
        sim = self.simulator
        connected = sim.connected
        ready = connected and not self.busy
        kind = "busy" if self.busy else "on" if sim.output_enabled else "off" if connected else "unknown"
        state = ("BUSY" if self.busy else
                 "OUTPUT ON" if sim.output_enabled else "OUTPUT OFF" if connected else "OUTPUT UNKNOWN")
        self.indicator.set_status(state, kind)
        self.power.update_appearance(state, kind)
        self.power.setEnabled(ready and (sim.output_enabled or not self._dirty))
        self.set_button.setEnabled(ready and not sim.output_enabled and self._valid_draft is not None)
        self.set_button.setToolTip("Switch OUTPUT OFF before applying settings." if sim.output_enabled else "")
        self.get_button.setEnabled(ready)
        slot = sim.slots.get(self.slot.currentData())
        self.save_button.setEnabled(ready and not sim.output_enabled and not self._dirty and slot is not None and not volatile_shape(sim.settings))
        self.recall_button.setEnabled(ready and not sim.output_enabled and slot is not None and slot.valid)
        self.refresh_button.setEnabled(ready)
        if hasattr(self, "error_button"):
            self.error_button.setEnabled(ready)
            self.beep_button.setEnabled(ready)
        if hasattr(self, "arb_mem"):
            self.update_arb_memory(ready)
        if not connected:
            self.applied.setText("Not connected")
        self._update_burst_runtime()
        self._refresh_preview()
        self.changed.emit()

    def _update_burst_runtime(self):
        sim = self.simulator
        s = sim.settings
        bus = (s.trigger_source == TriggerSource.BUS and
               (s.signal_mode == SignalMode.SWEEP or
                (s.signal_mode == SignalMode.BURST and s.burst_type == BurstType.TRIGGERED)))
        # No software controls for physical external inputs and no invented
        # trigger/gate state on a device without live waveform measurements.
        show = bus and self._signal_mode == s.signal_mode
        self.trigger_button.setText("Trigger")
        self.trigger_button.setVisible(show)
        self.trigger_button.setEnabled(show and sim.connected and sim.output_enabled and not self.busy and not self._dirty)
        self.gate_button.hide()
        self.mod_input_box.hide()
        self.fsk_input_button.hide()
        self.runtime_controls.setVisible(show)
        self.burst_runtime.setText("Unknown" if not sim.connected else
                                   "ON" if sim.output_enabled else "OFF")
        self._fit_mode_header()
        self.burst_status_timer.stop()

    def _burst_animation_enabled(self, settings):
        # A real burst's timing cannot be inferred from GUI command times.
        return False

    def _refresh_preview(self):
        super()._refresh_preview()
        note = self.preview_note.text().replace("held simulated input", "external input unknown (0 V example)")
        self.preview_note.setText(note)
        self.preview_note.setToolTip("Calculated preview only; no generator output or external input is measured. "
                                     "Animation is illustrative, not synchronized to hardware.")
        s = self._preview_settings()
        if (not self.simulator.connected or self.busy or
            (s and s.signal_mode == SignalMode.MODULATION and s.mod_source == ModulationSource.EXTERNAL)):
            self.animation_timer.stop()
            self.burst_cursor.hide()

    def render_arb_catalog(self):
        inv = self.simulator.arb_inventory
        key = self.arb_kind.currentData()
        old = self.arb_kind.blockSignals(True)
        self._arb_refs = {}
        try:
            for i in reversed(range(self.arb_kind.count())):
                if str(self.arb_kind.itemData(i)).startswith("stored:"):
                    self.arb_kind.removeItem(i)
            if inv:
                for attr in inv.attributes:
                    if attr.name not in BUILTINS.values():
                        self._arb_refs[attr.name] = attr
                        self.arb_kind.addItem(attr.name, "stored:"+attr.name)
                        self.arb_kind.setItemData(self.arb_kind.count()-1,
                            f"{attr.points} pts · PTP {attr.peak_to_peak:.5g} · Avg {attr.average:.5g}",
                            Qt.ItemDataRole.ToolTipRole)
            if key is not None and self.arb_kind.findData(key) < 0:
                self.arb_kind.addItem(key[7:]+" (unavailable)", key)
            self.arb_kind.setCurrentIndex(self.arb_kind.findData(key))
        finally:
            self.arb_kind.blockSignals(old)
        # Independent, explicit deletion target; never auto-select another name.
        selected = self.arb_slot.currentData()
        old = self.arb_slot.blockSignals(True)
        try:
            self.arb_slot.clear()
            self.arb_slot.addItem("Select stored ARB", None)
            if inv:
                for name in inv.catalog.nonvolatile:
                    attr = inv.attribute(name)
                    self.arb_slot.addItem(name, name)
                    if attr:
                        self.arb_slot.setItemData(self.arb_slot.count()-1,
                            f"{attr.points} pts · PTP {attr.peak_to_peak:.5g} · Avg {attr.average:.5g}",
                            Qt.ItemDataRole.ToolTipRole)
            self.arb_slot.setCurrentIndex(max(0, self.arb_slot.findData(selected)))
        finally:
            self.arb_slot.blockSignals(old)
        self.update_draft()

    def load_settings(self, s):
        super().load_settings(s)
        # The base editor retains inactive ARB selections in standard modes.
        # Do not reintroduce a reference to a deleted name after Get.
        inv = self.simulator.arb_inventory
        if (hasattr(self, "arb_slot") and inv and s.arbitrary.kind == ArbKind.STORED
                and s.arbitrary.reference.name not in inv.catalog.names):
            self.render_arb_catalog()

    def update_arb_actions(self):
        sim = self.simulator
        inv = sim.arb_inventory
        ready = sim.connected and not self.busy
        name = self.arb_slot.currentData()
        active = sim.settings.waveform == Waveform.ARBITRARY and shape_name(sim.settings.arbitrary) == name
        self.arb_slot.setEnabled(bool(ready and inv and inv.catalog.nonvolatile))
        self.arb_refresh.setEnabled(ready)
        self.arb_delete.setEnabled(bool(ready and not sim.output_enabled and inv
            and name in inv.catalog.nonvolatile and not active))
        if active:
            self.arb_delete.setToolTip("Apply another waveform before deleting the active ARB.")
        elif sim.output_enabled:
            self.arb_delete.setToolTip("Switch OUTPUT OFF before deleting ARB.")
        else:
            self.arb_delete.setToolTip("Permanently delete the selected named waveform.")
        self.arb_refresh.setToolTip("Read ARB memory only, without recalling configurations.")

    def update_arb_memory(self, ready):
        inv = self.simulator.arb_inventory
        show = self.shape.currentData() == Waveform.ARBITRARY.value
        visibility_changed = show == self.arb_mem.isHidden()
        self.arb_mem.setVisible(show)
        if visibility_changed:
            self.memory_card.layout().invalidate()
            self.fit_width(self._available_width)
        self.arb_free.setText(f"{inv.catalog.free} / 4 free" if inv else "Not read")
        self.update_arb_actions()
        self.arb_copy.setEnabled(bool(ready and not self.simulator.output_enabled
            and not self._dirty and inv and inv.catalog.free and inv.catalog.volatile
            and volatile_shape(self.simulator.settings)))
        self.arb_copy.setToolTip("Copy VOLATILE to a new name. Existing ARB names cannot be overwritten.")
        if volatile_shape(self.simulator.settings):
            self.save_button.setToolTip("Store the volatile waveform under a new name and select it before saving a configuration.")
        else:
            self.save_button.setToolTip("")
        key = self.arb_kind.currentData()
        attr = None
        if inv:
            if str(key).startswith("stored:"):
                attr = inv.attribute(key[7:])
            elif key == ArbKind.CUSTOM.value:
                attr = inv.attribute("VOLATILE") if self._valid_draft and not self._dirty else None
            else:
                try:
                    attr = inv.attribute(BUILTINS[ArbKind(key)])
                except (KeyError, ValueError):
                    pass
        if attr:
            self.arb_detail.setText(f"{attr.name} · {attr.points} pts\nPTP {attr.peak_to_peak:.5g} · Avg {attr.average:.5g}")
        elif key == ArbKind.CUSTOM.value:
            self.arb_detail.setText(f"{len(self._arb_custom)} local samples")
        else:
            self.arb_detail.setText("")

    def _read_draft(self, captured=None):
        s = super()._read_draft(captured)
        inv = self.simulator.arb_inventory
        if s.waveform == Waveform.ARBITRARY and inv and s.arbitrary.kind != ArbKind.CUSTOM:
            attr = inv.attribute(shape_name(s.arbitrary))
            if not attr:
                raise GeneratorValidationError("Waveform not in device memory. Refresh.", "arbitrary")
            try:
                Integrated33250ADriver.check_span(s, attr)
            except Exception as exc:
                raise GeneratorValidationError(str(exc), "amplitude_vpp") from exc
        return s

    def copy_arb(self, *_):
        if not self.arb_copy.isEnabled():
            return
        name, ok = QInputDialog.getText(self, "Store ARB", "New waveform name (max. 12 characters):")
        if not ok:
            return
        try:
            name = arb_name(name)
            if name in RESERVED or name in self.simulator.arb_inventory.catalog.names:
                raise ValueError("Existing and reserved names cannot be overwritten.")
        except ValueError as exc:
            self.notice.emit(str(exc))
            return
        if QMessageBox.question(self, "Store ARB", f"Copy VOLATILE to {name}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.request("arb_copy", name)

    def delete_arb(self, *_):
        if not self.arb_delete.isEnabled():
            return
        name = self.arb_slot.currentData()
        inv = self.simulator.arb_inventory
        attr = inv.attribute(name)
        if not attr:
            return
        if QMessageBox.question(self, "Delete ARB",
                f"Permanently delete {name} ({attr.points} points) from instrument memory?\n\n"
                "Samples cannot be recovered by this application. Saved configurations "
                "that refer to this waveform may no longer recall correctly.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.request("arb_delete", name, attr)

    def apply(self, *_):
        if self._valid_draft is None or not self.set_button.isEnabled():
            return
        draft = self._valid_draft
        replace_volatile = False
        inv = self.simulator.arb_inventory
        if draft.waveform == Waveform.ARBITRARY and draft.arbitrary.kind == ArbKind.CUSTOM:
            current = self.simulator.settings
            same_custom = current.waveform == Waveform.ARBITRARY and current.arbitrary == draft.arbitrary
            if inv and inv.catalog.volatile and not same_custom:
                if QMessageBox.question(self, "Upload Custom",
                        "Replace VOLATILE with the local samples? Named ARB waveforms will not be changed.",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                    return
                replace_volatile = True
            self.request("apply", draft, replace_volatile)
        else:
            self.request("apply", draft)

    def get(self, *_):
        self.request("get")

    def toggle_output(self, *_):
        if self.simulator.output_enabled or not self._dirty:
            self.request("output", not self.simulator.output_enabled, self.simulator.settings)

    def fire_trigger(self, *_):
        if not self._dirty:
            self.request("trigger")

    def toggle_gate(self, *_):
        pass

    def change_mod_input(self, *_):
        pass

    def toggle_fsk_input(self, *_):
        pass

    def refresh_slots(self, *_):
        if self._constructing:
            self.render_slots()
        else:
            self.request("refresh")

    def render_slots(self):
        selected = self.slot.currentData() or 1
        old = self.slot.blockSignals(True)
        self.slot.clear()
        for n in range(1,5):
            slot = self.simulator.slots.get(n)
            name = (slot.name or "Stored") if slot and slot.valid else "Empty" if slot else "Unknown"
            self.slot.addItem(f"Slot {n} · {name}", n)
            self.slot.setItemData(self.slot.count()-1, name, Qt.ItemDataRole.ToolTipRole)
        self.slot.setCurrentIndex(self.slot.findData(selected))
        self.slot.blockSignals(old)
        self.update_slot()

    def update_slot(self, *_):
        n = self.slot.currentData()
        slot = self.simulator.slots.get(n)
        if slot and slot.valid:
            detail = self.slot_details.get(n)
            self.slot_detail.setText(describe(detail) if detail else "Stored state · Recall to read settings")
        else:
            self.slot_detail.setText("Empty slot" if slot else "Not read")
        self.update_state()

    def save(self, *_):
        if self.busy or self._dirty or self.simulator.output_enabled or volatile_shape(self.simulator.settings):
            return
        n = self.slot.currentData()
        slot = self.simulator.slots.get(n)
        if slot is None:
            return
        if slot.valid and QMessageBox.question(self, "Save configuration",
            f"Overwrite configuration in slot {n} ({slot.name or 'Stored'})?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.request("save", n, self.simulator.settings)

    def recall(self, *_):
        n = self.slot.currentData()
        slot = self.simulator.slots.get(n)
        if self.busy or self.simulator.output_enabled or not slot or not slot.valid:
            return
        if QMessageBox.question(self, "Recall configuration",
            f"Recall slot {n}? Disconnect load and external control wiring first. "
            "The stored state may temporarily enable the output.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.request("recall", n, True)


class GeneratorHardwareWindow(QMainWindow):
    """Stage 4.1 hardware shell. Later the panel can be hosted in MainWindow."""
    def __init__(self, parent=None, *, connection_store=None, port_provider=list_ports,
                 session_factory=GeneratorSession):
        super().__init__(parent)
        self.connection_store = connection_store
        self.port_provider = port_provider
        self.session_factory = session_factory
        self.session = None
        self.snapshot = GeneratorSnapshot()
        self.view = HardwareView()
        self.future = None
        self.action = None
        self.action_args = ()
        self.queued = None
        self.next_poll = 0.
        self.closing = False
        self._settings = {}
        self.setWindowTitle("PowerSupplyControl — Agilent 33250A")
        self.resize(1050,730)
        self.setMinimumSize(840,550)
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0,0,0,0)
        outer.setSpacing(0)
        toolbar = QFrame()
        toolbar.setObjectName("toolbar")
        top = QVBoxLayout(toolbar)
        top.setContentsMargins(15,10,15,10)
        title = QHBoxLayout()
        title.addWidget(label("Power Supply Control", "appTitle"))
        title.addStretch()
        self.count = label("0 devices connected", "muted")
        title.addWidget(self.count)
        top.addLayout(title)
        controls = QHBoxLayout()
        controls.addWidget(label("RS-232", "muted"))
        self.ports = NoWheelCombo()
        controls.addWidget(self.ports,1)
        self.refresh_ports_button = button("Refresh", self.refresh_ports)
        self.settings_button = button("Settings", self.open_settings)
        self.connect_button = button("Connect", self.connect_port, True)
        self.disconnect_button = button("Disconnect", self.disconnect_port)
        for w in (self.refresh_ports_button,self.settings_button,self.connect_button,self.disconnect_button):
            controls.addWidget(w)
        controls.addWidget(label("Theme", "muted"))
        self.theme = NoWheelCombo()
        self.theme.addItems(["Light","Dark"])
        self.theme.setCurrentText(current_theme().title())
        controls.addWidget(self.theme)
        top.addLayout(controls)
        outer.addWidget(toolbar)
        row = QHBoxLayout()
        row.setSpacing(0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(176)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(8,12,8,10)
        side.addWidget(label("DEVICES","muted"))
        self.device_card, dl = card()
        head = QHBoxLayout()
        head.addWidget(label("33250A","section"),1)
        self.side_indicator = OutputIndicator()
        head.addWidget(self.side_indicator)
        dl.addLayout(head)
        self.side_port = label("", "muted", True)
        self.side_output = label("Output unknown")
        self.side_values = label("", "muted", True)
        for w in (self.side_port,self.side_output,self.side_values):
            dl.addWidget(w)
        side.addWidget(self.device_card)
        side.addWidget(label("CONNECTION STATUS","muted"))
        self.connection_status = label("Disconnected","muted",True)
        side.addWidget(self.connection_status)
        side.addStretch()
        side.addWidget(label("Disconnect returns to LOCAL. It does not switch the output OFF.","muted",True))
        row.addWidget(sidebar)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.panel = HardwareGeneratorPanel(self.view, self.request)
        self.scroll.setWidget(self.panel)
        row.addWidget(self.scroll,1)
        outer.addLayout(row,1)
        footer = QHBoxLayout()
        footer.setContentsMargins(11,5,11,5)
        self.status = label("Select the generator COM port.", "muted",True)
        footer.addWidget(self.status,1)
        footer.addWidget(label(f"v{__version__}", "muted"))
        outer.addLayout(footer)
        self.panel.changed.connect(self.update_card)
        self.ports.currentIndexChanged.connect(self.update_card)
        self.theme.currentTextChanged.connect(self.change_theme)
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self.tick)
        self.refresh_ports()
        self.panel.set_busy(False)
        self.timer.start()

    def settings_for(self, port):
        if port not in self._settings:
            settings = GeneratorSerialSettings(port, handshake="DTR/DSR",
                                               port_settle_ms=800, scpi_delay_ms=100)
            if self.connection_store is not None:
                raw = self.connection_store.value(f"generator_serial_settings/{port}", "", type=str)
                if raw:
                    try:
                        values = json.loads(raw)
                        values["port"] = port
                        settings = GeneratorSerialSettings(**values)
                    except (ValueError, TypeError, KeyError):
                        pass
            self._settings[port] = settings
        return self._settings[port]

    def open_settings(self, *_):
        port = self.ports.currentData()
        if not port or self.session is not None:
            return
        from .window import SettingsDialog
        dlg = SettingsDialog(self.settings_for(port), False, self)
        dlg.poll_delay.setToolTip("Delay after each completed output-state query or user operation. "
                                  "Full settings are read with Get.")
        if dlg.exec() == QDialog.DialogCode.Accepted:
            settings = dlg.values()
            self._settings[port] = settings
            if self.connection_store is not None:
                self.connection_store.setValue(f"generator_serial_settings/{port}",json.dumps(asdict(settings)))
                self.connection_store.sync()
            self.update_card()

    def refresh_ports(self, *_):
        if self.session is not None:
            return
        selected = self.ports.currentData()
        try:
            ports = self.port_provider()
        except Exception as exc:
            self.status.setText(str(exc))
            return
        old = self.ports.blockSignals(True)
        self.ports.clear()
        for port, desc in ports:
            self.ports.addItem(f"{port} — {desc}",port)
        if selected is not None and self.ports.findData(selected) >= 0:
            self.ports.setCurrentIndex(self.ports.findData(selected))
        self.ports.blockSignals(old)
        self.update_card()

    def connect_port(self, *_):
        port = self.ports.currentData()
        if not port or self.session is not None or self.closing:
            return
        self.session = self.session_factory(self.settings_for(port))
        self.panel.slot_details.clear()
        self._start("connect", ())

    def disconnect_port(self, *_):
        self.request("disconnect")

    def request(self, action, *args):
        if self.closing or self.session is None or not self.view.connected:
            return
        if self.future is not None:
            # During a background poll the user can issue one command, not
            # multiple commands based on a changing state.
            if self.action == "poll" and self.queued is None:
                self.queued = (action,args)
                self.panel.set_busy(True)
                self.update_card()
            return
        self._start(action,args)

    def _start(self, action, args):
        self.action, self.action_args = action,args
        self.future = self.session.submit(action,*args)
        if action != "poll":
            self.panel.set_busy(True)
            self.status.setText(f"{action.capitalize()}…")
        self.update_card()

    def tick(self):
        if self.future is not None:
            if not self.future.done():
                return
            action, args = self.action, self.action_args
            try:
                snap = self.future.result()
            except Exception as exc:
                snap = GeneratorSnapshot(message=f"{exc}. Check the physical output.",error=True)
            self.future = self.action = None
            old = self.snapshot
            self.snapshot = snap
            self.view.update(snap)
            if snap.arb_inventory != old.arb_inventory:
                self.panel.render_arb_catalog()
            if snap.message:
                self.status.setText(snap.message)
            if not self.view.connected:
                self.queued = None
                if self.session:
                    self.session.close()
                    self.session = None
                self.panel.slot_details.clear()
                self.panel.render_slots()
            elif not snap.error and (action in ("connect","get","apply","recall") or (action in ("poll","refresh","arb_refresh","arb_delete") and snap.state != old.state)):
                self.panel.load_settings(self.view.settings)
            if snap.error and self.view.connected:
                self.panel.update_draft()
            if not snap.error and action in ("connect","refresh","save","recall") and self.view.connected:
                if action in ("connect","refresh"):
                    self.panel.slot_details.clear()
                if action in ("save","recall"):
                    self.panel.slot_details[args[0]] = self.view.settings
                self.panel.render_slots()
            self.panel.set_busy(False)
            if self.session is not None:
                self.next_poll = monotonic() + self.session.settings.polling_delay_ms/1000
            if self.closing:
                if self.session is not None:
                    self._start("disconnect",())
                else:
                    self.close()
                return
            if self.queued is not None:
                action,args = self.queued
                self.queued = None
                self._start(action,args)
            self.update_card()
        elif self.session is not None and self.view.connected and monotonic()>=self.next_poll:
            self._start("poll",())

    def update_card(self,*_):
        port = self.ports.currentData()
        active = self.session is not None
        connected = self.view.connected
        busy = self.future is not None and self.action != "poll" or self.queued is not None
        self.connect_button.setEnabled(bool(port and not active and not self.closing))
        self.disconnect_button.setEnabled(connected and not busy and not self.closing)
        for w in (self.ports,self.settings_button,self.refresh_ports_button):
            w.setEnabled(not active and not self.closing)
        self.settings_button.setEnabled(bool(port and not active and not self.closing))
        self.count.setText("1 device connected" if connected else "0 devices connected")
        self.device_card.setVisible(connected)
        self.side_port.setText(f"{port or ''} · RS-232")
        state = "Output ON" if self.view.output_enabled else "Output OFF" if connected else "Output unknown"
        self.side_output.setText(state)
        self.side_indicator.set_status(state, "busy" if busy else "on" if self.view.output_enabled else "off" if connected else "unknown")
        self.side_values.setText(describe(self.view.settings) if connected else "")
        identity = self.snapshot.identity
        if connected and identity:
            s = self.session.settings
            self.panel.metadata.setText(f"{identity.manufacturer} · {s.port} · RS-232 · {s.baudrate} {s.framing}\n"
                                        f"FW {identity.firmware_version} · Poll {s.polling_delay_ms} ms")
        else:
            self.panel.metadata.setText("Agilent 33250A · not connected")
        self.connection_status.setText(self.snapshot.message if self.snapshot.error else
                                       "Connected · busy" if connected and busy else
                                       "Connected" if connected else "Connecting…" if active else "Disconnected")
        self.panel.fit_width(self.width()-176)

    def change_theme(self,mode):
        apply_theme(QApplication.instance(), mode.lower())
        self.panel.apply_theme()
        self.side_indicator.update()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,"panel"):
            self.panel.fit_width(self.width()-176)

    def finish(self):
        if self.session:
            self.session.close()
            self.session = None

    def closeEvent(self,event):
        self.closing = True
        self.queued = None
        if self.session is not None:
            self.panel.set_busy(True)
            if self.future is None:
                self._start("disconnect",())
            event.ignore()
            return
        self.timer.stop()
        self.panel.animation_timer.stop()
        self.panel.burst_status_timer.stop()
        event.accept()
