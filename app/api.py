import base64
import json
import logging
import os
import re
import ssl
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from curl_cffi import requests as curl_requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.accounts import Account
from app.auth import REDIRECT_URI
from app.config import Config
from app.privacy import redact_vin

logger = logging.getLogger(__name__)

TOKEN_EXPIRATION_THRESHOLD = 7200  # 2 hours
# After a failed renewal the old access token is used for as long as it is
# valid; how long to wait before asking Tesla again.
RENEWAL_RETRY_DELAY = 300
# At most one renewal forced by a 401/403 in this many seconds: with several
# blocked invoices, every one of them would otherwise renew the token.
FORCED_RENEWAL_INTERVAL = 600
MAX_RETRIES = 3
# (connect, read) timeouts; PDF downloads can be slow on flaky links
REQUEST_TIMEOUT = (10, 90)
PROBE_TIMEOUT = (10, 30)
OPTION_CODE_SUBSCRIPTION = "$CPF1"
# The subscriptions to fetch invoices of: Tesla's code -> the "product" stored
# with the invoice. The order matters. Tesla answers a code it does not know
# with the invoices of $CPF1 (seen 2026-12), so $CPF1 comes first and an
# invoice belongs to the first code that lists it.
# To add one: a line here, its name in documents.PRODUCT_NAMES and as
# "product_…" in static/i18n, and a new METADATA_VERSION, which makes every
# installation fetch the older invoices.
SUBSCRIPTION_PRODUCTS = {
    OPTION_CODE_SUBSCRIPTION: "connectivity",
    # Full Self-Driving (Supervised), in Europe Tesla Assisted Driving.
    # Confirmed with a German account (issue 29); an account without it gets
    # an empty list.
    "$APF2": "fsd",
    # UNCONFIRMED, therefore not asked for: "$APPB" is probably TAD Basics (sold
    # as Enhanced Autopilot before). On an account without it, it was answered
    # like $APF2, with an empty list, while all other codes tried got the
    # invoices of $CPF1. To confirm it, someone who pays for TAD Basics has to
    # run "Scan subscription invoices" in debug mode, which tries this code: it
    # must list invoices of its own, and "product codes named there" says which
    # code Tesla itself uses.
}
AUTH_HOST = "https://auth.tesla.com"
AUTH_URL = f"{AUTH_HOST}/oauth2/v3/token"
PRODUCTS_URL = "https://owner-api.teslamotors.com/api/1/products?orders=1"
OWNERSHIP_URL = "https://ownership.tesla.com/mobile-app"

CHARGING_HISTORY_GRAPHQL_URL = "https://akamai-apigateway-charging-ownership.tesla.com/graphql"
# Safety cap for the pagination loop, in case Tesla ever returns hasMoreData=true forever.
CHARGING_HISTORY_MAX_PAGES = 100

