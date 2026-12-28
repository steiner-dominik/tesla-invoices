import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

HA_OPTIONS_PATH = Path("/data/options.json")

# The example values earlier versions shipped as defaults. Left untouched they
# mean "not set up", not a mail server to try.
_EXAMPLE_MAIL_SERVERS = {"mailserver.example.com", "mail.example.com"}

EMAIL_SECURITY_MODES = ("auto", "starttls", "tls", "none")


# Minutes. Invoices appear hours after charging and Tesla's gateway dislikes
# frequent requests, so checking more often gains nothing.
DEFAULT_POLLING_INTERVAL = 60


class ConfigurationError(Exception):
    pass


def _to_int(value: object, name: str) -> int:
    """Convert an option to int, raising ConfigurationError (not a raw
    ValueError traceback) on garbage like POLLING_INTERVAL=abc."""
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        raise ConfigurationError(f"{name} must be a number, got {value!r}") from None


def _to_bool(value: object, name: str, default: bool) -> bool:
    """A misspelled switch must not silently mean "off"."""
    if isinstance(value, bool):
        return value
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return default
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    raise ConfigurationError(f"{name} must be true or false, got {value!r}")


def _email_switch(enabled: bool, server: str) -> tuple[bool, str]:
    """``(enable_email_export, email_server)`` with the shipped example values
    treated as not configured. Only a warning: the downloads of an existing
    installation must not stop because of them."""
    if server.strip().lower() not in _EXAMPLE_MAIL_SERVERS:
        return enabled, server.strip()
    if enabled:
        logger.warning(
            f"The email export is enabled, but the mail server is still the example value {server!r} — "
            "no emails are sent until it is set"
        )
    return False, ""


def _normalize_language(value: str) -> str:
    """Bare language code: "de-AT", "de_DE" and "DE" all mean "de"."""
    return (value or "").strip().replace("_", "-").split("-")[0].lower()[:2]


