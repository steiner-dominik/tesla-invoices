"""What kind of document a charging PDF is, and which ones share a session.

Tesla can attach several documents to one charging session: in Portugal each
Supercharger session comes with the invoice ("Fatura") and an internal
document ("Documento interno"). Cost and energy belong to the session, not to
the document, so every sidecar of a session carries the same figures and only
one of them may be added to a total.
"""

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

INVOICE = "invoice"
INTERNAL = "internal"

# (marks an internal document, marks a real invoice) per language. A PDF is
# internal only if the first matches and the second does not: an invoice may
# mention an internal document, and mistaking an invoice for one would keep it
# from being emailed. Anything unknown stays an invoice. Only Portuguese
# documents have been seen so far.
_INTERNAL_PATTERNS = (
    (
        re.compile(r"documento\s+interno", re.IGNORECASE),
        re.compile(r"(?:número|data)\s+da\s+fatura", re.IGNORECASE),
    ),
)

# Identifies the car or the Tesla account and says nothing about the document.
_PRIVATE_KEYS = {"vin", "din", "payoruid", "uid"}


def classify(text: str) -> str:
    """The document type, from the text of the PDF's first page."""
    # PDFs may store accented letters as letter + combining accent
    text = unicodedata.normalize("NFKC", text)
    for internal, invoice in _INTERNAL_PATTERNS:
        if internal.search(text) and not invoice.search(text):
            return INTERNAL
    return INVOICE


def is_internal(meta: dict) -> bool:
    return meta.get("document_type") == INTERNAL


def _session_key(meta: dict) -> tuple:
    session_id = meta.get("charge_session_id")
    if session_id:
        return ("id", str(session_id))
    # Saved before the session id was stored: documents of one session agree
    # on all of these, down to the second.
    return ("figures", *(meta.get(k) for k in ("vin", "date", "site_name", "energy_kwh", "total_cost", "currency")))


def repeated_filenames(metas: Iterable[dict]) -> set[str]:
    """File names whose figures are already counted with another document of
    the same charging session. The session's invoice is the one that counts;
    an internal document only does if it is all there is."""
    counted: dict[tuple, dict] = {}
    repeated: set[str] = set()
    charging = [m for m in metas if m.get("type") == "charging" and m.get("filename") and m.get("date")]
    for meta in sorted(charging, key=lambda m: (is_internal(m), m["filename"])):
        if counted.setdefault(_session_key(meta), meta) is not meta:
            repeated.add(meta["filename"])
    return repeated


def mask_private(value: Any) -> Any:
    """A copy of a Tesla API response with the identifiers of the car and the
    account masked, so it can be attached to a bug report."""
    if isinstance(value, dict):
        return {k: "***" if k.lower() in _PRIVATE_KEYS and v else mask_private(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_private(v) for v in value]
    return value