# GraphQL query as captured from the mobile app (2026-07).
CHARGING_HISTORY_QUERY = """
    query getChargingHistoryV2(
        $pageNumber: Int!, $sortBy: String, $sortOrder: SortByEnum, $latestSession: Boolean, $vin: String
    ) {
  me {
    charging {
      historyV2(
        pageNumber: $pageNumber
        sortBy: $sortBy
        sortOrder: $sortOrder
        latestSession: $latestSession
        vin: $vin
      ) {
        data {
          ...SparkHistoryItemFragment
        }
        totalResults
        hasMoreData
        pageNumber
      }
    }
  }
}

    fragment SparkHistoryItemFragment on SparkHistoryItem {
  countryCode
  programType
  billingType
  vin
  isMsp
  credit {
    distance
    distanceUnit
  }
  chargingPackage {
    distance
    distanceUnit
    energyApplied
  }
  chargingVoucher {
    voucherValue
  }
  invoices {
    fileName
    contentId
    invoiceType
    invoiceSubType
    label
  }
  chargeSessionId
  siteLocationName
  chargeStartDateTime
  chargeStopDateTime
  unlatchDateTime
  fees {
    ...SparkHistoryFeeFragment
  }
  vehicleMakeType
  sessionId
  surveyCompleted
  surveyType
  postId
  cabinetId
  din
  isDcEnforced
  siteAmenities
  siteEntryLocation {
    latitude
    longitude
  }
  siteAddress {
    ...SparkAddressFragment
  }
  sessionSource
  additionalNotes {
    left
    right
  }
  operator
}

    fragment SparkHistoryFeeFragment on SparkHistoryFee {
  sessionFeeId
  feeType
  payorUid
  amountDue
  currencyCode
  pricingType
  usageBase
  usageTier1
  usageTier2
  usageTier3
  usageTier4
  rateBase
  rateTier1
  rateTier2
  rateTier3
  rateTier4
  totalTier1
  totalTier2
  totalTier3
  totalTier4
  uom
  isPaid
  uid
  totalBase
  totalDue
  netDue
  status
  showPeriods
  outstandingAmount
  paidAmount
  periods {
    ...SparkHistoryFeePeriodsFragment
  }
}

    fragment SparkHistoryFeePeriodsFragment on SparkHistoryFeePeriods {
  sessionFeePeriodId
  startDateTime
  stopDateTime
  actualQuantity
  rate
}


    fragment SparkAddressFragment on SparkAddressType {
  street
  streetNumber
  city
  district
  state
  countryCode
  country
  postalCode
}
    """


def dig(obj: Any, *keys: str) -> Any:
    """Walk nested dicts, returning None as soon as a level is missing or not
    a dict. Chained ``(x.get("a") or {}).get("b")`` crashes with an
    AttributeError when Tesla returns a non-dict (e.g. ``"me": null`` becomes
    ``{}``, but ``"me": "Not Found"`` does not)."""
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def describe_request_error(error: Exception) -> str:
    """An error text without the URL's query string and the full VIN in it:
    it ends up in the log and in the dashboard's banner."""
    response = getattr(error, "response", None)
    if isinstance(error, requests.exceptions.HTTPError) and response is not None:
        url = (response.url or "").partition("?")[0]
        return f"HTTP {response.status_code} {response.reason or ''}".rstrip() + (f" from {url}" if url else "")
    return redact_vin(re.sub(r"\?[^\s'\")]*", "", str(error)))


class TeslaAuthError(Exception):
    pass


class TeslaLoginRejected(TeslaAuthError):
    """Only signing in again helps, unlike with an outage."""


class TeslaAPIError(Exception):
    @property
    def refused(self) -> bool:
        """Tesla understood the request and has nothing for it, as opposed to
        an outage or a problem with the login."""
        response = getattr(self.__cause__, "response", None)
        return getattr(response, "status_code", None) in (400, 404)


@dataclass
class ProbeResult:
    """What Tesla answered to TeslaAPIClient.probe()."""

    status: int | None = None
    content_type: str = ""
    body: Any = None  # parsed JSON, otherwise the raw bytes
    error: str = ""

    def summary(self) -> str:
        if self.status is None:
            return self.error or "no answer"
        kind = self.content_type if re.fullmatch(r"[a-z0-9.+/-]{1,60}", self.content_type) else "no content type"
        return f"HTTP {self.status} ({kind})"


class TLS13Adapter(HTTPAdapter):
    """Transport adapter that enforces TLS 1.3.

    Tesla hosts reject handshakes below TLS 1.3 with 403 Forbidden — first
    auth.tesla.com (see teslamate-org/teslamate#5406), then also the Owner
    API hosts (see bassmaster187/TeslaLogger@b244443). HTTP/1.1 is still
    accepted for the data endpoints, so this is sufficient for `requests`;
    the token refresh additionally needs a browser TLS fingerprint (see
    TokenManager._auth_post).
    """

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        kwargs["ssl_context"] = context
        return super().init_poolmanager(*args, **kwargs)


