"""PowerSupplyControl GUI entry point. The diagnostics main.py is unchanged."""
import argparse
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import traceback

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from power_supply_control import __version__
from power_supply_control.gui.demo import DEMO_PORTS, DemoTransport
from power_supply_control.gui.demo_e3648 import DEMO_DUAL_PORT
from power_supply_control.multichannel_demo_session import DemoMultiDeviceManager
from power_supply_control.gui.demo_n5700 import DemoN5700Transport
from power_supply_control.transport.ethernet_transport import EthernetSettings
from power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
from power_supply_control.gui.theme import apply_theme
from power_supply_control.gui.window import MainWindow
from power_supply_control.sessions import DeviceManager, SessionStatus
from power_supply_control.transport.serial_transport import SerialSettings, list_ports


def application_icon():
    # Relative to the imported entry point, including in the PyInstaller bundle.
    return QIcon(str(Path(__file__).resolve().parent / "power_supply_control" /
                     "resources" / "PowerSupplyControl.ico"))


def generator_panel_smoke_test():
    """Check the bundled production panel with an in-memory snapshot, never a COM port."""
    from power_supply_control.arbitrary import ArbAttributes, ArbKind, ArbitraryShape
    from power_supply_control.drivers.agilent_33250a import GeneratorState, GeneratorMemorySlot
    from power_supply_control.drivers.agilent_33250a_arb import ArbCatalog, BUILTINS
    from power_supply_control.drivers.agilent_33250a_integrated import ArbInventory
    from power_supply_control.generator import GeneratorSettings, Waveform
    from power_supply_control.generator_session import GeneratorSnapshot
    from power_supply_control.gui.generator_hardware import HardwareGeneratorPanel, HardwareView

    # Synthetic catalog only: no GeneratorSession or serial transport.
    names = (*BUILTINS.values(), "SMOKE_ARB", "VOLATILE")
    inventory = ArbInventory(
        ArbCatalog(names, ("SMOKE_ARB",), 3),
        tuple(ArbAttributes(name, 16384, 1., 0.) for name in names),
    )
    settings = GeneratorSettings(
        waveform=Waveform.ARBITRARY, frequency_hz=1000., amplitude_vpp=.5, offset_v=0.,
        arbitrary=ArbitraryShape(ArbKind.CUSTOM, (-1., 0., 1., 0.)),
    ).validate()
    view = HardwareView()
    view.update(GeneratorSnapshot(
        state=GeneratorState(settings, False), slots=(GeneratorMemorySlot(1, False),),
        arb_inventory=inventory,
    ))
    requests = []
    panel = HardwareGeneratorPanel(view, lambda *args: requests.append(args))
    try:
        panel.render_arb_catalog()
        panel.load_settings(settings)
        panel.set_busy(False)
        x, y = panel.curve.getData()
        if (x is None or y is None or len(x) < 2 or
                not panel.arb_copy.isEnabled() or panel.arb_delete.isEnabled()
                or panel.arb_free.text() != "3 / 4 free"
                or panel.arb_kind.currentData() != ArbKind.CUSTOM.value):
            raise RuntimeError("Packaged generator panel did not render the local ARB.")
        panel.arb_slot.setCurrentIndex(panel.arb_slot.findData("SMOKE_ARB"))
        if not panel.arb_delete.isEnabled():
            raise RuntimeError("Packaged generator ARB catalog selection failed.")
        panel.arb_refresh.click()
        if requests != [("arb_refresh",)]:
            raise RuntimeError("Packaged generator memory action failed.")
    finally:
        panel.close()
        panel.deleteLater()


