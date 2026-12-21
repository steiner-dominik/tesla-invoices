"""Bring stored invoices up to date after an update, once.

A routine sync only looks at this and last month. When a new version stores
more about an invoice or reads the PDFs better (METADATA_VERSION), everything
older would stay as it was until the user happened to run a full sync. So one
runs by itself. It only reads from Tesla, and PDFs that are there already are
not downloaded again.
"""

from pathlib import Path

from app import storage
from app.downloader import METADATA_VERSION

STATE_FILENAME = ".metadata_state.json"
# An invoice type or car that keeps failing must not cause a full sync every
# hour forever.
MAX_ATTEMPTS = 3


def _path(directory: Path) -> Path:
    return directory / STATE_FILENAME


def is_due(directory: Path) -> bool:
    state = storage.read_json_cached(_path(directory))
    if state.get("version") == METADATA_VERSION:
        return not state.get("done") and state.get("attempts", 0) < MAX_ATTEMPTS
    metas = [m for m in map(storage.read_json_cached, storage.sidecars(directory)) if m]
    if any(m.get("meta_version") != METADATA_VERSION for m in metas):
        return True
    # A new installation, or everything is current: nothing to catch up on
    record(directory, complete=True)
    return False


def record(directory: Path, complete: bool) -> None:
    """Note the outcome of a full sync."""
    state = storage.read_json(_path(directory))
    attempts = state.get("attempts", 0) if state.get("version") == METADATA_VERSION else 0
    storage.write_json_atomic(
        _path(directory), {"version": METADATA_VERSION, "done": complete, "attempts": attempts + 1}
    )
