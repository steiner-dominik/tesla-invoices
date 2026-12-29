"""The checks behind the buttons of the debug mode (DEBUG_MODE).

Their reports are made to be posted in a public issue: they describe what
Tesla answers, not what is in it. A report holds counts, field names and
types, plus the values of a few fields that only name a kind of thing (a
product, a currency, a country; see _SAFE_FIELDS). Everything else, whatever
it is, appears as its type.

All checks are read-only and part of the app. There is deliberately no way to
pass in code, a URL or a parameter: the app holds a token with full access to
the user's Tesla account.
"""

import logging
import re
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app import deletions, documents, last_charge, storage
from app.api import (
    CHARGING_HISTORY_MAX_PAGES,
    OPTION_CODE_SUBSCRIPTION,
    OWNERSHIP_URL,
    PRODUCTS_URL,
    SUBSCRIPTION_PRODUCTS,
    ProbeResult,
    TeslaAPIClient,
    dig,
)
from app.config import Config
from app.downloader import METADATA_VERSION, InvoiceDownloader

logger = logging.getLogger(__name__)

TIME_LIMIT = 180
# Between two requests: a burst is what Tesla's bot protection looks for
PAUSE = 0.4
MAX_CARS = 5
MAX_CODES = 25
MAX_SHAPE_LINES = 90
MAX_LAYOUT_LINES = 60
MAX_SESSIONS_SHOWN = 15
MAX_REPORT_LENGTH = 50_000  # a GitHub comment holds 65,536 characters

# What the account has or could buy. The answers name the products' codes.
_PRODUCT_LISTS = (
    "subscriptions/purchased/v2",
    "subscriptions",
    "upgrades/purchased/v2",
    "manage-upgrades/v1/purchased/items",
)
# Tried in addition to the codes found there: known codes of Autopilot and
# Full Self-Driving, which may or may not work for invoices.
_CANDIDATE_CODES = ("$APPF", "$APPB", "$APBS", "$APF1", "$APFB", "$APB1", "$CPF0")

_CODE_RE = re.compile(r"\$[A-Z0-9]{3,6}")
# In a field for codes, there may be several, and without the "$"
_CODES_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]{2,5}(?![A-Za-z0-9])")

# Fields whose value names a kind of thing, never a person, car or place
_SAFE_FIELDS = {
    name.lower()
    for name in (
        "optionCode currentOptionCode combineOptionCode optionGroup product productType productName subscriptionType "
        "billingPeriod invoiceType invoiceSubType contentType type status currency currencyCode countryCode "
        "programType billingType feeType pricingType uom vehicleMakeType sessionSource distanceUnit operator "
        "resource_type"
    ).split()
}
# Even there only something that reads like a name of a kind: no long numbers,
# no address, no "@"
_SAFE_VALUE_RE = re.compile(r"(?!.*\d{4})\$?[A-Za-z][A-Za-z0-9_$ ()+/&.,-]{0,39}")
# What went wrong, as a code ("INVALID_OPTION", "invalid_request"), not as a message
_ERROR_FIELDS = {"code", "error", "errorcode", "error_code"}
_ERROR_CODE_RE = re.compile(r"[A-Z_]{4,40}|[a-z]+(?:_[a-z]+){1,6}")
_FIELD_NAME_RE = re.compile(r"(?!.*\d{4})[A-Za-z_][A-Za-z0-9_.-]{0,49}")
_ID_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}|[^\s@]+@[^\s@]+|[0-9a-fA-F]{8}-[0-9a-fA-F-]{20,}")

# The words that stay readable in the layout of a PDF: what the app looks for,
# and what Tesla sells
_LAYOUT_WORDS = set(
    "gesamtbetrag total amount due grand importe montant totaal totale invoice date rechnungsdatum rechnung fatura "
    "fattura factura facture factuurdatum fakturadatum data fecha netto brutto net gross subtotal zwischensumme vat "
    "mwst ust iva tva btw moms tax steuer price preis quantity menge description beschreibung credit note gutschrift "
    "full self driving supervised capability assisted basics enhanced autopilot premium connectivity konnektivität "
    "subscription abonnement abo monthly month monat kr".split()
)
_LAYOUT_CODES = set("EUR USD GBP CHF SEK NOK DKK PLN CZK HUF RON CAD AUD NZD".split())


