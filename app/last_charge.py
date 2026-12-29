"""What the car itself reports about its last paid charge.

If someone else pays, e.g. a company through Tesla's fleet billing, neither
the session nor its invoice shows up in the driver's account. The car still
knows what it cost and shows it on its charging screen. Tesla passes that on
in the car list, which every sync asks for anyway: "cached_data" is the car's
last known state (a protobuf message, vehicle-command's VehicleData), also
while the car sleeps.

Tesla documents none of this, and only the latest charge is in there. Field
numbers: opencartools/vehicle-command#1, compared with a car's screen in
December 2026.
"""

import base64
import binascii
import math
import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app import documents

# VehicleData
_CHARGE_STATE = 3
# ChargeState
_CHARGING_STATE, _STATE_TIME, _FAST_CHARGER = 1, 44, 110
_COST, _CURRENCY, _PRICE, _TIME = 183, 184, 185, 190
_STARTING, _CHARGING = 4, 5  # ChargingState
_NAMES = {_COST: "cost", _CURRENCY: "currency", _PRICE: "price per kWh", _TIME: "time"}
# Up to here, Tesla's own vehicle-command documents the fields of ChargeState.
# Among those are the coordinates of home and work.
_LAST_DOCUMENTED = 178

_VARINT, _FIXED64, _BYTES, _FIXED32 = 0, 1, 2, 5
_MAX_LENGTH = 1_000_000  # of the text; it had 4,568 characters

# Whether the car notes the start or the end is unknown, and its clock is not
# Tesla's: this much is allowed around a session
_CLOCK_MARGIN = timedelta(minutes=5)
# The same amount this close to a session is the same charge
_SAME_COST_WITHIN = timedelta(hours=24)
# Two reports of the car with the same amount, but another time
_SAME_REPORT_WITHIN = timedelta(hours=2)
_JUST_NOW = timedelta(minutes=10)


@dataclass(frozen=True)
class LastCharge:
    time: datetime  # UTC
    cost: float
    currency: str
    price_per_kwh: float  # 0 if the car names none

    @property
    def energy_kwh(self) -> float:
        """An estimate, the car does not name it: too high if the cost holds
        idle fees. 0 if there is nothing to estimate it from."""
        return round(self.cost / self.price_per_kwh, 3) if self.price_per_kwh and self.cost else 0


def _varint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while shift < 70:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, at
        shift += 7
    raise ValueError("varint too long")


def _fields(data: bytes) -> Iterator[tuple[int, int, Any]]:
    """(number, wire type, value) of every field of a protobuf message."""
    at = 0
    while at < len(data):
        tag, at = _varint(data, at)
        number, wire = tag >> 3, tag & 7
        if wire == _VARINT:
            value, at = _varint(data, at)
        else:
            if wire == _BYTES:
                length, at = _varint(data, at)
            elif wire in (_FIXED32, _FIXED64):
                length = 4 if wire == _FIXED32 else 8
            else:
                raise ValueError(f"unknown wire type {wire}")
            value = data[at:at + length]
            at += length
            if at > len(data):
                raise ValueError("cut off")
        yield number, wire, value


def _message(data: bytes) -> dict[tuple[int, int], Any]:
    # By number and wire type: a field that changed its type is not there
    return {(number, wire): value for number, wire, value in _fields(data)}


def _float(state: dict, number: int) -> float | None:
    raw = state.get((number, _FIXED32))
    if raw is None:
        return None
    value = struct.unpack("<f", raw)[0]
    return value if math.isfinite(value) and value >= 0 else None


def _time(state: dict, number: int) -> datetime | None:
    raw = state.get((number, _BYTES))
    seconds = _message(raw).get((1, _VARINT)) if raw else None
    return datetime.fromtimestamp(seconds, UTC) if seconds else None


