"""The little the app needs from Home Assistant while running as its app."""

import logging
import os
from typing import Any

import requests

logger = logging.getLogger(__name__)

_API_URL = "http://supervisor/core/api"
_NOTIFICATION_URL = f"{_API_URL}/services/persistent_notification"

_token = ""


def adopt_token() -> None:
    """Take the Supervisor token out of the environment, where every child
    process and any dump of the environment would show it."""
    global _token
    _token = os.environ.pop("SUPERVISOR_TOKEN", "") or _token


def _notification(service: str, data: dict[str, str]) -> bool:
    if not _token:
        return False
    try:
        response = requests.post(
            f"{_NOTIFICATION_URL}/{service}", headers={"Authorization": f"Bearer {_token}"}, json=data, timeout=10
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        logger.warning(f"Could not update the Home Assistant notification: {e}")
        return False
    return True


def notify(notification_id: str, title: str, message: str) -> bool:
    return _notification("create", {"notification_id": notification_id, "title": title, "message": message})


def dismiss(notification_id: str) -> bool:
    return _notification("dismiss", {"notification_id": notification_id})


def set_state(entity_id: str, entity: dict[str, Any]) -> str:
    """Create or update an entity; returns an error text or ""."""
    if not _token:
        return "no Supervisor token"
    try:
        response = requests.post(
            f"{_API_URL}/states/{entity_id}", headers={"Authorization": f"Bearer {_token}"}, json=entity, timeout=10
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        return str(e)
    return ""
