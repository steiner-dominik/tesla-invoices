import base64
import json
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