@dataclass
class Config:
    homeassistant: bool
    refresh_token_path: Path
    access_token_path: Path
    invoice_path: Path
    enable_email_export: bool
    enable_subscription_invoice: bool
    polling_interval: int

    env_refresh_token: str
    env_access_token: str

    # Both invoice types can be switched off individually — or both at once,
    # which turns every sync into a pure connection check (the dashboard
    # shows a banner then). Deliberately not a config error: users may want
    # to pause downloads without disconnecting their account.
    enable_charging_invoice: bool = True
    # Preferred display currency in the dashboard; empty = auto-detect from
    # the invoices themselves. Costs are never converted between currencies.
    default_currency: str = ""
    # Default dashboard language ("en"/"de"). In HA mode main() fills the
    # LANGUAGE env var from the Core API; standalone sets it directly. Empty
    # means: let the browser decide. The dashboard's own language toggle
    # always wins (stored per browser).
    language: str = ""
    email_from: str = ""
    email_to: str = ""
    email_server: str = ""
    email_server_port: int = 587
    email_user: str = ""
    email_pass: str = ""
    # auto: TLS on port 465, STARTTLS on every other port. "none" is for a
    # relay in the local network that offers no encryption.
    email_security: str = "auto"
    # Where to report that syncing stopped working (standalone; the HA app
    # uses a Home Assistant notification). Empty: nowhere. Not the invoice
    # recipient by default, which may well be an accounting department.
    alert_email_to: str = ""

    # Home Assistant sensors (HA app only)
    publish_entities: bool = False
    entity_prefix: str = "tesla_invoices"

    # Host names the web UI may be opened under besides IP addresses and
    # local names; "*" allows all. See access.py.
    allowed_hosts: tuple[str, ...] = ()

    # Shows the checks of diagnostics.py on the Maintenance tab and logs more
    debug_mode: bool = False

    # Optional login for the standalone web UI (BASIC_AUTH_USER/_PASS).
    # The HA app never sets these: ingress already authenticates.
    basic_auth_user: str = ""
    basic_auth_pass: str = ""

    def __post_init__(self) -> None:
        if self.polling_interval < 1:
            raise ConfigurationError(f"polling_interval must be >= 1 minute, got {self.polling_interval}")
        if self.enable_email_export and not (self.email_server and self.email_from and self.email_to):
            raise ConfigurationError(
                "enable_email_export is set, but email settings (from/to/mailserver) are incomplete"
            )
        if self.email_security not in EMAIL_SECURITY_MODES:
            raise ConfigurationError(
                f"The email security must be one of {', '.join(EMAIL_SECURITY_MODES)}, got {self.email_security!r}"
            )
        if not re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", self.entity_prefix):
            raise ConfigurationError(
                f"entity_prefix may only contain a-z, 0-9 and single underscores, got {self.entity_prefix!r}"
            )
        if bool(self.basic_auth_user) != bool(self.basic_auth_pass):
            raise ConfigurationError("BASIC_AUTH_USER and BASIC_AUTH_PASS must be set together")

    @classmethod
    def from_ha(cls, options_path: Path = HA_OPTIONS_PATH) -> Config:
        try:
            with options_path.open() as f:
                options = json.load(f)
        except OSError as e:
            raise ConfigurationError(f"Could not read HA options file {options_path}: {e}") from e
        except json.JSONDecodeError as e:
            raise ConfigurationError(f"HA options file {options_path} is not valid JSON: {e}") from e

        email_opts = options.get("email") or {}
        enable_email_export, email_server = _email_switch(
            _to_bool(options.get("enable_email_export"), "enable_email_export", False),
            email_opts.get("mailserver") or "",
        )

        return cls(
            homeassistant=True,
            refresh_token_path=Path("/data/refresh_token.txt"),
            access_token_path=Path("/data/access_token.txt"),
            invoice_path=Path("/data/invoices/"),
            enable_email_export=enable_email_export,
            enable_charging_invoice=_to_bool(
                options.get("enable_charging_invoice"), "enable_charging_invoice", True
            ),
            enable_subscription_invoice=_to_bool(
                options.get("enable_subscription_invoice"), "enable_subscription_invoice", True
            ),
            polling_interval=_to_int(options.get("polling_interval") or DEFAULT_POLLING_INTERVAL, "polling_interval"),
            default_currency=(options.get("default_currency") or "").strip().upper(),
            language=_normalize_language(os.environ.get("LANGUAGE", "")),
            env_refresh_token=options.get("refresh_token", ""),
            publish_entities=_to_bool(options.get("publish_entities"), "publish_entities", True),
            entity_prefix=options.get("entity_prefix") or "tesla_invoices",
            debug_mode=_to_bool(options.get("debug_mode"), "debug_mode", False),
            # The HA app intentionally has no access_token option: the refresh
            # token is all that's needed (access tokens are obtained/rotated
            # automatically and persisted in /data). Only the standalone
            # deployment supports supplying one via ACCESS_TOKEN.
            env_access_token="",
            email_from=email_opts.get("from") or "",
            email_to=email_opts.get("to") or "",
            email_server=email_server,
            email_server_port=_to_int(email_opts.get("port") or 587, "email.port"),
            email_user=email_opts.get("user") or "",
            email_pass=email_opts.get("password") or "",
            email_security=(email_opts.get("security") or "auto").lower(),
        )

    @classmethod
    def from_env(cls) -> Config:
        enable_email_export, email_server = _email_switch(
            _to_bool(os.environ.get("ENABLE_EMAIL_EXPORT"), "ENABLE_EMAIL_EXPORT", False),
            os.environ.get("EMAIL_SERVER", ""),
        )
        return cls(
            homeassistant=False,
            refresh_token_path=Path(
                os.environ.get("REFRESH_TOKEN_PATH", "/opt/tesla-invoices/secrets/refresh_token.txt")
            ),
            access_token_path=Path(
                os.environ.get("ACCESS_TOKEN_PATH", "/opt/tesla-invoices/secrets/access_token.txt")
            ),
            invoice_path=Path(os.environ.get("INVOICE_PATH", "/opt/tesla-invoices/invoices/")),
            enable_email_export=enable_email_export,
            enable_charging_invoice=_to_bool(
                os.environ.get("ENABLE_CHARGING_INVOICE"), "ENABLE_CHARGING_INVOICE", True
            ),
            enable_subscription_invoice=_to_bool(
                os.environ.get("ENABLE_SUBSCRIPTION_INVOICE"), "ENABLE_SUBSCRIPTION_INVOICE", True
            ),
            polling_interval=_to_int(
                os.environ.get("POLLING_INTERVAL") or DEFAULT_POLLING_INTERVAL, "POLLING_INTERVAL"
            ),
            default_currency=os.environ.get("DEFAULT_CURRENCY", "").strip().upper(),
            language=_normalize_language(os.environ.get("LANGUAGE", "")),
            env_refresh_token=os.environ.get("REFRESH_TOKEN", ""),
            env_access_token=os.environ.get("ACCESS_TOKEN", ""),
            email_from=os.environ.get("EMAIL_FROM", ""),
            email_to=os.environ.get("EMAIL_TO", ""),
            email_server=email_server,
            email_server_port=_to_int(os.environ.get("EMAIL_SERVER_PORT") or 587, "EMAIL_SERVER_PORT"),
            email_user=os.environ.get("EMAIL_USER", ""),
            email_pass=os.environ.get("EMAIL_PASS", ""),
            email_security=(os.environ.get("EMAIL_SECURITY") or "auto").strip().lower(),
            alert_email_to=os.environ.get("ALERT_EMAIL_TO", "").strip(),
            allowed_hosts=tuple(
                h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()
            ),
            debug_mode=_to_bool(os.environ.get("DEBUG_MODE"), "DEBUG_MODE", False),
            basic_auth_user=os.environ.get("BASIC_AUTH_USER", ""),
            basic_auth_pass=os.environ.get("BASIC_AUTH_PASS", ""),
        )

    @classmethod
    def load(cls) -> Config:
        if HA_OPTIONS_PATH.exists():
            return cls.from_ha()
        return cls.from_env()
