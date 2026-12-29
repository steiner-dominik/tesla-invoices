"""Syncs that partly fail, and what must not be lost or duplicated."""

import asyncio
import json
import logging
import time
from datetime import datetime

import pytest
import requests

import app.server as server
from app import api, deletions, storage
from app.accounts import AccountError, AccountRegistry
from app.api import TeslaAPIClient, TeslaAPIError, TeslaAuthError, TeslaLoginRejected, TokenManager
from app.downloader import InvoiceDownloader
from app.emailer import STATE_FILENAME, EmailExporter
from app.privacy import RedactingFormatter

from .helpers import make_config, make_jwt, make_pdf
from .test_server import client  # noqa: F401  (fixture)

CAR, OTHER, SOLD = "5YJ3E7EB0KF000001", "5YJ3E7EB0KF000002", "5YJ3E7EB0KF000009"


def session(vin, number, when="2026-06-15T10:00:00Z"):
    return {
        "vin": vin,
        "chargeSessionId": number,
        "unlatchDateTime": when,
        "countryCode": "AT",
        "fees": [{"feeType": "CHARGING", "usageBase": 40, "totalDue": 16, "currencyCode": "EUR", "uom": "kWh"}],
        "invoices": [{"contentId": f"c{number}", "fileName": f"INV{number}.pdf"}],
    }


class FakeTesla:
    def __init__(self, vins, history, subscriptions=None):
        self.vins, self.history, self.subscriptions = vins, history, subscriptions or {}
        self.token_manager = type("Tokens", (), {"has_token": lambda self: True})()

    def get_vehicles(self):
        return {v: {"vin": v, "display_name": f"Car {v[-1]}"} for v in self.vins}

    @staticmethod
    def _answer(value):
        if isinstance(value, Exception):
            raise value
        return value

    def get_charging_history(self, vin, since=None):
        return self._answer(self.history.get(vin, []))

    def get_subscription_invoices(self, vin, option_code):
        return self._answer(self.subscriptions.get(vin, {"data": []}))

    def get_charging_invoice(self, invoice_id, vin):
        if invoice_id == "cBAD":
            raise TeslaAPIError("HTTP 500")
        return make_pdf("Invoice")

    def get_subscription_invoice(self, invoice_id, vin):
        return make_pdf("Total (EUR) 9.99")


def pdfs(config):
    return sorted(p.name for p in config.invoice_path.glob("*.pdf"))


def test_one_failing_check_does_not_stop_the_others(tmp_path):
    config = make_config(tmp_path)
    tesla = FakeTesla(
        [CAR, OTHER],
        {
            CAR: TeslaAPIError("down"),
            OTHER: [session(OTHER, "2")],
            None: [session(None, "3") | {"operator": "IONITY"}],
        },
        {CAR: TeslaAPIError("HTTP 404"), OTHER: {"data": None}},
    )
    report = InvoiceDownloader(config, tesla).download_invoices(None)

    assert len(pdfs(config)) == 2
    assert [e.partition(":")[0] for e in report.errors] == [
        "charging invoices of 'Car 1'", "subscription invoices of 'Car 1'",
    ]
    assert report.completed_checks == 3


def test_a_dead_login_stops_the_sync(tmp_path):
    tesla = FakeTesla([CAR, OTHER], {CAR: TeslaLoginRejected("no")})
    with pytest.raises(TeslaLoginRejected):
        InvoiceDownloader(make_config(tmp_path), tesla).download_invoices(None)


def test_invoices_of_a_sold_car_are_saved_with_its_name(tmp_path):
    config = make_config(tmp_path)
    config.invoice_path.mkdir()
    old = config.invoice_path / f"tesla_charging_invoice_{SOLD}_2024-01-01_AT_X.json"
    known = {"type": "charging", "vin": SOLD, "vehicle_name": "Old one", "filename": old.stem + ".pdf"}
    old.write_text(json.dumps(known))
    tesla = FakeTesla([CAR], {CAR: [session(CAR, "1")], None: [session(CAR, "1"), session(SOLD, "7")]})
    InvoiceDownloader(config, tesla).download_invoices(None)

    assert pdfs(config) == [
        f"tesla_charging_invoice_{CAR}_2026-06-15_AT_INV1.pdf",
        f"tesla_charging_invoice_{SOLD}_2026-06-15_AT_INV7.pdf",
    ]
    meta = json.loads((config.invoice_path / f"tesla_charging_invoice_{SOLD}_2026-06-15_AT_INV7.json").read_text())
    assert (meta["vin"], meta["vehicle_name"]) == (SOLD, "Old one")


