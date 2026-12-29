import json
import logging
import threading
import time
from datetime import UTC, datetime

import pytest

from app import deletions, diagnostics
from app.api import ProbeResult, TeslaAPIClient, TokenManager

from .helpers import cached_data, make_config, make_jwt, make_pdf

VIN = "XP7YGCEL9RB123456"
# Everything private in the answers below; none of it may reach a report
PRIVATE = (
    VIN, "123456", "Ana", "Example", "ana@example.org", "Hauptstrasse", "Vienna", "Knallrot", "INV-", "11111111",
    "2026-11", "2026-12-0", "99.00", "49.5", "4711",
)

CONNECTIVITY = {"InvoiceId": "INV-CONN-1", "InvoiceDate": "2026-11-01T00:00:00", "InvoiceFileName": "Ana Example.pdf"}
FSD = [
    {**CONNECTIVITY, "InvoiceId": "INV-FSD-1", "InvoiceDate": "2026-11-05T00:00:00", "InvoiceType": "SUBSCRIPTION"},
    {**CONNECTIVITY, "InvoiceId": "INV-FSD-2", "InvoiceDate": "2026-12-05T00:00:00", "InvoiceType": "SUBSCRIPTION"},
]
SESSION = {
    "vin": VIN, "countryCode": "AT", "siteLocationName": "Vienna, Hauptstrasse", "chargeStartDateTime": "2026-12-01",
    "fees": [{"feeType": "CHARGING", "currencyCode": "EUR", "totalDue": 49.5, "payorUid": 4711}],
    "invoices": [{"contentId": "11111111-2222-3333-4444-555555555555", "fileName": "Ana.pdf", "invoiceType": "IMMED"}],
}


def json_answer(body, status=200):
    return ProbeResult(status, "application/json", body)


class FakeTesla:
    """A client whose account has Premium Connectivity and an FSD subscription."""

    def __init__(self, pdf=None):
        self.pdf = pdf or make_pdf("Ana Example, Hauptstrasse 1", "Gesamtbetrag (EUR) 99.00")
        self.asked = []
        self.token_manager = TokenManager.__new__(TokenManager)
        self.token_manager.access_token = make_jwt(
            {"sub": "4711", "exp": time.time() + 7300, "ou_code": "EU", "scp": ["openid", "ana@example.org"]}
        )
        self.token_manager.refresh_token = "secret"
        self.token_manager._lock = threading.RLock()

    locale_params = TeslaAPIClient.locale_params
    history_request = TeslaAPIClient.history_request

    def ensure_authenticated(self):
        pass

    def get_vehicles(self):
        return {VIN: {"display_name": "Knallrot"}}

    def probe(self, url, params=None, **_):
        params = params or {}
        self.asked.append((url, params.get("optionCode")))
        if url.endswith("/subscriptions/purchased/v2"):
            bought = {"productName": "Full Self-Driving", "price": 99.0, "title": "Ana"}
            return json_answer({VIN: [{"optionCode": "$CPF1", "combineOptionCode": "$CPF1,$FSDX", **bought}]})
        if url.endswith("/subscriptions/invoices"):
            # As seen in December 2026: most codes are answered like $CPF1
            if not params.get("optionCode"):
                return json_answer({"code": "INVALID_OPTION", "message": f"no such option for {VIN}"}, 400)
            return json_answer({"data": {"$FSDX": FSD, "$APF2": []}.get(params["optionCode"], [CONNECTIVITY])})
        if "/documents/invoices/" in url or "/charging/invoice/" in url:
            return ProbeResult(200, "application/pdf", self.pdf)
        if "graphql" in url:
            history = {"data": [SESSION], "totalResults": 1, "hasMoreData": False}
            return json_answer({"data": {"me": {"charging": {"historyV2": history}}}})
        if "products" in url:
            return json_answer({"response": [{"vin": VIN, "display_name": "Knallrot", "id": 4711}], "count": 1})
        return ProbeResult(404, "text/html", b"<html>Ana Example</html>")


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(diagnostics, "PAUSE", 0)


def run(name, tmp_path, *clients):
    config = make_config(tmp_path)
    config.invoice_path.mkdir(exist_ok=True)
    return diagnostics.run(name, config, list(clients), "2026.12.5", {})


@pytest.mark.parametrize("name", diagnostics.CHECKS)
def test_reports_contain_nothing_private(tmp_path, name):
    config = make_config(tmp_path)
    config.invoice_path.mkdir()
    stem = f"tesla_subscription_invoice_{VIN}_2026-12-05"
    (config.invoice_path / f"{stem}.pdf").write_bytes(make_pdf("Ana Example ana@example.org", "Hauptstrasse 4711"))
    (config.invoice_path / f"{stem}.json").write_text(
        json.dumps({"type": "subscription", "vin": VIN, "vehicle_name": "Knallrot", "currency": "Ana 4711"})
    )
    report = run(name, tmp_path, FakeTesla())
    assert "The check stopped" not in report and "failed:" not in report
    assert [p for p in PRIVATE if p in report] == []


