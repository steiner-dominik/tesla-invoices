"""Atomic, lock-protected access to the JSON metadata sidecar files.

Three writers touch the same sidecar files — the downloader (during a sync),
the email exporter, and the PDF re-scan. Their read-modify-write cycles must
not interleave (a lost ``email_sent`` flag means a duplicate email), and a
crash mid-write must never leave a truncated file behind (a corrupt sidecar
is treated as "never emailed", again causing duplicates).
"""

import json
import logging
import os
import tempfile
import threading
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

from app.privacy import redact_vin

logger = logging.getLogger(__name__)


class StorageError(Exception):
    """A file exists but could not be read, so it must not be overwritten."""


# Tesla's own answer about a charging session, saved next to the PDF it
# belongs to. Only there to be read by humans; not a metadata sidecar.
RAW_SUFFIX = ".raw.json"

# One process-wide lock: sidecar updates are tiny and rare, so per-file
# locking would buy nothing but bookkeeping.
_LOCK = threading.RLock()


def raw_path(pdf_path: Path) -> Path:
    return pdf_path.with_suffix(RAW_SUFFIX)


def sidecars(directory: Path) -> list[Path]:
    """All metadata sidecars, without internal state files (leading dot, e.g.
    the email export state) and raw API data."""
    return [p for p in directory.glob("*.json") if not p.name.startswith(".") and not p.name.endswith(RAW_SUFFIX)]


def read_json(path: Path) -> dict:
    """The stored JSON object, or {} for a missing/unreadable/corrupt file."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        logger.warning(f"Could not parse {redact_vin(path.name)}, treating it as empty")
        return {}
    return data if isinstance(data, dict) else {}


def read_json_strict(path: Path) -> dict:
    """Like ``read_json`` for a read-modify-write of data that cannot be
    fetched again: a damaged or unreadable file raises instead of counting as
    empty, because writing the result back would wipe what it held."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        raise StorageError(f"{redact_vin(path.name)} exists but cannot be read ({type(e).__name__})") from e
    if not isinstance(data, dict):
        raise StorageError(f"{redact_vin(path.name)} does not hold the expected data")
    return data


# Parsed-sidecar cache for the read-heavy dashboard endpoints: every
# /api/analytics or CSV request re-reads every sidecar, which with years of
# invoices means thousands of open+parse calls per dashboard refresh. The
# (mtime_ns, size) check keeps it always-fresh: every write here goes through
# an atomic rename, which bumps the mtime.
_CACHE_LOCK = threading.Lock()
_read_cache: dict[Path, tuple[int, int, dict]] = {}


def read_json_cached(path: Path) -> dict:
    """Like ``read_json``, but served from an in-memory cache while the file
    on disk is unchanged. Callers must treat the returned dict as read-only —
    it is shared between requests."""
    try:
        stat = path.stat()
    except OSError:
        with _CACHE_LOCK:
            _read_cache.pop(path, None)
        return {}
    with _CACHE_LOCK:
        entry = _read_cache.get(path)
        if entry is not None and entry[0] == stat.st_mtime_ns and entry[1] == stat.st_size:
            return entry[2]
    data = read_json(path)
    with _CACHE_LOCK:
        _read_cache[path] = (stat.st_mtime_ns, stat.st_size, data)
    return data


def prune_read_cache(keep: set[Path]) -> None:
    """Drop cache entries for files that no longer exist (deleted invoices)
    so the cache cannot grow beyond the invoice directory's contents."""
    with _CACHE_LOCK:
        for path in [p for p in _read_cache if p not in keep]:
            _read_cache.pop(path, None)


def write_bytes_atomic(path: Path, content: bytes) -> None:
    """Write via a temp file + rename, so readers never see a partial file.

    The temp file lives in the target directory (rename must not cross
    filesystems) and starts with a dot, which every file listing in the app
    treats as internal.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(content)
            # mkstemp creates the file 0600; the rename keeps that, which
            # makes invoices unreadable for other users/apps when the
            # directory is shared (e.g. an SMB mount off Home Assistant).
            # These are invoices and their metadata, not secrets — token
            # files are written elsewhere and stay 0600.
            os.fchmod(tmp.fileno(), 0o644)
            # Without this a power loss can leave the renamed file empty.
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def write_json_atomic(path: Path, data: dict) -> None:
    write_bytes_atomic(path, json.dumps(data, indent=4, sort_keys=True).encode())


def update_json(path: Path, updates: dict, remove: Iterable[str] = ()) -> bool:
    """Merge ``updates`` into the JSON file (dropping any ``remove`` keys)
    as one locked read-modify-write. Keys written by other components
    survive, and unchanged files are not rewritten (spares flash storage).
    Returns True when the file was actually written.

    A file that exists but cannot be *read* (I/O or permission error) raises:
    merging into "nothing" would drop its ``email_sent`` flag. One that reads
    fine but holds garbage is replaced, there is nothing left to save.
    """
    removed = set(remove)
    with _LOCK:
        if path.exists():
            try:
                path.read_bytes()
            except OSError as e:
                raise StorageError(f"{redact_vin(path.name)} cannot be read ({type(e).__name__})") from e
        existing = read_json(path)
        merged = {k: v for k, v in {**existing, **updates}.items() if k not in removed}
        if merged == existing and path.exists():
            return False
        write_json_atomic(path, merged)
        return True
