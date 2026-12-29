import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app import api, deletions, documents, last_charge, storage
from app.accounts import DEFAULT_ID, owner_of
from app.api import TeslaAPIClient, TeslaAuthError
from app.config import Config
from app.privacy import redact_vin

logger = logging.getLogger(__name__)

# Bump whenever the metadata/PDF-extraction logic changes: sidecar JSON files
# with an older (or missing) meta_version are considered stale and re-derived
# on the next sync or rescan.
METADATA_VERSION = 8

# Only real currency codes (the countries Tesla sells in): with "any three
# capitals", "CAL 94304" in an address was read as an amount of 94,304 CAL.
_CURRENCY_CODES = (
    "AED AUD BGN BRL CAD CHF CLP CNY COP CZK DKK EUR GBP HKD HRK HUF IDR ILS INR ISK JOD JPY KRW MAD MOP MXN "
    "MYR NOK NZD PHP PLN QAR RON SAR SEK SGD THB TRY TWD USD ZAR"
).split()
# Currency stays case-sensitive ("EUR", not "due"); keywords are matched
# case-insensitively via the scoped (?i:...) group below.
_CURRENCY_RE = rf"(?:\b(?:{'|'.join(_CURRENCY_CODES)})\b|US\$|€|\$|£|\bkr\b|zł|Kč)"
# 1 234,56 / 1'234.50: a space or apostrophe only groups thousands if decimals
# follow, or two neighbouring numbers would be read as one.
_AMOUNT_RE = (
    r"(?:-?\d{1,3}(?:[ \u00a0\u202f'\u2019]\d{3})+[.,]\d{2}(?!\d)|-?\d+(?:[.,]\d{3})*(?:[.,]\d{1,2})?)"
)
_TOTAL_WORDS_RE = (
    r"(?i:gesamtbetrag|total\s+amount|amount\s+due|total\s+due|grand\s+total"
    r"|importe\s+total|montant\s+total|totaalbedrag|totaal|totale|total)"
)
# "kr" says nothing about which krone it is; the invoice's country does.
_KRONE_COUNTRIES = (("NOK", r"norge|norway"), ("SEK", r"sverige|sweden"), ("DKK", r"danmark|denmark"))

# Grand-total lines on Tesla invoices, localized, e.g.
# "Gesamtbetrag (EUR) 9.99", "Total amount (EUR) 4.30", "Total due: EUR 1.234,56"
_TOTAL_RE = re.compile(
    rf"{_TOTAL_WORDS_RE}\s*:?\s*(?:\(?\s*(?P<currency>{_CURRENCY_RE})\s*\)?\s*(?P<amount>{_AMOUNT_RE})"
    rf"|(?P<amount_first>{_AMOUNT_RE})\s*(?P<currency_last>{_CURRENCY_RE}))"
)

# Fallback: any amount directly next to a currency marker.
_CURRENCY_AMOUNT_RE = re.compile(
    rf"(?:(?P<currency1>{_CURRENCY_RE})\s*(?P<amount1>{_AMOUNT_RE}))"
    rf"|(?:(?P<amount2>{_AMOUNT_RE})\s*(?P<currency2>{_CURRENCY_RE}))"
)

# The invoice date as printed on the PDF, in the languages Tesla invoices
# come in: the first date after the label. Some layouts are tables, where
# the label heads a column and the date follows the other headers and values.
_INVOICE_DATE_RE = re.compile(
    r"(?:invoice\s*date|rechnungsdatum|data\s+da\s+fatura|data\s+(?:della\s+)?fattura|"
    r"fecha\s+de\s+(?:la\s+)?factura|date\s+de\s+(?:la\s+)?facture|factuurdatum|fakturadatum)"
    r"[\s\S]{0,200}?(?P<date>\d{1,4}[./-]\d{1,2}[./-]\d{2,4})",
    re.IGNORECASE,
)
# Tesla returns 0001-01-01 for the InvoiceDate of some old invoices.
_PLACEHOLDER_YEAR = 2000


# A stored invoice's name: type, VIN (or operator), date, rest
_STORED_NAME_RE = re.compile(
    r"^tesla_(?P<type>charging|subscription)_invoice_(?P<owner>[A-Z0-9]+)_(?P<date>\d{4}-\d{2}-\d{2})(?P<rest>.*)$"
)
_VIN_LENGTH = 17
# Sessions are sorted by their start but filed by their end; far more than any
# charging session lasts.
_SESSION_MARGIN = timedelta(days=7)


@dataclass
class SyncReport:
    """What a sync of one account could not do."""

    failed_invoices: int = 0
    # Checks that failed as a whole (e.g. one car's subscriptions)
    errors: list[str] = field(default_factory=list)
    # Checks that worked. With none, nothing is known to be up to date.
    completed_checks: int = 0


def metadata_from_filename(name: str) -> dict:
    """What a stored invoice's file name tells about it, for a PDF whose
    metadata file is gone; {} for files this app did not name."""
    match = _STORED_NAME_RE.match(Path(name).stem)
    if not match:
        return {}
    owner = match["owner"]
    return {
        "type": match["type"],
        "vin": owner if len(owner) == _VIN_LENGTH else "",
        "date": f"{match['date']}T00:00:00",
        "filename": name,
    }


