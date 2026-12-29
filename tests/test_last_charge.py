"""Charging sessions without an invoice: free ones, and what only the car
reports because someone else pays."""

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest

import app.server as server
from app import deletions, documents, entities, last_charge, storage
from app.downloader import InvoiceDownloader
from app.emailer import EmailExporter

from .helpers import cached_data, make_config
from .test_server import client  # noqa: F401  (fixture)
from .test_sync_robustness import CAR, OTHER, FakeTesla

WHEN = datetime(2026, 10, 14, 16, 20, 5, tzinfo=UTC)


def session(number="1", start=WHEN, minutes=30, cost=6412.35, kwh=41.37, currency="HUF", invoice=False, **extra):
    fee = {"feeType": "CHARGING", "usageBase": kwh, "totalDue": cost, "currencyCode": currency, "uom": "kWh"}
    end = (start + timedelta(minutes=minutes)).isoformat()
    return {
        "vin": CAR, "chargeSessionId": number, "countryCode": "HU", "siteLocationName": "Győr",
        "chargeStartDateTime": start.isoformat(), "chargeStopDateTime": end, "unlatchDateTime": end, "fees": [fee],
        "invoices": [{"contentId": f"c{number}", "fileName": f"INV{number}.pdf"}] if invoice else [], **extra,
    }


class Tesla(FakeTesla):
    """One car, with a history and a last charge that change between syncs."""

    def __init__(self, reported=None, sessions=()):
        super().__init__([CAR], {CAR: list(sessions)})
        self.reported = reported

    def get_vehicles(self):
        return {CAR: {"vin": CAR, "display_name": "My car", "cached_data": self.reported}}


@pytest.fixture
def config(tmp_path):
    return make_config(tmp_path)


def sync(config, tesla, months=None, **options):
    report = InvoiceDownloader(config, tesla, **options).download_invoices(months)
    assert (report.failed_invoices, report.errors) == (0, [])
    return stored(config)


def stored(config):
    metas = map(storage.read_json, storage.sidecars(config.invoice_path))
    return sorted((m for m in metas if m), key=lambda m: m["date"])


REPORT = cached_data(6412.35, "HUF", WHEN, 155)


# ---------- reading ----------


def test_reads_what_the_cars_screen_shows():
    charge = last_charge.read({"cached_data": REPORT})
    assert charge == last_charge.LastCharge(WHEN, 6412.35, "HUF", 155)
    assert charge.energy_kwh == 41.37


@pytest.mark.parametrize("data", [
    None, "", 5, [], "not base64!", "AAAA", base64.b64encode(b"\xff" * 40).decode(), "A" * 2_000_000,
    base64.b64encode(b"\x1a\x05abc").decode(),
    cached_data(float("nan"), "HUF", WHEN), cached_data(float("inf"), "HUF", WHEN), cached_data(-1, "HUF", WHEN),
    cached_data(5, "", WHEN), cached_data(5, "Ft", WHEN), cached_data(5, "é€", WHEN),
    cached_data(5, "HUF", datetime(1970, 1, 1, tzinfo=UTC)), cached_data(5, "HUF", datetime(2099, 1, 1, tzinfo=UTC)),
])
def test_nonsense_is_no_charge(data):
    assert last_charge.read({"cached_data": data}) is None


def test_cut_off_data_never_raises():
    raw = base64.b64decode(REPORT)
    for length in range(len(raw)):
        last_charge.read({"cached_data": base64.b64encode(raw[:length]).decode()})
    assert last_charge.read(None) is None and last_charge.read({}) is None


def test_a_charge_that_is_still_going_on_waits():
    def read(since_start):
        return last_charge.read({
            "cached_data": cached_data(5, "EUR", WHEN, 0.5, charging_since=WHEN + timedelta(minutes=since_start))
        })

    assert read(3) is None
    # At the next charger, what is reported is the charge before
    assert read(120).cost == 5


def test_without_a_price_there_is_no_energy():
    assert last_charge.read({"cached_data": cached_data(9, "EUR", WHEN)}).energy_kwh == 0


# ---------- only the car knows ----------


def test_saved_once_without_a_pdf(config):
    tesla = Tesla(REPORT)
    [meta] = sync(config, tesla)
    assert (meta["total_cost"], meta["currency"], meta["energy_kwh"], meta["price_per_kwh"]) == (
        6412.35, "HUF", 41.37, 155)
    assert meta["without_invoice"] == documents.REPORTED_BY_CAR and meta["energy_estimated"]
    assert (meta["vin"], meta["vehicle_name"]) == (CAR, "My car")
    assert datetime.fromisoformat(meta["date"]) == WHEN
    assert sync(config, tesla) == [meta]
    # Nothing to email, and never will be
    assert EmailExporter(config)._pending_invoices() == EmailExporter(config)._skipped_invoices() == []


