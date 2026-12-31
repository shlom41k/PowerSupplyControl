"""Stage 4.3B physical 33250A ARB check; OUTPUT is never enabled.

Read-only by default. --builtin-test selects the five ROM waveforms.
--test additionally uploads a small full-span custom shape to VOLATILE.
--binary uses IEEE-488.2 instead of ASCII integer transfer.
--copy-name NAME explicitly copies to a NEW persistent ARB name.
No deletion/overwrite of nonvolatile waveform or configuration slots.
"""
import argparse
from datetime import datetime
import logging
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from power_supply_control.arbitrary import ArbKind, ArbitraryShape, read_samples
from power_supply_control.drivers.agilent_33250a_arb import (
    Agilent33250AArbDriver, ArbBenchTransport, BUILTINS, RESERVED, TEST_BASE, arb_name,
)
from power_supply_control.drivers.agilent_33250a import GeneratorControlError
from power_supply_control.transport.serial_transport import GeneratorSerialSettings

LOG = logging.getLogger("power_supply_control.generator_session")
DEFAULT_CSV = Path(__file__).resolve().parent / "arbitrary_waveforms" / "asymmetric_pulse.csv"


def show_catalog(d):
    cat = d.catalog()
    LOG.info("All ARB names: %s", ", ".join(cat.names))
    LOG.info("Nonvolatile names: %s; free slots: %d", ", ".join(cat.nonvolatile) or "(empty)", cat.free)
    return cat


