import asyncio
import base64
import binascii
import functools
import hashlib
import logging
import os
import random
import re
import secrets
import time
from collections.abc import Iterable
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.middleware.gzip import GZipMiddleware

from app import access, auth, deletions, diagnostics, documents, entities, storage, upgrade
from app.accounts import (
    DEFAULT_ID,
    Account,
    AccountError,
    AccountRegistry,
    account_id_for_sub,
    clean_name,
    clean_recipients,
)
from app.alerts import FailureAlerts
from app.api import TeslaAPIClient, TeslaAuthError, TeslaLoginRejected, TokenManager
from app.config import Config
from app.downloader import METADATA_VERSION, InvoiceDownloader, SyncReport, metadata_from_filename
from app.emailer import EmailExporter
from app.privacy import redact_vin, redact_vin_in_filename


def _safe_file_entry(path: Path) -> dict[str, Any]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {}

    suffix = path.suffix.lower()
    if path.name.endswith(storage.RAW_SUFFIX):
        file_type = "raw"
    elif suffix == ".json":
        file_type = "json"
    elif suffix == ".pdf":
        file_type = "pdf"
    else:
        file_type = "other"

    return {
        "name": path.name,
        "type": file_type,
        "size": stat.st_size,
        # With UTC offset, so browsers in another time zone parse it correctly
        "modified": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
    }


logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# Fail fast: a broken configuration should crash the process so the
# supervisor/container runtime surfaces the error instead of running a zombie.
config = Config.load()

# One downloader (with its own token manager) per Tesla account.
registry: AccountRegistry
downloaders: dict[str, InvoiceDownloader]
# The default account's: rescans and the single-account code paths use it.
downloader: InvoiceDownloader


def _downloader_for(account: Account) -> InvoiceDownloader:
    if account.id not in downloaders:
        client = TeslaAPIClient(config, TokenManager(config, account))
        downloaders[account.id] = InvoiceDownloader(config, client, account.id)
    return downloaders[account.id]


def _init_accounts() -> None:
    global registry, downloaders, downloader
    registry = AccountRegistry(config)
    downloaders = {}
    downloader = _downloader_for(registry.default())


_init_accounts()


def _account_recipient(account_id: str) -> str:
    account = registry.get(account_id)
    return account.email_to if account else ""


emailer = EmailExporter(config, _account_recipient)
alerts = FailureAlerts(config, emailer)

# Set by the Dockerfile in release images
APP_VERSION = os.environ.get("APP_VERSION") or "dev"

# Serializes scheduled and manually triggered downloads.
_sync_lock = asyncio.Lock()
# The event loop only keeps weak references to tasks, so fire-and-forget
# tasks could be garbage-collected mid-run; keep strong references here.
_loop_task: asyncio.Task | None = None
_entities_task: asyncio.Task | None = None
_manual_sync_tasks: set[asyncio.Task] = set()
_sync_state: dict[str, Any] = {
    "running": False,
    "last_kind": None,
    "last_finished": None,
    "last_result": None,
    "last_success": None,
    # account id -> "ok" or the error of that account's last sync
    "accounts": {},
    # What the last sync could not do although it ran: what the dashboard
    # shows next to (or instead of) a plain "ok"
    "errors": [],
    "failed_invoices": 0,
    "failed_emails": 0,
    # ids of the accounts Tesla no longer accepts the login of
    "needs_login": [],
    # {"done": n, "total": n} of the invoices being worked through
    "progress": None,
}


SCHEDULED = "scheduled"
UPGRADE = "after an update"


def _current_and_previous_month() -> list[datetime]:
    cur = datetime.combine(date.today().replace(day=1), datetime.min.time())
    prev = (cur - timedelta(days=1)).replace(day=1)
    # Also fetch the previous month so invoices appearing shortly after a
    # month boundary are not missed.
    return [cur, prev]


def _now_iso() -> str:
    # With UTC offset, so browsers in another time zone parse it correctly
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _label(account: Account) -> str:
    return account.name or ("main account" if account.id == DEFAULT_ID else account.id)


def _accounts_to_sync(account_ids: list[str] | None) -> list[Account]:
    accounts = [a for a in registry.accounts() if account_ids is None or a.id in account_ids]
    connected = [a for a in accounts if _downloader_for(a).client.token_manager.has_token()]
    # With no token anywhere the default account still runs, so the sync
    # reports "no token configured" exactly as a single-account install does.
    return connected or accounts[:1]


async def _run_sync(
    months: list[datetime] | None, kind: str, skip_email: bool = False, account_ids: list[str] | None = None
) -> None:
    async with _sync_lock:
        _sync_state.update({"running": True, "last_kind": kind, "progress": None})
        try:
            accounts = _accounts_to_sync(account_ids)
            errors = []
            needs_login = []
            failed_invoices = 0
            synced = 0
            # One account failing (expired token, Tesla outage) must not keep
            # the others from syncing.
            for account in accounts:
                several = len(registry.accounts()) > 1
                account_downloader = _downloader_for(account)
                account_downloader.on_progress = _set_progress
                login_failed = False
                try:
                    report = await asyncio.to_thread(account_downloader.download_invoices, months) or SyncReport()
                    account_errors = report.errors
                    failed_invoices += report.failed_invoices
                    synced += bool(report.completed_checks or not account_errors)
                except Exception as e:
                    logger.error(f"Invoice sync ({kind}) failed{f' for {_label(account)}' if several else ''}: {e}")
                    account_errors = [str(e)]
                    login_failed = isinstance(e, TeslaLoginRejected)
                if login_failed:
                    needs_login.append(account.id)
                account_error = "; ".join(account_errors)
                _sync_state["accounts"][account.id] = account_error or "ok"
                errors.extend(f"{_label(account)}: {e}" if several else e for e in account_errors)
                # Not for a fresh install: that has no login that could stop working
                if kind == SCHEDULED and account_downloader.client.token_manager.has_token():
                    what = "the Tesla login no longer works" if login_failed else "syncing invoices keeps failing"
                    who = f" ({_label(account)})" if several else ""
                    await asyncio.to_thread(alerts.record, account.id, what + who, account_error, login_failed)
            failed_emails = 0
            if synced:
                failed_emails = await asyncio.to_thread(emailer.send_pending, skip_email) or 0
                if kind == SCHEDULED:
                    problem = f"{failed_emails} invoice(s) could not be sent" if failed_emails else ""
                    await asyncio.to_thread(alerts.record, "email", "emailing invoices keeps failing", problem)
            # Accounts this sync did not cover (after connecting one) keep theirs
            covered = {a.id for a in accounts}
            needs_login += [i for i in _sync_state["needs_login"] if i not in covered]
            _sync_state.update(
                errors=errors, needs_login=needs_login, failed_invoices=failed_invoices, failed_emails=failed_emails
            )
            problems = list(errors)
            if failed_invoices:
                problems.append(f"{failed_invoices} invoice download(s) failed")
            if failed_emails:
                problems.append(f"{failed_emails} email(s) failed")
            _sync_state["last_result"] = "; ".join(problems) or "ok"
            if months is None and account_ids is None:
                await asyncio.to_thread(upgrade.record, config.invoice_path, not errors and not failed_invoices)
            # Any account that synced counts; what failed shows in last_result.
            if synced:
                _sync_state["last_success"] = _now_iso()
        except Exception as e:
            logger.error(f"Invoice sync ({kind}) failed: {e}")
            _sync_state.update(last_result=str(e), errors=[str(e)], failed_invoices=0, failed_emails=0)
        finally:
            _sync_state.update({"running": False, "last_finished": _now_iso(), "progress": None})
            _entities_due.set()