def _kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "list"
    if not isinstance(value, str):
        return type(value).__name__
    if not value:
        return "empty text"
    if re.match(r"\d{4}-\d{2}-\d{2}", value):
        return "date"
    return "digits" if value.isdigit() else "text"


def _field(name: Any) -> str:
    """An object can be keyed by something private, such as the VIN."""
    return name if isinstance(name, str) and _FIELD_NAME_RE.fullmatch(name) else "<key>"


def _safe_values(name: str, values: list) -> str:
    allowed = _ERROR_CODE_RE if name.lower() in _ERROR_FIELDS else _SAFE_VALUE_RE
    if name.lower() not in _SAFE_FIELDS | _ERROR_FIELDS:
        return ""
    found = sorted({v for v in values if isinstance(v, str) and allowed.fullmatch(v) and not _ID_RE.search(v)})
    return f" = {', '.join(found[:12])}{', …' if len(found) > 12 else ''}" if found else ""


def _shape(name: str, values: list, depth: int = 0) -> Iterator[str]:
    """The merged structure of ``values``: one line per field, "?" if only
    some of them have it."""
    kinds = Counter(map(_kind, values))
    lists = [v for v in values if isinstance(v, list)]
    text = " or ".join(kinds)
    if lists:
        text = text.replace("list", f"list of {sum(map(len, lists))}")
    items = [item for v in lists for item in v]
    plain = [v for v in [*values, *items] if not isinstance(v, (dict, list))]
    if items and (item_kinds := sorted({_kind(i) for i in items})) != ["object"]:
        text += f" ({', '.join(item_kinds)})"
    yield f"{'  ' * depth}{name}: {text}{_safe_values(name.rstrip('?'), plain)}"
    if depth > 6:
        return
    objects = [v for v in [*values, *items] if isinstance(v, dict)]
    fields: dict[str, list] = {}
    for obj in objects:
        for key, value in obj.items():
            fields.setdefault(_field(key), []).append(value)
    for key, found in fields.items():
        yield from _shape(key if len(found) >= len(objects) else f"{key}?", found, depth + 1)


def shape(value: Any) -> list[str]:
    lines = list(_shape("answer", [value]))
    return lines[:MAX_SHAPE_LINES] + (["…"] if len(lines) > MAX_SHAPE_LINES else [])


def layout(pdf: bytes) -> list[str]:
    """The text of a PDF with every letter and digit masked, except in the
    words above: enough to see why no amount was found."""
    try:
        text = InvoiceDownloader._pdf_text(pdf)
    except Exception as e:
        return [f"(unreadable: {type(e).__name__})"]

    def mask(match: re.Match) -> str:
        word = match[0]
        return word if word.lower() in _LAYOUT_WORDS or word in _LAYOUT_CODES else "x" * len(word)

    masked = re.sub(r"\d", "9", re.sub(r"[^\W\d_]+", mask, text))
    lines = [line.strip() for line in masked.splitlines() if line.strip()]
    if not lines:
        return ["(no text in this PDF)"]
    return [line[:120] for line in lines[:MAX_LAYOUT_LINES]] + (["…"] if len(lines) > MAX_LAYOUT_LINES else [])


def option_codes(value: Any) -> list[str]:
    """Every product code in an answer, in order of appearance."""
    found: dict[str, None] = {}

    def walk(node: Any, name: str = "") -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                walk(child, str(key).lower())
        elif isinstance(node, list):
            for child in node:
                walk(child, name)
        elif isinstance(node, str):
            if "optioncode" in name:
                found.update(dict.fromkeys(f"${code}" for code in _CODES_RE.findall(node)))
            elif _CODE_RE.fullmatch(node):
                found[node] = None

    walk(value)
    return list(found)


def _records(body: Any) -> list[dict]:
    items = body.get("data") if isinstance(body, dict) else body
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