class InvoiceDownloader:
    def __init__(self, config: Config, client: TeslaAPIClient, account_id: str = DEFAULT_ID):
        self.config = config
        self.client = client
        self.account_id = account_id
        # Called with (done, total) while a sync works through its invoices.
        self.on_progress: Callable[[int, int], None] | None = None
        self._done = self._total = 0
        self._stored: dict[tuple, str] | None = None
        self._bare: dict[Path, dict] | None = None

    def _owned_elsewhere(self, existing: dict) -> bool:
        """The first account to save an invoice keeps it: a car visible to two
        accounts must not flip its invoices' account (or vehicle name) between
        syncs. Untouched sidecars still count as the default account's."""
        return bool(existing) and owner_of(existing) != self.account_id

    def _ownership(self, existing: dict) -> dict:
        # Only new sidecars are stamped; old ones stay the default's by owner_of().
        return {} if existing else {"account": self.account_id}

    @staticmethod
    def _month_set(months: Iterable[datetime] | None) -> set[tuple[int, int]] | None:
        if months is None:
            return None
        return {(m.year, m.month) for m in months}

    @staticmethod
    def _is_desired_date(item_datetime: datetime, months: set[tuple[int, int]] | None) -> bool:
        if months is None:  # None means: all invoices
            return True
        return (item_datetime.year, item_datetime.month) in months

    @staticmethod
    def _as_local(dt: datetime) -> datetime:
        """Timezone-aware timestamps (charging sessions come back in UTC) are
        converted to the process time zone, so month bucketing and file names
        follow the user's calendar — a session at 23:30 UTC on June 30 is a
        July invoice in Vienna, and the month window is built from local
        dates too. Naive values (date-only subscription invoices) already
        are calendar dates and stay untouched."""
        return dt.astimezone() if dt.tzinfo is not None else dt

    @staticmethod
    def _write_metadata(path: Path, metadata: dict) -> None:
        """Merge metadata into an existing sidecar file instead of overwriting.

        Keys written by others (e.g. the email exporter's ``email_sent``) must
        survive; the locked, atomic merge lives in app.storage.
        """
        storage.update_json(path, metadata)

    def _progress(self, done: int = 0, total: int = 0) -> None:
        self._done += done
        self._total += total
        if self.on_progress:
            self.on_progress(self._done, self._total)

    def download_invoices(self, months: list[datetime] | None = None) -> SyncReport:
        """Download invoices for the given months, or all invoices if
        ``months`` is None. A check that fails (one car, one invoice type) is
        reported and does not stop the others; only a failed login or vehicle
        list raises, because then nothing else can work."""
        report = SyncReport()
        self._done = self._total = 0
        self._stored = self._bare = None
        since = min(months) - _SESSION_MARGIN if months else None
        month_set = self._month_set(months)
        date_str = (
            "all months" if month_set is None else ", ".join(sorted(f"{y}-{m:02d}" for y, m in month_set))
        )
        logger.info(f"Starting invoice sync ({date_str})")
        if not self.config.enable_charging_invoice and not self.config.enable_subscription_invoice:
            # Legitimate configuration (downloads paused): the sync degrades
            # to a connection check — the vehicle fetch below still validates
            # the token and keeps it rotated.
            logger.info(
                "Charging and subscription invoice downloads are both disabled — "
                "only checking the Tesla connection, nothing will be downloaded"
            )

        self.config.invoice_path.mkdir(parents=True, exist_ok=True)
        self._label_stored_documents()
        vehicles = self.client.get_vehicles()

        def check(what: str, run: Callable[[], int]) -> bool:
            try:
                report.failed_invoices += run()
            except TeslaAuthError:
                raise
            except Exception as e:
                logger.error(f"Checking {what} failed: {e}")
                report.errors.append(f"{what}: {e}")
                return False
            report.completed_checks += 1
            return True

        # vin=None is the account-wide history
        def charging(vin: str | None, name: str, skip: frozenset[str] = frozenset()) -> int:
            # Only passed on when it limits something
            window = {"since": since} if since else {}
            sessions = self._extract_charging_sessions(self.client.get_charging_history(vin, **window))
            if vin:
                return self._save_charging_invoices(sessions, month_set, vin, name)
            return self._save_account_wide(sessions, month_set, skip)

        def subscriptions(vin: str, name: str) -> int:
            failures = 0
            seen: set[str] = set()
            problem: api.TeslaAPIError | None = None
            # If one code fails, those after it are not asked: without its
            # invoices there is no telling which of theirs are really theirs.
            for code, product in api.SUBSCRIPTION_PRODUCTS.items():
                try:
                    answer = self.client.get_subscription_invoices(vin, code)
                except api.TeslaAPIError as e:
                    if not e.refused:
                        raise
                    # Not offered for this car or country, which is no problem
                    # unless there were invoices of it before
                    if code == api.OPTION_CODE_SUBSCRIPTION or self._has_product(vin, product):
                        problem = problem or e
                    else:
                        logger.info(f"Tesla has no '{product}' subscription for '{name or 'this vehicle'}'")
                    continue
                if not isinstance(answer, dict):
                    raise api.TeslaAPIError(f"unexpected answer of type {type(answer).__name__}")
                invoices = answer.get("data") or []
                new = [i for i in invoices if str(i.get("InvoiceId") or "") not in seen]
                seen.update(str(i["InvoiceId"]) for i in invoices if i.get("InvoiceId"))
                failures += self._save_subscription_invoices(new, month_set, vin, name, product)
            if problem:
                raise problem
            return failures

        checked_vins = set()
        for vin, vehicle in vehicles.items():
            display_name = vehicle.get("display_name") or ""
            # Logs may be pasted into public bug reports; never log the full
            # VIN (or other personal data) at normal log levels.
            label = display_name or f"VIN ending in {vin[-4:]}"

            if self.config.enable_charging_invoice:
                logger.info(f"Checking vehicle '{label}' for new charging invoices")
                if check(f"charging invoices of '{label}'", lambda v=vin, n=display_name: charging(v, n)):
                    checked_vins.add(vin)

            if self.config.enable_subscription_invoice:
                logger.info(f"Checking vehicle '{label}' for new subscription invoices")
                check(f"subscription invoices of '{label}'", lambda v=vin, n=display_name: subscriptions(v, n))

        if self.config.enable_charging_invoice:
            # Sessions on other networks (e.g. IONITY, billed by Tesla) carry
            # no VIN, and cars that left the account (sold, lease returned)
            # are not in the vehicle list: the per-vehicle queries above
            # return neither.
            logger.info("Checking for charging invoices from other networks and former vehicles")
            check(
                "charging invoices from other networks and former vehicles",
                lambda: charging(None, "", frozenset(checked_vins)),
            )

            # Last, so that the sessions Tesla lists are known
            for vin, vehicle in vehicles.items():
                try:
                    self._save_reported_charge(vehicle, vin, month_set)
                except (OSError, storage.StorageError) as e:
                    logger.error(f"Could not save the last charge a car reported: {redact_vin(e)}")
                    report.failed_invoices += 1

        if report.failed_invoices or report.errors:
            logger.warning(
                f"Invoice sync finished, but {report.failed_invoices} download(s) and {len(report.errors)} "
                "check(s) failed; they will be retried on the next sync"
            )
        else:
            logger.info("Invoice sync finished")
        return report

    def _save_account_wide(
        self, sessions: list[dict], months: set[tuple[int, int]] | None, checked_vins: frozenset[str]
    ) -> int:
        """Save what the per-vehicle queries did not cover, each session under
        its own VIN."""
        by_vin: dict[str | None, list[dict]] = {}
        for session in sessions:
            vin = session.get("vin") or None
            if vin not in checked_vins:
                by_vin.setdefault(vin, []).append(session)
        names = self._stored_vehicle_names() if any(by_vin) else {}
        return sum(
            self._save_charging_invoices(group, months, vin, names.get(vin or "", "")) for vin, group in by_vin.items()
        )

    def _stored_vehicle_names(self) -> dict[str, str]:
        """VIN -> name from earlier invoices: Tesla no longer names a car that
        left the account."""
        return {
            meta["vin"]: meta["vehicle_name"]
            for meta in map(storage.read_json_cached, storage.sidecars(self.config.invoice_path))
            if meta.get("vin") and meta.get("vehicle_name")
        }

    @staticmethod
    def _document_keys(meta: dict) -> list[tuple]:
        """What identifies a charging document whatever date its file name
        carries: that date is local, so it changes with the time zone."""
        name = _STORED_NAME_RE.match(Path(str(meta.get("filename") or "")).stem)
        if meta.get("type") != "charging" or not name:
            return []
        keys: list[tuple] = []
        if instant := documents.instant(meta.get("date")):
            keys.append((name["owner"], name["rest"], instant))
        if meta.get("charge_session_id"):
            keys.append((name["owner"], name["rest"], str(meta["charge_session_id"])))
        return keys

    def _stored_name(self, metadata: dict) -> str | None:
        """The file name an invoice is already stored under, if any."""
        if self._stored is None:
            self._stored = {}
            metas = [storage.read_json_cached(p) for p in sorted(storage.sidecars(self.config.invoice_path))]
            for meta in [*metas, *deletions.metadata(self.config.invoice_path)]:
                for key in self._document_keys(meta):
                    self._stored.setdefault(key, meta["filename"])
        return next((self._stored[k] for k in self._document_keys(metadata) if k in self._stored), None)

    @staticmethod
    def _extract_charging_sessions(charging_payload: Any) -> list[dict]:
        # The API client already returns a plain list of sessions for the
        # GraphQL endpoint; the dict handling below covers raw payloads
        # (old REST shape or an unparsed GraphQL response).
        if isinstance(charging_payload, list):
            return charging_payload

        if not isinstance(charging_payload, dict):
            return []

        data_payload = charging_payload.get("data")
        if isinstance(data_payload, list):  # old REST shape: {"data": [...]}
            return data_payload
        if isinstance(data_payload, dict):
            # GraphQL response: data.me.charging.historyV2.data
            history_v2 = api.dig(data_payload, "me", "charging", "historyV2")
            if isinstance(history_v2, dict) and isinstance(history_v2.get("data"), list):
                return history_v2["data"]

        return []

    def _save_charging_invoices(
        self,
        charging_sessions: list[dict],
        months: set[tuple[int, int]] | None,
        vin: str | None,
        vehicle_name: str,
    ) -> int:
        """Returns the number of invoices that failed; one bad session or
        invoice must not abort the sync for everything else."""
        failures = 0
        wanted: list[tuple[dict, dict, datetime]] = []
        bare: list[tuple[dict, datetime]] = []
        for session in charging_sessions:
            try:
                session_vin = session.get("vin")
                if session_vin and session_vin != vin:
                    # Defense against the GraphQL endpoint ignoring the vin
                    # filter and returning account-wide history: never save
                    # another vehicle's invoice under this VIN's file name.
                    continue
                session_date = (
                    session.get("unlatchDateTime")
                    or session.get("chargeStopDateTime")
                    or session.get("chargeStartDateTime")
                )
                if not session_date:
                    logger.warning(f"Charging session without any date, skipping: {session.get('chargeSessionId')}")
                    continue
                session_dt = self._as_local(datetime.fromisoformat(session_date))
                if not self._is_desired_date(session_dt, months):
                    continue
                invoices = session.get("invoices") or []
                wanted.extend((session, invoice, session_dt) for invoice in invoices)
                if not invoices:
                    bare.append((session, session_dt))
            except Exception as e:
                logger.error(f"Failed to process charging session {session.get('chargeSessionId')}: {e}")
                failures += 1

        self._progress(total=len(wanted))
        for session, invoice, session_dt in wanted:
            try:
                self._save_one_charging_invoice(session, invoice, session_dt, vin, vehicle_name)
            except Exception as e:
                logger.error(
                    f"Failed to save charging invoice {invoice.get('fileName')} "
                    f"(session {session.get('chargeSessionId')}): {e}"
                )
                failures += 1
            self._progress(done=1)
        for session, session_dt in bare:
            try:
                self._save_session_without_invoice(session, session_dt, vin, vehicle_name)
            except Exception as e:
                logger.error(f"Failed to save charging session {session.get('chargeSessionId')}: {e}")
                failures += 1
        return failures

    # ---------- sessions without an invoice ----------

    def _bare_sidecars(self) -> dict[Path, dict]:
        """The stored sessions without an invoice; read once per sync."""
        if self._bare is None:
            metas = {p: storage.read_json_cached(p) for p in storage.sidecars(self.config.invoice_path)}
            self._bare = {p: m for p, m in metas.items() if m.get("without_invoice")}
        return self._bare

    def _blocked(self) -> list[dict]:
        """The metadata of what the user deleted for good."""
        directory = self.config.invoice_path
        return [m for m in deletions.metadata(directory) if deletions.is_blocked(directory, m.get("filename") or "")]

    def _write_bare(self, name: str, metadata: dict) -> None:
        path = self.config.invoice_path / Path(name).with_suffix(".json").name
        self._write_metadata(path, metadata)
        self._bare_sidecars()[path] = storage.read_json(path)
        deletions.forget(self.config.invoice_path, name)

    def _replace_bare(self, keep: Path, metadata: dict) -> None:
        """``keep`` has just been written with ``metadata``, which is more than
        what is known about the same session without its invoice."""
        for path, bare in list(self._bare_sidecars().items()):
            if path == keep or bare.get("vin") != metadata["vin"]:
                continue
            reported = last_charge.from_metadata(bare)
            same_id = bare.get("charge_session_id") and bare["charge_session_id"] == metadata["charge_session_id"]
            if same_id or (reported and last_charge.is_same(reported, metadata)):
                path.unlink(missing_ok=True)
                storage.raw_path(path.with_suffix(".pdf")).unlink(missing_ok=True)
                del self._bare_sidecars()[path]
                logger.info("Replaced a charging session without an invoice by what Tesla lists now")

    def _save_session_without_invoice(
        self, session: dict, session_dt: datetime, vin: str | None, vehicle_name: str
    ) -> None:
        """A free session, or one whose invoice is still to come: that then
        takes this entry's place."""
        session_id = str(session.get("chargeSessionId") or "")
        figures = self._charging_fee_metadata(session)
        ended = session.get("chargeStopDateTime") or session.get("unlatchDateTime")
        if not session_id or not ended or not session.get("fees"):
            return  # still going on, or nothing known about it yet
        if not any(figures.get(k) for k in ("total_cost", "energy_kwh", "charging_minutes")):
            return  # plugged in, but nothing charged
        directory = self.config.invoice_path
        stored = [storage.read_json_cached(p) for p in storage.sidecars(directory)]
        same = [m for m in stored if m.get("charge_session_id") == session_id]
        if any(not m.get("without_invoice") for m in same) or any(
            m.get("charge_session_id") == session_id for m in self._blocked()
        ):
            return  # its invoice is here (Tesla may stop listing one), or not wanted
        country = session.get("countryCode") or "UN"
        safe_id = re.sub(r"[^A-Za-z0-9-]", "", session_id)
        existing = same[0] if same else {}
        # An existing one may be under another date, if the time zone changed
        owner, day = self._owner(session, vin), session_dt.strftime("%Y-%m-%d")
        name = existing.get("filename") or f"tesla_charging_invoice_{owner}_{day}_{country}_{safe_id}.pdf"
        if self._owned_elsewhere(existing):
            return
        metadata = {
            **self._ownership(existing),
            **self._session_metadata(session, session_dt, vin, vehicle_name, name, country),
            "without_invoice": documents.NO_INVOICE,
        }
        self._write_bare(name, metadata)
        self._save_raw(directory / name, {"document": {}, "session": session})
        self._replace_bare((directory / name).with_suffix(".json"), metadata)

    def _save_reported_charge(self, vehicle: dict, vin: str, months: set[tuple[int, int]] | None) -> None:
        """What the car says about its last paid charge, unless Tesla lists
        that session anyway."""
        charge = last_charge.read(vehicle)
        if not charge:
            return
        local = self._as_local(charge.time)
        if not self._is_desired_date(local, months):
            return

        def same(meta: dict) -> bool:
            return meta.get("type") == "charging" and meta.get("vin") == vin and last_charge.is_same(charge, meta)

        if any(map(same, self._blocked())):
            return
        stored = filter(same, map(storage.read_json_cached, storage.sidecars(self.config.invoice_path)))
        existing: dict = {}
        for meta in stored:
            if meta.get("without_invoice") != documents.REPORTED_BY_CAR:
                return
            existing = meta
        if self._owned_elsewhere(existing):
            return
        name = existing.get("filename") or (
            f"tesla_charging_invoice_{vin}_{local.strftime('%Y-%m-%d')}_reported_{int(charge.time.timestamp())}.pdf"
        )
        if not existing:
            logger.info("Saving the last charge the car reports; Tesla lists no session for it")
        path = self.config.invoice_path / name
        if existing.get("total_cost") != charge.cost or not storage.raw_path(path).exists():
            # Not with every sync: fields that have nothing to do with the
            # charge, such as whether the car is parked, change all the time
            self._save_raw(path, last_charge.raw(vehicle))
        self._write_bare(name, {
            **self._ownership(existing),
            "type": "charging",
            "meta_version": METADATA_VERSION,
            "vin": vin,
            "vehicle_name": vehicle.get("display_name") or "",
            "date": local.isoformat(),
            "filename": name,
            "country": "",
            "site_name": "",
            "charge_session_id": "",
            "energy_kwh": charge.energy_kwh,
            "energy_estimated": bool(charge.energy_kwh),
            "price_per_kwh": charge.price_per_kwh,
            "charging_cost": charge.cost,
            "charging_minutes": 0,
            "total_cost": charge.cost,
            "currency": charge.currency,
            "without_invoice": documents.REPORTED_BY_CAR,
        })

    @staticmethod
    def _owner(session: dict, vin: str | None) -> str:
        """Sessions on other networks have no vehicle; their operator takes
        the VIN's place in the file name (e.g. ..._IONITY_2026-09-08_...)."""
        return vin or re.sub(r"[^A-Z0-9]", "", (session.get("operator") or "").upper()) or "EXTERNAL"

    def _session_metadata(
        self, session: dict, session_dt: datetime, vin: str | None, vehicle_name: str, name: str, country: str
    ) -> dict:
        return {
            "type": "charging",
            "meta_version": METADATA_VERSION,
            "vin": vin or "",
            "vehicle_name": vehicle_name,
            "date": session_dt.isoformat(),
            "charge_start": session.get("chargeStartDateTime") or "",
            "filename": name,
            "country": country,
            **self._charging_fee_metadata(session),
            "site_name": session.get("siteLocationName", ""),
            "charge_session_id": str(session.get("chargeSessionId") or ""),
            "credit": self._credit(session),
            # Another car make at a Supercharger: it has no VIN
            "non_tesla": session.get("vehicleMakeType") == "NON_TESLA",
        }

    @staticmethod
    def _credit(session: dict) -> str:
        """The free Supercharging used for the session, as Tesla gives it away
        (e.g. for a referral): "150 km". It may have covered only part of it."""
        credit = session.get("credit")
        if not isinstance(credit, dict) or not credit.get("distance"):
            return ""
        return f"{credit['distance']:g} {credit.get('distanceUnit') or 'km'}"

    def _save_one_charging_invoice(
        self, session: dict, invoice: dict, session_dt: datetime, vin: str | None, vehicle_name: str
    ) -> None:
        invoice_id = invoice["contentId"]
        # Every invoice is stored as .pdf, whatever Tesla named it: some are
        # PDFs named INVOICESTATUS….XML, and old ones have no name at all.
        # The rest of the app lists *.pdf.
        tesla_name = invoice.get("fileName") or ""
        filename = Path(tesla_name).with_suffix(".pdf").name if tesla_name else f"{invoice_id}.pdf"
        country_code = session.get("countryCode", "UN")

        owner = self._owner(session, vin)
        base_name = f"tesla_charging_invoice_{owner}_{session_dt.strftime('%Y-%m-%d')}_{country_code}_{filename}"
        local_pdf_path = self.config.invoice_path / base_name
        local_json_path = local_pdf_path.with_suffix(".json")
        # Files stored under Tesla's own name before (no .pdf, or no name at
        # all, which left a file ending in "_") move to the new name.
        legacy_pdf = local_pdf_path.with_name(base_name.removesuffix(filename) + tesla_name)
        if legacy_pdf != local_pdf_path:
            self._adopt_legacy(legacy_pdf, local_pdf_path)
            self._adopt_legacy(legacy_pdf.with_suffix(".json"), local_json_path)
        session_id = str(session.get("chargeSessionId") or "")
        if not local_json_path.exists():
            # Stored under another date? The time zone may have changed since.
            identity = {
                "type": "charging", "filename": base_name, "date": session_dt.isoformat(),
                "charge_session_id": session_id,
            }
            stored_name = self._stored_name(identity)
            if stored_name:
                base_name = Path(stored_name).with_suffix(".pdf").name
                local_pdf_path = self.config.invoice_path / base_name
                local_json_path = local_pdf_path.with_suffix(".json")
        if deletions.is_blocked(self.config.invoice_path, base_name):
            return
        existing_meta = storage.read_json(local_json_path)
        if self._owned_elsewhere(existing_meta):
            return

        # Save session data even if the PDF exists, to keep analytics populated
        metadata = {
            **self._ownership(existing_meta),
            **({} if existing_meta else deletions.email_state(self.config.invoice_path, base_name)),
            **self._session_metadata(session, session_dt, vin, vehicle_name, base_name, country_code),
        }
        self._write_metadata(local_json_path, metadata)
        self._save_raw(local_pdf_path, {"document": invoice, "session": session})
        self._replace_bare(local_json_path, metadata)

        if local_pdf_path.exists():
            logger.debug(f"Invoice {filename} already saved")
        else:
            # Log the Tesla-side file name only: the local name contains the VIN,
            # and logs may be pasted into public bug reports.
            logger.info(f"Downloading new charging invoice {filename}")
            content = self.client.get_charging_invoice(invoice_id, vin)
            storage.write_bytes_atomic(local_pdf_path, content)
            deletions.forget(self.config.invoice_path, base_name)
            logger.debug(f"Saved '{redact_vin(local_pdf_path)}'")

        if "document_type" not in existing_meta:
            document_type = self.document_type_from_pdf(local_pdf_path.read_bytes())
            self._write_metadata(local_json_path, {"document_type": document_type})

    def _label_stored_documents(self) -> None:
        """Tell invoices and internal documents of older versions apart.
        Saving a document does that too, but Tesla no longer lists every
        internal document it once handed out. Each PDF is read only once."""
        for json_path in storage.sidecars(self.config.invoice_path):
            meta = storage.read_json_cached(json_path)
            pdf_path = json_path.with_suffix(".pdf")
            if meta.get("type") != "charging" or "document_type" in meta or not pdf_path.is_file():
                continue
            try:
                document_type = self.document_type_from_pdf(pdf_path.read_bytes())
                if json_path.exists():  # not deleted in the meantime
                    self._write_metadata(json_path, {"document_type": document_type})
            except (OSError, storage.StorageError) as e:
                logger.warning(f"Could not label {redact_vin(pdf_path.name)}: {e}")
            time.sleep(0.01)  # reading PDFs holds the GIL; keeps /health responsive

    @staticmethod
    def _save_raw(pdf_path: Path, data: dict) -> None:
        """Keep what Tesla reported about this document, for bug reports. A
        diagnostic aid only: failing to write it must not cost the invoice."""
        path = storage.raw_path(pdf_path)
        raw = documents.mask_private(data)
        try:
            if storage.read_json(path) != raw:  # spares flash storage
                storage.write_json_atomic(path, raw)
        except OSError as e:
            logger.warning(f"Could not save {redact_vin(path.name)}: {e}")

    @staticmethod
    def _adopt_legacy(old: Path, new: Path) -> None:
        if old == new or not old.is_file():
            return
        if not new.exists():
            old.replace(new)
        elif old.samefile(new):
            # Names that differ only in case (Tesla's "….PDF") are one and the
            # same file on a case-insensitive filesystem (e.g. a Docker Desktop
            # bind mount on macOS/Windows): deleting "old" would delete the
            # invoice. Correct the case once, via a temporary name, since the
            # rest of the app lists *.pdf.
            if new.name in os.listdir(new.parent):
                return
            temp = new.with_name(new.name + ".renaming")
            old.replace(temp)
            temp.replace(new)
        else:
            old.unlink()
        logger.info(f"Moved {redact_vin(old.name)} to {redact_vin(new.name)}")

    @staticmethod
    def _charging_fee_metadata(session: dict) -> dict:
        """Aggregate cost/energy figures from the GraphQL fee list.

        A session carries one fee entry per fee type (CHARGING, PARKING, ...),
        each with its own usage and totals. Energy figures only make sense for
        the CHARGING fee, and only where Tesla bills by energy (uom kWh; some
        regions are billed by the minute). Costs are summed over all fee
        types; ``charging_cost`` leaves out idle and parking fees and is what
        the price per kWh is based on.
        """
        fees = session.get("fees") or []
        if isinstance(fees, dict):  # old REST shape, kept as fallback
            return {
                "energy_kwh": fees.get("energyDelivered", 0) or session.get("kwhDelivered", 0),
                "total_tier1_kwh": fees.get("totalTier1Kwh", 0),
                "total_tier2_kwh": fees.get("totalTier2Kwh", 0),
                "total_base_cost": fees.get("totalBaseCost", 0),
                "total_cost": fees.get("totalCost", 0) or session.get("totalCost", 0),
                "currency": session.get("currencyCode", ""),
            }

        charging_fees = [f for f in fees if f.get("feeType") == "CHARGING"]
        by_time = [f for f in charging_fees if str(f.get("uom") or "").lower().startswith("min")]
        # No unit given: kWh, as everywhere before the unit was checked
        energy_fees = [f for f in charging_fees if str(f.get("uom") or "kwh").lower() == "kwh"]
        return {
            "energy_kwh": sum(f.get("usageBase") or 0 for f in energy_fees),
            "charging_cost": sum(f.get("totalDue") or 0 for f in charging_fees),
            # Billed by time, as in Austria for a while from October 2024 (the
            # meters were not certified). Neither Tesla's data nor the PDF then
            # names the energy, so this is what there is to show.
            "charging_minutes": InvoiceDownloader._charging_minutes(session, by_time) if by_time else 0,
            "total_tier1_kwh": sum(f.get("usageTier1") or 0 for f in energy_fees),
            "total_tier2_kwh": sum(f.get("usageTier2") or 0 for f in energy_fees),
            "total_base_cost": sum(f.get("totalBase") or 0 for f in charging_fees),
            "total_cost": sum(f.get("totalDue") or 0 for f in fees),
            "currency": next((f.get("currencyCode") for f in fees if f.get("currencyCode")), ""),
        }

    @staticmethod
    def _charging_minutes(session: dict, fees: list[dict]) -> int:
        """The billed minutes, over all price tiers (e.g. 27.61; the PDF
        lists them per tier); how long the session took if they are missing."""
        if billed := sum(f.get("usageBase") or 0 for f in fees):
            return round(billed)
        start = documents.instant(session.get("chargeStartDateTime"))
        stop = documents.instant(session.get("chargeStopDateTime"))
        return round((stop - start).total_seconds() / 60) if start and stop and stop > start else 0

    @staticmethod
    def _is_thousands_separator(cleaned: str, sep: str) -> bool:
        """A single separator followed by exactly three digits ("1,234" /
        "1.234") is a thousands separator: invoices print decimals with one
        or two digits. "0,375" stays a decimal — a thousands group cannot
        follow a bare zero."""
        int_part, _, frac_part = cleaned.partition(sep)
        return len(frac_part) == 3 and int_part.lstrip("-") not in ("", "0")

    @staticmethod
    def _parse_currency_amount(amount_text: str) -> float:
        cleaned = re.sub(r"[\s'\u2019]", "", amount_text)
        if not cleaned:
            return 0.0

        if "," in cleaned and "." in cleaned:
            if cleaned.rfind(",") > cleaned.rfind("."):
                cleaned = cleaned.replace(".", "").replace(",", ".")  # 1.234,56
            else:
                cleaned = cleaned.replace(",", "")  # 1,234.56
        elif "," in cleaned:
            if cleaned.count(",") > 1 or InvoiceDownloader._is_thousands_separator(cleaned, ","):
                cleaned = cleaned.replace(",", "")  # 1,234,567 / 1,234
            else:
                cleaned = cleaned.replace(",", ".")  # 8,50
        elif "." in cleaned:
            if cleaned.count(".") > 1 or InvoiceDownloader._is_thousands_separator(cleaned, "."):
                cleaned = cleaned.replace(".", "")  # 1.234.567 / 1.234

        try:
            return float(cleaned)
        except ValueError:
            return 0.0

    @staticmethod
    def _normalize_currency(currency: str) -> str:
        normalized = (currency or "").strip().upper()
        mapping = {"€": "EUR", "$": "USD", "US$": "USD", "£": "GBP", "ZŁ": "PLN", "KČ": "CZK"}
        return mapping.get(normalized, normalized)

    @staticmethod
    def _pdf_text(pdf_bytes: bytes, max_pages: int | None = None) -> str:
        import io

        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        return "\n".join(page.extract_text() or "" for page in reader.pages[:max_pages])

    @staticmethod
    def pdf_page_width(path: Path) -> float | None:
        """Width of the first page in points (1/72 inch), as displayed."""
        import pypdf

        try:
            page = pypdf.PdfReader(path).pages[0]
            box = page.cropbox
            sideways = (page.rotation or 0) % 180 == 90
            return float(box.height if sideways else box.width) or None
        except Exception as e:
            logger.debug(f"Could not read the page size of a PDF: {e}")
            return None

    @staticmethod
    def document_type_from_pdf(pdf_bytes: bytes) -> str:
        """Whether a charging PDF is the invoice or an internal document; an
        unreadable PDF counts as an invoice."""
        try:
            return documents.classify(InvoiceDownloader._pdf_text(pdf_bytes, max_pages=1))
        except Exception as e:
            logger.warning(f"Could not read the document type from a PDF: {e}")
            return documents.INVOICE

    @staticmethod
    def extract_date_from_pdf(pdf_bytes: bytes, currency: str = "") -> datetime | None:
        """The invoice date printed on the PDF, or None. Day-first unless the
        date is unambiguous or the invoice is in USD (US invoices print
        month/day); dotted dates are always day-first."""
        try:
            match = _INVOICE_DATE_RE.search(InvoiceDownloader._pdf_text(pdf_bytes))
        except Exception as e:
            logger.error(f"Failed to read the date from a PDF: {e}")
            return None
        if not match:
            return None
        raw = match.group("date")
        parts = re.split(r"[./-]", raw)
        a, b, c = (int(p) for p in parts)
        if len(parts[0]) == 4:
            year, month, day = a, b, c
        else:
            year = c + 2000 if c < 100 else c
            month_first = "." not in raw and (a <= 12 < b or (b <= 12 and a <= 12 and currency == "USD"))
            month, day = (a, b) if month_first else (b, a)
        try:
            return datetime(year, month, day)
        except ValueError:
            return None

    @staticmethod
    def extract_cost_from_pdf(pdf_bytes: bytes) -> tuple[float, str]:
        """Returns (amount, currency); the amount keeps its sign so credit
        notes (negative totals) reduce the analytics instead of vanishing."""
        try:
            text = InvoiceDownloader._pdf_text(pdf_bytes)

            # An invoice may carry several total lines (net, tax, gross);
            # the gross grand total is the largest of them (by magnitude).
            amounts: list[tuple[float, str]] = []
            for match in _TOTAL_RE.finditer(text):
                amount = InvoiceDownloader._parse_currency_amount(match["amount"] or match["amount_first"])
                currency = InvoiceDownloader._normalize_currency(match["currency"] or match["currency_last"])
                if amount:
                    amounts.append((amount, currency))

            if not amounts:
                # No recognizable total line: fall back to the largest
                # amount that sits directly next to a currency marker.
                for match in _CURRENCY_AMOUNT_RE.finditer(text):
                    currency = InvoiceDownloader._normalize_currency(
                        match.group("currency1") or match.group("currency2") or ""
                    )
                    amount = InvoiceDownloader._parse_currency_amount(
                        match.group("amount1") or match.group("amount2") or ""
                    )
                    if amount:
                        amounts.append((amount, currency))

            if amounts:
                amount, currency = max(amounts, key=lambda x: abs(x[0]))
                if currency == "KR":
                    currency = next(
                        (code for code, names in _KRONE_COUNTRIES if re.search(names, text, re.IGNORECASE)), ""
                    )
                    if not currency:
                        return 0.0, ""  # unknown beats a guess
                return amount, currency
        except Exception as e:
            logger.error(f"Failed to extract cost from PDF: {e}")
        return 0.0, ""

    @staticmethod
    def _read_json(path: Path) -> dict:
        return storage.read_json(path)

    def _subscription_paths(self, stem: str, invoice_id: str) -> tuple[Path, Path, dict]:
        """Pick the file name for a subscription invoice.

        Legacy names carry no invoice id, so the first invoice of a day keeps
        the plain name. A *different* invoice on the same date (same VIN) gets
        the invoice id appended instead of being silently skipped and having
        its metadata overwrite the first one's. One that turned out to be a
        stored invoice under another id (_same_invoice) stays with that.
        """
        pdf_path = self.config.invoice_path / f"{stem}.pdf"
        json_path = pdf_path.with_suffix(".json")
        existing = self._read_json(json_path)
        # A deleted invoice keeps its name, or another one of the same day
        # would take it over together with the "do not download" mark.
        claimed = existing or deletions.entry(self.config.invoice_path, pdf_path.name)
        claimed_id = str(claimed.get("invoice_id") or "")
        if invoice_id and claimed_id and claimed_id != invoice_id:
            for path in self._same_day(stem):
                meta = self._read_json(path.with_suffix(".json"))
                if invoice_id in (meta.get("other_invoice_ids") or []):
                    return path, path.with_suffix(".json"), meta
            safe_id = re.sub(r"[^A-Za-z0-9_-]", "", invoice_id)[:24]
            pdf_path = self.config.invoice_path / f"{stem}_{safe_id}.pdf"
            json_path = pdf_path.with_suffix(".json")
            existing = self._read_json(json_path)
        return pdf_path, json_path, existing

    def _has_product(self, vin: str, product: str) -> bool:
        metas = map(storage.read_json_cached, storage.sidecars(self.config.invoice_path))
        return any(m.get("vin") == vin and m.get("product") == product for m in metas)

    def _same_day(self, stem: str) -> list[Path]:
        """The stored PDFs of this car and day, of the same kind (a credit
        note is no invoice)."""
        paths = sorted(self.config.invoice_path.glob(f"{stem}*.pdf"))
        return [p for p in paths if p.stem == stem or not p.stem.removeprefix(stem).startswith("_creditnote")]

    def _same_invoice(self, stem: str, content: bytes) -> Path | None:
        """The stored PDF that is the same document as ``content``. Should
        Tesla ever give its invoices new ids, all of them would otherwise be
        stored, counted and emailed a second time."""
        text = self._comparable_text(content)
        for path in self._same_day(stem):
            stored = path.read_bytes()
            if stored == content or (text and self._comparable_text(stored) == text):
                return path
        return None

    @staticmethod
    def _comparable_text(content: bytes) -> str:
        # Not the bytes alone: Tesla may create the file anew for every download
        try:
            text = " ".join(InvoiceDownloader._pdf_text(content).split())
        except Exception:
            return ""
        # Two different invoices differ in their number. A PDF that is mostly an
        # image ("Page 1 of 1") says too little to call it the same as another.
        return text if len(text) >= 30 and re.search(r"\d", text) else ""

    def _save_subscription_invoices(
        self,
        subscription_invoices: list[dict],
        months: set[tuple[int, int]] | None,
        vin: str,
        vehicle_name: str,
        product: str,
    ) -> int:
        """Returns the number of invoices that failed; one bad invoice must
        not abort the sync for everything else."""
        failures = 0
        self._progress(total=len(subscription_invoices))
        for invoice in subscription_invoices:
            try:
                self._save_one_subscription_invoice(invoice, months, vin, vehicle_name, product)
            except Exception as e:
                logger.error(f"Failed to save subscription invoice {invoice.get('InvoiceId')}: {e}")
                failures += 1
            self._progress(done=1)
        return failures

    def _save_one_subscription_invoice(
        self,
        invoice: dict,
        months: set[tuple[int, int]] | None,
        vin: str,
        vehicle_name: str,
        product: str,
    ) -> None:
        invoice_dt = self._as_local(datetime.fromisoformat(invoice["InvoiceDate"]))
        if not self._is_desired_date(invoice_dt, months):
            return

        invoice_id = str(invoice.get("InvoiceId") or "")
        is_credit_note = bool(invoice.get("IsCreditNote"))
        # Credit notes share the month with the invoice they correct,
        # so they need their own file name.
        credit_suffix = "_creditnote" if is_credit_note else ""
        stem = f"tesla_subscription_invoice_{vin}_{invoice_dt.strftime('%Y-%m-%d')}{credit_suffix}"
        local_pdf_path, local_json_path, existing_meta = self._subscription_paths(stem, invoice_id)
        if deletions.is_blocked(self.config.invoice_path, local_pdf_path.name):
            return
        if self._owned_elsewhere(existing_meta):
            return

        stored_id = existing_meta.get("invoice_id") or invoice_id
        if stored_id != invoice_id:
            # Listed under a second id, so the caller could not tell that
            # another code has it already: the label stays.
            product = existing_meta.get("product") or api.SUBSCRIPTION_PRODUCTS[api.OPTION_CODE_SUBSCRIPTION]

        # Reuse the stored cost only if it was extracted by the current
        # logic; otherwise re-parse the PDF (stale/garbage values). A stored
        # 0.0 at the current version means "parsed, nothing found" — don't
        # re-parse the same PDF on every cycle.
        total_cost = 0.0
        currency = ""
        have_cost = existing_meta.get("meta_version") == METADATA_VERSION and "total_cost" in existing_meta
        if have_cost:
            total_cost = float(existing_meta.get("total_cost") or 0.0)
            currency = existing_meta.get("currency") or ""

        if not local_pdf_path.exists():
            logger.info(f"Downloading new subscription invoice {invoice['InvoiceFileName']}")
            content = self.client.get_subscription_invoice(invoice["InvoiceId"], vin)
            if invoice_id and (same := self._same_invoice(stem, content)):
                meta = self._read_json(same.with_suffix(".json"))
                others = [*(meta.get("other_invoice_ids") or []), invoice_id]
                self._write_metadata(same.with_suffix(".json"), {"other_invoice_ids": others})
                logger.info("Tesla lists a stored subscription invoice under a second id; not storing it again")
                return
            storage.write_bytes_atomic(local_pdf_path, content)
            logger.debug(f"Saved '{redact_vin(local_pdf_path)}'")

        if not have_cost and local_pdf_path.exists():
            logger.debug(f"Parsing PDF {redact_vin(local_pdf_path.name)} to extract cost")
            total_cost, currency = self.extract_cost_from_pdf(local_pdf_path.read_bytes())
            if is_credit_note:
                # Some credit-note layouts print the refunded amount as
                # positive; analytics must subtract it either way.
                total_cost = -abs(total_cost)

        date = invoice_dt.isoformat()
        if invoice_dt.year < _PLACEHOLDER_YEAR:
            # The file keeps its placeholder-dated name (stable across syncs);
            # the date the dashboard uses comes from the PDF itself.
            known = str(existing_meta.get("date") or "")
            if known[:4] >= str(_PLACEHOLDER_YEAR):
                date = known
            elif local_pdf_path.exists():
                pdf_dt = self.extract_date_from_pdf(local_pdf_path.read_bytes(), currency)
                if pdf_dt:
                    date = pdf_dt.isoformat()
                else:
                    logger.warning(f"No invoice date found in {redact_vin(local_pdf_path.name)}")

        metadata = {
            **self._ownership(existing_meta),
            **({} if existing_meta else deletions.email_state(self.config.invoice_path, local_pdf_path.name)),
            "type": "subscription",
            "meta_version": METADATA_VERSION,
            "vin": vin,
            "vehicle_name": vehicle_name,
            "date": date,
            "filename": local_pdf_path.name,
            "total_cost": total_cost,
            "currency": currency,
            "product": product,
            # The subscriptions/invoices response carries no description
            # field, only SubscriptionId/InvoiceType/IsCreditNote.
            "description": "Subscription credit note" if is_credit_note else "Subscription",
            "subscription_id": invoice.get("SubscriptionId", ""),
            "invoice_id": stored_id,
            "is_credit_note": is_credit_note,
        }
        self._write_metadata(local_json_path, metadata)
        self._save_raw(local_pdf_path, {"document": invoice})
        deletions.forget(self.config.invoice_path, local_pdf_path.name)