def smoke_test(app):
    """Exercise a packaged application without touching real ports or user settings."""
    if app.windowIcon().isNull():
        return 1
    with TemporaryDirectory(prefix="PowerSupplyControl-smoke-") as folder:
        root = Path(folder)
        settings = QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat)
        apply_theme(app, "dark")
        manager = DemoMultiDeviceManager(transport_factory=DemoTransport, poll_interval=.1)
        try:
            window = MainWindow(manager, lambda: [*DEMO_PORTS, (DEMO_DUAL_PORT, "Simulated E3648A")], demo=True,
                                theme_settings=settings, log_directory=root / "logs")
            window.show()
            session = manager.connect(SerialSettings("COM35"), allow_remote=True, display=False, protect=True)
            dual = manager.connect(SerialSettings(DEMO_DUAL_PORT), allow_remote=True,
                                   protect=True, display=False, refresh_on_connect=True)
            lan = manager.connect(EthernetSettings("192.0.2.1"), allow_remote=True,
                                  protect=True, display=False,
                                  ethernet_transport_factory=DemoN5700Transport)
            # Explicitly inject the byte-level simulator. Never open COM29
            # in the frozen smoke test, even if a physical port exists.
            usb = manager.connect(DPS150Settings("COM29", open_settle_s=0, session_settle_s=0),
                                  allow_remote=True, display=False, poll_interval=.1,
                                  dps150_transport_factory=lambda config: DPS150Transport(
                                      config, serial_factory=DPS150SimulatedSerial))
            deadline = monotonic() + 20
            result = 1
            timer = QTimer(window)
            sequence = None
            sequence_path = root / "smoke-sequence.csv"

            def finish(code):
                nonlocal result
                result = code
                timer.stop()
                window.close()

            def check():
                nonlocal deadline, sequence
                if sequence is not None:
                    if sequence.last_result is None:
                        if monotonic() >= deadline:
                            finish(1)
                        return
                    try:
                        from power_supply_control.sequencing import Phase
                        from power_supply_control.sequence_csv import export_sequence_csv
                        from power_supply_control.csv_recording import load_offline_csv
                        p = sequence.last_result
                        if p.phase != Phase.COMPLETED or not p.off_verified:
                            raise RuntimeError(f"Packaged sequence failed: {p.error}")
                        if len(window._sequence_archives) != 1:
                            raise RuntimeError("Packaged sequence recording missing.")
                        recording = window._sequence_archives[0]
                        if (len(recording.series) != 5 or not all(series.view.count for series in recording.series)
                                or not any(series.model == "DPS-150" and series.port == "COM29"
                                           for series in recording.series)):
                            raise RuntimeError("Packaged sequence did not record all five channels, including USB.")
                        export_sequence_csv(recording, sequence_path)
                        reopened = load_offline_csv(sequence_path).archive
                        if (reopened.run_id != recording.run_id or reopened.count != recording.count
                                or tuple(s.key for s in reopened.series) != tuple(s.key for s in recording.series)
                                or len(reopened.markers) != len(recording.markers)):
                            raise RuntimeError("Packaged sequence CSV round trip failed.")
                        generator_panel_smoke_test()
                        finish(0)
                    except Exception:
                        traceback.print_exc()
                        finish(1)
                    return
                snapshot = session.snapshot
                network = lan.snapshot
                binary = usb.snapshot
                usb_ready = (binary.status == SessionStatus.READY and binary.samples >= 2
                             and binary.dps150 is not None and binary.state is not None
                             and not binary.state.output_enabled
                             and binary.profile.capabilities.binary_thresholds
                             and binary.profile.capabilities.binary_presets
                             and len(binary.configurations) == 6
                             and binary.protection.cc_enabled
                             and binary.protection.cc_timeout_ms == 50
                             and not binary.verification_pending and binary.operation is None)
                channels = dual.channel_views
                dual_ready = (dual.snapshot.status == SessionStatus.READY
                              and len(channels) == 2
                              and all(view.snapshot.status == SessionStatus.READY
                                      and view.snapshot.samples >= 2
                                      and view.snapshot.state is not None
                                      and not view.snapshot.state.output_enabled
                                      and view.snapshot.state.voltage_setpoint == 0
                                      and view.snapshot.state.current_limit == .1
                                      and len(view.snapshot.configurations) == 5
                                      and not view.snapshot.verification_pending
                                      for view in channels))
                rows = set(window._device_rows)
                if (snapshot.status == SessionStatus.READY and snapshot.samples >= 2
                        and not snapshot.verification_pending and snapshot.operation is None
                        and network.status == SessionStatus.READY and network.samples >= 2
                        and not network.verification_pending and network.operation is None
                        and dual_ready and usb_ready
                        and len(window._device_ports) == 4
                        and {(DEMO_DUAL_PORT, None, True),
                             (DEMO_DUAL_PORT, "1", False),
                             (DEMO_DUAL_PORT, "2", False)} <= rows
                        and manager.activity_log.status.phase == "running"):
                    # Verify that PyInstaller included the profile editor and
                    # JSON persistence code. This round trip never starts a
                    # profile and uses only the isolated demo workspace.
                    try:
                        window.open_profiles()
                        dialog = window._profile_dialog
                        dialog.show_for(session)
                        dialog.mode.setCurrentIndex(1)
                        dialog.cycles.setValue(2)
                        path = root / "smoke-profile.json"
                        saved = dialog.save_profile(path)
                        dialog.cycles.setValue(3)
                        loaded = dialog.load_profile(path)
                        if (saved != loaded or dialog.cycles.value() != 2
                                or dialog.custom.rows() != loaded.rows
                                or dialog.confirm.isChecked()
                                or session.snapshot.state.output_enabled):
                            raise RuntimeError("Packaged output profile round trip failed.")
                        dialog.close()
                        # Exercise all four physical sessions (five channels)
                        # together, including the isolated USB binary path.
                        window.open_sequencing()
                        sequence = window._sequence_dialog
                        sequence.example.click()
                        if sequence.plan is None or set(sequence.plan.instruments) != {
                                session.session_id, dual.session_id, lan.session_id, usb.session_id}:
                            raise RuntimeError("Packaged scenario omitted a simulated instrument.")
                        sequence.record.setChecked(True)
                        sequence.confirm.setChecked(True)
                        if not sequence.run.isEnabled():
                            raise RuntimeError(f"Packaged sequence not ready: {sequence.validation.text()}")
                        sequence.run.click()
                        if not sequence.active:
                            raise RuntimeError("Packaged sequence did not start.")
                        deadline = monotonic() + 60
                        return
                    except Exception:
                        traceback.print_exc()
                        finish(1)
                        return
                elif (snapshot.status == SessionStatus.ERROR or network.status == SessionStatus.ERROR
                      or dual.snapshot.status == SessionStatus.ERROR
                      or binary.status == SessionStatus.ERROR
                      or manager.activity_log.status.phase == "error"
                      or monotonic() >= deadline):
                    finish(1)

            timer.timeout.connect(check)
            timer.start(100)
            app.exec()
            return result
        finally:
            manager.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="PowerSupplyControl desktop GUI")
    parser.add_argument("--version", action="version", version=f"PowerSupplyControl {__version__}")
    parser.add_argument("--demo", action="store_true",
                        help="Use isolated simulated instruments. Never opens real serial ports.")
    parser.add_argument("--generator-demo", action="store_true",
                        help="Open the isolated 33250A GUI simulator; never opens ports.")
    parser.add_argument("--generator-hardware", action="store_true",
                        help="Open the dedicated real Agilent 33250A control window.")
    parser.add_argument("--generator-trace", action="store_true",
                        help="Write a timestamped generator SCPI log in the working directory.")
    parser.add_argument("--experimental-n5700", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.generator_trace and (args.demo or args.generator_demo or args.smoke_test):
        parser.error("--generator-trace is available for real hardware only.")
    if args.generator_hardware and (args.demo or args.generator_demo or args.smoke_test):
        parser.error("--generator-hardware cannot be combined with simulation or smoke-test options.")
    if args.smoke_test:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication([sys.argv[0]])
    app.setApplicationName("PowerSupplyControl")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(application_icon())
    if args.smoke_test:
        return smoke_test(app)
    if args.generator_trace:
        import logging
        from datetime import datetime
        path = Path.cwd() / f"agilent_33250a_gui_{datetime.now():%Y%m%d_%H%M%S_%f}.log"
        try:
            fh = logging.FileHandler(path, mode="x", encoding="utf-8")
        except OSError as exc:
            print(f"Cannot create generator trace: {exc}", file=sys.stderr)
        else:
            fh.setFormatter(logging.Formatter("%(asctime)s | %(message)s"))
            log = logging.getLogger("power_supply_control.generator_session")
            log.setLevel(logging.INFO)
            log.addHandler(fh)
            print(f"Generator trace: {path}", flush=True)
    if args.generator_hardware:
        from power_supply_control.gui.generator_hardware import GeneratorHardwareWindow
        store = QSettings("PowerSupplyControl", "PowerSupplyControl")
        apply_theme(app, store.value("appearance", "dark"))
        window = GeneratorHardwareWindow(connection_store=store)
        window.show()
        try:
            return app.exec()
        finally:
            window.finish()
    if args.generator_demo:
        from power_supply_control.gui.generator_demo import GeneratorDemoWindow
        apply_theme(app, "light")
        window = GeneratorDemoWindow(connection_store=QSettings("PowerSupplyControl", "PowerSupplyControl"))
        window.show()
        return app.exec()
    settings = QSettings("PowerSupplyControl", "PowerSupplyControl")
    apply_theme(app, settings.value("appearance", "dark"))
    if args.demo:
        manager = DemoMultiDeviceManager(transport_factory=DemoTransport)
        window = MainWindow(manager, lambda: [*DEMO_PORTS, (DEMO_DUAL_PORT, "Simulated E3648A")],
                            demo=True, theme_settings=settings)
    else:
        manager = DeviceManager()
        window = MainWindow(manager, list_ports, theme_settings=settings)
    window.show()
    # The window normally coordinates orderly asynchronous disconnect itself.
    # Also initiate cleanup on external event-loop termination.
    app.aboutToQuit.connect(window.request_app_quit)
    try:
        return app.exec()
    finally:
        window.finish_app_quit()


if __name__ == "__main__":
    raise SystemExit(main())