class Report:
    def __init__(self, config: Config, clients: list[TeslaAPIClient]):
        self.config = config
        self.clients = clients
        self.lines: list[str] = []
        self._deadline = time.monotonic() + TIME_LIMIT
        self._shapes: dict[tuple, str] = {}

    def add(self, text: str = "") -> None:
        self.lines.append(text)

    def block(self, lines: list[str]) -> None:
        self.lines.extend(f"    {line}" for line in lines)

    def ask(self, client: TeslaAPIClient, url: str, **request: Any) -> ProbeResult:
        if time.monotonic() > self._deadline:
            return ProbeResult(error="skipped, the check took too long")
        time.sleep(PAUSE)
        return client.probe(url, **request)

    def answer(self, what: str, result: ProbeResult, extra: str = "") -> None:
        """One line for the answer, and its structure if it is a new one."""
        self.add(f"- {what}: {result.summary()}{extra}")
        if not isinstance(result.body, (dict, list)):
            return
        lines = shape(result.body)
        # Lists of different length are still the same structure
        key = tuple(re.sub(r"list of \d+", "list", line) for line in lines)
        if key in self._shapes:
            self.add(f"    (same structure as {self._shapes[key]})")
        else:
            self._shapes[key] = what
            self.block(lines)

    def cars(self) -> Iterator[tuple[str, TeslaAPIClient, str]]:
        """(label, client, VIN) of every car of every connected account."""
        for number, client in enumerate(self.clients, 1):
            account = f"Account {number}, " if len(self.clients) > 1 else ""
            try:
                vins = list(client.get_vehicles())
            except Exception as e:
                self.add(f"## {account or 'Car list, '}failed: {type(e).__name__}")
                continue
            if not vins:
                self.add(f"## {account}no cars in this account")
            for car, vin in enumerate(vins[:MAX_CARS], 1):
                label = f"{account}car {car}"
                self.add()
                self.add(f"## {label[0].upper()}{label[1:]} of {len(vins)}")
                yield label, client, vin

    def text(self) -> str:
        # The last safety net; nothing above should let any of this through
        text = _ID_RE.sub("<removed>", "\n".join(self.lines).strip())
        return text if len(text) <= MAX_REPORT_LENGTH else text[:MAX_REPORT_LENGTH] + "\n… (cut off)"


def _check_pdf(report: Report, result: ProbeResult, subscription: bool) -> None:
    pdf = result.body if isinstance(result.body, bytes) else b""
    if b"%PDF" not in pdf[:1024]:
        report.answer("newest invoice", result, ", not a PDF")
        return
    line = f"- newest invoice: {result.summary()}, PDF of {len(pdf) // 1024} KB"
    if not subscription:
        report.add(f"{line}, document type: {InvoiceDownloader.document_type_from_pdf(pdf)}")
        return
    # The layout in any case: it shows whether the amount found is the total
    amount, currency = InvoiceDownloader.extract_cost_from_pdf(pdf)
    report.add(f"{line}, amount {f'found ({currency})' if amount else 'NOT found'}, masked text:")
    report.block(layout(pdf))


def check_subscriptions(report: Report) -> None:
    """Which products Tesla has invoices for, and whether the app can read them."""
    for _, client, vin in report.cars():
        params = client.locale_params(vin)
        named: dict[str, None] = {}
        for path in _PRODUCT_LISTS:
            result = report.ask(client, f"{OWNERSHIP_URL}/{path}", params=params)
            report.answer(path, result)
            named.update(dict.fromkeys(option_codes(result.body)))
        report.add(f"- product codes named there: {', '.join(named) or 'none'}")
        codes = list(dict.fromkeys([*SUBSCRIPTION_PRODUCTS, *named, *_CANDIDATE_CODES]))

        report.add()
        report.add("Invoices by product code:")
        seen: set[str] = set()
        lists: dict[frozenset, str] = {}
        for code in [*codes[:MAX_CODES], ""]:
            query = {**params, "optionCode": code} if code else params
            result = report.ask(client, f"{OWNERSHIP_URL}/subscriptions/invoices", params=query)
            invoices = _records(result.body)
            ids = frozenset(str(i.get("InvoiceId")) for i in invoices)
            new = [i for i in invoices if str(i.get("InvoiceId")) not in seen]
            seen |= ids
            what = code or "without a code"
            counts = f", {len(invoices)} invoice(s)" if result.status == 200 else ""
            if ids in lists:
                counts += f", the same as {lists[ids]}"
            elif ids:
                lists[ids] = what
                counts += f", {len(new)} not listed above"
            report.answer(what, result, counts)
            if new and code != OPTION_CODE_SUBSCRIPTION:
                newest = max(new, key=lambda i: str(i.get("InvoiceDate") or ""))
                url = f"{OWNERSHIP_URL}/documents/invoices/{quote(str(newest.get('InvoiceId')), safe='')}"
                _check_pdf(report, report.ask(client, url, params=params), subscription=True)