def test_the_next_charge_does_not_replace_the_last(config):
    tesla = Tesla(REPORT)
    sync(config, tesla)
    tesla.reported = cached_data(20.5, "EUR", WHEN + timedelta(hours=2), 0.5)
    assert [m["total_cost"] for m in sync(config, tesla)] == [6412.35, 20.5]
    tesla.reported = None  # Tesla stops reporting it
    assert len(sync(config, tesla)) == 2


@pytest.mark.parametrize("cost, moved", [
    (5100, timedelta(0)),  # idle fees were added
    (6412.35, timedelta(minutes=40)),  # stamped with the end instead of the start
])
def test_a_corrected_report_updates_the_entry(config, cost, moved):
    tesla = Tesla(REPORT)
    [before] = sync(config, tesla)
    tesla.reported = cached_data(cost, "HUF", WHEN + moved, 155)
    [after] = sync(config, tesla)
    assert after["total_cost"] == cost and after["filename"] == before["filename"]


def test_routine_syncs_only_look_at_their_months(config):
    assert sync(config, Tesla(REPORT), [datetime(2026, 9, 1)]) == []
    assert len(sync(config, Tesla(REPORT), [datetime(2026, 10, 1)])) == 1


def test_not_saved_if_charging_invoices_are_off(tmp_path):
    config = make_config(tmp_path, enable_charging_invoice=False)
    assert sync(config, Tesla(REPORT)) == []


def test_saved_even_if_the_history_fails(config):
    tesla = Tesla(REPORT)
    tesla.history = {CAR: RuntimeError("down"), None: RuntimeError("down")}
    report = InvoiceDownloader(config, tesla).download_invoices(None)
    assert len(report.errors) == 2 and len(stored(config)) == 1


def test_a_car_in_two_accounts_is_saved_once(config):
    [first] = sync(config, Tesla(REPORT))
    assert sync(config, Tesla(REPORT), account_id="second") == [first]


def test_another_time_zone_does_not_duplicate_it(config, monkeypatch):
    import time

    late = cached_data(9, "EUR", datetime(2026, 10, 14, 23, 30, tzinfo=UTC), 0.5)
    try:
        for zone in ("UTC", "Europe/Vienna"):
            monkeypatch.setenv("TZ", zone)
            time.tzset()
            assert len(sync(config, Tesla(late))) == 1
    finally:
        monkeypatch.undo()
        time.tzset()


# ---------- Tesla lists it as well ----------


@pytest.mark.parametrize("stamp", [WHEN, WHEN + timedelta(minutes=30), WHEN + timedelta(hours=5)])
def test_listed_sessions_are_not_added_again(config, stamp):
    tesla = Tesla(cached_data(6412.35, "HUF", stamp, 155), [session(invoice=True)])
    [meta] = sync(config, tesla)
    assert "without_invoice" not in meta
    assert sync(config, tesla) == [meta]


def test_the_invoice_takes_the_entrys_place(config):
    tesla = Tesla(REPORT)
    sync(config, tesla)
    tesla.history[CAR] = [session()]  # listed, but no invoice yet
    [listed] = sync(config, tesla)
    assert listed["without_invoice"] == documents.NO_INVOICE and listed["site_name"] == "Győr"
    assert "energy_estimated" not in listed

    tesla.history[CAR] = [session(invoice=True)]
    [final] = sync(config, tesla)
    assert "without_invoice" not in final and final["filename"].endswith("INV1.pdf")
    names = sorted(p.name for p in config.invoice_path.iterdir() if not p.name.startswith("."))
    stem = final["filename"].removesuffix(".pdf")
    assert names == [f"{stem}.json", f"{stem}.pdf", f"{stem}.raw.json"]
    assert [p.name for p in EmailExporter(config)._pending_invoices()] == [final["filename"]]


def test_other_sessions_leave_it_alone(config):
    tesla = Tesla(REPORT)
    sync(config, tesla)
    tesla.history[CAR] = [session("2", WHEN + timedelta(hours=3), cost=12, currency="EUR", invoice=True)]
    assert len(sync(config, tesla)) == 2


def test_a_session_whose_invoice_is_no_longer_listed_stays_single(config):
    tesla = Tesla(sessions=[session(invoice=True)])
    [meta] = sync(config, tesla)
    tesla.history[CAR] = [session()]
    assert sync(config, tesla) == [meta]


