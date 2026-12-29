import base64
import json
import struct
from datetime import datetime
from pathlib import Path

from app.config import Config


def make_jwt(payload: dict) -> str:
    """Build an unsigned JWT with a base64url-encoded payload."""
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    # ensure_ascii=False keeps raw UTF-8 bytes so payloads can exercise the
    # base64url-specific alphabet ('-' and '_')
    body = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.signature"


def make_config(tmp_path: Path, **overrides) -> Config:
    defaults = dict(
        homeassistant=False,
        refresh_token_path=tmp_path / "refresh_token.txt",
        access_token_path=tmp_path / "access_token.txt",
        invoice_path=tmp_path / "invoices",
        enable_email_export=False,
        enable_subscription_invoice=True,
        polling_interval=15,
        env_refresh_token="",
        env_access_token="",
    )
    defaults.update(overrides)
    return Config(**defaults)


def make_pdf(*lines: str) -> bytes:
    """A minimal one-page PDF with real, extractable text."""
    text = " ".join(f"({line}) Tj T*" for line in lines)
    stream = f"BT /F1 12 Tf 50 750 Td 16 TL {text} ET".encode("cp1252")
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj%s\nendobj\n" % (number, body)
    xref = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"xref\n0 6\n0000000000 65535 f \n%strailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (
        xref,
        len(out),
    )


def _field(number: int, wire: int, value) -> bytes:
    """One protobuf field."""

    def varint(n: int) -> bytes:
        out = b""
        while n > 0x7F:
            out, n = out + bytes([n & 0x7F | 0x80]), n >> 7
        return out + bytes([n])

    body = {
        0: lambda: varint(value), 2: lambda: varint(len(value)) + value, 5: lambda: struct.pack("<f", value),
    }[wire]()
    return varint(number << 3 | wire) + body


def cached_data(
    cost: float, currency: str, when: datetime, price: float = 0, *, charging_since: datetime | None = None
) -> str:
    """A car's cached state as in Tesla's car list, with its last paid charge.
    ``charging_since``: it is at a fast charger, and the state is that old."""
    state = _field(114, 0, 75) + _field(183, 5, cost) + _field(184, 2, currency.encode())
    state += _field(185, 5, price) + _field(190, 2, _field(1, 0, int(when.timestamp())))
    if charging_since:
        state += _field(1, 2, _field(5, 2, b"")) + _field(110, 0, 1)
        state += _field(44, 2, _field(1, 0, int(charging_since.timestamp())))
    return base64.b64encode(_field(2, 2, b"other") + _field(3, 2, state) + _field(999, 0, 1)).decode()
