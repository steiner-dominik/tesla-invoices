"""Remembers invoices the user deleted.

Tesla still has them, so the next sync would bring them back. Two things must
survive a deletion: that the invoice was emailed already (or it goes out a
second time), and the user's choice not to download it again.

Kept in one file inside the invoice directory, the persistent volume of both
deployments; the leading dot hides it from every listing.
"""

import threading
from pathlib import Path

from app import storage

STATE_FILENAME = ".deleted_invoices.json"
_EMAIL_KEYS = ("email_sent", "email_skipped", "email_recipients")
_LOCK = threading.Lock()


def _path(directory: Path) -> Path:
    return directory / STATE_FILENAME


def _entries(directory: Path) -> dict[str, dict]:
    entries = storage.read_json_cached(_path(directory))
    return {name: e for name, e in entries.items() if isinstance(e, dict)}


def entry(directory: Path, filename: str) -> dict:
    """The metadata a deleted invoice had, or {}."""
    return _entries(directory).get(filename, {}).get("metadata") or {}


def metadata(directory: Path) -> list[dict]:
    return [e["metadata"] for e in _entries(directory).values() if e.get("metadata")]


def is_blocked(directory: Path, filename: str) -> bool:
    return bool(_entries(directory).get(filename, {}).get("blocked"))


def blocked_count(directory: Path) -> int:
    return sum(bool(e.get("blocked")) for e in _entries(directory).values())


def email_state(directory: Path, filename: str) -> dict:
    """What to carry over to an invoice that is downloaded again."""
    return {k: v for k, v in entry(directory, filename).items() if k in _EMAIL_KEYS}


def remember(directory: Path, filename: str, meta: dict, blocked: bool) -> None:
    with _LOCK:
        entries = storage.read_json_strict(_path(directory))
        entries[filename] = {"metadata": {**meta, "filename": filename}, "blocked": blocked}
        storage.write_json_atomic(_path(directory), entries)


def forget(directory: Path, filename: str) -> None:
    if filename not in _entries(directory):
        return
    with _LOCK:
        entries = storage.read_json_strict(_path(directory))
        entries.pop(filename, None)
        storage.write_json_atomic(_path(directory), entries)


def unblock_all(directory: Path) -> int:
    """Allow every deleted invoice to be downloaded again."""
    with _LOCK:
        entries = storage.read_json_strict(_path(directory))
        blocked = [e for e in entries.values() if isinstance(e, dict) and e.get("blocked")]
        for e in blocked:
            e["blocked"] = False
        if blocked:
            storage.write_json_atomic(_path(directory), entries)
        return len(blocked)