def _check_history(report: Report, client: TeslaAPIClient, vin: str | None, what: str) -> ProbeResult:
    """The newest page of the history, and its newest invoice."""
    result = report.ask(client, **client.history_request(vin, page=1))
    history = dig(result.body, "data", "me", "charging", "historyV2")
    sessions = _records(history)
    without = sum(not s.get("invoices") for s in sessions)
    total = dig(history, "totalResults")
    total = total if isinstance(total, int) else "?"
    report.answer(what, result, f", {len(sessions)} of {total} session(s), {without} without an invoice")
    invoice = next((i for s in sessions for i in _records(s.get("invoices")) if i.get("contentId")), None)
    if invoice:
        url = f"{OWNERSHIP_URL}/charging/invoice/{quote(str(invoice['contentId']), safe='')}"
        _check_pdf(report, report.ask(client, url, params=client.locale_params(vin)), subscription=False)
    return result


def _whole_history(report: Report, client: TeslaAPIClient, result: ProbeResult) -> list[dict]:
    """Every session of the account, starting with the page that is there."""
    sessions: list[dict] = []
    page = 1
    while True:
        history = dig(result.body, "data", "me", "charging", "historyV2")
        found = _records(history)
        sessions.extend(found)
        if result.status != 200 or not isinstance(history, dict):
            report.add(f"- stopped at page {page}: {result.summary()}; the numbers below are incomplete")
            return sessions
        if not found or not history.get("hasMoreData") or page >= CHARGING_HISTORY_MAX_PAGES:
            return sessions
        page += 1
        result = report.ask(client, **client.history_request(None, page))


def _describe_sessions(report: Report, title: str, sessions: list[dict]) -> None:
    """Sessions that need an explanation, by what kind they are."""
    report.add(f"- {title}: {len(sessions)}")

    def kinds(name: str, values: list) -> str:
        return _safe_values(name, values).removeprefix(" = ") or "none"

    lines = Counter()
    for session in sessions:
        fees, invoices = _records(session.get("fees")), _records(session.get("invoices"))
        lines[", ".join((
            f"country {kinds('countryCode', [session.get('countryCode')])}",
            f"network {kinds('operator', [session.get('operator')])}",
            f"source {kinds('sessionSource', [session.get('sessionSource')])}",
            f"with a car: {'yes' if session.get('vin') else 'no'}",
            f"fees {kinds('feeType', [f.get('feeType') for f in fees])}",
            f"pricing {kinds('pricingType', [f.get('pricingType') for f in fees])}",
            f"status {kinds('status', [f.get('status') for f in fees])}",
            f"free: {'no' if any(f.get('totalDue') for f in fees) else 'yes'}",
            f"invoices {kinds('invoiceType', [i.get('invoiceType') for i in invoices])}",
        ))] += 1
    report.block([f"{number}x {line}" for line, number in lines.most_common(MAX_SESSIONS_SHOWN)])


def _compare_with_stored(report: Report, sessions: list[dict]) -> None:
    folder = report.config.invoice_path
    stored = [m for m in map(storage.read_json, storage.sidecars(folder)) if m.get("type") == "charging"]
    stored_ids = {str(m["charge_session_id"]) for m in stored if m.get("charge_session_id")}
    deleted_ids = {str(m.get("charge_session_id") or "") for m in deletions.metadata(folder)} - {""}
    by_id = {str(s.get("chargeSessionId") or ""): s for s in sessions}
    with_invoice = {i: s for i, s in by_id.items() if s.get("invoices")}
    missing = with_invoice.keys() - stored_ids

    report.add(f"- sessions: {len(sessions)}, different ones: {len(by_id)}, with an invoice: {len(with_invoice)}")
    documents_listed = sum(len(_records(s.get("invoices"))) for s in sessions)
    report.add(f"- documents listed: {documents_listed}, stored: {len(stored)}")
    report.add(f"- stored without a session id: {sum(not m.get('charge_session_id') for m in stored)}")
    report.add(f"- stored, but no longer listed: {len(stored_ids - by_id.keys())}")
    report.add(f"- not stored because you deleted them: {len(missing & deleted_ids)}")
    _describe_sessions(report, "without an invoice", [s for i, s in by_id.items() if i not in with_invoice])
    _describe_sessions(report, "with an invoice that is not stored", [by_id[i] for i in missing - deleted_ids])