# ---------- sessions without an invoice ----------


def test_free_sessions_are_shown(config):
    [meta] = sync(config, Tesla(sessions=[session(cost=0, kwh=28, currency="EUR")]))
    assert (meta["total_cost"], meta["energy_kwh"], meta["site_name"]) == (0, 28, "Győr")
    assert documents.note(meta) == "free, no invoice"
    fees = json.loads(next(config.invoice_path.glob("*.raw.json")).read_text())["session"]["fees"]
    assert fees[0]["usageBase"] == 28


@pytest.mark.parametrize("changes", [
    {"chargeStopDateTime": None, "unlatchDateTime": None},  # still charging
    {"fees": []}, {"fees": None}, {"chargeSessionId": None},
    {"fees": [{"feeType": "CHARGING", "usageBase": 0, "totalDue": 0, "uom": "kWh"}]},  # only plugged in
])
def test_sessions_that_say_nothing_are_left_out(config, changes):
    assert sync(config, Tesla(sessions=[session() | changes])) == []


def test_a_session_of_another_network_without_a_car(config):
    tesla = Tesla()
    tesla.history[None] = [session(cost=0, currency="EUR") | {"vin": None, "operator": "IONITY"}]
    [meta] = sync(config, tesla)
    assert meta["vin"] == "" and "_IONITY_2026-10-14_HU_1" in meta["filename"]


# ---------- deleting ----------


@pytest.mark.parametrize("sessions, reported", [([], REPORT), ([session()], None)])
def test_deleted_entries(client, sessions, reported):  # noqa: F811
    config = server.config
    config.invoice_path.mkdir(exist_ok=True)
    tesla = Tesla(reported, sessions)

    def delete(query=""):
        name = stored(config)[0]["filename"].replace(".pdf", ".json")
        assert client.delete(f"/api/files/{name}{query}", headers={"X-Requested-With": "t"}).status_code == 200
        assert not [p for p in config.invoice_path.iterdir() if not p.name.startswith(".")]

    assert len(sync(config, tesla)) == 1
    delete()
    assert len(sync(config, tesla)) == 1  # like an invoice that was deleted
    delete("?block=true")
    assert sync(config, tesla) == [] and deletions.blocked_count(config.invoice_path) == 1
    deletions.unblock_all(config.invoice_path)
    assert len(sync(config, tesla)) == 1


def test_a_deleted_invoice_does_not_come_back_as_a_report(client):  # noqa: F811
    config = server.config
    config.invoice_path.mkdir(exist_ok=True)
    tesla = Tesla(REPORT, [session(invoice=True)])
    [meta] = sync(config, tesla)
    client.delete(f"/api/files/{meta['filename']}?block=true", headers={"X-Requested-With": "t"})
    assert sync(config, tesla) == []


# ---------- dashboard, exports, Home Assistant ----------


def test_dashboard_and_exports(client):  # noqa: F811
    config = server.config
    config.invoice_path.mkdir(exist_ok=True)
    sync(config, Tesla(REPORT, [
        session("2", WHEN - timedelta(days=3), cost=50, currency="EUR", invoice=True),
        session("3", WHEN - timedelta(days=5), cost=0, currency="EUR"),
    ]))
    answer = client.get("/api/analytics").json()
    assert [(d.get("without_invoice"), d.get("pdf_missing")) for d in answer["data"]] == [
        ("car", True), (None, None), ("history", True)]
    assert answer["summary"]["invoice_count"] == 1
    assert answer["summary"]["cost_by_currency"] == {"EUR": 50, "HUF": 6412.35}
    # A big number in a small currency does not become the main one
    assert answer["summary"]["primary_currency"] == "EUR"
    csv = client.get("/api/export.csv").text.splitlines()
    assert csv[1].endswith(",\"reported by the car, no invoice, energy estimated\"")
    assert csv[2].endswith(",") and csv[3].endswith(",\"free, no invoice\"")
    name = answer["data"][0]["filename"]
    assert client.get(f"/api/invoices/{name}/fees").json() == {"fees": []}
    assert client.get(f"/api/download/{name}").status_code == 404


