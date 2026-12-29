"""Atomic CSV output: a failed write must not truncate an existing recording."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from datetime import datetime, timezone
import os


@contextmanager
def atomic_csv(path):
    target = Path(path)
    # Close the temporary file before replacement on Windows.
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                dir=target.parent, prefix=".psc-", suffix=".tmp",
                                delete=False) as file:
            temporary = Path(file.name)
            yield file
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def local_timestamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone().isoformat(timespec="microseconds")
