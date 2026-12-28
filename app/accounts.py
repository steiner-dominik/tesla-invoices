"""Several Tesla accounts in one instance.

The *default* account is the single account the app always had: its tokens
live at the configured REFRESH_TOKEN_PATH / ACCESS_TOKEN_PATH (or come from
the env vars / Home Assistant options), so existing installs need no
migration. Extra accounts are added in the dashboard only; each keeps its
tokens in ``<secrets dir>/accounts/<id>/``. ``<secrets dir>/accounts.json``
holds every account's display name and, if it has its own, the recipient of
its invoices.

An extra account's id is derived from the Tesla user id (the ``sub`` claim
of its tokens): signing the same Tesla user in again after removing it gets
the same id back, and with it the invoices recorded under that id.
"""

import hashlib
import re
import secrets
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

from app import storage
from app.config import Config

DEFAULT_ID = "default"
REFRESH_TOKEN_FILE = "refresh_token.txt"
ACCESS_TOKEN_FILE = "access_token.txt"
NAME_MAX_LENGTH = 40


class AccountError(Exception):
    pass


@dataclass
class Account:
    id: str
    name: str
    refresh_token_path: Path
    access_token_path: Path
    env_refresh_token: str = ""
    env_access_token: str = ""
    # Where this account's invoices are emailed to; empty: the configured recipient
    email_to: str = ""


def account_id_for_sub(sub: str) -> str:
    # Hashed, not the raw Tesla user id: the id ends up in every sidecar and
    # in the dashboard's API responses.
    return "a" + hashlib.sha256(sub.encode()).hexdigest()[:10]


def owner_of(metadata: dict) -> str:
    """The account an invoice sidecar belongs to. Sidecars written before
    multi-account support have no ``account`` field; they can only have come
    from the default account."""
    return str(metadata.get("account") or DEFAULT_ID)


def clean_name(name: str | None) -> str:
    return " ".join((name or "").split())[:NAME_MAX_LENGTH]


def _is_address(text: str) -> bool:
    """Close enough to catch a typo; no display names, and no line breaks,
    which could add headers to the email."""
    user, _, domain = text.partition("@")
    return bool(user and domain) and "@" not in domain and not re.search(r'[\s<>"]', text)


def clean_recipients(value: str | None) -> str:
    """One or several addresses, separated by commas."""
    addresses = [a.strip() for a in re.split(r"[,;]", value or "") if a.strip()]
    if not all(map(_is_address, addresses)):
        raise AccountError("Not a valid email address")
    return ", ".join(addresses)


class AccountRegistry:
    def __init__(self, config: Config):
        self.config = config
        self.secrets_dir = config.refresh_token_path.parent
        self.registry_path = self.secrets_dir / "accounts.json"
        self.accounts_dir = self.secrets_dir / "accounts"
        # Adopting a login runs in a worker thread, renaming in the event loop
        self._lock = threading.Lock()

    def _entries(self, for_update: bool = False) -> dict[str, dict[str, str]]:
        """account id -> {"name", "email_to"}. ``for_update``: refuse a
        damaged file instead of treating it as empty, or saving would drop
        every account it held."""
        try:
            data = (storage.read_json_strict if for_update else storage.read_json)(self.registry_path)
        except storage.StorageError as e:
            raise AccountError(f"The account list is damaged: {e}. Restore or delete it, then try again.") from e
        return {
            k: {field: str(v.get(field) or "") for field in ("name", "email_to")}
            for k, v in data.items()
            if isinstance(v, dict)
        }

    def _save(self, entries: dict[str, dict[str, str]]) -> None:
        # Without an own recipient the file looks as it always did
        storage.write_json_atomic(
            self.registry_path,
            {k: {f: v for f, v in e.items() if v or f == "name"} for k, e in entries.items()},
        )

    def _extra(self, account_id: str, name: str = "", email_to: str = "") -> Account:
        directory = self.accounts_dir / account_id
        return Account(
            account_id, name, directory / REFRESH_TOKEN_FILE, directory / ACCESS_TOKEN_FILE, email_to=email_to
        )

    def _default(self, name: str = "", email_to: str = "") -> Account:
        return Account(
            DEFAULT_ID,
            name,
            self.config.refresh_token_path,
            self.config.access_token_path,
            self.config.env_refresh_token,
            self.config.env_access_token,
            email_to,
        )

    def default(self) -> Account:
        return self._default(**self._entries().get(DEFAULT_ID, {}))

    def accounts(self) -> list[Account]:
        """Every account, the default one first, the others in the order
        they were added."""
        entries = self._entries()
        extras = [self._extra(i, **e) for i, e in entries.items() if i != DEFAULT_ID]
        return [self._default(**entries.get(DEFAULT_ID, {})), *extras]

    def get(self, account_id: str) -> Account | None:
        return next((a for a in self.accounts() if a.id == account_id), None)

    def staging(self) -> Account:
        """A throwaway account for a login in progress: its tokens are only
        moved to a real account once Tesla accepted them and they were
        checked against the accounts already connected."""
        return self._extra(f".pending-{secrets.token_hex(6)}")

    def discard(self, staged: Account) -> None:
        shutil.rmtree(staged.refresh_token_path.parent, ignore_errors=True)

    def adopt(self, staged: Account, target_id: str | None, name: str | None, sub: str) -> Account:
        """Move a staged login's tokens to their account and return it.

        ``target_id`` set: reconnect that account. ``target_id`` None with a
        ``name``: a new account. Neither: the default account (the app's
        behaviour before multi-account support).
        """
        with self._lock:
            return self._adopt(staged, target_id, name, sub)

    def _adopt(self, staged: Account, target_id: str | None, name: str | None, sub: str) -> Account:
        entries = self._entries(for_update=True)
        if target_id is None and name is not None:
            target = self._extra(account_id_for_sub(sub), clean_name(name))
            entries.setdefault(target.id, {})["name"] = target.name
        elif target_id in (None, DEFAULT_ID):
            target = self.default()
        else:
            existing = self.get(target_id)
            if existing is None:
                raise AccountError("Unknown account")
            if account_id_for_sub(sub) != existing.id:
                raise AccountError(
                    "This is a different Tesla login than the account's — add it as a new account instead"
                )
            target = existing

        for src, dst in (
            (staged.refresh_token_path, target.refresh_token_path),
            (staged.access_token_path, target.access_token_path),
        ):
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.replace(dst)
        self.discard(staged)
        if target.id in entries:
            self._save(entries)
        return target

    def rename(self, account_id: str, name: str) -> None:
        self._update(account_id, "name", clean_name(name))

    def set_recipient(self, account_id: str, email_to: str) -> None:
        """Where the account's invoices go; empty: the configured recipient."""
        self._update(account_id, "email_to", clean_recipients(email_to))

    def _update(self, account_id: str, field: str, value: str) -> None:
        with self._lock:
            entries = self._entries(for_update=True)
            if account_id != DEFAULT_ID and account_id not in entries:
                raise AccountError("Unknown account")
            entries.setdefault(account_id, {"name": ""})[field] = value
            self._save(entries)

    def remove(self, account_id: str) -> None:
        """Forget an extra account and delete its tokens. Its invoices stay."""
        if account_id == DEFAULT_ID:
            raise AccountError("The main account cannot be removed")
        with self._lock:
            entries = self._entries(for_update=True)
            if account_id not in entries:
                raise AccountError("Unknown account")
            del entries[account_id]
            self._save(entries)
        shutil.rmtree(self.accounts_dir / account_id, ignore_errors=True)
