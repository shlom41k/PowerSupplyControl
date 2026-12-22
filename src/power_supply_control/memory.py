from dataclasses import dataclass
from datetime import datetime
from time import sleep
from typing import Callable, Sequence

from .drivers.base import ControlRejected, DeviceState, MemorySlotInfo, OutputRange, PowerSupplyDriver, RecalledSettings
from .progress import MemoryProgress
from .state_reader import DISPLAY_STEP_SECONDS


# Common final setpoints after a complete memory scan (not an individual Recall).
REFRESH_VOLTAGE = 0.0
REFRESH_CURRENT = 0.1


@dataclass(frozen=True, slots=True)
class RecalledSlot:
    number: int
    state: DeviceState | RecalledSettings


@dataclass(frozen=True, slots=True)
class ConfigurationObservation:
    """Last observed setpoints, not a query of the slot's current stored contents."""
    number: int
    voltage: float
    current: float
    output_range: OutputRange
    timestamp_utc: datetime
    source: str

    @classmethod
    def from_state(cls, slot: int, state: DeviceState | RecalledSettings, source: str):
        return cls(slot, state.voltage_setpoint, state.current_limit,
                   state.output_range, state.timestamp_utc, source)


MemoryCallback = Callable[[MemoryProgress], None]
SlotCallback = Callable[[RecalledSlot], None]


def _run_memory_steps(
    driver: PowerSupplyDriver, slots: Sequence[int], operation, *,
    description: str, display: bool, on_progress: MemoryCallback | None,
    recall: bool = False,
):
    """An explicit, bounded operation. Do not offer a background automatic recall."""
    shown = False
    visible = False
    completed = False

    def report(count: int, detail: str) -> None:
        nonlocal shown, visible
        event = MemoryProgress(count, len(slots), detail)
        if display:
            if count == 0 or recall:
                # Recall can restore display OFF and invalidate its previous text.
                # Only show new text if the display remains enabled.
                visible = driver.show_message(event.text)
                shown = shown or visible
            elif visible:
                driver.update_message(event.text)
        if on_progress is not None:
            on_progress(event)
        if visible:
            sleep(DISPLAY_STEP_SECONDS)

    try:
        report(0, f"Starting {description}")
        results = []
        for count, slot in enumerate(slots, 1):
            result = operation(slot)
            results.append(result)
            report(count, f"{description}: slot {slot}")
        completed = True
        return results
    finally:
        if shown:
            if completed:
                driver.clear_message()
            else:
                try:
                    driver.clear_message()
                except Exception:
                    pass


def list_memory(
    driver: PowerSupplyDriver, *, display: bool = False,
    on_progress: MemoryCallback | None = None,
) -> list[MemorySlotInfo]:
    slots = tuple(range(1, driver.profile.memory_locations + 1))
    if not driver.supports_memory_names:
        # Listing known slot numbers requires no communication. Do not simulate a read.
        return [driver.read_memory_slot(slot) for slot in slots]
    return _run_memory_steps(
        driver, slots, driver.read_memory_slot, description="Read memory names",
        display=display, on_progress=on_progress,
    )


def recall_slots(
    driver: PowerSupplyDriver, slots: Sequence[int], *,
    confirm_unloaded: bool = False, display: bool = False,
    on_progress: MemoryCallback | None = None, on_slot: SlotCallback | None = None,
    before_slot: Callable[[int], None] | None = None, settings_only=False,
) -> list[RecalledSlot]:
    if confirm_unloaded is not True:
        raise ControlRejected("Disconnect the load and explicitly authorize instrument recall.")
    slots = tuple(slots)
    if not slots or any(
        isinstance(slot, bool) or not isinstance(slot, int)
        or not 1 <= slot <= driver.profile.memory_locations for slot in slots
    ) or len(set(slots)) != len(slots):
        raise ControlRejected(f"Choose distinct slot numbers from 1 to {driver.profile.memory_locations}.")
    def read_one(slot):
        if before_slot is not None:
            before_slot(slot)
        result = RecalledSlot(slot, driver.recall_memory_slot(slot, confirm_unloaded=True, **({"settings_only": True} if settings_only else {})))
        if on_slot is not None:
            on_slot(result)
        return result

    return _run_memory_steps(
        driver, slots, read_one,
        description="Recall and confirm output OFF", display=display, on_progress=on_progress,
        recall=True,
    )