def _set_progress(done: int, total: int) -> None:
    # Called from the sync's worker thread; replaced as a whole, so a reader
    # never sees one number without the other.
    _sync_state["progress"] = {"done": done, "total": total}


def _start_sync(months: list[datetime] | None, kind: str, **options: Any) -> None:
    task = asyncio.create_task(_run_sync(months, kind=kind, **options))
    _manual_sync_tasks.add(task)
    task.add_done_callback(_manual_sync_tasks.discard)


async def _catch_up_after_update() -> None:
    """The one-time full sync after an update (upgrade.py). It does not email
    what it finds, which would be old invoices; new ones were just emailed by
    the routine sync, so it waits if that did not work."""
    if _sync_state["errors"] or _sync_state["failed_emails"]:
        return
    try:
        due = await asyncio.to_thread(upgrade.is_due, config.invoice_path)
    except Exception as e:
        logger.error(f"Could not check whether older invoices need an update: {e}")
        return
    if due:
        logger.info("The app was updated: refreshing the data of older invoices once")
        await _run_sync(None, kind=UPGRADE, skip_email=True)


async def _download_loop() -> None:
    logger.info(f"Automatic sync started: checking for new invoices every {config.polling_interval} minutes")
    while True:
        await _run_sync(_current_and_previous_month(), kind=SCHEDULED)
        await _catch_up_after_update()
        # Jitter breaks the metronomic request cadence, which bot-mitigation
        # systems (Akamai fronts the Tesla APIs) score on.
        await asyncio.sleep(config.polling_interval * 60 + random.uniform(0, 60))


_entities_due = asyncio.Event()
_publisher = entities.Publisher()


async def _entities_loop() -> None:
    """Refresh the Home Assistant sensors after every sync, and regularly in
    between: Home Assistant forgets them when it restarts, and a new month
    starts at zero."""
    while True:
        _entities_due.clear()
        try:
            await asyncio.to_thread(_publish_entities)
        except Exception as e:
            logger.error(f"Updating the Home Assistant sensors failed: {e}")
        with suppress(TimeoutError):
            await asyncio.wait_for(_entities_due.wait(), entities.REFRESH_SECONDS)


def _publish_entities() -> None:
    metas = [m for m in map(storage.read_json_cached, storage.sidecars(config.invoice_path)) if m]
    _publisher.publish(entities.build(
        metas,
        _sync_state,
        _account_states(),
        config.entity_prefix,
        config.default_currency,
        datetime.now().astimezone(),
    ))


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _loop_task, _entities_task
    config.invoice_path.mkdir(parents=True, exist_ok=True)
    _loop_task = asyncio.create_task(_download_loop())
    if config.homeassistant and config.publish_entities:
        _entities_task = asyncio.create_task(_entities_loop())
    try:
        yield
    finally:
        for task in filter(None, (_loop_task, _entities_task)):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        _loop_task = _entities_task = None


# No /docs and /openapi.json: they would describe every endpoint to anyone who
# can reach the port. The README documents the API.
app = FastAPI(title="Tesla Invoices", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class CompressTextResponses:
    """gzip for the API's JSON and the UI files (/api/analytics: ~116 KB for
    300 invoices, ~10 KB compressed). Never for PDFs or the ZIP export: they
    are compressed already, and recompressing them costs a small box real CPU."""

    def __init__(self, app):
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        skip = path.startswith("/api/download/") or path == "/api/export.zip"
        await (self.app if skip else self.gzip)(scope, receive, send)

# Stylesheet, scripts and the translation files (static/i18n/*.json). The
# dashboard references them with RELATIVE paths so they stay inside the Home
# Assistant ingress prefix.
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# The exact value is irrelevant — HTML forms cannot set custom headers, and a
# cross-origin script could only add one after a CORS preflight, which this
# app never answers. Its mere presence therefore proves a same-origin caller.
CSRF_HEADER = "x-requested-with"

# Expensive GET endpoints (full directory scan / ZIP assembly) also require
# the header: otherwise any website could hot-link them cross-origin (e.g.
# an <img> tag) and burn CPU and disk I/O on repeat — a denial of service,
# even though the response itself never leaks cross-origin.
CSRF_GET_PATHS = ("/api/export.csv", "/api/export.zip")


@app.middleware("http")
async def enforce_csrf_header(request: Request, call_next):
    """Reject cross-site mutations: without this, any website open in a
    browser on the same network could trigger syncs, delete files, or mail
    the stored invoices to an arbitrary address via a simple form POST."""
    needs_header = request.method not in ("GET", "HEAD", "OPTIONS") or request.url.path in CSRF_GET_PATHS
    if needs_header and CSRF_HEADER not in request.headers:
        return JSONResponse(
            status_code=403,
            content={"detail": "Missing X-Requested-With header — cross-site requests are rejected"},
        )
    return await call_next(request)


def _basic_auth_ok(header: str) -> bool:
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        user, _, password = base64.b64decode(encoded.strip()).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    # compare_digest on both parts: no timing oracle for the user name either.
    # Compared as UTF-8 bytes: on str, compare_digest raises TypeError for
    # any non-ASCII character, which turned a password like "Grüße" (or a
    # client sending one) into an HTTP 500 instead of a login.
    user_ok = secrets.compare_digest(user.encode(), config.basic_auth_user.encode())
    return secrets.compare_digest(password.encode(), config.basic_auth_pass.encode()) and user_ok


# Registered after (= wrapped around) the CSRF middleware, so unauthenticated
# requests are answered with 401 before anything else runs.
@app.middleware("http")
async def enforce_basic_auth(request: Request, call_next):
    """Optional login for standalone deployments (BASIC_AUTH_USER/_PASS).
    /health stays open: the Docker HEALTHCHECK and the HA watchdog poll it
    without credentials. The HA app never sets these options — ingress
    already authenticates."""
    if config.basic_auth_user and request.url.path != "/health":
        who = _client_address(request)
        if login_throttle.is_locked(who):
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many failed logins — try again in a minute"},
                headers={"Retry-After": str(login_throttle.LOCK_SECONDS)},
            )
        header = request.headers.get("authorization", "")
        if not _basic_auth_ok(header):
            # The browser's first request never carries a login: not a guess
            if header:
                logger.warning(f"Failed web login from {who} (attempt {login_throttle.failed(who)})")
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Tesla Invoices"'})
        login_throttle.succeeded(who)
    return await call_next(request)