def check_charging(report: Report) -> None:
    """What the charging history looks like, whether its invoices load, and
    whether the app has all of them."""
    for _, client, vin in report.cars():
        _check_history(report, client, vin, "charging history")
    for number, client in enumerate(report.clients, 1):
        report.add()
        report.add(f"## Account {number}, all cars and other networks")
        newest = _check_history(report, client, None, "account-wide history")
        report.add()
        report.add("Whole history, compared with the stored invoices:")
        _compare_with_stored(report, _whole_history(report, client, newest))


def check_last_charge(report: Report) -> None:
    """Whether the car reports what its last paid charge cost (last_charge.py),
    and why the app shows it or not."""
    recent = {(d.year, d.month) for d in _this_and_last_month()}
    stored = [storage.read_json(p) for p in storage.sidecars(report.config.invoice_path)]
    for _, client, vin in report.cars():
        result = report.ask(client, PRODUCTS_URL)
        products = result.body.get("response") if isinstance(result.body, dict) else None
        cars = [p for p in products if isinstance(p, dict)] if isinstance(products, list) else []
        car = next((p for p in cars if p.get("vin") == vin), {})
        data = car.get("cached_data")
        size = f"{len(data)} characters" if isinstance(data, str) and data else _kind(data)
        report.add(f"- car list: {result.summary()}, state of the car: {size}")
        report.add(f"- undocumented charging fields: {', '.join(last_charge.undocumented_fields(car)) or 'none'}")
        charge = last_charge.read(car)
        if not charge:
            report.add("- last paid charge: none found, or one that is still going on")
            continue
        price = "with" if charge.price_per_kwh else "without"
        free = ", free" if not charge.cost else ""
        report.add(f"- last paid charge: found, currency {charge.currency}, {price} a price per kWh{free}")
        local = charge.time.astimezone()
        in_window = "yes" if (local.year, local.month) in recent else "no, only a full sync saves it"
        report.add(f"- this or last month, which every sync covers: {in_window}")

        result = report.ask(client, **client.history_request(vin, page=1))
        sessions = _records(dig(result.body, "data", "me", "charging", "historyV2"))
        listed = any(last_charge.is_same(charge, _as_metadata(s)) for s in sessions)
        report.add(f"- charging history: {result.summary()}, newest page has this charge: {'yes' if listed else 'no'}")
        kinds = sorted({
            {documents.REPORTED_BY_CAR: "as reported by the car", documents.NO_INVOICE: "without an invoice"}.get(
                m.get("without_invoice") or "", "with its invoice")
            for m in stored if m.get("type") == "charging" and m.get("vin") == vin and last_charge.is_same(charge, m)
        })
        report.add(f"- stored: {', '.join(kinds) or 'no'}")


def _this_and_last_month() -> list[datetime]:
    now = datetime.now().astimezone()
    return [now, now.replace(day=1) - timedelta(days=1)]


def _as_metadata(session: dict) -> dict:
    end = session.get("unlatchDateTime") or session.get("chargeStopDateTime") or session.get("chargeStartDateTime")
    return {
        **InvoiceDownloader._charging_fee_metadata(session),
        "date": end, "charge_start": session.get("chargeStartDateTime"),
    }


def check_connection(report: Report) -> None:
    """Whether the login works, and what Tesla returns about the account."""
    for number, client in enumerate(report.clients, 1):
        report.add()
        report.add(f"## Account {number}")
        try:
            client.ensure_authenticated()
        except Exception as e:
            report.add(f"- login: failed ({type(e).__name__})")
            continue
        claims = client.token_manager.jwt_decode(client.token_manager.current_access_token())
        hours = (claims.get("exp", 0) - time.time()) / 3600
        renewable = "yes" if client.token_manager.refresh_token else "no"
        report.add(f"- login: works, token valid for {hours:.1f} hours, renewable: {renewable}")
        region, scopes = claims.get("ou_code"), claims.get("scp")
        if isinstance(region, str) and re.fullmatch(r"[A-Z]{2}", region):
            report.add(f"- region: {region}")
        if isinstance(scopes, list):
            known = sorted(s for s in scopes if isinstance(s, str) and re.fullmatch(r"[a-z_]{1,40}", s))
            report.add(f"- permissions: {', '.join(known)}")
        report.answer("car list", report.ask(client, PRODUCTS_URL))