@pytest.mark.parametrize("known_session_id", [True, False])
def test_changing_the_time_zone_does_not_duplicate_invoices(tmp_path, monkeypatch, known_session_id):
    config = make_config(tmp_path)
    tesla = FakeTesla([CAR], {CAR: [session(CAR, "9", "2026-06-15T23:30:00Z")]})
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        InvoiceDownloader(config, tesla).download_invoices(None)
        sidecar = next(p for p in config.invoice_path.glob("*.json") if not p.name.endswith(".raw.json"))
        # Sidecars of earlier versions have no session id
        storage.update_json(sidecar, {"email_sent": 1}, remove=() if known_session_id else ("charge_session_id",))
        monkeypatch.setenv("TZ", "Europe/Vienna")
        time.tzset()
        InvoiceDownloader(config, tesla).download_invoices(None)
        assert pdfs(config) == [f"tesla_charging_invoice_{CAR}_2026-06-15_AT_INV9.pdf"]
        assert EmailExporter(config)._pending_invoices() == []
    finally:
        monkeypatch.undo()
        time.tzset()


def test_idle_fees_and_minutes_stay_out_of_the_price_per_kwh():
    fees = InvoiceDownloader._charging_fee_metadata
    mixed = fees({"fees": [
        {"feeType": "CHARGING", "usageBase": 40, "uom": "kWh", "totalDue": 16},
        {"feeType": "PARKING", "usageBase": 20, "uom": "min", "totalDue": 20},
    ]})
    assert (mixed["energy_kwh"], mixed["charging_cost"], mixed["total_cost"]) == (40, 16, 36)
    by_minute = fees({"fees": [{"feeType": "CHARGING", "usageBase": 30, "uom": "min", "totalDue": 9}]})
    assert (by_minute["energy_kwh"], by_minute["total_cost"]) == (0, 9)
    assert fees({"fees": [{"feeType": "CHARGING", "usageBase": 5}]})["energy_kwh"] == 5  # no unit given


@pytest.mark.parametrize(
    "lines, expected",
    [
        (["Total (EUR) 1 234,56"], (1234.56, "EUR")),
        (["Total CHF 1'234.50"], (1234.5, "CHF")),
        (["Summe 9,99 EUR", "Suite CAL 94304"], (9.99, "EUR")),
        (["Montant 9,99 EUR", "KWH 5500"], (9.99, "EUR")),
        (["Total amount 99,00 kr", "Tesla Norway AS"], (99.0, "NOK")),
        (["Total amount 99,00 kr"], (0.0, "")),
        (["Gesamtbetrag (EUR) 9.99"], (9.99, "EUR")),
        (["Totaal (EUR) 9.99"], (9.99, "EUR")),  # Dutch invoices until November 2024
        (  # and since December 2024; neither the net amount nor the tax rate must win
            [
                "Omschrijving Prijs per eenheid (EUR) Aantal Btw (%) Totaal (EUR)",
                "Premium Connectivity 8.26 1 21 8.26",
                "Subtotaal 8.26",
                "Totale belasting 1.73",
                "Totaalbedrag (EUR) 9.99",
                "Code Totaalbedrag (EUR) Btw (%) Totale belasting (EUR) Omschrijving",
                "NLSR 8.26 21.00 1.73 Lokaal standaard btw-tarief",
            ],
            (9.99, "EUR"),
        ),
        (["Total (EUR) 12 345"], (12.0, "EUR")),  # two numbers, not 12,345
        (["Total due: EUR 1.234,56"], (1234.56, "EUR")),
        (["Total EUR -9.99"], (-9.99, "EUR")),
    ],
)
def test_amounts_on_real_looking_invoices(lines, expected):
    assert InvoiceDownloader.extract_cost_from_pdf(make_pdf(*lines)) == expected


