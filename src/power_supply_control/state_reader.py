from time import sleep

from .drivers.base import DeviceState, PowerSupplyDriver
from .progress import ProgressCallback, ReadingProgress


# Presentation only. The transport never waits for an animation.
DISPLAY_STEP_SECONDS = 0.25


def acquire_state(
    driver: PowerSupplyDriver,
    *,
    display: bool = False,
    on_progress: ProgressCallback | None = None,
) -> DeviceState:
    """Acquire a snapshot and mirror real acquisition progress on the display."""
    shown = False
    completed = False

    def report(event: ReadingProgress) -> None:
        nonlocal shown
        if display:
            if event.completed == 0:
                shown = driver.show_message(event.text)
            elif shown:
                driver.update_message(event.text)

        # Send the same milestone to the UI/console after the display command.
        if on_progress is not None:
            on_progress(event)

        # Optional visual dwell, not a protocol timing dependency.
        if shown:
            sleep(DISPLAY_STEP_SECONDS)

    try:
        state = driver.read_state(on_progress=report if display or on_progress is not None else None)
        completed = True
        return state
    finally:
        if shown:
            if completed:
                driver.clear_message()
            else:
                # A failed transport may already have been closed; retain the first error.
                try:
                    driver.clear_message()
                except Exception:
                    pass
