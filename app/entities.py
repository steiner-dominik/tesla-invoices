"""Home Assistant sensors: cost and energy of this month, last sync, login.

Written straight to the Core API, so no MQTT broker is needed. Home Assistant
does not store such entities: after its restart they are missing until they
are written again, which is why they are refreshed regularly.
"""

import logging
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from app import documents, homeassistant
from app.accounts import DEFAULT_ID

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 600


def main_currency(costs: dict[str, float], preferred: str) -> str:
    """The preferred currency if it occurs, else the one carrying the largest
    share of the cost (by magnitude, so a currency holding only credit notes
    cannot win)."""
    if preferred and preferred in costs:
        return preferred
    return max(costs, key=lambda c: abs(costs[c]), default=preferred)


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _totals(metas: Iterable[dict]) -> tuple[dict[str, float], float, int]:
    """``(cost by currency, kWh, charging sessions)``; every charging session
    counts once, however many documents it has."""
    metas = list(metas)
    repeated = documents.repeated_filenames(metas)
    costs: dict[str, float] = {}
    energy, sessions = 0.0, 0
    for meta in metas:
        if meta.get("filename") in repeated:
            continue
        if cost := _number(meta.get("total_cost")):
            currency = meta.get("currency") or ""
            costs[currency] = costs.get(currency, 0.0) + cost
        if meta.get("type") == "charging":
            energy += _number(meta.get("energy_kwh"))
            sessions += 1
    return costs, energy, sessions


def main_currency_costs(metas: Iterable[dict]) -> dict[str, float]:
    """What to choose the main currency from. One charge abroad that only the
    car reported, say 5,000 HUF, must not outweigh all invoices in EUR and
    change the sensor's unit; it only counts if there is nothing else."""
    metas = list(metas)
    return _totals(m for m in metas if not m.get("without_invoice"))[0] or _totals(metas)[0]


def _last_charge(metas: Iterable[dict], unit: str) -> dict[str, Any] | None:
    """The newest charging session, with or without an invoice."""
    sessions = [
        (when, meta) for meta in metas
        if meta.get("type") == "charging" and not documents.is_internal(meta)
        and (when := documents.instant(meta.get("date")))
    ]
    if not sessions:
        return None
    _, meta = max(sessions, key=lambda s: s[0])
    attributes = {
        "friendly_name": "Tesla Invoices last charge cost",
        "icon": "mdi:ev-station",
        "date": meta["date"],
        "vehicle": meta.get("vehicle_name") or meta.get("vin") or "",
        "location": meta.get("site_name") or "",
        "energy_kwh": round(_number(meta.get("energy_kwh")), 2),
        "energy_estimated": bool(meta.get("energy_estimated")),
        "reported_by_car": meta.get("without_invoice") == documents.REPORTED_BY_CAR,
        "has_invoice": not meta.get("without_invoice"),
    }
    # No state class: every charge may be in another currency
    if currency := meta.get("currency") or unit:
        attributes |= {"device_class": "monetary", "unit_of_measurement": currency}
    return {"state": str(round(_number(meta.get("total_cost")), 2)), "attributes": attributes}


def _login_text(account: dict[str, Any]) -> str:
    if not account["connected"]:
        return "not connected"
    return "login expired" if account["needs_login"] else "connected"


def build(
    metas: list[dict], sync: dict[str, Any], accounts: list[dict[str, Any]], prefix: str, currency: str, now: datetime
) -> dict[str, dict[str, Any]]:
    """Entity id -> state and attributes, as the Core API takes them."""
    month = now.strftime("%Y-%m")
    costs, energy, sessions = _totals(m for m in metas if str(m.get("date") or "").startswith(month))
    # From all invoices: a unit that changed with the month's charging stops
    # would break the sensor's history and statistics.
    unit = main_currency(main_currency_costs(metas), currency)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
    connected = [a for a in accounts if a["connected"]]
    logged_in = bool(connected) and not any(a["needs_login"] for a in connected)
    cost_attributes: dict[str, Any] = {
        "friendly_name": "Tesla Invoices cost this month",
        "icon": "mdi:cash",
        "state_class": "total",
        "last_reset": month_start,
        # Never converted into each other
        "cost_by_currency": {c or "unknown": round(v, 2) for c, v in sorted(costs.items())},
    }
    if unit:
        cost_attributes |= {"device_class": "monetary", "unit_of_measurement": unit}
    last_charge = _last_charge(metas, unit)
    return {
        **({f"sensor.{prefix}_last_charge_cost": last_charge} if last_charge else {}),
        f"sensor.{prefix}_cost_this_month": {
            "state": str(round(costs.get(unit, 0.0), 2)), "attributes": cost_attributes,
        },
        f"sensor.{prefix}_energy_this_month": {
            "state": str(round(energy, 2)),
            "attributes": {
                "friendly_name": "Tesla Invoices energy this month",
                "device_class": "energy",
                "state_class": "total",
                "unit_of_measurement": "kWh",
                "last_reset": month_start,
                "charging_sessions": sessions,
            },
        },
        f"sensor.{prefix}_last_sync": {
            "state": sync.get("last_success") or "unknown",
            "attributes": {
                "friendly_name": "Tesla Invoices last sync",
                "device_class": "timestamp",
                "icon": "mdi:cloud-check",
                "result": sync.get("last_result") or "unknown",
                "failed_invoices": sync.get("failed_invoices") or 0,
                "failed_emails": sync.get("failed_emails") or 0,
            },
        },
        f"binary_sensor.{prefix}_login": {
            "state": "on" if logged_in else "off",
            "attributes": {
                "friendly_name": "Tesla Invoices login",
                "device_class": "connectivity",
                "accounts": {
                    a["name"] or ("main account" if a["id"] == DEFAULT_ID else a["id"]): _login_text(a)
                    for a in accounts
                },
            },
        },
    }


class Publisher:
    def __init__(self) -> None:
        self._failing = False

    def publish(self, entities: dict[str, dict[str, Any]]) -> None:
        for entity_id, entity in entities.items():
            error = homeassistant.set_state(entity_id, entity)
            if error:
                # Once, not every ten minutes while Home Assistant restarts
                if not self._failing:
                    logger.warning(f"Could not update the Home Assistant sensors: {error}")
                self._failing = True
                return
        self._failing = False
