import base64
import hashlib

import pytest
from fastapi.testclient import TestClient

import app.server as server
from app import access

from .test_server import client  # noqa: F401  (fixture)

HEADERS = {"X-Requested-With": "x"}


@pytest.mark.parametrize(
    "host", ["192.168.1.5:9000", "[fd00::1]:9000", "[::1]", "localhost:9000", "nas", "tesla.local", "pi.fritz.box."]
)
def test_local_names_and_addresses_are_allowed(host):
    assert access.is_allowed_host(host, ())


@pytest.mark.parametrize(
    "host", ["attacker.example", "192.168.1.5.attacker.example", "local.attacker.example:9000", ""]
)
def test_foreign_domains_are_refused(host):
    assert not access.is_allowed_host(host, ())


def test_configured_domains_are_allowed():
    assert access.is_allowed_host("invoices.example.org", ("invoices.example.org",))
    assert access.is_allowed_host("a.example.org:443", ("*.example.org",))
    assert not access.is_allowed_host("badexample.org", ("*.example.org",))
    assert access.is_allowed_host("anything.example", ("*",))


def test_dns_rebinding_is_refused(client, monkeypatch):  # noqa: F811
    evil = {"Host": "attacker.example", "Origin": "http://attacker.example"}
    response = client.get("/api/analytics", headers=evil)
    assert response.status_code == 403
    assert "ALLOWED_HOSTS=attacker.example" in response.json()["detail"]
    assert client.delete("/api/files/x.pdf", headers=evil).status_code == 403
    # The container healthcheck and external monitoring stay unaffected
    assert client.get("/health", headers=evil).status_code == 200
    # A login protects by itself: the browser has none for the foreign domain
    monkeypatch.setattr(server.config, "basic_auth_user", "admin")
    monkeypatch.setattr(server.config, "basic_auth_pass", "secret")
    assert client.get("/api/analytics", headers=evil).status_code == 401


def test_home_assistant_only_accepts_ingress(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server.config, "homeassistant", True)

    def status(peer, path="/api/analytics"):
        return TestClient(server.app, headers=HEADERS, client=(peer, 1234)).get(path).status_code

    assert status("172.30.32.2") == 200
    assert status("::ffff:172.30.32.2") == 200
    assert status("127.0.0.1", "/health") == 200  # the image's own healthcheck
    assert status("172.30.33.7") == 403  # another app
    assert status("172.30.33.7", "/health") == 403


def test_wrong_passwords_lock_an_address_for_a_while(client, monkeypatch):  # noqa: F811
    now = [1000.0]
    monkeypatch.setattr(access.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(server, "login_throttle", access.LoginThrottle())
    monkeypatch.setattr(server.config, "basic_auth_user", "admin")
    monkeypatch.setattr(server.config, "basic_auth_pass", "secret")

    # A browser's first request carries no login and is not a guess
    for _ in range(20):
        assert client.get("/api/analytics").status_code == 401
    for _ in range(access.LoginThrottle.MAX_FAILURES):
        assert client.get("/api/analytics", auth=("admin", "guess")).status_code == 401
    assert client.get("/api/analytics", auth=("admin", "secret")).status_code == 429
    now[0] += access.LoginThrottle.LOCK_SECONDS
    assert client.get("/api/analytics", auth=("admin", "secret")).status_code == 200


def test_security_headers_on_every_response(client):  # noqa: F811
    (server.config.invoice_path / "a.pdf").write_bytes(b"%PDF")
    page = client.get("/")
    policy = page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "SAMEORIGIN"  # not DENY: ingress is a frame
    inline = page.text.split("<script>")[1].split("</script>")[0]
    digest = base64.b64encode(hashlib.sha256(inline.encode()).digest()).decode()
    assert policy.count("'sha256-") == 1 and f"'sha256-{digest}'" in policy and "unsafe-inline" not in policy
    # Nothing the policy would block
    assert " style=" not in page.text and " onclick=" not in page.text
    pdf = client.get("/api/download/a.pdf?inline=true")
    assert pdf.headers["content-security-policy"] == "frame-ancestors 'self'"
    assert client.get("/api/download/missing.pdf").headers["x-content-type-options"] == "nosniff"


def test_api_description_is_not_published(client):  # noqa: F811
    assert client.get("/docs").status_code == client.get("/openapi.json").status_code == 404
