"""Charging sessions with several documents (home-assistant-apps#4): in
Portugal Tesla adds an internal document to the invoice of every session."""

import csv
import io
import json
import unicodedata

import pytest

import app.server as server
from app import documents, storage
from app.downloader import InvoiceDownloader
from app.emailer import EmailExporter
from app.privacy import redact_vin_in_filename

from .helpers import make_config, make_pdf
from .test_server import client  # noqa: F401  (fixture)

VIN = "5YJ3E1EA7KF000001"
# Wording and line breaks as in the documents of the issue
INVOICE_LINES = ("Fatura", "Número da fatura", "FT PPU000/1", "Data da fatura", "2026/12/13")
INTERNAL_LINES = ("Documento interno", "Número do documento", "interno", "Data do documento", "interno", "2026/12/13")
PDFS = {"c-int": make_pdf(*INTERNAL_LINES), "c-inv": make_pdf(*INVOICE_LINES)}


def _session(**overrides):
    return {
        "vin": VIN,
        "din": "secret-din",
        "chargeSessionId": "s1",
        "countryCode": "PT",
        "siteLocationName": "Fátima, Portugal",
        "unlatchDateTime": "2026-12-13T12:58:00+00:00",
        # The internal document comes first, as in the issue
        "invoices": [
            {"contentId": "c-int", "fileName": "4036P0000000001PT-PT.pdf", "invoiceType": "SOMETHING"},
            {"contentId": "c-inv", "fileName": "FTPPU0001.pdf", "invoiceType": "IMMEDIATE"},
        ],
        "fees": [
            {
                "feeType": "CHARGING",
                "payorUid": "secret-uid",
                "currencyCode": "EUR",
                "usageBase": 47.01,
                "totalDue": 9.87,
            }
        ],
        **overrides,
    }


class DummyClient:
    def __init__(self, sessions, pdfs=PDFS):
        self.sessions, self.pdfs = sessions, pdfs

    def get_vehicles(self):
        return {VIN: {"display_name": "Car"}}

    def get_charging_history(self, vin):
        return self.sessions

    def get_charging_invoice(self, content_id, vin):
        return self.pdfs[content_id]


def _sync(config, *sessions, pdfs=PDFS):
    InvoiceDownloader(config, DummyClient(list(sessions), pdfs)).download_invoices()
    return {("internal" if "4036P" in p.name else "invoice"): p for p in config.invoice_path.glob("*.pdf")}


@pytest.fixture
def config(tmp_path):
    return make_config(tmp_path, enable_subscription_invoice=False)


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (INTERNAL_LINES, "internal"),
        (INVOICE_LINES, "invoice"),
        # An invoice that mentions an internal document stays an invoice
        ((*INVOICE_LINES, "Documento interno n. 1"), "invoice"),
        (("Rechnung", "Rechnungsnummer"), "invoice"),
        ((), "invoice"),
    ],
)
def test_document_type_from_pdf(lines, expected):
    assert InvoiceDownloader.document_type_from_pdf(make_pdf(*lines)) == expected


def test_document_type_edge_cases():
    assert InvoiceDownloader.document_type_from_pdf(b"not a pdf") == "invoice"
    decomposed = unicodedata.normalize("NFD", "Número da fatura\nDocumento interno")
    assert documents.classify(decomposed) == "invoice"


def test_sync_stores_type_and_session_id(config):
    pdfs = _sync(config, _session())
    for kind, pdf in pdfs.items():
        meta = json.loads(pdf.with_suffix(".json").read_text())
        assert (meta["document_type"], meta["charge_session_id"]) == (kind, "s1")
    assert set(pdfs) == {"internal", "invoice"}


def test_sync_completes_sidecars_from_older_versions(config):
    sidecar = _sync(config, _session())["internal"].with_suffix(".json")
    storage.update_json(sidecar, {"email_sent": 1}, remove=("document_type", "charge_session_id"))

    _sync(config, _session(), pdfs={})  # the stored PDFs are used, nothing is downloaded

    meta = json.loads(sidecar.read_text())
    assert (meta["document_type"], meta["charge_session_id"], meta["email_sent"]) == ("internal", "s1", 1)


