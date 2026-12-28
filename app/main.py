import logging
import os
import sys
import time

from app import homeassistant
from app.privacy import RedactingFormatter

logger = logging.getLogger(__name__)

SUPERVISOR_INFO_URL = "http://supervisor/info"
CORE_CONFIG_URL = "http://supervisor/core/api/config"


def _apply_home_assistant_timezone() -> None:
    """Adopt Home Assistant's configured time zone for this process.

    Containers default to UTC, which makes log timestamps and the
    current/previous-month window confusing around midnight. The Supervisor
    exposes the HA time zone via its API (requires ``hassio_api: true`` in the
    app's config.yaml). Standalone deployments set the ``TZ`` environment
    variable instead, which always takes precedence and is honored natively
    (tzdata is installed in the image).
    """
    token = os.environ.get("SUPERVISOR_TOKEN")
    if os.environ.get("TZ") or not token:
        return
    try:
        import requests

        response = requests.get(
            SUPERVISOR_INFO_URL, headers={"Authorization": f"Bearer {token}"}, timeout=10
        )
        response.raise_for_status()
        timezone = (response.json().get("data") or {}).get("timezone")
    except Exception as e:
        logger.warning(f"Could not read the time zone from Home Assistant, staying on UTC: {e}")
        return
    if timezone:
        os.environ["TZ"] = timezone
        time.tzset()
        logger.info(f"Using the Home Assistant time zone: {timezone}")


def _apply_home_assistant_language() -> None:
    """Adopt Home Assistant's configured language as the dashboard default.

    The Core API exposes it via /core/api/config (requires
    ``homeassistant_api: true`` in the app's config.yaml). Standalone
    deployments set the ``LANGUAGE`` environment variable instead, which
    always takes precedence. Either way this is only the *default*: the
    dashboard has its own language toggle, stored per browser.
    """
    token = os.environ.get("SUPERVISOR_TOKEN")
    if os.environ.get("LANGUAGE") or not token:
        return
    try:
        import requests

        response = requests.get(
            CORE_CONFIG_URL, headers={"Authorization": f"Bearer {token}"}, timeout=10
        )
        response.raise_for_status()
        language = (response.json() or {}).get("language")
    except Exception as e:
        logger.warning(f"Could not read the language from Home Assistant, defaulting to English: {e}")
        return
    if language:
        os.environ["LANGUAGE"] = str(language)
        logger.info(f"Using the Home Assistant language: {language}")


def _port() -> int:
    from app.config import ConfigurationError

    value = os.environ.get("PORT") or "9000"
    if not value.isdigit() or not 0 < int(value) < 65536:
        raise ConfigurationError(f"PORT must be a port number, got {value!r}")
    return int(value)


def main() -> None:
    # Every line of every library goes through the redacting formatter:
    # urllib3 logs the request URL, VIN included, whenever it retries.
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(handlers=[handler], level=logging.INFO)

    # Before anything computes dates or logs timestamps.
    _apply_home_assistant_timezone()
    # Before app.config is imported (it reads the LANGUAGE env var).
    _apply_home_assistant_language()
    homeassistant.adopt_token()

    # Imported here so configuration errors are logged cleanly after logging
    # is set up, and the process exits non-zero for the supervisor/watchdog.
    from app.config import ConfigurationError

    try:
        from app.server import app, config
        port = _port()
    except ConfigurationError as e:
        logger.error(f"Configuration error: {e}")
        sys.exit(1)

    if config.debug_mode:
        # Only the app's own messages: those of the libraries hold whole requests
        logging.getLogger("app").setLevel(logging.DEBUG)
        logger.warning("Debug mode is on: the checks for bug reports are at the bottom of the Maintenance tab")

    import uvicorn

    # PORT is only for standalone deployments; the HA app ingress expects
    # the fixed port 9000 (ingress_port in config.yaml).
    # access_log=False: the Supervisor watchdog and Docker HEALTHCHECK poll
    # /health constantly, which would drown the log in one line per request.
    # The app logs every meaningful event (syncs, downloads, emails) itself.
    # log_config=None: uvicorn's messages use the redacting handler as well.
    # proxy_headers off in Home Assistant: access.py checks the real peer.
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        log_level="info",
        access_log=False,
        log_config=None,
        server_header=False,
        proxy_headers=not config.homeassistant,
    )


if __name__ == "__main__":
    main()