login_throttle = access.LoginThrottle()


def _client_address(request: Request) -> str:
    return request.client.host if request.client else ""


# Wrapped around the login: requests from the wrong place get no login prompt.
@app.middleware("http")
async def enforce_origin(request: Request, call_next):
    """In Home Assistant only ingress may connect: it authenticates the user,
    a direct connection from another app would not. Standalone, the page must
    be opened under a name that is this installation's own (access.py)."""
    if config.homeassistant:
        if not access.is_home_assistant_peer(_client_address(request)):
            return JSONResponse(
                status_code=403, content={"detail": "Only reachable through Home Assistant"}
            )
    elif request.url.path != "/health" and not config.basic_auth_user:
        # With a login, a foreign page gets nowhere: the browser has no
        # credentials for the attacker's domain.
        host = request.headers.get("host", "")
        if not access.is_allowed_host(host, config.allowed_hosts):
            name = access.host_name(host)[:100]
            return JSONResponse(
                status_code=403,
                content={
                    "detail": f"This app does not know the host name '{name}'. If it is yours, "
                    f"set ALLOWED_HOSTS={name} (or set up a login) and restart the app."
                },
            )
    return await call_next(request)


# The dashboard's own files are served under content hashes: index.html
# references them as static/…?v=<hash of the file>. A URL with the current
# hash can be cached for good, since a changed file gets a new URL; anything
# else (index.html itself, files fetched at runtime like the translations,
# an outdated hash) is revalidated on every load. Without this, browsers
# cached the files heuristically, and after an upgrade could pair the new
# index.html with a stale app.js that renders nothing.
ASSET_URL_RE = re.compile(r'(?P<attr>(?:href|src)=")(?P<path>static/[^"?#]+)"')
IMMUTABLE = "public, max-age=31536000, immutable"


@functools.cache
def _asset_hash(path: str) -> str:
    """Content hash of a file under static/; the image's files never change
    while the process runs."""
    return hashlib.sha256((STATIC_DIR / path).read_bytes()).hexdigest()[:12]


def _hashed_index() -> str:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return ASSET_URL_RE.sub(
        lambda m: f'{m["attr"]}{m["path"]}?v={_asset_hash(m["path"].removeprefix("static/"))}"', html
    )