def test_internal_documents_tesla_no_longer_lists(client, config):  # noqa: F811
    """home-assistant-apps#4: saved by 2026.12.0, then only the invoice was
    still in Tesla's answer, so only that one was brought up to date."""
    config.invoice_path = server.config.invoice_path
    pdfs = _sync(config, _session())
    for pdf in pdfs.values():
        storage.update_json(
            pdf.with_suffix(".json"),
            {"meta_version": 3, "email_skipped": 1},
            remove=("document_type", "charge_session_id", "charging_cost", "charging_minutes"),
        )
    storage.raw_path(pdfs["internal"]).unlink()
    session = _session()
    del session["invoices"][0]

    _sync(config, session, pdfs={})

    meta = json.loads(pdfs["internal"].with_suffix(".json").read_text())
    assert (meta["document_type"], meta["meta_version"]) == ("internal", 3)
    assert "charge_session_id" not in meta
    result = client.get("/api/analytics").json()
    assert result["summary"]["cost_by_currency"] == {"EUR": 9.87}
    assert result["summary"]["total_kwh"] == 47.01
    assert (result["summary"]["invoice_count"], result["summary"]["email_skipped_count"]) == (1, 1)


def test_stored_documents_are_labelled_even_if_tesla_is_down(config):
    sidecar = _sync(config, _session())["internal"].with_suffix(".json")
    storage.update_json(sidecar, {}, remove=("document_type",))

    class Down(DummyClient):
        def get_vehicles(self):
            raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        InvoiceDownloader(config, Down([])).download_invoices()
    assert json.loads(sidecar.read_text())["document_type"] == "internal"


def test_raw_data_is_saved_without_private_ids(config):
    session = _session()
    raw_file = storage.raw_path(_sync(config, session)["internal"])
    raw = json.loads(raw_file.read_text())

    assert raw["document"] == session["invoices"][0]
    assert raw["session"]["invoices"] == session["invoices"]
    assert raw["session"]["vin"] == raw["session"]["din"] == raw["session"]["fees"][0]["payorUid"] == "***"
    assert VIN not in raw_file.read_text() and "secret" not in raw_file.read_text()
    assert session["vin"] == VIN  # masking works on a copy

    before = raw_file.stat().st_mtime_ns
    _sync(config, session)
    assert raw_file.stat().st_mtime_ns == before  # unchanged data is not rewritten


def test_failing_raw_write_does_not_cost_the_invoice(config, monkeypatch):
    write = storage.write_json_atomic

    def failing(path, data):
        if path.name.endswith(storage.RAW_SUFFIX):
            raise OSError("disk full")
        write(path, data)

    monkeypatch.setattr(storage, "write_json_atomic", failing)
    assert set(_sync(config, _session())) == {"internal", "invoice"}


def _rows(client):  # noqa: F811
    text = client.get("/api/export.csv").text
    return {row["document_type"]: row for row in csv.DictReader(io.StringIO(text))}


def test_session_is_counted_once_with_its_invoice(client, config):  # noqa: F811
    config.invoice_path = server.config.invoice_path
    _sync(config, _session(), _session(chargeSessionId="s2", unlatchDateTime="2026-12-14T12:00:00+00:00"))

    result = client.get("/api/analytics").json()
    assert result["summary"]["cost_by_currency"] == {"EUR": 19.74}  # two sessions, four documents
    assert result["summary"]["total_kwh"] == 94.02
    assert result["summary"]["invoice_count"] == 2
    assert len(result["data"]) == 4  # raw files are no sidecars
    assert all(d.get("counted_elsewhere", False) == (d["document_type"] == "internal") for d in result["data"])

    rows = _rows(client)
    assert (rows["invoice"]["energy_kwh"], rows["invoice"]["total_cost"]) == ("47.01", "9.87")
    assert (rows["internal"]["energy_kwh"], rows["internal"]["total_cost"]) == ("", "")


def _meta(name, **overrides):
    return {
        "type": "charging",
        "filename": name,
        "date": "2026-12-13T12:58:00+00:00",
        "vin": VIN,
        "total_cost": 9.87,
        **overrides,
    }