def test_scan_finds_products_the_app_does_not_know(tmp_path):
    tesla = FakeTesla()
    report = run("subscriptions", tmp_path, tesla)

    # The code comes from Tesla's own list of purchased products
    assert "product codes named there: $CPF1, $FSDX\n" in report
    assert "combineOptionCode: text = $CPF1,$FSDX" in report
    assert "productName: text = Full Self-Driving" in report
    assert "- $CPF1: HTTP 200 (application/json), 1 invoice(s), 1 not listed above" in report
    assert "- $FSDX: HTTP 200 (application/json), 2 invoice(s), 2 not listed above" in report
    assert "- $APPF: HTTP 200 (application/json), 1 invoice(s), the same as $CPF1" in report
    assert "- $APF2: HTTP 200 (application/json), 0 invoice(s)\n" in report
    assert "code: text = INVALID_OPTION" in report
    # Its newest invoice is one the app can read
    assert any(url.endswith("/documents/invoices/INV-FSD-2") for url, _ in tesla.asked)
    assert "amount found (EUR), masked text:\n    xxx xxxxxxx, xxxxxxxxxxxx 9\n    Gesamtbetrag (EUR) 99.99" in report


def test_unreadable_amount_shows_the_masked_layout(tmp_path):
    report = run("subscriptions", tmp_path, FakeTesla(make_pdf("Ana Example", "Full Self-Driving 99")))
    assert "amount NOT found, masked text:\n    xxx xxxxxxx\n    Full Self-Driving 99" in report
    lines = diagnostics.layout(make_pdf("Ana Example", "Full Self-Driving 99,00", "Rechnung 4711"))
    assert lines == ["xxx xxxxxxx", "Full Self-Driving 99,99", "Rechnung 9999"]


def test_every_connected_account_and_car_is_checked(tmp_path):
    report = run("subscriptions", tmp_path, FakeTesla(), FakeTesla())
    assert "## Account 1, car 1 of 1" in report and "## Account 2, car 1 of 1" in report


def test_charging_check(tmp_path):
    report = run("charging", tmp_path, FakeTesla())
    assert "1 of 1 session(s), 0 without an invoice" in report
    assert "countryCode: text = AT" in report and "invoiceType: text = IMMED" in report
    assert "document type: invoice" in report


def test_charging_check_explains_what_is_missing(tmp_path):
    def session(number, **values):
        return {**SESSION, "chargeSessionId": f"S{number}", **values}

    free = [{"feeType": "CHARGING", "pricingType": "NO_CHARGE", "totalDue": 0}]
    pages = [
        [session(1), session(2)],
        [session(3, countryCode="DE"), session(4)],
        [session(5, invoices=[], fees=free), session(6, invoices=None, fees=free), session(4)],
    ]
    tesla = FakeTesla()
    asked = []

    def probe(url, json_data=None, **_):
        if "graphql" not in url:
            return ProbeResult(200, "application/pdf", tesla.pdf)
        page, vin = json_data["variables"]["pageNumber"], json_data["variables"].get("vin")
        asked.append((page, bool(vin)))
        history = {"data": pages[page - 1], "totalResults": 7, "hasMoreData": page < 3}
        return json_answer({"data": {"me": {"charging": {"historyV2": history}}}})

    tesla.probe = probe
    folder = make_config(tmp_path).invoice_path
    folder.mkdir()
    for name, session_id in (("a", "S1"), ("b", "S2"), ("gone", "S9"), ("old", "")):
        (folder / f"{name}.json").write_text(json.dumps({"type": "charging", "charge_session_id": session_id}))
    deletions.remember(folder, "deleted.pdf", {"type": "charging", "charge_session_id": "S4"}, blocked=True)

    report = run("charging", tmp_path, tesla)
    assert asked == [(1, True), (1, False), (2, False), (3, False)]
    assert "- sessions: 7, different ones: 6, with an invoice: 4" in report
    assert "- stored without a session id: 1\n- stored, but no longer listed: 1" in report
    assert "- not stored because you deleted them: 1" in report
    assert "- without an invoice: 2\n    2x country AT" in report and "pricing NO_CHARGE" in report
    assert "- with an invoice that is not stored: 1\n    1x country DE" in report
    assert "incomplete" not in report and [p for p in PRIVATE if p in report] == []

    pages[1:] = []
    tesla.probe = lambda url, **k: probe(url, **k) if k.get("json_data", {}).get("variables", {}).get(
        "pageNumber") != 2 else ProbeResult(error="ReadTimeout")
    assert "stopped at page 2: ReadTimeout; the numbers below are incomplete" in run("charging", tmp_path, tesla)


