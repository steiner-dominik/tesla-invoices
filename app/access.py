"""Who may talk to the web UI, and what browsers may do with its pages."""

import base64
import hashlib
import ipaddress
import time
from html.parser import HTMLParser

# Home Assistant's ingress proxy and watchdog; everything else on the internal
# network is another app, which has no business here (ingress requirement:
# https://developers.home-assistant.io/docs/apps/presentation#ingress).
_SUPERVISOR = ipaddress.ip_address("172.30.32.2")

# Names only a local resolver answers for. An attacker cannot point a domain
# they own at this app under one of them.
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".home", ".internal", ".home.arpa", ".fritz.box")


def is_home_assistant_peer(host: str | None) -> bool:
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback or address == _SUPERVISOR


def host_name(header: str) -> str:
    """The Host header without its port."""
    header = header.strip().lower()
    if header.startswith("["):  # [::1]:9000
        return header[1:].partition("]")[0]
    return header.partition(":")[0].rstrip(".")


def is_allowed_host(header: str, allowed: tuple[str, ...]) -> bool:
    """Stops DNS rebinding: a website can point its own domain at this
    machine's local address, and the browser then treats its page as this
    app — custom headers, reading answers and all. Such a request still
    carries the attacker's domain as Host."""
    if "*" in allowed:
        return True
    name = host_name(header)
    if not name:
        return False
    if name in allowed or any(a.startswith("*.") and name.endswith(a[1:]) for a in allowed):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith(_LOCAL_SUFFIXES)


class LoginThrottle:
    """Slows down guessing the Basic Auth password, per client address."""

    MAX_FAILURES = 10
    LOCK_SECONDS = 60
    _MAX_CLIENTS = 1000

    def __init__(self) -> None:
        self._failures: dict[str, tuple[int, float]] = {}

    def is_locked(self, client: str) -> bool:
        count, last = self._failures.get(client, (0, 0.0))
        if count and time.monotonic() - last >= self.LOCK_SECONDS:
            del self._failures[client]
            return False
        return count >= self.MAX_FAILURES

    def failed(self, client: str) -> int:
        if client not in self._failures and len(self._failures) >= self._MAX_CLIENTS:
            del self._failures[next(iter(self._failures))]
        count = self._failures.get(client, (0, 0.0))[0] + 1
        self._failures[client] = (count, time.monotonic())
        return count

    def succeeded(self, client: str) -> None:
        self._failures.pop(client, None)


class _InlineScripts(HTMLParser):
    """Collects the scripts written into a page; the policy names their hash."""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self._inside = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and "src" not in dict(attrs):
            self._inside = True
            self.scripts.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._inside = False

    def handle_data(self, data: str) -> None:
        if self._inside:
            self.scripts[-1] += data


def security_headers(index_html: str) -> dict[str, str]:
    """For every response. SAMEORIGIN rather than DENY: Home Assistant shows
    the dashboard in a frame of its own origin, and so does the dashboard with
    its PDFs."""
    page = _InlineScripts()
    page.feed(index_html)
    scripts = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(code.encode()).digest()).decode() + "'" for code in page.scripts
    )
    return {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            f"default-src 'self'; script-src 'self' {scripts}; img-src 'self' data:; object-src 'none'; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
        ),
    }


# The browser's own PDF viewer runs inside the PDF's document; the full policy
# would apply to it and can leave the page blank.
PDF_CONTENT_SECURITY_POLICY = "frame-ancestors 'self'"