class TestDeletedInvoices:
    def _sync(self, config):
        InvoiceDownloader(config, FakeTesla(
            [CAR], {CAR: [session(CAR, "1")]},
            {CAR: {"data": [{"InvoiceDate": "2026-06-01", "InvoiceId": "S1", "InvoiceFileName": "s.pdf"}]}},
        )).download_invoices(None)

    @pytest.mark.parametrize("kind", ["charging", "subscription"])
    def test_comes_back_without_a_second_email(self, client, kind):  # noqa: F811
        config = server.config
        self._sync(config)
        name = next(n for n in pdfs(config) if kind in n)
        storage.update_json((config.invoice_path / name).with_suffix(".json"), {"email_sent": 5})
        assert client.delete(f"/api/files/{name}").status_code == 200
        self._sync(config)
        assert name in pdfs(config)
        assert name not in [p.name for p in EmailExporter(config)._pending_invoices()]
        assert deletions.metadata(config.invoice_path) == []

    @pytest.mark.parametrize("kind", ["charging", "subscription"])
    def test_blocked_until_allowed_again(self, client, kind):  # noqa: F811
        config = server.config
        self._sync(config)
        name = next(n for n in pdfs(config) if kind in n)
        client.delete(f"/api/files/{name}?block=true")
        self._sync(config)
        assert name not in pdfs(config)
        assert client.get("/api/analytics").json()["summary"]["blocked_count"] == 1
        assert client.post("/api/files/allow-deleted").json()["allowed"] == 1
        self._sync(config)
        assert name in pdfs(config)


class TestSyncResult:
    @pytest.fixture
    def sync(self, client, monkeypatch):  # noqa: F811
        def run(tesla, **kwargs):
            server.downloader.client = tesla
            monkeypatch.setattr(server.InvoiceDownloader, "_pdf_text", staticmethod(lambda *a, **k: ""))
            asyncio.run(server._run_sync(None, **{"kind": "manual", **kwargs}))
            return client.get("/api/analytics").json()

        return run

    def test_failed_downloads_and_emails_are_reported(self, sync, monkeypatch):
        for key, value in {
            "enable_email_export": True, "email_server": "smtp.example.org",
            "email_from": "a@example.org", "email_to": "b@example.org",
        }.items():
            monkeypatch.setattr(server.config, key, value)
        (server.config.invoice_path / STATE_FILENAME).write_text('{"export_enabled": true}')

        def refuse(self):
            raise OSError("connection refused")

        monkeypatch.setattr(EmailExporter, "_connect", refuse)
        result = sync(FakeTesla([CAR], {CAR: [session(CAR, "BAD"), session(CAR, "1")]}))

        assert (result["sync"]["failed_invoices"], result["sync"]["failed_emails"]) == (1, 1)
        assert result["sync"]["last_result"] == "1 invoice download(s) failed; 1 email(s) failed"
        assert result["sync"]["progress"] is None and not result["sync"]["running"]
        missing = {row["filename"][-10:]: row.get("pdf_missing", False) for row in result["data"]}
        assert missing == {"INVBAD.pdf": True, "T_INV1.pdf": False}

    def test_success_needs_at_least_one_working_check(self, sync, monkeypatch):
        monkeypatch.setattr(server.config, "enable_subscription_invoice", False)
        server._sync_state["last_success"] = None
        down = TeslaAPIError("down")
        assert sync(FakeTesla([CAR], {CAR: down, None: down}))["sync"]["last_success"] is None
        assert sync(FakeTesla([CAR], {CAR: down}))["sync"]["last_success"]

    def test_a_rejected_login_asks_for_a_new_one_and_alerts_once(self, sync, monkeypatch):
        sent = []
        monkeypatch.setattr(server.config, "homeassistant", False)
        monkeypatch.setattr(server.alerts, "_problems", {})
        monkeypatch.setattr(server.alerts, "_send", lambda key, title, message: sent.append((key, title)))
        tesla = FakeTesla([CAR], {CAR: TeslaLoginRejected("Tesla no longer accepts the stored login")})
        for _ in range(5):
            result = sync(tesla, kind=server.SCHEDULED)
        assert result["summary"]["accounts"][0]["needs_login"] is True
        assert sent == [("default", "Tesla Invoices: the Tesla login no longer works")]
        assert sync(FakeTesla([CAR], {}), kind=server.SCHEDULED)["sync"]["needs_login"] == []
        assert server.alerts._problems == {}


