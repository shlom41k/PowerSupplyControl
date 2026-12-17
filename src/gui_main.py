"""PowerSupplyControl GUI entry point. The diagnostics main.py is unchanged."""
import argparse
import sys

from PySide6.QtWidgets import QApplication

from power_supply_control.gui.demo import DEMO_PORTS, DemoTransport
from power_supply_control.gui.theme import apply_theme
from power_supply_control.gui.window import MainWindow
from power_supply_control.sessions import DeviceManager
from power_supply_control.transport.serial_transport import list_ports


def main(argv=None):
    parser = argparse.ArgumentParser(description="PowerSupplyControl desktop GUI")
    parser.add_argument("--demo", action="store_true",
                        help="Use isolated simulated instruments. Never opens real serial ports.")
    args = parser.parse_args(argv)
    app = QApplication([sys.argv[0]])
    app.setApplicationName("PowerSupplyControl")
    apply_theme(app)
    if args.demo:
        manager = DeviceManager(transport_factory=DemoTransport)
        window = MainWindow(manager, lambda: DEMO_PORTS, demo=True)
    else:
        manager = DeviceManager()
        window = MainWindow(manager, list_ports)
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