def read(vehicle: Any, now: datetime | None = None) -> LastCharge | None:
    """The last paid charge in a car's entry of the car list. None if there is
    none, or nothing that makes sense: the data is undocumented and may change
    at any time, which must never stop a sync."""
    text = vehicle.get("cached_data") if isinstance(vehicle, dict) else None
    if not isinstance(text, str) or not text or len(text) > _MAX_LENGTH:
        return None
    try:
        padded = text + "=" * (-len(text) % 4)
        data = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True)
        state = _message(_message(data).get((_CHARGE_STATE, _BYTES), b""))
        cost, price = _float(state, _COST), _float(state, _PRICE)
        currency = state.get((_CURRENCY, _BYTES), b"").decode("ascii")
        time, state_time = _time(state, _TIME), _time(state, _STATE_TIME)
        charging = any(n in (_STARTING, _CHARGING) for n, _, _ in _fields(state.get((_CHARGING_STATE, _BYTES), b"")))
    except (binascii.Error, ValueError, IndexError, OverflowError, OSError):
        return None
    if cost is None or time is None or not re.fullmatch(r"[A-Z]{3}", currency):
        return None
    if not datetime(2012, 1, 1, tzinfo=UTC) < time < (now or datetime.now(UTC)) + timedelta(days=1):
        return None
    if charging and state.get((_FAST_CHARGER, _VARINT)) and state_time and state_time - time < _JUST_NOW:
        # Possibly the charge that is still going on. The next sync gets it.
        return None
    # 32-bit floats: 6412.35 arrives as 6412.35009765625
    return LastCharge(time, round(cost, 2), currency, round(price or 0, 4))


def _undocumented(vehicle: dict) -> list[tuple[int, int, Any]]:
    try:
        data = base64.b64decode(str(vehicle.get("cached_data") or "") + "==")
        state = _message(data).get((_CHARGE_STATE, _BYTES), b"")
        return [field for field in _fields(state) if field[0] > _LAST_DOCUMENTED]
    except (binascii.Error, ValueError, IndexError):
        return []


def undocumented_fields(vehicle: dict) -> list[str]:
    """For bug reports: which fields the charge state has beyond the documented
    ones, and their wire types, but not what is in them."""
    names = {_VARINT: "number", _FIXED32: "float", _FIXED64: "double", _BYTES: "bytes"}
    return [f"{number} {names[wire]}" for number, wire, _ in _undocumented(vehicle)]


def raw(vehicle: dict) -> dict[str, Any]:
    """What the car reported, to be kept next to the entry made from it: the
    undocumented fields of the charge state by number, as far as they are known
    with a name. A later version may learn to read more of them."""

    def value(number: int, wire: int, content: Any) -> Any:
        if wire == _VARINT:
            return content
        if wire in (_FIXED32, _FIXED64):
            result = struct.unpack("<f" if wire == _FIXED32 else "<d", content)[0]
            # A 32-bit float is only good for seven digits
            return float(f"{result:.{7 if wire == _FIXED32 else 15}g}") if math.isfinite(result) else str(result)
        if number == _TIME and (time := _time({(number, wire): content}, number)):
            return time.isoformat()
        text = content.decode("utf-8", "replace")
        return text if text.isprintable() and "\ufffd" not in text else content.hex()

    fields = {}
    for number, wire, content in _undocumented(vehicle):
        name = f"{number} ({_NAMES[number]})" if number in _NAMES else str(number)
        try:
            fields[name] = value(number, wire, content)
        except (ValueError, IndexError, OverflowError, OSError):
            fields[name] = content.hex()
    return {"charge_state": fields}


def _same_cost(charge: LastCharge, meta: dict) -> bool:
    try:
        cost = float(meta.get("total_cost") or 0)
    except (TypeError, ValueError):
        return False
    return (
        charge.cost > 0
        and charge.currency == meta.get("currency")
        and math.isclose(charge.cost, cost, rel_tol=1e-6, abs_tol=0.011)
    )


def is_same(charge: LastCharge, meta: dict) -> bool:
    """Whether ``meta``, the metadata of a stored charging session of the same
    car, is about this charge."""
    end = documents.instant(meta.get("date"))
    if not end:
        return False
    if meta.get("without_invoice") == documents.REPORTED_BY_CAR:
        distance = abs(charge.time - end)
        return distance <= _CLOCK_MARGIN or (distance <= _SAME_REPORT_WITHIN and _same_cost(charge, meta))
    start = documents.instant(meta.get("charge_start")) or end
    if start - _CLOCK_MARGIN <= charge.time <= end + _CLOCK_MARGIN:
        return True
    near = start - _SAME_COST_WITHIN <= charge.time <= end + _SAME_COST_WITHIN
    return near and _same_cost(charge, meta)


def from_metadata(meta: dict) -> LastCharge | None:
    """The report a sidecar was made from."""
    time = documents.instant(meta.get("date"))
    if not time or meta.get("without_invoice") != documents.REPORTED_BY_CAR:
        return None
    return LastCharge(time, meta.get("total_cost") or 0, meta.get("currency") or "", meta.get("price_per_kwh") or 0)
