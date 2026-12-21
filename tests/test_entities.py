from datetime import datetime, timedelta, timezone

import pytest

from app import entities, homeassistant
from app.config import Config, ConfigurationError

from .helpers import make_config

NOW = datetime(2026, 12, 21, 22, 0, tzinfo=timezone(timedelta(hours=1)))
SYNC = {"last_success": "2026-12-21T21:00:00+01:00", "last_result": "ok", "failed_invoices": 0, "failed_emails": 0}


def account(name="", connected=True, needs_login=False):
    return {"id": name or "default", "name": name, "connected": connected, "needs_login": needs_login}


def charging(name, date, cost, currency="EUR", kwh=10, **extra):
    return {
        "type": "charging", "filename": name, "date": date, "total_cost": cost, "currency": currency,
        "energy_kwh": kwh, "charge_session_id": name, **extra,
    }


def build(metas, accounts=None, currency="", now=NOW):
    return entities.build(metas, SYNC, accounts or [account()], "tesla_invoices", currency, now)


def test_only_this_month_counts_and_every_session_once():
    # Portugal: an invoice and an internal document for the same session
    invoice = charging("a.pdf", "2026-12-01T00:10:00+01:00", 5.5, kwh=11)
    internal = {**invoice, "filename": "b.pdf", "document_type": "internal"}
    subscription = {"type": "subscription", "filename": "s.pdf", "date": "2026-12-05T00:00:00", "total_cost": 9.99,
                    "currency": "EUR"}
    old = charging("o.pdf", "2026-11-30T23:50:00+01:00", 100, kwh=200)
    result = build([invoice, internal, subscription, old])

    cost = result["sensor.tesla_invoices_cost_this_month"]
    assert cost["state"] == "15.49"
    assert cost["attributes"]["unit_of_measurement"] == "EUR"
    assert cost["attributes"]["last_reset"] == "2026-12-01T00:00:00+01:00"
    energy = result["sensor.tesla_invoices_energy_this_month"]
    assert (energy["state"], energy["attributes"]["charging_sessions"]) == ("11.0", 1)
    assert result["sensor.tesla_invoices_last_sync"]["state"] == SYNC["last_success"]


def test_the_unit_does_not_change_with_a_month_abroad():
    home = charging("h.pdf", "2026-10-01T10:00:00+02:00", 500)
    metas = [home, charging("c.pdf", "2026-12-02T10:00:00+01:00", 40, "CHF")]
    cost = build(metas)["sensor.tesla_invoices_cost_this_month"]
    assert (cost["state"], cost["attributes"]["unit_of_measurement"]) == ("0.0", "EUR")
    assert cost["attributes"]["cost_by_currency"] == {"CHF": 40}
    assert build(metas, currency="CHF")["sensor.tesla_invoices_cost_this_month"]["state"] == "40.0"


def test_a_new_month_starts_at_zero():
    metas = [charging("a.pdf", "2026-12-01T10:00:00+01:00", 5)]
    january = NOW.replace(year=2027, month=1, day=1)
    assert build(metas, now=january)["sensor.tesla_invoices_cost_this_month"]["state"] == "0.0"


def test_a_fresh_install_has_no_unit_yet():
    attributes = build([])["sensor.tesla_invoices_cost_this_month"]["attributes"]
    assert "unit_of_measurement" not in attributes and "device_class" not in attributes


@pytest.mark.parametrize(
    "accounts, state",
    [
        ([account()], "on"),
        ([account(connected=False)], "off"),
        ([account(), account("Ana", needs_login=True)], "off"),
        ([account(connected=False), account("Ana")], "on"),  # an unused main account is no problem
    ],
)
def test_login_state(accounts, state):
    assert build([], accounts)["binary_sensor.tesla_invoices_login"]["state"] == state


def test_an_unreachable_home_assistant_is_logged_once(monkeypatch, caplog):
    monkeypatch.setattr(homeassistant, "set_state", lambda *_: "connection refused")
    publisher = entities.Publisher()
    for _ in range(3):
        publisher.publish(build([]))
    assert len(caplog.records) == 1
    monkeypatch.setattr(homeassistant, "set_state", lambda *_: "")
    publisher.publish(build([]))
    monkeypatch.setattr(homeassistant, "set_state", lambda *_: "again")
    publisher.publish(build([]))
    assert len(caplog.records) == 2


def test_options(tmp_path):
    options = tmp_path / "options.json"
    options.write_text("{}")  # an existing installation that never saved the new options
    config = Config.from_ha(options)
    assert config.publish_entities and config.entity_prefix == "tesla_invoices"
    with pytest.raises(ConfigurationError, match="entity_prefix"):
        make_config(tmp_path, entity_prefix="Tesla.Invoices")
