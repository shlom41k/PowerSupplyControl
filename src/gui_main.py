"""PowerSupplyControl GUI entry point. The diagnostics main.py is unchanged."""
import argparse
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from power_supply_control import __version__
from power_supply_control.gui.demo import DEMO_PORTS, DemoTransport
from power_supply_control.gui.demo_n5700 import DemoN5700Transport
from power_supply_control.transport.ethernet_transport import EthernetSettings
from power_supply_control.gui.theme import apply_theme
from power_supply_control.gui.window import MainWindow
from power_supply_control.sessions import DeviceManager, SessionStatus
from power_supply_control.transport.serial_transport import SerialSettings, list_ports


def application_icon():
    # Relative to the imported entry point, including in the PyInstaller bundle.
    return QIcon(str(Path(__file__).resolve().parent / "power_supply_control" /
                     "resources" / "PowerSupplyControl.ico"))


def smoke_test(app):
    """Exercise a packaged application without touching real ports or user settings."""
    if app.windowIcon().isNull():
        return 1
    with TemporaryDirectory(prefix="PowerSupplyControl-smoke-") as folder:
        root = Path(folder)
        settings = QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat)
        apply_theme(app, "dark")
        manager = DeviceManager(transport_factory=DemoTransport, poll_interval=.1)
        try:
            window = MainWindow(manager, lambda: DEMO_PORTS, demo=True,
                                theme_settings=settings, log_directory=root / "logs")
            window.show()
            session = manager.connect(SerialSettings("COM35"), allow_remote=True, display=False, protect=True)
            lan = manager.connect(EthernetSettings("192.0.2.1"), allow_remote=True,
                                  protect=True, display=False,
                                  ethernet_transport_factory=DemoN5700Transport)
            deadline = monotonic() + 15
            result = 1
            timer = QTimer(window)

            def check():
                nonlocal result
                snapshot = session.snapshot
                network = lan.snapshot
                if (snapshot.status == SessionStatus.READY and snapshot.samples >= 2
                        and network.status == SessionStatus.READY and network.samples >= 2
                        and len(window._device_ports) == 2
                        and manager.activity_log.status.phase == "running"):
                    result = 0
                elif (snapshot.status == SessionStatus.ERROR or network.status == SessionStatus.ERROR
                      or manager.activity_log.status.phase == "error"
                      or monotonic() >= deadline):
                    result = 1
                else:
                    return
                timer.stop()
                window.close()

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
    parser.add_argument("--experimental-n5700", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.smoke_test:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication([sys.argv[0]])
    app.setApplicationName("PowerSupplyControl")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(application_icon())
    if args.smoke_test:
        return smoke_test(app)
    settings = QSettings("PowerSupplyControl", "PowerSupplyControl")
    apply_theme(app, settings.value("appearance", "dark"))
    if args.demo:
        manager = DeviceManager(transport_factory=DemoTransport)
        window = MainWindow(manager, lambda: DEMO_PORTS, demo=True, theme_settings=settings)
    else:
        manager = DeviceManager()
        window = MainWindow(manager, list_ports, theme_settings=settings)
    window.show()
    # The window normally coordinates orderly asynchronous disconnect itself.
    # Also initiate cleanup on external event-loop termination.
    app.aboutToQuit.connect(manager.request_close)
    try:
        return app.exec()
    finally:
        manager.close()


if __name__ == "__main__":
    raise SystemExit(main())