def test_home_assistant_sensor():
    def build(*metas):
        sync_state = {"last_success": None, "last_result": "ok", "failed_invoices": 0, "failed_emails": 0}
        return entities.build(list(metas), sync_state, [], "tesla_invoices", "", WHEN)

    invoice = {"type": "charging", "filename": "a.pdf", "date": "2026-10-01T10:00:00+02:00", "total_cost": 50,
               "currency": "EUR", "energy_kwh": 100, "charge_session_id": "1"}
    reported = {"type": "charging", "filename": "b.pdf", "date": WHEN.isoformat(), "total_cost": 6412.35,
                "currency": "HUF", "energy_kwh": 41.37, "energy_estimated": True, "without_invoice": "car",
                "vehicle_name": "My car"}
    result = build(reported, invoice)
    last = result["sensor.tesla_invoices_last_charge_cost"]
    assert (last["state"], last["attributes"]["unit_of_measurement"]) == ("6412.35", "HUF")
    assert last["attributes"]["reported_by_car"] and not last["attributes"]["has_invoice"]
    assert "state_class" not in last["attributes"]
    # The unit of the monthly cost stays, or its statistics would break
    assert result["sensor.tesla_invoices_cost_this_month"]["attributes"]["unit_of_measurement"] == "EUR"
    assert build(reported)["sensor.tesla_invoices_cost_this_month"]["attributes"]["unit_of_measurement"] == "HUF"
    assert "sensor.tesla_invoices_last_charge_cost" not in build()


def test_reports_of_another_car_do_not_match(config):
    other = session(invoice=True) | {"vin": OTHER}
    tesla = Tesla(REPORT)
    tesla.history[None] = [other]
    assert len(sync(config, tesla)) == 2


# ---------- raw data, credits, non-Teslas ----------


def raw_of(config, meta):
    return storage.raw_path(config.invoice_path / meta["filename"])


def test_keeps_what_the_car_reported(config):
    tesla = Tesla(REPORT)
    path = raw_of(config, sync(config, tesla)[0])
    assert json.loads(path.read_text()) == {"charge_state": {
        "183 (cost)": 6412.35, "184 (currency)": "HUF", "185 (price per kWh)": 155,
        "190 (time)": WHEN.isoformat(),
    }}
    # Not rewritten with every sync, but there again if it is missing
    before = path.stat().st_mtime_ns
    sync(config, tesla)
    assert path.stat().st_mtime_ns == before
    path.unlink()
    sync(config, tesla)
    assert path.exists()
    # It goes when the invoice comes
    tesla.history[CAR] = [session(invoice=True)]
    sync(config, tesla)
    assert not path.exists() and len(list(config.invoice_path.glob("*.raw.json"))) == 1


def test_raw_data_leaves_out_home_and_copes_with_anything():
    from .helpers import _field

    state = _field(176, 2, b"home") + _field(187, 2, b"\xff\xfe") + _field(188, 2, "Győr".encode())
    state += _field(190, 2, b"\x80") + _field(199, 0, 7) + _field(200, 5, float("nan"))
    data = base64.b64encode(_field(3, 2, state)).decode()
    assert last_charge.raw({"cached_data": data}) == {"charge_state": {
        "187": "fffe", "188": "Győr", "190 (time)": "80", "199": 7, "200": "nan",
    }}
    for broken in (None, "", "!", 5):
        assert last_charge.raw({"cached_data": broken}) == {"charge_state": {}}


def test_subscriptions_keep_raw_data_too(config):
    tesla = Tesla()
    tesla.subscriptions[CAR] = {"data": [{
        "InvoiceId": "S1", "InvoiceDate": "2026-10-01T00:00:00", "InvoiceFileName": "x.pdf",
        "SubscriptionId": "secret", "InvoiceType": "INVOICE",
    }]}
    [meta] = sync(config, tesla)
    document = json.loads(raw_of(config, meta).read_text())["document"]
    assert (document["InvoiceId"], document["InvoiceType"], document["SubscriptionId"]) == ("S1", "INVOICE", "***")


@pytest.mark.parametrize("credit, text", [
    ({"distance": 150, "distanceUnit": "km"}, "150 km"), ({"distance": 93.5, "distanceUnit": "mi"}, "93.5 mi"),
    ({"distance": 0}, ""), (None, ""), ("odd", ""),
])
def test_credits(config, credit, text):
    [meta] = sync(config, Tesla(sessions=[session(invoice=True, credit=credit)]))
    assert meta["credit"] == text
    assert documents.note(meta) == (f"credit used: {text}" if text else "")


def test_annon_tesla_is_told_apart(config):
    tesla = Tesla()
    tesla.history[None] = [
        session("1", cost=0) | {"vin": None, "vehicleMakeType": "NON_TESLA"},
        session("2", cost=0) | {"vin": None, "vehicleMakeType": None, "operator": "IONITY"},
    ]
    assert {m["charge_session_id"]: m["non_tesla"] for m in sync(config, tesla)} == {"1": True, "2": False}