def check_stored(report: Report) -> None:
    """What the app made of the invoices it has stored. Asks Tesla nothing."""
    folder = report.config.invoice_path
    pdfs = {p.name for p in folder.glob("*.pdf")}
    found = [(p, storage.read_json(p)) for p in storage.sidecars(folder)]
    metas = [(p, m) for p, m in found if m]
    with_data = {p.with_suffix(".pdf").name for p, _ in metas}
    report.add()
    report.add(f"- {len(pdfs)} PDF(s), {len(metas)} with data")
    report.add(f"- unreadable data files: {len(found) - len(metas)}")
    bare = {p.with_suffix(".pdf").name for p, m in metas if m.get("without_invoice")}
    report.add(f"- PDFs without data: {len(pdfs - with_data)}, data without a PDF: {len(with_data - pdfs - bare)}")
    report.add(f"- charging sessions Tesla has no invoice for: {len(bare)}")

    def count(title: str, value: Callable[[dict], Any], group: list[dict]) -> None:
        def label(meta: dict) -> str:
            text = str(value(meta) or "none")
            return text if _SAFE_VALUE_RE.fullmatch(text) or text.isdigit() and len(text) < 4 else "other"

        counts = Counter(map(label, group)).most_common(20)
        report.add(f"- {title}: {', '.join(f'{name} ({n})' for name, n in counts)}")

    for kind in ("charging", "subscription"):
        group = [m for _, m in metas if m.get("type") == kind]
        report.add()
        report.add(f"## {kind.capitalize()}: {len(group)}")
        if not group:
            continue
        count("currency", lambda m: m.get("currency"), group)
        count(f"data version (current: {METADATA_VERSION})", lambda m: m.get("meta_version"), group)
        report.add(f"- without an amount: {sum(not m.get('total_cost') for m in group)}")
        if kind == "charging":
            count("country", lambda m: m.get("country"), group)
            count("document type", lambda m: m.get("document_type"), group)
            report.add(f"- billed by the minute: {sum(bool(m.get('charging_minutes')) for m in group)}")
            repeated = len(documents.repeated_filenames(group))
            report.add(f"- counted with another document of the same session: {repeated}")
        else:
            count("product", lambda m: m.get("product"), group)
            report.add(f"- credit notes: {sum(bool(m.get('is_credit_note')) for m in group)}")

    unread = [
        p.with_suffix(".pdf")
        for p, m in metas
        if m.get("type") == "subscription" and not m.get("total_cost") and p.with_suffix(".pdf").name in pdfs
    ]
    for number, path in enumerate(unread[-3:], 1):
        report.add()
        report.add(f"## Layout of a subscription PDF without an amount ({number}), masked")
        report.block(layout(path.read_bytes()))


CHECKS: dict[str, Callable[[Report], None]] = {
    "subscriptions": check_subscriptions,
    "charging": check_charging,
    "last_charge": check_last_charge,
    "connection": check_connection,
    "stored": check_stored,
}


def run(name: str, config: Config, clients: list[TeslaAPIClient], version: str, sync_state: dict) -> str:
    """The report of one check. A check that fails still reports how far it got."""
    report = Report(config, clients)
    variant = "Home Assistant" if config.homeassistant else "standalone"
    report.add(f"Tesla Invoices {version}, {variant}, check: {name}, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC")
    report.add(
        f"Accounts: {len(clients)}, charging invoices: {'on' if config.enable_charging_invoice else 'off'}, "
        f"subscription invoices: {'on' if config.enable_subscription_invoice else 'off'}"
    )
    report.add(
        f"Last sync: {len(sync_state.get('errors') or [])} error(s), "
        f"{sync_state.get('failed_invoices') or 0} failed download(s), "
        f"{'succeeded before' if sync_state.get('last_success') else 'no success since the start'}"
    )
    try:
        CHECKS[name](report)
    except Exception as e:
        # The message could quote an answer; the place in the code cannot
        frame = traceback.extract_tb(e.__traceback__)[-1]
        logger.error(f"The debug check '{name}' failed: {type(e).__name__}")
        report.add()
        report.add(f"The check stopped: {type(e).__name__} in {Path(frame.filename).name}, line {frame.lineno}")
    return report.text()