def test_repeated_filenames():
    repeated = documents.repeated_filenames
    # Unrecognized language: still counted once
    assert repeated([_meta("b", charge_session_id="1"), _meta("a", charge_session_id="1")]) == {"b"}
    # Saved before the session id was stored
    assert repeated([_meta("a"), _meta("b")]) == {"b"}
    assert repeated([_meta("a"), _meta("b", date="2026-12-13T14:00:00+00:00")]) == set()
    # Different sessions, even with equal figures
    assert repeated([_meta("a", charge_session_id="1"), _meta("b", charge_session_id="2")]) == set()
    # Only one of them has the session id, in either order; the time zone may
    # have changed in between, and minutes were once stored as energy
    assert repeated([_meta("a"), _meta("b", charge_session_id="1")]) == {"b"}
    assert repeated([_meta("a", document_type="internal"), _meta("b", charge_session_id="1")]) == {"a"}
    assert repeated(
        [
            _meta("a", charge_session_id="1", energy_kwh=0),
            _meta("b", date="2026-12-13T13:58:00+01:00", energy_kwh=28),
        ]
    ) == {"b"}
    assert repeated([_meta("a", total_cost=1), _meta("b", charge_session_id="1")]) == set()
    # An internal document alone still counts; subscriptions are never sessions
    assert repeated([_meta("a", document_type="internal")]) == set()
    assert repeated([_meta("a", type="subscription"), _meta("b", type="subscription")]) == set()


def test_internal_documents_are_not_emailed_automatically(client, config):  # noqa: F811
    config.invoice_path = server.config.invoice_path
    pdfs = _sync(config, _session())
    exporter = EmailExporter(config)
    assert exporter._pending_invoices() == [pdfs["invoice"]]

    # Marked as skipped by an older version: not part of the backlog either
    for pdf in pdfs.values():
        storage.update_json(pdf.with_suffix(".json"), {"email_skipped": 1})
    assert exporter._skipped_invoices() == [pdfs["invoice"]]
    assert client.get("/api/analytics").json()["summary"]["email_skipped_count"] == 1


def test_combined_email_counts_a_session_once(config):
    pdfs = _sync(config, _session(), pdfs=dict.fromkeys(PDFS, make_pdf("Unknown wording")))
    body = EmailExporter(config)._combined_body(sorted(pdfs.values()), 1, 1)
    assert "Total: 9.87 EUR" in body


def test_rescan_labels_stored_charging_pdfs(client, config):  # noqa: F811
    config.invoice_path = server.config.invoice_path
    pdfs = _sync(config, _session())
    for pdf in pdfs.values():
        storage.update_json(pdf.with_suffix(".json"), {}, remove=("document_type",))

    assert client.post("/api/files/rescan").json() == {"status": "ok", "updated": 2}
    assert client.post("/api/files/rescan").json()["updated"] == 0
    meta = json.loads(pdfs["internal"].with_suffix(".json").read_text())
    assert (meta["document_type"], meta["total_cost"]) == ("internal", 9.87)


def test_raw_files_in_the_file_browser(client, config):  # noqa: F811
    config.invoice_path = server.config.invoice_path
    pdf = _sync(config, _session())["internal"]
    raw = storage.raw_path(pdf)

    entry = next(f for f in client.get("/api/files").json()["files"] if f["name"] == raw.name)
    assert entry["type"] == "raw" and entry["date"].startswith("2026-12-13")

    disposition = client.get(f"/api/download/{raw.name}").headers["content-disposition"]
    assert VIN not in disposition and "4036P0000000001PT-PT.raw.json" in disposition

    assert client.delete(f"/api/files/{pdf.name}").status_code == 200
    assert not raw.exists()


def test_redact_vin_in_filename():
    # The document number is 17 characters long too, and must survive
    assert (
        redact_vin_in_filename(f"tesla_charging_invoice_{VIN}_2026-12-13_PT_4036P0000000001PT-PT.raw.json")
        == "tesla_charging_invoice_0001_2026-12-13_PT_4036P0000000001PT-PT.raw.json"
    )
    ionity = "tesla_charging_invoice_IONITY_2026-12-13_PT_1.raw.json"
    assert redact_vin_in_filename(ionity) == ionity
