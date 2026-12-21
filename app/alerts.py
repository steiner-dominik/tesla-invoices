"""Tells the user that syncing has stopped working.

Without this, an expired Tesla login only shows in the dashboard, which nobody
opens for weeks. One alert per problem, not one per failed sync: a Home
Assistant notification (withdrawn once it works again) or, standalone, an
email to ALERT_EMAIL_TO.
"""

import logging
import time
from dataclasses import dataclass

from app import homeassistant
from app.config import Config
from app.emailer import EmailExporter

logger = logging.getLogger(__name__)

# A rejected login does not fix itself, so it is reported soon. Anything else
# is often a Tesla outage, which is only worth a message if it lasts.
LOGIN_FAILURES = 3
OTHER_FAILURE_SECONDS = 24 * 3600


@dataclass
class _Problem:
    since: float
    failures: int = 0
    alerted: bool = False


class FailureAlerts:
    def __init__(self, config: Config, emailer: EmailExporter):
        self.config = config
        self.emailer = emailer
        self._problems: dict[str, _Problem] = {}

    def record(self, key: str, what: str, error: str = "", login: bool = False) -> None:
        """Report the outcome of one scheduled sync; no ``error`` means it
        worked. ``key`` names the thing that can fail (an account, email)."""
        if not error:
            problem = self._problems.pop(key, None)
            if problem and problem.alerted and self.config.homeassistant:
                homeassistant.dismiss(self._notification_id(key))
            return
        problem = self._problems.setdefault(key, _Problem(since=time.monotonic()))
        problem.failures += 1
        lasting = time.monotonic() - problem.since >= OTHER_FAILURE_SECONDS
        if problem.alerted or not (lasting or (login and problem.failures >= LOGIN_FAILURES)):
            return
        # Marked even if sending fails: retrying on every sync would only
        # add a second error to the log each time.
        problem.alerted = True
        action = "Open Tesla Invoices " + ("and reconnect the Tesla account." if login else "for details.")
        self._send(key, f"Tesla Invoices: {what}", f"{what[0].upper()}{what[1:]}.\n\n{error}\n\n{action}")

    @staticmethod
    def _notification_id(key: str) -> str:
        return f"tesla_invoices_{key}"

    def _send(self, key: str, title: str, message: str) -> None:
        if self.config.homeassistant:
            homeassistant.notify(self._notification_id(key), title, message)
        elif self.config.alert_email_to and self.emailer.is_configured:
            try:
                self.emailer.send_text(self.config.alert_email_to, title, message)
            except Exception as e:
                logger.error(f"Could not send the alert email: {type(e).__name__}")
