"""Headless counterpart of the packaged four-device smoke scenario."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from src.power_supply_control.gui.demo import DemoTransport
from src.power_supply_control.gui.demo_e3648 import DEMO_DUAL_PORT
from src.power_supply_control.gui.demo_n5700 import DemoN5700Transport
from src.power_supply_control.multichannel_demo_session import DemoMultiDeviceManager
from src.power_supply_control.sessions import SessionStatus
from src.power_supply_control.transport.serial_transport import SerialSettings
from src.power_supply_control.transport.ethernet_transport import EthernetSettings
from src.power_supply_control.transport.dps150_transport import DPS150Settings, DPS150Transport
from src.power_supply_control.transport.dps150_simulator import DPS150SimulatedSerial
from src.power_supply_control.sequencing import Phase, SequenceEngine
from src.power_supply_control.sequencing.editor import compile_draft, demo_draft, snapshot_specs
from src.power_supply_control.sequencing.multi_backend import MultiSessionBackend
from src.power_supply_control.sequencing.capture import SequenceCapture
from src.power_supply_control.sequence_csv import export_sequence_csv
from src.power_supply_control.csv_recording import load_offline_csv


class ReleaseSmokeTests(unittest.TestCase):
    def test_all_four_demo_instruments_and_five_recorded_channels(self):
        manager = DemoMultiDeviceManager(transport_factory=DemoTransport, poll_interval=.1)
        engine = None
        future = None
        try:
            serial = manager.connect(SerialSettings("COM35"), allow_remote=True,
                                     protect=True, display=False)
            dual = manager.connect(SerialSettings(DEMO_DUAL_PORT), allow_remote=True,
                                   protect=True, display=False, refresh_on_connect=True)
            lan = manager.connect(EthernetSettings("192.0.2.1"), allow_remote=True,
                                  protect=True, display=False,
                                  ethernet_transport_factory=DemoN5700Transport)
            usb = manager.connect(DPS150Settings("COM29", open_settle_s=0, session_settle_s=0),
                                  allow_remote=True, display=False, poll_interval=.1,
                                  dps150_transport_factory=lambda config: DPS150Transport(
                                      config, serial_factory=DPS150SimulatedSerial))
            owners = (serial, dual, lan, usb)
            deadline = monotonic() + 20
            while True:
                specs = snapshot_specs(manager)
                if (len(specs) == 4 and all(not spec.start_issue for spec in specs)
                        and all(s.snapshot.samples >= 2 for s in owners)):
                    break
                if any(s.snapshot.status == SessionStatus.ERROR for s in owners) or monotonic() >= deadline:
                    self.fail(f"Demo initialization failed: {specs}")
                sleep(.02)
            self.assertEqual(len(usb.snapshot.configurations), 6)
            self.assertTrue(usb.snapshot.protection.cc_enabled)
            self.assertEqual(usb.snapshot.protection.cc_timeout_ms, 50)
            plan = compile_draft(demo_draft(specs), specs, repeats=1)
            self.assertEqual(set(plan.instruments), {s.session_id for s in owners})
            capture = SequenceCapture(owners, plan)
            engine = SequenceEngine(MultiSessionBackend(owners, record=False), event_sink=capture)
            future = engine.start(plan)
            result = future.result(60)
            self.assertEqual(result.phase, Phase.COMPLETED, result.error)
            self.assertTrue(result.off_verified)
            self.assertTrue(all(not s.snapshot.state.output_enabled for s in owners))
            archive = capture.run_recording.archive("Release smoke")
            self.assertEqual(len(archive.series), 5)
            self.assertTrue(all(s.view.count > 0 for s in archive.series))
            self.assertTrue(any(s.model == "DPS-150" and s.port == "COM29" for s in archive.series))
            with TemporaryDirectory() as folder:
                path = Path(folder) / "sequence.csv"
                export_sequence_csv(archive, path)
                reopened = load_offline_csv(path).archive
                self.assertEqual(reopened.run_id, archive.run_id)
                self.assertEqual(reopened.count, archive.count)
                self.assertEqual(tuple(s.key for s in reopened.series), tuple(s.key for s in archive.series))
                self.assertEqual(len(reopened.markers), len(archive.markers))
        finally:
            if engine is not None and future is not None and not future.done():
                engine.request_stop()
                future.result(20)
            self.assertEqual(manager.close(10), ())


if __name__ == "__main__":
    unittest.main()