def test_outages_only_alert_after_a_day(tmp_path, monkeypatch):
    from app import alerts

    now = [0.0]
    monkeypatch.setattr(alerts.time, "monotonic", lambda: now[0])
    config = make_config(tmp_path)
    watcher = alerts.FailureAlerts(config, EmailExporter(config))
    sent = []
    monkeypatch.setattr(watcher, "_send", lambda *a: sent.append(a))
    for hour in range(24):
        now[0] = hour * 3600
        watcher.record("default", "syncing invoices keeps failing", "HTTP 503")
    assert not sent
    now[0] = 24 * 3600
    watcher.record("default", "syncing invoices keeps failing", "HTTP 503")
    assert len(sent) == 1


def test_home_assistant_notification(tmp_path, monkeypatch):
    import os

    from app import alerts, homeassistant

    calls = []

    def post(url, headers, json, timeout):
        calls.append((url.rpartition("/")[2], headers["Authorization"], json["notification_id"]))
        return type("R", (), {"raise_for_status": lambda self: None})()

    monkeypatch.setattr(homeassistant.requests, "post", post)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "secret")
    monkeypatch.setattr(homeassistant, "_token", "")
    homeassistant.adopt_token()
    assert "SUPERVISOR_TOKEN" not in os.environ
    config = make_config(tmp_path, homeassistant=True)
    watcher = alerts.FailureAlerts(config, EmailExporter(config))
    for _ in range(4):
        watcher.record("default", "the Tesla login no longer works", "no", login=True)
    watcher.record("default", "")
    assert calls == [
        ("create", "Bearer secret", "tesla_invoices_default"), ("dismiss", "Bearer secret", "tesla_invoices_default"),
    ]


class TestTokenRenewal:
    def _manager(self, tmp_path, remaining):
        config = make_config(tmp_path)
        config.refresh_token_path.write_text(make_jwt({"iat": 1}))
        config.access_token_path.write_text(make_jwt({"iat": 1, "exp": time.time() + remaining}))
        return config, TokenManager(config)

    def test_a_valid_token_outlives_a_failed_renewal(self, tmp_path, monkeypatch):
        _, tm = self._manager(tmp_path, 3600)
        attempts = []

        def down(payload):
            attempts.append(1)
            raise api.curl_requests.exceptions.RequestException("down")

        monkeypatch.setattr(tm, "_auth_post", down)
        for _ in range(5):
            tm.refresh_access_token_if_needed()
        assert len(attempts) == 1  # not once per request
        _, expired = self._manager(tmp_path, -1)
        monkeypatch.setattr(expired, "_auth_post", down)
        with pytest.raises(TeslaAuthError):
            expired.refresh_access_token_if_needed()

    def test_the_new_refresh_token_is_stored_first(self, tmp_path, monkeypatch):
        config, tm = self._manager(tmp_path, -1)
        monkeypatch.setattr(tm, "_auth_post", lambda p: {"refresh_token": "rotated"})
        with pytest.raises(TeslaAuthError, match="no token"):
            tm.refresh_access_token_if_needed()
        assert config.refresh_token_path.read_text() == "rotated"

    def test_only_a_rejection_asks_for_a_new_login(self, tmp_path, monkeypatch):
        _, tm = self._manager(tmp_path, -1)
        for status, rejected in ((400, True), (401, True), (403, False), (503, False)):
            error = api.curl_requests.exceptions.HTTPError("x")
            error.response = type("R", (), {"status_code": status})()
            monkeypatch.setattr(tm, "_auth_post", lambda p, e=error: (_ for _ in ()).throw(e))
            with pytest.raises(TeslaAuthError) as caught:
                tm.refresh_access_token_if_needed()
            assert isinstance(caught.value, TeslaLoginRejected) is rejected

    def test_blocked_invoices_renew_the_token_once(self, tmp_path, monkeypatch):
        config, tm = self._manager(tmp_path, 99999)
        tesla = TeslaAPIClient(config, tm)
        renewals = []

        def renew(payload):
            renewals.append(1)
            return {"access_token": make_jwt({"iat": len(renewals) + 1, "exp": 9999999999})}

        def forbidden(method, url, **kwargs):
            response = requests.Response()
            response.status_code, response.reason, response.url = 403, "Forbidden", f"{url}?vin={CAR}"
            return response

        monkeypatch.setattr(tm, "_auth_post", renew)
        monkeypatch.setattr(tesla.sess, "request", forbidden)
        for _ in range(4):
            with pytest.raises(TeslaAPIError) as error:
                tesla.get_charging_invoice("x", CAR)
            assert CAR not in str(error.value) and "HTTP 403" in str(error.value)
        assert len(renewals) == 1

    def test_a_replaced_token_file_is_picked_up(self, tmp_path, monkeypatch):
        config, tm = self._manager(tmp_path, 99999)
        tm.refresh_access_token_if_needed()
        new = make_jwt({"iat": 50})
        config.refresh_token_path.write_text(new)
        used = []
        monkeypatch.setattr(
            tm, "_auth_post",
            lambda p: used.append(p["refresh_token"]) or {"access_token": make_jwt({"iat": 60, "exp": 9999999999})},
        )
        tm.refresh_access_token_if_needed()
        tm.refresh_access_token_if_needed()
        assert used == [new]