def run(args, *, confirm=input, transport_factory=ArbBenchTransport):
    writes = bool(args.test or args.builtin_test or args.select)
    shape = ArbitraryShape(ArbKind.CUSTOM, read_samples(args.csv or DEFAULT_CSV)) if args.test else None
    name = arb_name(args.copy_name) if args.copy_name else None
    settings = GeneratorSerialSettings(args.port, baudrate=args.baud,
        bytesize=int(args.framing[0]), parity=args.framing[1], handshake=args.handshake,
        timeout=args.timeout, write_timeout=args.timeout, port_settle_ms=args.settle_ms,
        scpi_delay_ms=args.scpi_delay_ms)
    if args.binary and (settings.framing != "8N1" or settings.xonxoff):
        raise ValueError("Binary requires 8N1 without XON/XOFF.")
    if confirm("Close PowerSupplyControl, disconnect ALL signal cables and verify OUTPUT OFF. "
               "Confirm correct COM port. Type YES: ").strip().upper() != "YES":
        LOG.info("Cancelled; no connection.")
        return False
    d = Agilent33250AArbDriver(transport_factory(settings), allow_control=writes)
    try:
        LOG.info("IDENTIFIED: %s", d.connect())
        LOG.info("Initial OUTPUT %s; FUNC %s", "ON" if d.read_output() else "OFF", d._query("FUNC?"))
        before = show_catalog(d)
        LOG.info("Binary byte order: %s", d._query("FORM:BORD?"))
        for arb in before.names:
            LOG.info("Attributes: %s", d.attributes(arb))
        selected = d.selected()
        if selected is not None:
            LOG.info("Active ARB: %s", selected)
        if not writes:
            LOG.info("READ-ONLY PASS; no output/setting/memory writes or error-queue reads.")
            return True
        if d.read_output():
            raise GeneratorControlError("OUTPUT is ON. Abort without configuration writes.")
        if args.select and arb_name(args.select) not in before.names:
            raise GeneratorControlError("Requested ARB name not present.")
        if name and (name in RESERVED or name in before.names or not before.free):
            raise GeneratorControlError("Copy destination must be NEW and have a free nonvolatile slot.")
        if args.test:
            LOG.info("Custom upload: %d input samples; %s transfer. Existing VOLATILE: %s",
                     len(shape.samples), "binary" if args.binary else "ASCII integer", before.volatile)
        LOG.info("Test switches working settings to 1 kHz / 0.5 Vpp / 0 V / High Z; "
                 "SYNC OFF; output stays OFF. Final working waveform is SINE.")
        if name:
            LOG.info("A new nonvolatile waveform %s will be written; no existing name will be replaced.", name)
        token = "OVERWRITE VOLATILE" if args.test and before.volatile else "WRITE"
        if confirm(f"Approve changes? Type {token}: ").strip().upper() != token:
            LOG.info("Cancelled; no configuration or memory writes.")
            return False
        if name and confirm(f"Approve new persistent waveform? Type COPY {name}: ").strip().upper() != f"COPY {name}":
            LOG.info("Cancelled; no configuration or memory writes.")
            return False
        if d.catalog() != before or d.read_output():
            raise GeneratorControlError("Catalog/output changed during confirmation; abort.")
        if args.builtin_test or args.test:
            for arb in BUILTINS.values():
                start = perf_counter()
                LOG.info("=== SELECT %s ===", arb)
                result = d.select(arb)
                LOG.info("Selection verified in %.2f s: %s", perf_counter()-start, result)
        if args.test:
            LOG.info("=== UPLOAD VOLATILE ===")
            start = perf_counter()
            attrs = d.upload(shape, binary=args.binary, replace_volatile=before.volatile)
            LOG.info("Upload metadata verified: %s (%.2f s)", attrs, perf_counter()-start)
            LOG.info("Select VOLATILE: %s", d.select("VOLATILE"))
            if name:
                LOG.info("Copy metadata verified: %s", d.copy_new(name))
                LOG.info("Select new persistent ARB: %s", d.select(name))
        if args.select:
            LOG.info("Selection verified: %s", d.select(args.select))
        after = show_catalog(d)
        expected = set(before.nonvolatile) | ({name} if name else set())
        if set(after.nonvolatile) != expected:
            raise GeneratorControlError("Unexpected change to existing nonvolatile names.")
        if args.test and not after.volatile:
            raise GeneratorControlError("VOLATILE disappeared after test.")
        LOG.info("=== RESTORE STANDARD SINE (not original settings) ===")
        final = d.apply(TEST_BASE)
        if final.output_enabled:
            raise GeneratorControlError("Final OUTPUT OFF not confirmed.")
        LOG.info("TEST PASS; standard SINE selected, OUTPUT OFF confirmed. "
                 "ARB readback verifies metadata, not individual samples.")
        return True
    finally:
        if d.identity is not None and d.transport.is_connected:
            d.close()
        else:
            d.transport.close()
        LOG.info("Session closed. Verify physical OUTPUT and LOCAL state.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("port")
    p.add_argument("--baud", type=int, default=115200, choices=GeneratorSerialSettings.BAUD_RATES)
    p.add_argument("--framing", default="8N1", choices=("8N1","7E1","7O1"))
    p.add_argument("--handshake", default="DTR/DSR", choices=GeneratorSerialSettings.HANDSHAKES)
    p.add_argument("--timeout", type=float, default=3)
    p.add_argument("--settle-ms", type=int, default=800)
    p.add_argument("--scpi-delay-ms", type=int, default=100)
    action = p.add_mutually_exclusive_group()
    action.add_argument("--builtin-test", action="store_true")
    action.add_argument("--test", action="store_true")
    action.add_argument("--select", metavar="NAME")
    p.add_argument("--binary", action="store_true")
    p.add_argument("--csv", type=Path)
    p.add_argument("--copy-name")
    args = p.parse_args()
    if (args.binary or args.csv or args.copy_name) and not args.test:
        p.error("--binary, --csv and --copy-name require --test.")
    path = Path.cwd() / ("agilent_33250a_arb_check_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f")+".log")
    logging.basicConfig(level=logging.INFO, format="%(relativeCreated)9.0f ms | %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(path, mode="x", encoding="utf-8")])
    try:
        return 0 if run(args) else 1
    except (Exception, KeyboardInterrupt) as exc:
        LOG.error("TEST FAILED: %s: %s", type(exc).__name__, exc)
        LOG.error("No retry or automatic restoration. Check physical OUTPUT OFF and LOCAL.")
        return 1
    finally:
        print(f"Trace saved to: {path}")


if __name__ == "__main__":
    raise SystemExit(main())