@app.middleware("http")
async def cache_ui_files(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") and response.status_code == 200:
        version = request.query_params.get("v")
        current = version and version == _asset_hash(path.removeprefix("/static/"))
        response.headers["Cache-Control"] = IMMUTABLE if current else "no-cache"
    elif path in ("/", "/sw.js", "/manifest.webmanifest"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in _security_headers().items():
        response.headers.setdefault(name, value)
    if response.headers.get("content-type") == "application/pdf":
        response.headers["Content-Security-Policy"] = access.PDF_CONTENT_SECURITY_POLICY
    return response


@functools.cache
def _security_headers() -> dict[str, str]:
    return access.security_headers((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


# Added last, so it is the outermost layer and compresses every final response.
app.add_middleware(CompressTextResponses)


@app.get("/")
async def index():
    return HTMLResponse(_hashed_index())


# Served from the app ROOT (not /static/): the web-app manifest's scope
# defaults to its own directory, and the same applies to the service
# worker — both must cover "." for the PWA install to span the whole app
# (including under the Home Assistant ingress prefix).
@app.get("/manifest.webmanifest")
async def webmanifest():
    return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker():
    return FileResponse(STATIC_DIR / "js" / "sw.js", media_type="text/javascript")


@app.get("/favicon.ico")
async def favicon():
    # Browsers request /favicon.ico when no page is loaded (e.g. direct PDF
    # views); serve the PNG icon instead of a 404.
    return FileResponse(STATIC_DIR / "icons" / "icon-192.png", media_type="image/png")


@app.get("/health")
async def health() -> dict[str, str]:
    # The Supervisor watchdog polls this endpoint: report unhealthy when the
    # download loop has died, so the app gets restarted instead of idling.
    if _loop_task is not None and _loop_task.done():
        raise HTTPException(status_code=500, detail="Download loop is not running")
    return {"status": "ok"}


@app.get("/api/analytics")
async def get_analytics() -> dict[str, Any]:
    # File scanning happens in a thread so the event loop (and the watchdog's
    # /health endpoint) stays responsive.
    return await asyncio.to_thread(_collect_analytics)


def _account_states() -> list[dict[str, Any]]:
    return [
        {
            "id": a.id,
            "name": a.name,
            # Its own recipient, if it has one
            "email_to": a.email_to,
            "connected": _downloader_for(a).client.token_manager.has_token(),
            "last_result": _sync_state["accounts"].get(a.id),
            "needs_login": a.id in _sync_state["needs_login"],
        }
        for a in registry.accounts()
    ]


def _collect_analytics() -> dict[str, Any]:
    if not config.invoice_path.exists():
        return {"data": [], "summary": {}, "sync": _sync_state}

    data = []
    # Costs are grouped per currency and never converted: summing EUR and USD
    # invoices into one number would be meaningless.
    cost_by_currency: dict[str, float] = {}
    total_kwh = 0.0
    vehicles = set()
    email_skipped_count = 0

    seen: set[Path] = set()
    pdfs = {p.name for p in config.invoice_path.glob("*.pdf")}
    metas: list[tuple[Path, dict]] = []
    for json_file in storage.sidecars(config.invoice_path):
        seen.add(json_file)
        # Cached read: unchanged sidecars cost one stat() instead of an
        # open+parse, which matters once years of invoices accumulate.
        meta = storage.read_json_cached(json_file)
        if meta:  # else: unreadable/corrupt sidecar (already logged)
            metas.append((json_file, meta))
    repeated = documents.repeated_filenames(m for _, m in metas)

    for json_file, meta in metas:
        try:
            counts = meta.get("filename") not in repeated
            # The PDF failed to download (it is retried): there is nothing to
            # view, and its figures may be all there is
            has_pdf = json_file.with_suffix(".pdf").name in pdfs
            flags = {}
            if not counts:
                flags["counted_elsewhere"] = True  # listed, but in the totals already
            if not has_pdf:
                flags["pdf_missing"] = True
            # A copy where needed: cached dicts are read-only
            data.append({**meta, **flags} if flags else meta)
            cost = float(meta.get("total_cost", 0) or 0)
            if cost and counts:
                currency = meta.get("currency") or ""
                cost_by_currency[currency] = cost_by_currency.get(currency, 0.0) + cost
            if meta.get("type") == "charging" and counts:
                total_kwh += float(meta.get("energy_kwh", 0) or 0)
            vehicles.add(meta.get("vehicle_name") or meta.get("vin"))
            # Only count sidecars whose PDF still exists — the combined
            # export sends PDFs, so orphans would inflate the button count
            if (
                "email_skipped" in meta
                and "email_sent" not in meta
                and not documents.is_internal(meta)
                and has_pdf
            ):
                email_skipped_count += 1
        except Exception as e:
            logger.error(f"Failed to read {redact_vin(json_file.name)}: {e}")
    storage.prune_read_cache(seen)

    data.sort(key=lambda x: x.get("date", ""), reverse=True)

    main_costs = entities.main_currency_costs(meta for _, meta in metas)
    primary_currency = entities.main_currency(main_costs, config.default_currency) if cost_by_currency else ""
    accounts = _account_states()
    summary = {
        "cost_by_currency": {c: round(v, 2) for c, v in sorted(cost_by_currency.items())},
        "primary_currency": primary_currency,
        "total_kwh": round(total_kwh, 2),
        "vehicles": sorted(v for v in vehicles if v),
        "invoice_count": sum(not documents.is_internal(m) and not m.get("without_invoice") for m in data),
        # Manual sending only needs mailserver+from, not the auto-export switch
        "email_configured": emailer.is_configured,
        # Pre-populates the recipient prompt of the manual Email button
        "email_default_to": config.email_to,
        # The UI only offers "also email during this sync" when auto-export is on
        "email_export_enabled": config.enable_email_export,
        # Invoices flagged email_skipped, sendable via the combined export
        "email_skipped_count": email_skipped_count,
        # Default dashboard language (HA language or LANGUAGE env var);
        # empty lets the browser decide. The user's toggle choice wins.
        "language": config.language,
        "version": APP_VERSION,
        # Deleted with "do not download again"
        "blocked_count": deletions.blocked_count(config.invoice_path),
        # Whether a Tesla token is configured; the UI shows the login flow
        # (and a setup banner) when this is false.
        "token_configured": any(a["connected"] for a in accounts),
        # Every Tesla account, the default ("main") one first. Invoices carry
        # their account's id; ones without belong to the default account.
        "accounts": accounts,
        # With both switched off the UI shows a "connection check only,
        # nothing will be downloaded" banner.
        "charging_invoice_enabled": config.enable_charging_invoice,
        "subscription_invoice_enabled": config.enable_subscription_invoice,
        # The buttons of the debug mode; none unless it is on
        "debug_checks": list(diagnostics.CHECKS) if config.debug_mode else [],
    }

    return {"summary": summary, "data": data, "sync": _sync_state}


@app.get("/api/files")
async def list_debug_files() -> dict[str, Any]:
    return await asyncio.to_thread(_scan_files)


def _invoice_date(path: Path) -> str:
    """Invoice date from the metadata sidecar (the PDF's mtime is just the
    download time, which says nothing about when the invoice is from)."""
    if path.name.endswith(storage.RAW_SUFFIX):
        sidecar = path.with_name(path.name.removesuffix(storage.RAW_SUFFIX) + ".json")
    else:
        sidecar = path if path.suffix == ".json" else path.with_suffix(".json")
    return str(storage.read_json_cached(sidecar).get("date") or "")


def _scan_files() -> dict[str, Any]:
    invoice_dir = config.invoice_path.resolve()
    invoice_dir.mkdir(parents=True, exist_ok=True)

    files = []
    for path in invoice_dir.iterdir():
        # Dotfiles are internal state (e.g. the email export state), not invoices
        if path.is_file() and not path.name.startswith("."):
            entry = _safe_file_entry(path)
            if entry:
                entry["date"] = _invoice_date(path)
                files.append(entry)

    # Newest invoice first (fall back to mtime for files without metadata),
    # so recent invoices are visible without scrolling.
    files.sort(key=lambda e: e["date"] or e["modified"], reverse=True)

    return {"path": str(invoice_dir), "files": files}


@app.get("/api/files/{filename}/preview")
async def preview_file(filename: str) -> dict[str, Any]:
    file_path = _resolve_invoice_file(filename, (".pdf", ".json"))
    if file_path.suffix == ".pdf":
        # The page width lets the dashboard scale the PDF where the browser
        # does not (Safari's engine on iOS and in the Home Assistant apps)
        width = await asyncio.to_thread(InvoiceDownloader.pdf_page_width, file_path)
        return {"preview": f"PDF ({file_path.stat().st_size} bytes)", "page_width": width}
    # The raw data of a session can be long; its start is enough to look at
    text = await asyncio.to_thread(file_path.read_text, encoding="utf-8", errors="replace")
    return {"preview": text if len(text) <= PREVIEW_LENGTH else text[:PREVIEW_LENGTH] + "\n…"}


PREVIEW_LENGTH = 20_000


@app.post("/api/files/allow-deleted")
async def allow_deleted() -> dict[str, Any]:
    """Undo "do not download again" for every deleted invoice."""
    return {"status": "ok", "allowed": await asyncio.to_thread(deletions.unblock_all, config.invoice_path)}


@app.post("/api/files/rescan", status_code=200)
async def rescan_pdfs() -> dict[str, Any]:
    """Re-extract cost/currency from stored subscription PDFs, and the document
    type from charging PDFs, with the current parser logic. Charging figures
    come from the Tesla API, not the PDFs, so a normal sync refreshes those."""
    # Serialized against syncs via the same lock, so the rescan never reads a
    # PDF that is still being downloaded and never fights the downloader over
    # a sidecar. Refuse instead of queueing: a full sync can take minutes.
    if _sync_lock.locked():
        raise HTTPException(status_code=409, detail="A sync is running — retry when it has finished")
    async with _sync_lock:
        # PDF parsing is CPU-heavy; run it in a thread so the event loop (and
        # the watchdog's /health endpoint) stays responsive during a long rescan.
        return await asyncio.to_thread(_rescan_pdfs)


def _rescan_pdfs() -> dict[str, Any]:
    updated = 0
    for pdf_path in sorted(config.invoice_path.glob("*.pdf")):
        # PDF text extraction is pure Python and holds the GIL for most of
        # each file; this brief sleep hands the interpreter back to the event
        # loop between files so /health (HA watchdog!) stays responsive
        # during a long rescan.
        time.sleep(0.01)
        json_path = pdf_path.with_suffix(".json")
        existing = storage.read_json(json_path)
        # Without metadata, the file name still tells type, car and date
        base = {} if existing.get("filename") else metadata_from_filename(pdf_path.name)
        kind = existing.get("type") or base.get("type")
        if not kind:
            logger.warning(f"Rescan skipped {redact_vin(pdf_path.name)}: not an invoice this app downloaded")
            continue

        if kind == "charging":
            try:
                document_type = downloader.document_type_from_pdf(pdf_path.read_bytes())
            except OSError as exc:
                logger.warning(f"Failed to rescan {redact_vin(pdf_path.name)}: {exc}")
                continue
            if storage.update_json(json_path, {**base, **existing, "document_type": document_type}):
                updated += 1
            continue

        try:
            total_cost, currency = downloader.extract_cost_from_pdf(pdf_path.read_bytes())
        except Exception as exc:
            logger.warning(f"Failed to rescan {redact_vin(pdf_path.name)}: {exc}")
            continue

        if total_cost == 0 and not currency:
            logger.warning(f"Rescan could not extract a cost from {redact_vin(pdf_path.name)}")
            continue

        if existing.get("is_credit_note"):
            # Credit notes must reduce the totals, whatever sign the PDF prints.
            total_cost = -abs(total_cost)

        if storage.update_json(
            json_path,
            {**base, **existing, "total_cost": total_cost, "currency": currency, "meta_version": METADATA_VERSION},
        ):
            updated += 1

    logger.info(f"PDF rescan finished: {updated} metadata file(s) updated")
    return {"status": "ok", "updated": updated}


@app.post("/api/sync", status_code=202)
async def trigger_sync(month: str = "all", skip_email: bool = False) -> dict[str, str]:
    """Manually trigger a download: month=all|recent|cur|prev|YYYY-MM, where
    ``recent`` is what every scheduled sync checks (this and last month).

    ``skip_email=true`` marks the invoices found by this sync as skipped
    instead of emailing each one — meant for bulk/history syncs, where one
    mail per invoice would flood the recipient."""
    # Also check the pending manual tasks: two rapid clicks would both pass
    # the lock check (the first task may not have acquired the lock yet) and
    # queue the same full sync twice.
    if _sync_lock.locked() or _manual_sync_tasks:
        raise HTTPException(status_code=409, detail="A sync is already running")

    if month == "all":
        months = None
    elif month == "recent":
        months = _current_and_previous_month()
    elif month in ("cur", "prev"):
        months = [_current_and_previous_month()[0 if month == "cur" else 1]]
    else:
        try:
            months = [datetime.strptime(month, "%Y-%m")]
        except ValueError:
            raise HTTPException(status_code=422, detail="month must be all, recent, cur, prev or YYYY-MM") from None

    _start_sync(months, f"manual ({month})", skip_email=skip_email)
    return {"status": "started", "month": month}


@app.get("/api/sync")
async def sync_status() -> dict[str, Any]:
    """Only the sync state: cheap enough to poll while a sync runs."""
    return _sync_state


# The debug check that runs or ran last. Its report may take minutes, longer
# than a proxy in between would wait for one answer, so the UI polls for it.
_debug_state: dict[str, Any] = {"running": False, "check": None, "report": None}


def _require_debug_mode() -> None:
    if not config.debug_mode:
        raise HTTPException(status_code=404, detail="Debug mode is off")


@app.get("/api/debug")
async def debug_status() -> dict[str, Any]:
    _require_debug_mode()
    return _debug_state


@app.post("/api/debug/{check}", status_code=202)
async def start_debug_check(check: str) -> dict[str, str]:
    """Run one of the fixed checks in diagnostics.py. There is no parameter
    besides its name, on purpose."""
    _require_debug_mode()
    if check not in diagnostics.CHECKS:
        raise HTTPException(status_code=404, detail="Unknown check")
    if _debug_state["running"] or _sync_lock.locked() or _manual_sync_tasks:
        raise HTTPException(status_code=409, detail="A sync or check is running — retry when it has finished")
    _debug_state.update(running=True, check=check, report=None)
    task = asyncio.create_task(_run_debug_check(check))
    _debug_tasks.add(task)
    task.add_done_callback(_debug_tasks.discard)
    return {"status": "started", "check": check}


_debug_tasks: set[asyncio.Task] = set()


async def _run_debug_check(check: str) -> None:
    report = None
    try:
        # Not at the same time as a sync: both together look like a bot to Tesla
        async with _sync_lock:
            clients = [_downloader_for(a).client for a in registry.accounts()]
            clients = [c for c in clients if c.token_manager.has_token()]
            logger.info(f"Running the debug check '{check}'")
            report = await asyncio.to_thread(diagnostics.run, check, config, clients, APP_VERSION, _sync_state)
    finally:
        _debug_state.update(running=False, report=report)


# Holds the PKCE verifier (and which account the login is for) between
# login/start and login/complete, by the login's state: two open tabs must not
# break each other. Lost on restart, in which case the user simply starts again.
_pending_logins: dict[str, dict[str, Any]] = {}
MAX_PENDING_LOGINS = 10
PENDING_LOGIN_SECONDS = 3600


def _forget_old_logins() -> None:
    oldest = time.monotonic() - PENDING_LOGIN_SECONDS
    for state in [s for s, login in _pending_logins.items() if login["started"] < oldest]:
        del _pending_logins[state]
    while len(_pending_logins) >= MAX_PENDING_LOGINS:
        del _pending_logins[next(iter(_pending_logins))]


class LoginTarget(BaseModel):
    """Which account a login is for: ``account`` reconnects an existing one,
    ``name`` adds a new one, neither means the default account."""

    account: str | None = None
    name: str | None = None


def _validated_target(target: LoginTarget | None) -> LoginTarget:
    target = target or LoginTarget()
    if target.account is not None and registry.get(target.account) is None:
        raise HTTPException(status_code=404, detail="Unknown account")
    if target.account is None and target.name is not None and not target.name.strip():
        raise HTTPException(status_code=422, detail="Give the new account a name")
    return target


def _adopt_login(staged: Account, token_manager: TokenManager, target: LoginTarget) -> Account:
    """Move a login Tesla accepted to its account, unless that Tesla user is
    already connected as another account (e.g. the browser was still signed
    in to the other person's Tesla account)."""
    sub = token_manager.user_id()
    if not sub:
        raise AccountError("Tesla's token does not say which user it belongs to")
    _refuse_duplicate(sub, target)
    target_id = target.account or (DEFAULT_ID if target.name is None else account_id_for_sub(sub))
    existing = downloaders.get(target_id)
    if existing is None:
        account = registry.adopt(staged, target.account, target.name if target.account is None else None, sub)
        _downloader_for(account)
        return account
    # Under the account's own token lock: a sync refreshing this account's
    # token right now would otherwise write the old session over the new one.
    with existing.client.token_manager._lock:
        account = registry.adopt(staged, target.account, target.name if target.account is None else None, sub)
        existing.client.token_manager.load_tokens()
    return account


def _refuse_duplicate(sub: str, target: LoginTarget) -> None:
    target_id = target.account or (None if target.name is not None else DEFAULT_ID)
    for other in registry.accounts():
        if other.id != target_id and _downloader_for(other).client.token_manager.user_id() == sub:
            raise AccountError(f"This Tesla login is already connected as {_label(other)}")


async def _connect(target: LoginTarget, exchange) -> dict[str, str]:
    """Run ``exchange(token_manager)`` against a throwaway staging account,
    adopt the result, and kick off a first sync for the account so the
    dashboard is not empty after connecting. A failed login leaves nothing
    behind — never an empty account, never a clobbered working token."""
    staged = registry.staging()
    token_manager = TokenManager(config, staged)
    try:
        await asyncio.to_thread(exchange, token_manager)
        # In a thread: adopting may wait for a sync's token refresh to finish.
        account = await asyncio.to_thread(_adopt_login, staged, token_manager, target)
    except TeslaAuthError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except AccountError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    finally:
        registry.discard(staged)
    logger.info(f"Tesla account connected: {_label(account)}")
    # Waits for a sync that is running, which began without this login
    _start_sync(_current_and_previous_month(), "after login", account_ids=[account.id])
    return {"status": "connected", "account": account.id}


@app.post("/api/auth/login/start")
async def auth_login_start(target: LoginTarget | None = None) -> dict[str, str]:
    """Begin an interactive Tesla login: return the URL the user opens in
    their browser to sign in. No token is needed to call this — it is how a
    fresh install gets its first token."""
    target = _validated_target(target)
    verifier, challenge = auth.generate_pkce()
    state = secrets.token_urlsafe(16)
    _forget_old_logins()
    _pending_logins[state] = {"verifier": verifier, "target": target, "started": time.monotonic()}
    return {"url": auth.build_authorize_url(challenge, state)}


class CallbackRequest(LoginTarget):
    """The target may also be given here: the dashboard asks for a new
    account's name next to the pasted address, after the login started."""

    callback_url: str


@app.post("/api/auth/login/complete")
async def auth_login_complete(payload: CallbackRequest) -> dict[str, str]:
    """Finish the login: parse the pasted callback URL, exchange the code for
    tokens, persist them, and kick off a first sync so invoices appear right
    away instead of only on the next poll."""
    code, state = auth.parse_callback(payload.callback_url)
    if not code:
        raise HTTPException(status_code=422, detail="No authorization code found in the pasted address")

    if not _pending_logins:
        raise HTTPException(status_code=409, detail="No login in progress — start the login again")
    # state is only absent when the user pasted a bare code, which can only
    # belong to the latest login; when present it must be one of ours, which
    # ties the callback to a login this server started.
    state = state or next(reversed(_pending_logins))
    login = _pending_logins.get(state)
    if login is None:
        raise HTTPException(status_code=422, detail="Login state mismatch — start the login again")

    if payload.account is not None or payload.name is not None:
        target = _validated_target(LoginTarget(account=payload.account, name=payload.name))
    else:
        target = login["target"]
    result = await _connect(
        target,
        lambda tm: tm.exchange_authorization_code(code, login["verifier"]),
    )
    _pending_logins.pop(state, None)
    return result


class RefreshTokenRequest(LoginTarget):
    refresh_token: str


@app.post("/api/auth/token")
async def auth_set_refresh_token(payload: RefreshTokenRequest) -> dict[str, str]:
    """Fallback for when the browser login flow is not workable: accept a
    refresh token generated with a third-party tool (e.g. tesla_auth). The
    token is verified against Tesla before it is stored — a bad paste never
    replaces a working credential."""
    token = payload.refresh_token.strip()
    if not token:
        raise HTTPException(status_code=422, detail="No refresh token provided")
    target = _validated_target(LoginTarget(account=payload.account, name=payload.name))
    # Checked before Tesla sees the token: verifying it rotates the session,
    # which would strand the account already using it with a dead token.
    pasted_sub = str(TokenManager.jwt_decode(token).get("sub") or "")
    if pasted_sub:
        try:
            _refuse_duplicate(pasted_sub, target)
        except AccountError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
    return await _connect(target, lambda tm: tm.set_refresh_token(token))


class AccountRequest(BaseModel):
    """What to change; anything left out stays as it is."""

    name: str | None = None
    # Where the account's invoices are emailed to; "" for the configured recipient
    email_to: str | None = None


@app.patch("/api/accounts/{account_id}")
async def change_account(account_id: str, payload: AccountRequest) -> dict[str, str]:
    if payload.name is not None and account_id != DEFAULT_ID and not clean_name(payload.name):
        raise HTTPException(status_code=422, detail="An added account needs a name")
    try:
        email_to = None if payload.email_to is None else clean_recipients(payload.email_to)
    except AccountError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    try:
        if payload.name is not None:
            registry.rename(account_id, payload.name)
        if email_to is not None:
            registry.set_recipient(account_id, email_to)
    except AccountError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {"status": "changed"}


@app.delete("/api/accounts/{account_id}")
async def remove_account(account_id: str) -> dict[str, str]:
    """Disconnect an extra account: its tokens are deleted, its invoices stay."""
    # A running sync could still refresh (and re-persist) this account's token.
    if _sync_lock.locked():
        raise HTTPException(status_code=409, detail="A sync is running — retry when it has finished")
    if account_id == DEFAULT_ID:
        raise HTTPException(status_code=409, detail="The main account cannot be removed")
    try:
        registry.remove(account_id)
    except AccountError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    downloaders.pop(account_id, None)
    _sync_state["accounts"].pop(account_id, None)
    _sync_state["needs_login"] = [i for i in _sync_state["needs_login"] if i != account_id]
    logger.info(f"Tesla account {account_id} removed")
    return {"status": "removed"}


def _resolve_invoice_file(filename: str, suffixes: tuple[str, ...]) -> Path:
    file_path = (config.invoice_path / filename).resolve()
    # Never serve anything outside the invoice directory (e.g. token files in /data)
    if not file_path.is_relative_to(config.invoice_path.resolve()) or file_path.suffix not in suffixes:
        raise HTTPException(status_code=404, detail="File not found")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return file_path


@app.get("/api/download/{filename}")
async def download_invoice(filename: str, inline: bool = False):
    """Serve an invoice; ``inline=true`` opens it in the browser instead of downloading."""
    file_path = _resolve_invoice_file(filename, (".pdf", ".json"))
    media_type = "application/pdf" if file_path.suffix == ".pdf" else "application/json"
    # Raw API data is there to be attached to bug reports, so it is offered
    # under a name without the full VIN.
    is_raw = file_path.name.endswith(storage.RAW_SUFFIX)
    return FileResponse(
        path=file_path,
        filename=redact_vin_in_filename(file_path.name) if is_raw else file_path.name,
        media_type=media_type,
        content_disposition_type="inline" if inline else "attachment",
    )


@app.get("/api/invoices/{filename}/fees")
async def invoice_fees(filename: str) -> dict[str, Any]:
    """What Tesla charged for the session of a charging invoice, fee by fee.
    Empty for subscriptions, and for invoices saved before the raw data was
    kept (a full sync adds it)."""
    raw_name = Path(filename).with_suffix(storage.RAW_SUFFIX).name
    raw = storage.read_json_cached(config.invoice_path / raw_name) if filename.endswith(".pdf") else {}
    session = raw.get("session")
    fees = session.get("fees") if isinstance(session, dict) else None
    return {
        "fees": [
            {
                "type": fee.get("feeType") or "",
                "quantity": fee.get("usageBase"),
                "unit": fee.get("uom") or "",
                "rate": fee.get("rateBase"),
                "total": fee.get("totalDue"),
                "currency": fee.get("currencyCode") or "",
            }
            for fee in (fees if isinstance(fees, list) else [])
            if isinstance(fee, dict)
        ]
    }


@app.delete("/api/files/{filename}")
async def delete_file(filename: str, block: bool = False) -> dict[str, Any]:
    """Delete a single stored file (PDF or metadata sidecar). A deleted PDF
    is re-downloaded on the next sync that covers it, unless ``block=true``.
    So is a charging session without an invoice, whose metadata is all there is."""
    file_path = _resolve_invoice_file(filename, (".pdf", ".json"))
    if file_path.suffix == ".pdf":
        # First: if this fails, nothing is deleted
        meta = storage.read_json(file_path.with_suffix(".json")) or metadata_from_filename(file_path.name)
        await asyncio.to_thread(deletions.remember, config.invoice_path, file_path.name, meta, block)
    elif (meta := storage.read_json(file_path)).get("without_invoice"):
        name = file_path.with_suffix(".pdf").name
        await asyncio.to_thread(deletions.remember, config.invoice_path, name, meta, block)
        storage.raw_path(file_path.with_suffix(".pdf")).unlink(missing_ok=True)
    file_path.unlink()
    # Deleting a PDF removes its sidecar too — an orphan sidecar would keep a
    # ghost row in the dashboard and CSV with no file behind it.
    sidecar_deleted = False
    if file_path.suffix == ".pdf":
        sidecar = file_path.with_suffix(".json")
        if sidecar.is_file():
            sidecar.unlink()
            sidecar_deleted = True
        storage.raw_path(file_path).unlink(missing_ok=True)
    logger.info(f"Deleted {redact_vin(file_path.name)} via file browser (sidecar too: {sidecar_deleted})")
    return {"status": "deleted", "file": file_path.name, "sidecar_deleted": sidecar_deleted}


class EmailRequest(BaseModel):
    """Recipient travels in the POST body: addresses in query strings end up
    in proxy and access logs."""

    to: str | None = None


# Files being emailed right now: a second click would send the invoice twice.
_sending: set[str] = set()


def _validated_recipient(payload: EmailRequest | None, pdfs: Iterable[Path] = ()) -> str:
    """The recipient asked for; else where all of ``pdfs`` are meant to go."""
    if not emailer.is_configured:
        raise HTTPException(status_code=400, detail="Email is not configured (from/mailserver missing)")
    meant_for = {emailer.recipient_for(storage.read_json(p.with_suffix(".json"))) for p in pdfs}
    default = meant_for.pop() if len(meant_for) == 1 else config.email_to
    recipient = ((payload.to if payload else None) or default).strip()
    if "@" not in recipient:
        raise HTTPException(status_code=422, detail="Recipient must be a valid email address")
    return recipient


# NOTE: the next three must be registered before /api/email/{filename}, or their
# names would be interpreted as a file name by the route below.
@app.post("/api/email/test")
async def email_test(payload: EmailRequest | None = None) -> dict[str, str]:
    """Send a test message, to find wrong mail settings before an invoice."""
    recipient = _validated_recipient(payload)
    try:
        await asyncio.to_thread(emailer.send_test, recipient)
    except Exception as e:
        logger.error(f"Test email failed: {type(e).__name__}")
        raise HTTPException(status_code=502, detail=f"Sending failed: {e}") from e
    return {"status": "sent", "to": recipient}


@app.post("/api/email/send-skipped")
async def email_skipped_invoices(payload: EmailRequest | None = None) -> dict[str, Any]:
    """Send all invoices flagged ``email_skipped`` as a combined export
    (batched into a few emails instead of one per invoice): to ``to``, or
    without it each account's to its recipient."""
    to = payload.to if payload else None
    recipients = [] if to else await asyncio.to_thread(emailer.backlog_recipients)
    if recipients:
        for one in recipients:
            _validated_recipient(EmailRequest(to=one))
        recipient = ", ".join(recipients)
    else:
        recipient = _validated_recipient(payload)
    try:
        result = await asyncio.to_thread(emailer.send_skipped, recipient if to else None)
    except Exception as e:
        logger.error(f"Combined email export failed: {e}")
        raise HTTPException(status_code=502, detail=f"Sending failed: {e}") from e
    return {"status": "sent", "to": recipient, **result}


class SelectionEmailRequest(EmailRequest):
    filenames: list[str]


@app.post("/api/email/selection")
async def email_selection(payload: SelectionEmailRequest) -> dict[str, Any]:
    """Send several invoices together, batched into as few emails as fit."""
    pdfs = [_resolve_invoice_file(name, (".pdf",)) for name in dict.fromkeys(payload.filenames)]
    recipient = _validated_recipient(payload, pdfs)
    if not pdfs:
        raise HTTPException(status_code=422, detail="No invoices selected")
    if _sending.intersection(p.name for p in pdfs):
        raise HTTPException(status_code=409, detail="One of these invoices is being sent already")
    names = {p.name for p in pdfs}
    _sending.update(names)
    try:
        result = await asyncio.to_thread(emailer.send_selection, pdfs, recipient)
    except Exception as e:
        logger.error(f"Emailing {len(pdfs)} selected invoice(s) failed: {redact_vin(e)}")
        raise HTTPException(status_code=502, detail=f"Sending failed: {e}") from e
    finally:
        _sending.difference_update(names)
    return {"status": "sent", "to": recipient, **result}


@app.post("/api/email/{filename}")
async def email_invoice(filename: str, payload: EmailRequest | None = None) -> dict[str, str]:
    """Manually send one invoice PDF; body ``{"to": …}`` overrides the
    configured recipient (the UI pre-populates it with the config default)."""
    file_path = _resolve_invoice_file(filename, (".pdf",))
    recipient = _validated_recipient(payload, [file_path])
    if file_path.name in _sending:
        raise HTTPException(status_code=409, detail="This invoice is being sent already")
    _sending.add(file_path.name)
    try:
        await asyncio.to_thread(emailer.send_single, file_path, recipient)
    except Exception as e:
        logger.error(f"Manual email send failed for {redact_vin(filename)}: {e}")
        raise HTTPException(status_code=502, detail=f"Sending failed: {e}") from e
    finally:
        _sending.discard(file_path.name)
    return {"status": "sent", "to": recipient}


class ExportRequest(BaseModel):
    """The invoices to export, by file name: the dashboard sends the ones its
    filters currently show."""

    filenames: list[str]


@app.get("/api/export.zip")
async def export_zip() -> FileResponse:
    """All stored invoice PDFs bundled into a single ZIP for bulk download."""
    return await _zip_response(None)


@app.post("/api/export.zip")
async def export_zip_selection(payload: ExportRequest) -> FileResponse:
    return await _zip_response(set(payload.filenames))


async def _zip_response(only: set[str] | None) -> FileResponse:
    zip_path = await asyncio.to_thread(_build_zip, only)
    # Served from a temp file and deleted after the response: years of
    # invoices assembled in memory could OOM a small Home Assistant box.
    return FileResponse(
        path=zip_path,
        media_type="application/zip",
        filename="tesla_invoices.zip",
        background=BackgroundTask(os.unlink, zip_path),
    )


def _build_zip(only: set[str] | None = None) -> str:
    import tempfile
    import zipfile

    fd, zip_path = tempfile.mkstemp(prefix="tesla_invoices_", suffix=".zip")
    try:
        # PDFs are already compressed, so store them as-is instead of wasting
        # CPU on deflate for a ~0% gain.
        with os.fdopen(fd, "wb") as fh, zipfile.ZipFile(fh, "w", zipfile.ZIP_STORED) as archive:
            for pdf_file in sorted(config.invoice_path.glob("*.pdf")):
                if pdf_file.name.startswith("."):
                    continue  # internal state files are never invoices
                if only is not None and pdf_file.name not in only:
                    continue
                archive.write(pdf_file, arcname=pdf_file.name)
    except BaseException:
        with suppress(OSError):
            os.unlink(zip_path)
        raise
    return zip_path


def _csv_safe(value: Any) -> Any:
    """Neutralize spreadsheet formula injection: text from the Tesla API
    (e.g. site names) must not execute when the CSV is opened in Excel.
    Numbers stay untouched, so negative costs are unaffected."""
    if isinstance(value, str) and value.lstrip(" ")[:1] in ("=", "+", "-", "@", "\t", "\r", "\n"):
        return "'" + value
    return value


class CsvStyle(StrEnum):
    """``plain`` is for scripts. Excel needs a byte order mark to recognize
    UTF-8, and where the decimal separator is a comma (e.g. German) it only
    splits columns at semicolons and reads 1.5 as a date."""

    PLAIN = "plain"
    EXCEL = "excel"
    EXCEL_COMMA = "excel-comma"


@app.get("/api/export.csv")
async def export_csv(style: CsvStyle = CsvStyle.PLAIN) -> Response:
    """All invoice metadata as CSV, for expense reports and spreadsheets."""
    return await asyncio.to_thread(_build_csv, style)


@app.post("/api/export.csv")
async def export_csv_selection(payload: ExportRequest, style: CsvStyle = CsvStyle.PLAIN) -> Response:
    return await asyncio.to_thread(_build_csv, style, set(payload.filenames))


def _excel_value(field: str, value: Any, style: CsvStyle) -> Any:
    if field == "date" and isinstance(value, str) and "T" in value:
        # Excel does not recognize a "T" or a UTC offset as part of a date
        day, clock = value[:10], value[11:16]
        return day if clock == "00:00" else f"{day} {clock}"
    if style is CsvStyle.EXCEL_COMMA and isinstance(value, float):
        return str(value).replace(".", ",")
    return value


def _build_csv(style: CsvStyle = CsvStyle.PLAIN, only: set[str] | None = None) -> Response:
    import csv
    import io

    fields = [
        "date",
        "type",
        "vehicle_name",
        "vin",
        "site_name",
        "description",
        "country",
        "energy_kwh",
        "total_cost",
        "currency",
        "filename",
        "document_type",
        "charging_minutes",
        "product",
        "note",
    ]
    # Unreadable/corrupt sidecars come back empty (already logged)
    metas = [m for m in map(storage.read_json_cached, storage.sidecars(config.invoice_path)) if m]
    repeated = documents.repeated_filenames(metas)
    rows = []
    for meta in metas:
        if only is not None and meta.get("filename") not in only:
            continue
        row = {field: _csv_safe(meta.get(field, "")) for field in fields}
        row["product"] = documents.product_name(meta)
        row["note"] = documents.note(meta)
        if meta.get("filename") in repeated:
            # Summing the columns must not count a charging session twice
            row["energy_kwh"] = row["total_cost"] = row["charging_minutes"] = ""
        rows.append(row)
    rows.sort(key=lambda r: r.get("date", ""), reverse=True)

    buffer = io.StringIO()
    if style is not CsvStyle.PLAIN:
        rows = [{field: _excel_value(field, value, style) for field, value in row.items()} for row in rows]
        buffer.write("\ufeff")
    delimiter = ";" if style is CsvStyle.EXCEL_COMMA else ","
    writer = csv.DictWriter(buffer, fieldnames=fields, delimiter=delimiter)
    writer.writeheader()
    writer.writerows(rows)
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="tesla_invoices.csv"'},
    )