class TokenManager:
    def __init__(self, config: Config, account: Account | None = None):
        self.config = config
        # Without an account: the single account configured in Config (the
        # app's only account before multi-account support).
        self.account = account or Account(
            "default",
            "",
            config.refresh_token_path,
            config.access_token_path,
            config.env_refresh_token,
            config.env_access_token,
        )
        self.access_token: str = ""
        self.refresh_token: str = ""
        # Access-token-only mode warns once, not on every request of a sync.
        self._expiry_warned = False
        # Interactive logins (UI thread) and the sync loop's refreshes touch
        # the same token state and files; without this they can interleave —
        # e.g. a sync reading a half-rotated token pair, or two refreshes
        # racing and one persisting an already-invalidated refresh token.
        # RLock because refresh_access_token_if_needed calls the other
        # locked methods.
        self._lock = threading.RLock()
        self._renewal_blocked_until = 0.0
        self._last_forced_renewal: float | None = None
        # mtime of the refresh token file as this process last saw it, to
        # notice a file the user replaced by hand.
        self._refresh_file_mtime: int | None = None

    @staticmethod
    def jwt_decode(token: str) -> dict[str, Any]:
        if not token:
            return {}
        try:
            payload = token.split(".")[1]
            payload += "=" * ((4 - len(payload) % 4) % 4)
            # JWT payloads use base64url, not standard base64
            return json.loads(base64.urlsafe_b64decode(payload))
        except Exception:
            return {}

    @staticmethod
    def _persist_token(path: Path, token: str) -> None:
        """Tokens grant full account access: keep them out of reach of other
        users on the host (relevant mainly for standalone deployments).

        Written to a 0600 temp file and renamed into place, so the token is
        never readable by others — not even for the moment between a write
        and a later chmod — and a crash mid-write can never leave a truncated
        token behind (which would lose the only valid refresh token).
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp creates the file with mode 0600 regardless of the umask
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as tmp:
                tmp.write(token)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise

    def _determine_best_token(self, token_type: str, required: bool = True) -> str:
        if token_type == "access":
            path = self.account.access_token_path
            env_token = self.account.env_access_token
        else:
            path = self.account.refresh_token_path
            env_token = self.account.env_refresh_token

        file_token = path.read_text().strip() if path.exists() else ""

        file_token_json = self.jwt_decode(file_token)
        env_token_json = self.jwt_decode(env_token)

        if not file_token_json and not env_token_json:
            if required:
                raise TeslaAuthError(f"Could not find any valid {token_type} token from file or options.")
            return ""

        best_token = env_token
        if file_token_json and env_token_json:
            if file_token_json.get("iat", 0) > env_token_json.get("iat", 0):
                best_token = file_token
        elif file_token_json and not env_token_json:
            best_token = file_token
        elif not file_token_json and env_token_json:
            self._persist_token(path, env_token)

        return best_token

    def current_access_token(self) -> str:
        """The access token, read under the lock — callers building request
        headers must use this instead of reading ``access_token`` directly,
        so they can never observe a half-rotated token pair mid-refresh."""
        with self._lock:
            return self.access_token

    def has_token(self) -> bool:
        """Read-only check for whether any usable token is configured, for the
        UI's setup state. Unlike load_tokens() it never raises or persists.
        Text that is not a Tesla token does not count: load_tokens() would
        refuse it, so showing "Connected" would be wrong."""
        pairs = (
            (self.account.refresh_token_path, self.account.env_refresh_token),
            (self.account.access_token_path, self.account.env_access_token),
        )
        for path, env_token in pairs:
            if self.jwt_decode(env_token.strip()):
                return True
            try:
                if path.exists() and self._usable(path, path.read_text().strip()):
                    return True
            except OSError:
                pass
        return False

    def _usable(self, path: Path, token: str) -> bool:
        # A token Tesla accepted in this process counts whatever it looks like
        accepted = {self.access_token, self.refresh_token} - {""}
        return bool(token) and (token in accepted or bool(self.jwt_decode(token)))

    def user_id(self) -> str:
        """The Tesla user id (``sub``) the configured tokens belong to, or ""
        when there is none. Read-only, like has_token()."""
        candidates = (
            self.access_token,
            self.refresh_token,
            self.account.env_access_token,
            self.account.env_refresh_token,
        )
        for path in (self.account.access_token_path, self.account.refresh_token_path):
            try:
                candidates += (path.read_text().strip(),) if path.exists() else ()
            except OSError:
                pass
        for token in candidates:
            sub = self.jwt_decode(token).get("sub")
            if sub:
                return str(sub)
        return ""

    def load_tokens(self) -> None:
        # A refresh token is recommended (access tokens are then obtained and
        # rotated automatically), but an access token alone also works for
        # standalone users who prefer a short-lived credential — until it
        # expires. At least one of the two must be present.
        with self._lock:
            previous_access_token = self.access_token
            self._refresh_file_mtime = self._refresh_mtime()
            self.access_token = self._determine_best_token("access", required=False)
            self.refresh_token = self._determine_best_token("refresh", required=False)
            if self.access_token != previous_access_token:
                # A new token deserves its own expiry warning.
                self._expiry_warned = False
            if not self.access_token and not self.refresh_token:
                raise TeslaAuthError(
                    "No Tesla token configured. Provide a refresh token (recommended), "
                    "or an access token if you prefer a short-lived credential."
                )

    def _refresh_mtime(self) -> int | None:
        try:
            return self.account.refresh_token_path.stat().st_mtime_ns
        except OSError:
            return None

    def refresh_access_token_if_needed(self) -> None:
        with self._lock:
            # In HA mode the user can paste new tokens into the app options at
            # any time, so re-evaluate file vs. options before every cycle.
            # Standalone, the user can replace the mounted token file.
            replaced = self._refresh_file_mtime is not None and self._refresh_mtime() != self._refresh_file_mtime
            if self.config.homeassistant or not self.access_token or replaced:
                previous_refresh_token = self.refresh_token
                self.load_tokens()
                if replaced and self.refresh_token and self.refresh_token != previous_refresh_token:
                    logger.info("The refresh token file was replaced; renewing the access token from it")
                    self.access_token = ""
                    self._renewal_blocked_until = 0.0

            # A missing/undecodable access token simply counts as expired (exp 0)
            # and is bootstrapped from the refresh token below.
            jwt_json = self.jwt_decode(self.access_token)
            remaining = jwt_json.get("exp", 0) - time.time()

            if remaining >= TOKEN_EXPIRATION_THRESHOLD:
                return

            if self.refresh_token:
                if remaining > 0 and time.monotonic() < self._renewal_blocked_until:
                    return
                try:
                    self.refresh_access_token()
                except TeslaAuthError as e:
                    if remaining <= 0:
                        raise
                    # Renewed well ahead of its expiry, so one failure (e.g.
                    # an outage of auth.tesla.com) is no reason to stop.
                    self._renewal_blocked_until = time.monotonic() + RENEWAL_RETRY_DELAY
                    logger.warning(
                        f"{e} — continuing with the current token, valid for another {int(remaining / 60)} minutes"
                    )
            elif remaining <= 0:
                raise TeslaLoginRejected(
                    "The Tesla access token has expired and no refresh token is configured. "
                    "Provide a fresh access token, or configure a refresh token "
                    "so tokens can be renewed automatically."
                )
            elif not self._expiry_warned:
                # Access-token-only mode: keep using the token until it really expires.
                self._expiry_warned = True
                logger.warning(
                    f"The Tesla access token expires in about {int(remaining / 60)} minutes and no refresh token "
                    "is configured — syncing will stop working then until a new token is provided"
                )

    @staticmethod
    def _auth_post(payload: dict[str, str]) -> dict[str, Any]:
        """POST to the token endpoint with a browser TLS fingerprint.

        Tesla fingerprints the TLS ClientHello of the refresh request itself:
        with Python's ssl stack it still answers 200, but the issued access
        token is silently scoped down and then rejected by the Owner API with
        403 "forbidden, see fleet-api" (observed 2026-06, and live here
        2026-07; same as teslamate-org/teslamate#5399, fixed there by
        switching the auth transport, #5406). Neither requests nor httpx
        (even over HTTP/2 + TLS 1.3) pass the check, so the refresh goes
        through curl_cffi impersonating Chrome. The data endpoints are not
        affected and stay on `requests`.
        """
        result = curl_requests.post(AUTH_URL, json=payload, impersonate="chrome", timeout=30)
        result.raise_for_status()
        try:
            data = result.json()
        except ValueError as e:
            raise TeslaAuthError("Tesla's login server sent an unreadable answer") from e
        return data if isinstance(data, dict) else {}

    def exchange_authorization_code(self, code: str, verifier: str) -> None:
        """Complete an interactive login: swap the authorization code (from the
        UI OAuth flow) for tokens and persist them. The refresh token is what
        every later sync runs on; the access token is a free head start."""
        logger.info("Completing Tesla login (exchanging authorization code)")
        payload = {
            "grant_type": "authorization_code",
            "client_id": "ownerapi",
            "code": code,
            "code_verifier": verifier,
            # Must match the redirect_uri used to build the authorize URL.
            "redirect_uri": REDIRECT_URI,
        }
        try:
            data = self._auth_post(payload)
        except curl_requests.exceptions.RequestException as e:
            raise TeslaAuthError(f"Tesla login failed: {e}") from e

        refresh_token = data.get("refresh_token")
        if not refresh_token:
            raise TeslaAuthError(
                "Tesla did not return a refresh token — the login may be incomplete "
                "or the pasted address may be missing the code"
            )
        with self._lock:
            self.refresh_token = refresh_token
            self._persist_token(self.account.refresh_token_path, refresh_token)
            access_token = data.get("access_token")
            if access_token:
                self.access_token = access_token
                self._persist_token(self.account.access_token_path, access_token)
            self._expiry_warned = False
        logger.info("Tesla login complete; refresh token stored")

    def set_refresh_token(self, refresh_token: str) -> None:
        """Adopt a manually supplied refresh token (e.g. obtained with the
        tesla_auth desktop tool or a token app) — the UI's fallback when the
        in-app browser login is not workable. The token is verified by
        performing a real refresh first, so a typo or an expired token can
        never clobber a working credential."""
        with self._lock:
            previous_refresh = self.refresh_token
            previous_access = self.access_token
            self.refresh_token = refresh_token
            try:
                self.refresh_access_token()
            except TeslaAuthError:
                self.refresh_token = previous_refresh
                self.access_token = previous_access
                raise
            # refresh_access_token only persists a *rotated* refresh token;
            # when Tesla keeps the pasted one, persist it here.
            if self.refresh_token == refresh_token:
                self._persist_token(self.account.refresh_token_path, refresh_token)
        logger.info("Manually supplied refresh token verified and stored")

    def refresh_access_token(self) -> None:
        with self._lock:
            if not self.refresh_token:
                raise TeslaAuthError(
                    "Cannot renew the Tesla access token because no refresh token is configured"
                )
            logger.info("Requesting a new Tesla access token")
            payload = {
                "grant_type": "refresh_token",
                "client_id": "ownerapi",
                "refresh_token": self.refresh_token,
                "scope": "openid email offline_access",
            }
            try:
                data = self._auth_post(payload)
            except curl_requests.exceptions.RequestException as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (400, 401):  # invalid_grant: revoked or replaced
                    raise TeslaLoginRejected(f"Tesla no longer accepts the stored login (HTTP {status})") from e
                raise TeslaAuthError(f"Renewing the Tesla access token failed: {e}") from e

            access_token = data.get("access_token")
            new_refresh_token = data.get("refresh_token")
            # Tesla may rotate the refresh token; losing the new one would
            # permanently break auth once the old one is invalidated. So it is
            # stored first, whatever else goes wrong.
            if new_refresh_token and new_refresh_token != self.refresh_token:
                self.refresh_token = new_refresh_token
                self._persist_token(self.account.refresh_token_path, new_refresh_token)
                self._refresh_file_mtime = self._refresh_mtime()
                logger.info("Tesla issued a new refresh token; stored it for future syncs")
            if not access_token:
                raise TeslaAuthError("Renewing the Tesla access token failed: Tesla's answer contained no token")
            self.access_token = access_token
            self._persist_token(self.account.access_token_path, access_token)
            self._renewal_blocked_until = 0.0
        logger.info("Tesla access token renewed")


    def renew_rejected_token(self, rejected: str) -> bool:
        """Tesla answered 401/403 to ``rejected``. Returns whether a retry
        makes sense: the token was renewed, now or in the meantime."""
        with self._lock:
            if self.access_token and self.access_token != rejected:
                return True
            now = time.monotonic()
            if self._last_forced_renewal is not None and now - self._last_forced_renewal < FORCED_RENEWAL_INTERVAL:
                return False
            self._last_forced_renewal = now
            self.refresh_access_token()
            return True


class TeslaAPIClient:
    def __init__(self, config: Config, token_manager: TokenManager):
        self.config = config
        self.token_manager = token_manager
        self.sess = requests.Session()
        # allowed_methods=None retries POST too: every request this client
        # makes is a read-only fetch, so replaying is safe. 429 honors
        # Retry-After should Tesla ever rate-limit properly.
        retries = Retry(
            total=MAX_RETRIES, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=None
        )
        # This session only ever talks to Tesla hosts, all of which have
        # started requiring TLS 1.3, so the pin applies to everything.
        self.sess.mount("https://", TLS13Adapter(max_retries=retries))

    def ensure_authenticated(self):
        self.token_manager.refresh_access_token_if_needed()

    def locale_params(self, vin: str | None) -> dict[str, str]:
        params = {
            "deviceLanguage": "en",
            # Fixed to US: the Tesla app sends US regardless of the account's
            # actual country, and the Akamai GraphQL gateway rejects others.
            "deviceCountry": "US",
            "ttpLocale": "en_US",
        }
        return {**params, "vin": vin} if vin else params

    def base_req(self, url: str, method="get", json_data=None, params=None, extra_headers=None) -> Any:
        self.ensure_authenticated()
        logger.debug(f"{method.upper()} Request to url: {url}")

        auth_retried = False
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            # Rebuilt every attempt: a forced refresh below replaces the token.
            token = self.token_manager.current_access_token()
            headers = {
                "Authorization": f"Bearer {token}",
                **(extra_headers or {}),
            }
            try:
                result = self.sess.request(
                    method=method, url=url, headers=headers, json=json_data, params=params, timeout=REQUEST_TIMEOUT
                )
                result.raise_for_status()
                break
            except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ConnectionError) as e:
                # The Akamai gateway sometimes kills connections with a bare
                # TCP reset (104) — both idle pooled sockets and, during bot
                # -mitigation episodes, fresh ones. Drop the connection pool
                # so the retry starts from a clean handshake.
                logger.warning(
                    f"Connection to Tesla was interrupted, retrying (attempt {attempt + 1} of {MAX_RETRIES}): "
                    f"{describe_request_error(e)}"
                )
                last_error = e
                self.sess.close()
                time.sleep(attempt * 3 + 1)
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                last_error = e
                # Tesla rejects some tokens before their exp (revoked, or
                # poisoned by a refresh it didn't like); a forced refresh
                # recovers instead of trusting the token until it expires.
                if status in (401, 403) and not auth_retried:
                    auth_retried = True
                    if self.token_manager.renew_rejected_token(token):
                        logger.warning(
                            f"Tesla rejected the request (HTTP {status} from {url}); "
                            "retrying with a renewed access token"
                        )
                        continue
                raise TeslaAPIError(f"Request failed: {describe_request_error(e)}") from e
            except requests.exceptions.RequestException as e:
                raise TeslaAPIError(f"Request failed: {describe_request_error(e)}") from e
        else:
            reason = describe_request_error(last_error) if last_error else "unknown"
            raise TeslaAPIError(f"Giving up after {MAX_RETRIES} tries, last error: {reason}")

        content_type = result.headers.get("Content-Type", "")
        if "application/json" in content_type:
            return result.json()
        elif "application/pdf" in content_type:
            return result.content
        return result

    def probe(self, url: str, method="get", json_data=None, params=None, extra_headers=None) -> ProbeResult:
        """One request for the debug checks, whose result is whatever Tesla
        answers. Unlike base_req it neither repeats a refused request nor
        renews the token over it: a check asks for things that may not exist,
        and must not disturb the login the syncs depend on."""
        self.ensure_authenticated()
        headers = {
            "Authorization": f"Bearer {self.token_manager.current_access_token()}",
            **(extra_headers or {}),
        }
        with requests.Session() as session:
            session.mount("https://", TLS13Adapter(max_retries=0))
            try:
                response = session.request(
                    method, url, headers=headers, json=json_data, params=params, timeout=PROBE_TIMEOUT,
                    allow_redirects=False,
                )
            except requests.exceptions.RequestException as e:
                return ProbeResult(error=type(e).__name__)
        content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        try:
            body = response.json()
        except ValueError:
            body = response.content
        return ProbeResult(response.status_code, content_type, body)

    def get_vehicles(self) -> dict[str, Any]:
        vehicles = {}
        products = self.base_req(url=PRODUCTS_URL)
        # Tesla occasionally answers 200 with an HTML/plain-text body (e.g. a
        # bot-mitigation page); fail with a clear error, not AttributeError.
        if not isinstance(products, dict):
            raise TeslaAPIError(f"Unexpected vehicle list response type: {type(products).__name__}")
        for product in products.get("response") or []:
            if isinstance(product, dict) and "vin" in product:
                vehicles[product["vin"]] = product
        return vehicles

    @staticmethod
    def _starts_before(session: Any, limit: datetime) -> bool:
        try:
            started = datetime.fromisoformat(session["chargeStartDateTime"])
        except (KeyError, TypeError, ValueError):
            return False
        return started.astimezone() < limit.astimezone()

    def history_request(self, vin: str | None, page: int) -> dict[str, Any]:
        """The request for one page of the charging history."""
        return {
            "url": CHARGING_HISTORY_GRAPHQL_URL,
            "method": "post",
            "json_data": {
                "query": CHARGING_HISTORY_QUERY,
                "variables": {
                    "sortBy": "start_datetime",
                    "sortOrder": "DESC",
                    "pageNumber": page,
                    # Without this GraphQL variable the gateway returns the
                    # account-wide history (the vin in the URL params is not
                    # enough), which would duplicate every invoice once per
                    # vehicle on multi-vehicle accounts.
                    **({"vin": vin} if vin else {}),
                },
                "operationName": "getChargingHistoryV2",
            },
            "params": {
                **self.locale_params(vin),
                "operationName": "getChargingHistoryV2",
                "screen": "charging_history_screen",
            },
            # The Akamai gateway 403s requests that don't look like the
            # mobile app; mirror the captured app headers. The user-agent
            # is load-bearing: without it `requests` sends
            # "python-requests/x", which the gateway rejects even for
            # tokens that pass every other endpoint (seen live 2026-07-05).
            "extra_headers": {
                "accept": "*/*",
                "accept-language": "en",
                "cache-control": "no-cache",
                "charset": "utf-8",
                "user-agent": "okhttp/4.12.0",
            },
        }

    def get_charging_history(self, vin: str | None, since: datetime | None = None) -> list[dict[str, Any]]:
        """Fetch all charging history sessions for a VIN, following pagination.
        ``vin=None`` fetches the account-wide history, which is the only place
        sessions on other networks (e.g. IONITY, billed by Tesla) appear:
        they carry no VIN.

        ``since`` stops the pagination once a page reaches sessions that
        started before it (the history is sorted newest first), so a routine
        sync does not download years of sessions every time.

        Tesla replaced the REST charging history endpoint with a paginated
        GraphQL API (observed 2026-07). Intentionally changed; the old endpoint
        was:
            url = "https://ownership.tesla.com/mobile-app/charging/history"
            params = {**self.locale_params(vin), "operationName": "getChargingHistoryV2"}
            response = self.base_req(url, params=params)
        Note: the charging invoice PDF download (get_charging_invoice) and the
        subscription endpoints still use the old ownership.tesla.com REST API.
        """
        sessions: list[dict[str, Any]] = []
        page = 1
        while True:
            response = self.base_req(**self.history_request(vin, page))

            if not isinstance(response, dict):
                raise TeslaAPIError(f"Unexpected charging history response type: {type(response).__name__}")
            if response.get("errors"):
                raise TeslaAPIError(f"Charging history GraphQL error: {response['errors']}")

            history = dig(response, "data", "me", "charging", "historyV2")
            if not isinstance(history, dict):
                # Not the same as "no invoices": Tesla changed its API before,
                # and a sync that finds nothing must not look successful then.
                raise TeslaAPIError("Tesla's charging history has an unexpected format (historyV2 is missing)")
            page_data = history.get("data") or []
            sessions.extend(page_data)
            logger.debug(
                "Charging history page %s: %s sessions (total %s, hasMoreData=%s)",
                page,
                len(page_data),
                history.get("totalResults"),
                history.get("hasMoreData"),
            )

            if not history.get("hasMoreData") or not page_data:
                break
            if since is not None and self._starts_before(page_data[-1], since):
                break
            page += 1
            if page > CHARGING_HISTORY_MAX_PAGES:
                logger.warning("Stopping charging history pagination after %s pages", CHARGING_HISTORY_MAX_PAGES)
                break

        logger.debug("Charging history fetched: %s sessions total", len(sessions))
        return sessions

    @staticmethod
    def _expect_pdf(response: Any, what: str) -> bytes:
        """Tesla sometimes answers 200 with a JSON/HTML error body; writing
        that to disk would corrupt the invoice, so fail the single item.
        Some PDFs arrive with another Content-Type (old Portuguese charging
        invoices come as application/xml, named INVOICESTATUS….XML), so the
        content decides, not the header."""
        if isinstance(response, requests.Response):
            response = response.content
        if not isinstance(response, (bytes, bytearray)):
            raise TeslaAPIError(f"Expected PDF content for {what}, got {type(response).__name__}")
        content = bytes(response)
        # The %PDF signature must appear near the start (the spec allows a
        # small amount of leading junk) — a PDF Content-Type on an HTML error
        # page must not slip through.
        if b"%PDF" not in content[:1024]:
            raise TeslaAPIError(f"Response for {what} is not a PDF (missing %PDF signature)")
        return content

    def get_charging_invoice(self, invoice_id: str, vin: str | None) -> bytes:
        url = f"{OWNERSHIP_URL}/charging/invoice/{invoice_id}"
        response = self.base_req(url, params=self.locale_params(vin))
        return self._expect_pdf(response, f"charging invoice {invoice_id}")

    def get_subscription_invoices(self, vin: str, option_code: str = OPTION_CODE_SUBSCRIPTION) -> dict[str, Any]:
        url = f"{OWNERSHIP_URL}/subscriptions/invoices"
        params = {**self.locale_params(vin), "optionCode": option_code}
        response = self.base_req(url, params=params)
        # Only the record count — the raw response carries personal data
        # (billing address etc.) that must not end up in logs.
        if isinstance(response, dict):
            logger.debug("Received %s subscription invoice record(s)", len(response.get("data") or []))
        return response

    def get_subscription_invoice(self, invoice_id: str, vin: str) -> bytes:
        url = f"{OWNERSHIP_URL}/documents/invoices/{invoice_id}"
        response = self.base_req(url, params=self.locale_params(vin))
        content = self._expect_pdf(response, f"subscription invoice {invoice_id}")
        logger.debug("Subscription invoice PDF response for %s: %s bytes", invoice_id, len(content))
        return content