class TestChargingHistory:
    def _client(self, tmp_path, monkeypatch, pages):
        config = make_config(tmp_path)
        tesla = TeslaAPIClient(config, TokenManager(config))
        fetched = []

        def base_req(url, json_data=None, **kwargs):
            page = json_data["variables"]["pageNumber"]
            fetched.append(page)
            data = [{"chargeStartDateTime": pages[page - 1]}]
            return {"data": {"me": {"charging": {"historyV2": {"data": data, "hasMoreData": page < len(pages)}}}}}

        monkeypatch.setattr(tesla, "base_req", base_req)
        return tesla, fetched

    def test_stops_at_the_requested_window(self, tmp_path, monkeypatch):
        pages = ["2026-12-01T00:00:00Z", "2026-11-05T00:00:00Z", "2026-09-01T00:00:00Z", "2024-01-01T00:00:00Z"]
        tesla, fetched = self._client(tmp_path, monkeypatch, pages)
        assert len(tesla.get_charging_history(CAR, since=datetime(2026, 11, 1))) == 3
        assert fetched == [1, 2, 3]
        fetched.clear()
        assert len(tesla.get_charging_history(CAR)) == 4

    def test_a_missing_history_is_an_error(self, tmp_path, monkeypatch):
        config = make_config(tmp_path)
        tesla = TeslaAPIClient(config, TokenManager(config))
        monkeypatch.setattr(tesla, "base_req", lambda *a, **k: {"data": {"me": None}})
        with pytest.raises(TeslaAPIError, match="unexpected format"):
            tesla.get_charging_history(CAR)


def test_logs_never_contain_the_vin_whoever_writes_them():
    url = f"/graphql?deviceCountry=US&vin={CAR}&operationName=x"
    record = logging.LogRecord("urllib3", logging.WARNING, "", 0, "Retrying after %s: %s", ("reset", url), None)
    line = RedactingFormatter("%(message)s").format(record)
    assert CAR not in line and "…0001" in line


def test_damaged_files_are_not_overwritten(tmp_path):
    registry = AccountRegistry(make_config(tmp_path))
    storage.write_json_atomic(registry.registry_path, {"a1": {"name": "Ana"}})
    registry.registry_path.write_text('{"a1": {"na')
    with pytest.raises(AccountError, match="damaged"):
        registry.rename("default", "Me")
    assert registry.registry_path.read_text() == '{"a1": {"na'


def test_connecting_one_account_keeps_the_others_login_problem(client, monkeypatch):  # noqa: F811
    monkeypatch.setitem(server._sync_state, "needs_login", ["other", "default"])
    server.downloader.client = FakeTesla([CAR], {})
    asyncio.run(server._run_sync(None, kind="after login", account_ids=["default"]))
    assert server._sync_state["needs_login"] == ["other"]


