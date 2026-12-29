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
from datetime import UTC, datetime
from typing import Any

INVOICE = "invoice"
INTERNAL = "internal"

# "without_invoice" in the metadata of a charging session that has no PDF
# because Tesla has none for it (yet), and where the session is from:
# Tesla's charging history (free sessions, or the invoice is still to come),
NO_INVOICE = "history"
# or only the car, because someone else pays. See last_charge.py.
REPORTED_BY_CAR = "car"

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

# What a subscription is for, in emails and exports (the dashboard translates)
PRODUCT_NAMES = {"connectivity": "Premium Connectivity", "fsd": "FSD / TAD"}

# Identifies the car, the Tesla account or a contract, and says nothing about the
# document.
_PRIVATE_KEYS = {"vin", "din", "payoruid", "uid", "subscriptionid"}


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


def note(meta: dict) -> str:
    """For exports: why a charging session has no invoice."""
    if meta.get("without_invoice") == REPORTED_BY_CAR:
        return "reported by the car, no invoice" + (", energy estimated" if meta.get("energy_estimated") else "")
    if meta.get("without_invoice"):
        return "no invoice" if meta.get("total_cost") else "free, no invoice"
    return f"credit used: {meta['credit']}" if meta.get("credit") else ""


def product_name(meta: dict) -> str:
    """"" for anything but a subscription. Metadata without a product is from
    before it was stored: only Premium Connectivity was fetched then."""
    if meta.get("type") != "subscription":
        return ""
    product = str(meta.get("product") or "connectivity")
    return PRODUCT_NAMES.get(product, product)


def instant(value: Any) -> datetime | None:
    """A timestamp independent of the time zone it was written in."""
    try:
        return datetime.fromisoformat(str(value)).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _figures(meta: dict) -> tuple:
    """What documents of one session agree on, down to the second. Not the
    energy: older versions stored the minutes there if billed by time."""
    return (instant(meta.get("date")), *(meta.get(k) for k in ("vin", "site_name", "total_cost", "currency")))


def repeated_filenames(metas: Iterable[dict]) -> set[str]:
    """File names whose figures are already counted with another document of
    the same charging session. The session's invoice is the one that counts;
    an internal document only does if it is all there is."""
    charging = [m for m in metas if m.get("type") == "charging" and m.get("filename") and m.get("date")]
    # Sidecars from before the session id was stored get one with the next
    # sync, but only if Tesla still lists the document. The others are matched
    # by their figures, also with documents that do have the id.
    ids = {_figures(m): str(m["charge_session_id"]) for m in charging if m.get("charge_session_id")}

    def session_key(meta: dict) -> Any:
        figures = _figures(meta)
        return str(meta.get("charge_session_id") or "") or ids.get(figures, figures)

    counted: dict[Any, dict] = {}
    repeated: set[str] = set()
    for meta in sorted(charging, key=lambda m: (is_internal(m), m["filename"])):
        if counted.setdefault(session_key(meta), meta) is not meta:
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