def test_last_charge_check(tmp_path):
    now = datetime.now(UTC).replace(microsecond=0)
    tesla = FakeTesla()
    answers = {"car": {"vin": VIN, "cached_data": cached_data(4711.99, "HUF", now, 155)}, "history": []}
    asked = []

    def probe(url, **_):
        asked.append(url.rpartition("/")[2])
        if "graphql" in url:
            return json_answer({"data": {"me": {"charging": {"historyV2": {"data": answers["history"]}}}}})
        return json_answer({"response": [{"energy_site_id": 1}, answers["car"]]})

    tesla.probe = probe
    report = run("last_charge", tmp_path, tesla)
    assert "- last paid charge: found, currency HUF, with a price per kWh\n" in report
    assert "which every sync covers: yes" in report and "newest page has this charge: no\n- stored: no" in report
    assert "undocumented charging fields: 183 float, 184 bytes, 185 float, 190 bytes" in report
    assert asked == ["products?orders=1", "graphql"]  # nothing that wakes the car
    assert not [p for p in (*PRIVATE, answers["car"]["cached_data"]) if p in report]

    answers["history"] = [{**SESSION, "chargeStartDateTime": now.isoformat()}]
    meta = {"type": "charging", "vin": VIN, "date": now.isoformat(), "without_invoice": "car"}
    (make_config(tmp_path).invoice_path / "x.json").write_text(json.dumps(meta))
    report = run("last_charge", tmp_path, tesla)
    assert "newest page has this charge: yes\n- stored: as reported by the car" in report

    for data in (None, "", "!", 5):
        answers["car"] = {"vin": VIN, "cached_data": data}
        report = run("last_charge", tmp_path, tesla)
        assert "last paid charge: none found" in report and "The check stopped" not in report


def test_connection_check(tmp_path):
    report = run("connection", tmp_path, FakeTesla())
    assert "- region: EU" in report and "- permissions: openid" in report and "secret" not in report


def test_a_failing_check_reports_where_but_not_what(tmp_path, monkeypatch, caplog):
    def broken(report):
        report.add("so far")
        raise ValueError("Ana Example")

    monkeypatch.setitem(diagnostics.CHECKS, "charging", broken)
    with caplog.at_level(logging.DEBUG):
        report = run("charging", tmp_path)
    assert "so far" in report and "The check stopped: ValueError in test_diagnostics.py, line" in report
    assert "Ana" not in report and "Ana" not in caplog.text


def test_time_limit_ends_the_requests_but_not_the_report(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "TIME_LIMIT", -1)
    tesla = FakeTesla()
    assert "skipped, the check took too long" in run("subscriptions", tmp_path, tesla)
    assert tesla.asked == []


def test_shape_merges_lists_and_marks_optional_fields():
    lines = diagnostics.shape({"data": [{"a": 1, "currency": "EUR"}, {"a": None, "currency": "CHF", "b": "x"}]})
    assert lines == [
        "answer: object",
        "  data: list of 2",
        "    a: number or null",
        "    currency: text = CHF, EUR",
        "    b?: text",
    ]


def test_option_codes_are_found_with_and_without_dollar():
    answer = {
        "eligible": [{"optionCode": "APF2"}, {"addOns": ["$TADB"]}, {"combineOptionCode": "$CPF1_$APPB"}],
        "price": "$99", "name": "ABCD",
    }
    assert diagnostics.option_codes(answer) == ["$APF2", "$TADB", "$CPF1", "$APPB"]


class TestProbe:
    @pytest.fixture
    def client(self, tmp_path):
        manager = TokenManager(make_config(tmp_path, env_access_token=make_jwt({"exp": 9999999999, "iat": 1})))
        return TeslaAPIClient(manager.config, manager)

    def answer(self, monkeypatch, outcome):
        import requests

        calls = []

        def request(session, method, url, **kwargs):
            calls.append(kwargs)
            if isinstance(outcome, Exception):
                raise outcome
            response = requests.Response()
            response.status_code, response._content = outcome
            response.headers["Content-Type"] = "application/json; charset=utf-8"
            return response

        monkeypatch.setattr(requests.Session, "request", request)
        return calls

    def test_a_refusal_is_a_result_and_does_not_renew_the_token(self, client, monkeypatch):
        calls = self.answer(monkeypatch, (403, b'{"error": "forbidden"}'))
        monkeypatch.setattr(
            client.token_manager, "renew_rejected_token", lambda _: pytest.fail("must not touch the login")
        )
        result = client.probe("https://ownership.tesla.com/x")
        assert (result.status, result.content_type, result.body) == (403, "application/json", {"error": "forbidden"})
        assert len(calls) == 1 and calls[0]["allow_redirects"] is False

    def test_a_failed_connection_names_only_the_error(self, client, monkeypatch):
        import requests

        self.answer(monkeypatch, requests.exceptions.ConnectionError(f"https://x/?vin={VIN}"))
        assert client.probe("https://ownership.tesla.com/x").summary() == "ConnectionError"