class TestCatchingUpAfterAnUpdate:
    @pytest.fixture
    def syncs(self, client, monkeypatch):  # noqa: F811
        """Runs what follows a scheduled sync; returns the syncs it started."""
        started = []
        monkeypatch.setitem(server._sync_state, "errors", [])
        monkeypatch.setitem(server._sync_state, "failed_emails", 0)
        real = server._run_sync

        async def spy(months, kind, **options):
            started.append((months, kind, options))
            await real(months, kind, **options)

        monkeypatch.setattr(server, "_run_sync", spy)

        def run():
            asyncio.run(server._catch_up_after_update())
            return len(started)

        run.started = started
        return run

    def _old_invoice(self):
        name = f"tesla_charging_invoice_{CAR}_2024-06-15_AT_INV1"
        (server.config.invoice_path / f"{name}.pdf").write_bytes(make_pdf("Documento interno"))
        meta = {"type": "charging", "filename": f"{name}.pdf", "meta_version": 3, "total_cost": 16, "email_sent": 1}
        path = server.config.invoice_path / f"{name}.json"
        path.write_text(json.dumps(meta))
        return path

    def test_old_invoices_are_refreshed_once_and_not_emailed(self, client, syncs):  # noqa: F811
        path = self._old_invoice()
        history = [session(CAR, "1", "2024-06-15T10:00:00Z"), session(CAR, "2", "2024-07-15T10:00:00Z")]
        server.downloader.client = FakeTesla([CAR], {CAR: history})
        assert [syncs(), syncs()] == [1, 1]
        assert syncs.started[0] == (None, server.UPGRADE, {"skip_email": True})
        meta = json.loads(path.read_text())
        assert (meta["charging_cost"], meta["document_type"], meta["email_sent"]) == (16, "internal", 1)
        assert EmailExporter(server.config)._pending_invoices() == []

    def test_a_new_installation_does_not_download_everything(self, client, syncs):  # noqa: F811
        server.downloader.client = FakeTesla([CAR], {CAR: [session(CAR, "1", "2020-01-01T10:00:00Z")]})
        assert syncs() == 0
        self._old_invoice()  # e.g. restored from a backup later: a sync is up to the user
        assert syncs() == 0

    def test_a_lasting_failure_is_not_retried_forever(self, client, syncs):  # noqa: F811
        self._old_invoice()
        down = TeslaAPIError("HTTP 404")
        server.downloader.client = FakeTesla([CAR], {CAR: []}, {CAR: down})
        counts = []
        for _ in range(5):
            server._sync_state["errors"] = []  # the routine sync before it worked
            counts.append(syncs())
        assert counts == [1, 2, 3, 3, 3]

    def test_waits_while_new_invoices_are_not_emailed_yet(self, client, syncs):  # noqa: F811
        self._old_invoice()
        server._sync_state["failed_emails"] = 1
        assert syncs() == 0

    def test_a_full_sync_by_hand_counts(self, client, syncs):  # noqa: F811
        self._old_invoice()
        server.downloader.client = FakeTesla([CAR], {CAR: []})
        asyncio.run(server._run_sync(None, "manual (all)"))
        assert syncs() == 1  # only the one by hand


def test_sessions_billed_by_time_keep_their_duration():
    fees = InvoiceDownloader._charging_fee_metadata
    # As Tesla reports an Austrian session of 2025, idle fee included
    billed = fees({"fees": [
        {"feeType": "CHARGING", "usageBase": 27.61, "uom": "min", "totalDue": 13.16, "currencyCode": "EUR"},
        {"feeType": "PARKING", "usageBase": 0, "uom": "min", "totalDue": 0, "currencyCode": "EUR"},
    ]})
    assert (billed["charging_minutes"], billed["energy_kwh"], billed["charging_cost"]) == (28, 0, 13.16)
    times = {"chargeStartDateTime": "2024-11-01T10:00:00Z", "chargeStopDateTime": "2024-11-01T11:25:40+01:00"}
    assert fees({"fees": [{"feeType": "CHARGING", "uom": "MIN"}], **times})["charging_minutes"] == 26
    assert fees({"fees": [{"feeType": "CHARGING", "usageBase": 40, "uom": "kWh"}], **times})["charging_minutes"] == 0
