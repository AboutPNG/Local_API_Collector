#!/usr/bin/env python3
"""
Aruba Central (new Central / HPE GreenLake) collector - the counterpart of C_LOGS_v1.py.

Every run writes two files, stamped with the time the run started (with -SS seconds added when
another run already used that minute):

    data_central\\central_clients_YYYY-MM-DD_HH-MM.txt          connected clients
    data_central\\metrics\\central_metrics_YYYY-MM-DD_HH-MM.json  everything else:
        aps                   per-AP status, CPU, memory, client count
        radios                per-radio channel utilization, TX/RX, noise, retries
        tenant_client_health  Poor / Fair / Good client counts for the account
        sites_client_health   the same counts per site
        onboarding            client onboarding score (overall and per stage)
        usage                 account-wide TX/RX bytes
        top_clients           top clients by data used since the previous poll

These never go into the Aruba Master "data" folder; build_db.py --source central loads them
into their own database (central_clients.db).

One-time setup (stores the API client secret in Windows Credential Manager):
    python C_LOGS_central.py --setup

Normal run (Timer.py does this every 15 minutes):
    python C_LOGS_central.py

Credentials are read from the environment first, then Windows Credential Manager:
    CENTRAL_CLIENT_ID, CENTRAL_CLIENT_SECRET

central_config.json (written by --setup, next to this script) holds the non-secret settings.
Only base_url is required:
    base_url            API gateway URL, shown in Central under Menu > API Gateway > REST API
    token_url           OAuth token URL (default: the Central-scoped credentials URL)
    client_filter       which clients to collect (default: connected wireless clients)
    collect_radios      false skips the per-AP radio calls (default true)
    max_radio_seconds   stop the radio sweep after this long (default 600)
    rate_limit_reserve  stop the radio sweep when this few API calls remain (default 100; only
                        applies if the API reports a limit larger than this)
    daily_call_limit    the account's daily API quota (default 5000, Central's base quota).
                        Only used when Central doesn't report the daily limit in its headers.
    top_clients         how many top clients to record per poll, 1-100 (default 100)
    radio_workers       concurrent worker threads for the radio sweep, 1-5 (default 3)
    max_run_seconds     start no new API calls after the run has taken this long, so it still saves
                        what it collected (and its API call count) before Timer.py stops it
                        (default 660; keep it under Timer.py's 780-second limit per collector)
    ca_bundle           a CA certificate file (.pem) to trust for Central and the token URL, for
                        a proxy or private CA that re-signs HTTPS (a relative path is taken from
                        this script's folder). The certificate is always checked; this only adds
                        trust, it never turns the check off.

If a run fails with "certificate is not trusted" (CERTIFICATE_VERIFY_FAILED), set "ca_bundle" to
the CA certificate (.pem) that signed it, e.g. the certificate of a proxy that inspects HTTPS.

API calls per poll: about 8, plus 1 per 1,000 clients, plus 1 per online AP for radios.

Rate limits: Central allows a few calls per second and a daily quota per account (the quota
resets at midnight UTC), and answers HTTP 429 once either is used up. This script keeps to 5
calls a second, waits out a 429 for up to 3 minutes, and counts its calls per day in
central_api_usage.json. The radio sweep (the bulk of the calls) only runs as often as the
daily quota allows after reserving enough calls for every remaining client collection today,
so it can no longer use up the quota and make the client collection fail with HTTP 429.

Exit code: 0 if the clients were collected, 1 if not. A failed client collection writes no
file, so a partial list can never be mistaken for a real drop in clients. Each metric is
collected independently; one that fails is reported and the others are still saved.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import getpass
import hashlib
import json
import math
import os
import random
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from requests.adapters import HTTPAdapter

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "central_config.json"
USAGE_FILE = HERE / "central_api_usage.json"   # API calls made today (UTC), for the quota
DATA_DIR = HERE / "data_central"
METRICS_DIR = DATA_DIR / "metrics"
KEYRING_SERVICE = "ArubaCentralCollector"

DEFAULT_TOKEN_URL = "https://sso.common.cloud.hpe.com/as/token.oauth2"
DEFAULT_CLIENT_FILTER = "status eq 'Connected' and clientConnectionType eq 'Wireless'"
POLL_MINUTES = 15

CLIENTS_PATH = "/network-monitoring/v1/clients"
APS_PATH = "/network-monitoring/v1/aps"
TENANT_HEALTH_PATH = "/network-monitoring/v1/tenant-client-health"
SITES_HEALTH_PATH = "/network-monitoring/v1/sites-client-health"
ONBOARDING_PATH = "/network-monitoring/v1/client-onboarding-score"
USAGE_PATH = "/network-monitoring/v1/clients-usage"
TOP_CLIENTS_PATH = "/network-monitoring/v1/clients-topn-usage"

PAGE_SIZE = 1000            # the API's maximum
MAX_PAGES = 1000            # guard against broken pagination cursors/offsets
MAX_PAGES_NO_TOTAL = 20     # offset paging without a reported total (20,000 sites at 1000 a page)
TIMEOUT_S = (10, 30)        # connect, read
MAX_ATTEMPTS = 5            # for server errors and network failures
MAX_TIMEOUT_ATTEMPTS = 2    # a call unanswered for 30 seconds twice is unlikely to be answered a 3rd time
DEFAULT_MAX_RUN_S = 660     # Timer.py stops a collector after 780 seconds; see max_run_seconds
# 5 calls/s. Central's per-second limit (7 or 10 depending on the platform) is shared by every
# token and integration on the account, so staying well under it leaves room for the others.
MIN_CALL_GAP_S = 0.2
MAX_RATE_WAIT_S = 60        # wait out a short limit, but give up on a long one (e.g. daily)
RATE_RETRY_BUDGET_S = 180   # total time one call may spend waiting out repeated 429s
RATE_BACKOFF_CAP_S = 30     # longest single wait when Central doesn't say how long to wait
DEFAULT_DAILY_LIMIT = 5000  # Central's base daily quota; central_config.json can override it
DEFAULT_RADIO_WORKERS = 3   # hides network RTT while _throttle() caps rate at 5 calls/s
TOKEN_EXPIRY_MARGIN_S = 120 # refresh cached OAuth token this many seconds before expiry
USER_AGENT = "WirelessCollector-Central/1.0"
# Any header that looks like rate-limit information, whatever Central names it (e.g. the
# X-RateLimit-Remaining-day style Classic Central uses), so each run can show the real limits
RATE_HEADER = re.compile(r"rate-?limit|retry-after|quota", re.IGNORECASE)
# X-RateLimit-Remaining, X-RateLimit-Limit-day, X-Rate-Limit-Remaining-second, ...
LIMIT_HEADER = re.compile(r"x-?rate-?limit-(remaining|limit)(?:-(\w+))?$", re.IGNORECASE)
SHORT_WINDOWS = {"second", "sec", "s", "minute", "min", "m"}


class CentralError(Exception):
    """A Central API failure, with a message that is safe to print (never holds the secret)."""


class RateLimitExhausted(CentralError):
    """The limit will not reset soon enough to be worth waiting for."""


class RunDeadlineReached(CentralError):
    """The run is out of time (max_run_seconds), so no further calls are started."""


# --------------------------------------------------------------------------- #
# Settings and credentials
# --------------------------------------------------------------------------- #
def normalise_base_url(value):
    """Accepts 'us1', 'us1.api.central.arubanetworks.com' or a full https:// URL."""
    value = value.strip().rstrip("/")
    if not value:
        raise ValueError("The API base URL is empty.")
    if re.fullmatch(r"[A-Za-z]+\d+", value):
        return f"https://{value.lower()}.api.central.arubanetworks.com"
    return require_https(value if "://" in value else f"https://{value}", "API base URL")


def require_https(url, what):
    """The client secret and the access token must never travel unencrypted. Plain http is
    only accepted for this computer itself, for testing against a local copy of the API."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1"):
        return url
    raise CentralError(f"The {what} must start with https://, so the API secret and token "
                       f"are never sent unencrypted (got: {url})")


def load_config():
    config = {}
    if CONFIG_PATH.exists():
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except ValueError as e:
            raise CentralError(f"{CONFIG_PATH.name} is not valid JSON: {e}")
        if not isinstance(config, dict):
            raise CentralError(f"{CONFIG_PATH.name} must contain a JSON object.")
    base_url = os.environ.get("CENTRAL_BASE_URL") or config.get("base_url")
    if not base_url:
        raise CentralError("Aruba Central is not set up yet. "
                           "Run:  python C_LOGS_central.py --setup")
    config["base_url"] = normalise_base_url(base_url)
    config["token_url"] = require_https(config.get("token_url", DEFAULT_TOKEN_URL), "token URL")
    return config


def tls_verify(config):
    """What to check certificates against: ca_bundle if set, else the normal trusted CAs.
    It is passed on every request, because a REQUESTS_CA_BUNDLE environment variable would
    otherwise override a session-wide setting."""
    ca_bundle = config.get("ca_bundle")
    if not ca_bundle:
        return True
    path = Path(ca_bundle)
    if not path.is_absolute():
        path = HERE / path
    if not path.is_file():
        raise CentralError(f"ca_bundle in {CONFIG_PATH.name} points to a file that does not "
                           f"exist: {path}")
    return str(path)


def _keyring():
    try:
        import keyring
    except ImportError:
        raise CentralError("The 'keyring' package is missing. Run Install_Dependencies.bat, "
                           "or set CENTRAL_CLIENT_ID and CENTRAL_CLIENT_SECRET.")
    return keyring


def load_credentials():
    client_id = os.environ.get("CENTRAL_CLIENT_ID")
    client_secret = os.environ.get("CENTRAL_CLIENT_SECRET")
    if client_id and client_secret:
        return client_id, client_secret
    keyring = _keyring()
    client_id = keyring.get_password(KEYRING_SERVICE, "client_id")
    client_secret = keyring.get_password(KEYRING_SERVICE, "client_secret")
    if not client_id or not client_secret:
        raise CentralError("No Aruba Central credentials were found for this Windows user. "
                           "Run:  python C_LOGS_central.py --setup  as the same user that "
                           "runs Timer.py.")
    return client_id, client_secret


def atomic_write_json(path, payload, compact=False):
    """Write-then-rename, so a dashboard refresh can never ingest half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as file:
        if compact:
            json.dump(payload, file, separators=(",", ":"))
        else:
            json.dump(payload, file, indent=1)
    os.replace(tmp, path)


@contextmanager
def file_lock(lock_path, timeout_s=30):
    """Cross-platform advisory lock for state files shared across overlapping runs."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+")
    started = time.monotonic()
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() - started > timeout_s:
                fh.close()
                raise TimeoutError(f"Timed out waiting for lock {lock_path.name}")
            time.sleep(0.1)
    try:
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def _secret_tag(client_secret):
    """A short one-way fingerprint of the client secret. The cached token is only reused for
    the secret it was issued to, so a changed (rotated or mistyped) secret is tested at once
    instead of hiding behind an old token for up to 2 hours. The secret itself is never cached."""
    return hashlib.sha256(client_secret.encode("utf-8")).hexdigest()[:16]


def _load_cached_token(token_url, client_id, client_secret):
    """Return a still-valid cached OAuth token from the OS keyring, or None."""
    try:
        raw = _keyring().get_password(KEYRING_SERVICE, "cached_token")
        if not raw:
            return None
        cached = json.loads(raw)
        if (isinstance(cached, dict)
                and cached.get("token_url") == token_url
                and cached.get("client_id") == client_id
                and cached.get("secret_sha256") == _secret_tag(client_secret)
                and cached.get("access_token")
                and float(cached.get("expires_at", 0)) > time.time() + TOKEN_EXPIRY_MARGIN_S):
            return cached["access_token"]
    except Exception:
        return None
    return None


def _save_cached_token(token_url, client_id, client_secret, access_token, expires_in):
    """Cache the OAuth token in the OS keyring so 15-min polls reuse the 2-hour token."""
    try:
        ttl = int(expires_in) if expires_in else 7200
    except (TypeError, ValueError):
        ttl = 7200
    payload = json.dumps({
        "token_url": token_url,
        "client_id": client_id,
        "secret_sha256": _secret_tag(client_secret),
        "access_token": access_token,
        "expires_at": time.time() + max(0, ttl),
    })
    try:
        _keyring().set_password(KEYRING_SERVICE, "cached_token", payload)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #
class CentralClient:
    def __init__(self, base_url, token_url, client_id, client_secret, max_workers=DEFAULT_RADIO_WORKERS,
                 verify=True):
        self.base_url = base_url
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.verify = verify            # True, or the ca_bundle path (see tls_verify)
        self.session = requests.Session()
        pool_size = max(4, int(max_workers) + 2)
        adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        self.calls = 0
        self.retries = 0                # retried attempts (429/5xx/401), excluded from baseline
        self.rate_limited = 0           # 429 responses this run
        # {window: {"remaining": n, "limit": n}}, window "" for X-RateLimit-Remaining itself,
        # "day" for X-RateLimit-Remaining-day and so on, from the latest response
        self.windows = {}
        self.rate_headers = {}          # every rate-limit-like header from the latest response
        self.exhausted = None           # once the limit won't reset soon, every call fails fast
        self.max_run_s = None           # set by collect(): after deadline no new calls start
        self.deadline = None            # time.monotonic() value
        self._last_call = 0.0
        self._lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._token = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.session.close()

    def fetch_token(self, force=False, use_cache=True, if_token=None):
        """Reuse a still-valid cached 2-hour token, or request a new one with retries.
        if_token: when set, skip fetching if another thread already rotated past that token."""
        with self._token_lock:
            if if_token is not None and self._token != if_token:
                return
            if not force and use_cache:
                cached = _load_cached_token(self.token_url, self.client_id, self.client_secret)
                if cached:
                    self._token = cached
                    return

            problem = "no attempt made"
            timeouts = 0
            for attempt in range(MAX_ATTEMPTS):
                late = self.out_of_time()
                if late:
                    raise RunDeadlineReached(f"Token request: {late}")
                try:
                    response = self.session.post(
                        self.token_url,
                        data={"grant_type": "client_credentials", "client_id": self.client_id,
                              "client_secret": self.client_secret},
                        timeout=TIMEOUT_S,
                        verify=self.verify,
                        allow_redirects=False)
                except requests.exceptions.SSLError as e:
                    # Retrying can't fix an untrusted certificate, so say what to do at once
                    raise CentralError(_tls_problem(self.token_url, e, self.verify))
                except requests.RequestException as e:
                    problem = type(e).__name__
                    if isinstance(e, requests.exceptions.Timeout):
                        timeouts += 1
                        if timeouts >= MAX_TIMEOUT_ATTEMPTS:
                            break
                    if attempt + 1 < MAX_ATTEMPTS:
                        self._pause("Token request", min(RATE_BACKOFF_CAP_S, 2 ** attempt)
                                    + random.uniform(0, 1), problem)
                    continue

                if 300 <= response.status_code < 400:
                    raise CentralError(
                        f"Token URL redirected to {response.headers.get('Location', '?')}. "
                        "Check token_url in central_config.json.")
                if response.status_code in (429, 500, 502, 503, 504):
                    problem = f"HTTP {response.status_code}"
                    if attempt + 1 < MAX_ATTEMPTS:
                        wait = self._rate_wait(response, attempt) if response.status_code in (429, 503) \
                            else min(RATE_BACKOFF_CAP_S, 2 ** attempt) + random.uniform(0, 1)
                        self._pause("Token request", min(MAX_RATE_WAIT_S, wait), problem)
                    continue
                if response.status_code != 200:
                    try:
                        reason = response.json().get("error", "")
                    except ValueError:
                        reason = ""
                    raise CentralError(f"Token request failed: HTTP {response.status_code} {reason}".strip()
                                       + ". Check the client ID and secret.")
                try:
                    body = response.json()
                    token = body["access_token"]
                except (ValueError, KeyError, TypeError):
                    raise CentralError("The token response did not contain an access token.")
                self._token = token
                if use_cache:
                    _save_cached_token(self.token_url, self.client_id, self.client_secret, token,
                                       body.get("expires_in"))
                return

            raise CentralError(f"Could not obtain token after {attempt + 1} attempts ({problem})")

    def out_of_time(self, wait=0.0):
        """Why not to start a call (or wait `wait` seconds for a retry) now, or None."""
        if self.deadline is None:
            return None
        if time.monotonic() + wait < self.deadline:
            return None
        if wait:
            return (f"waiting {wait:.0f} more seconds would pass the run's {self.max_run_s} "
                    f"second limit (max_run_seconds in {CONFIG_PATH.name})")
        return (f"the run reached its {self.max_run_s} second limit "
                f"(max_run_seconds in {CONFIG_PATH.name})")

    def _pause(self, what, seconds, problem):
        """Sleep before a retry, unless that would run past the deadline: then give up now,
        so the run still has time to save what it collected."""
        late = self.out_of_time(seconds)
        if late:
            raise RunDeadlineReached(f"{what}: {problem}, not retried: {late}")
        time.sleep(seconds)

    def _throttle(self):
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._last_call + MIN_CALL_GAP_S)
            self._last_call = scheduled
        wait = scheduled - now
        if wait > 0:
            time.sleep(wait)

    def _read_limits(self, response):
        found = {k: v for k, v in response.headers.items() if RATE_HEADER.search(k)}
        parsed = []
        for name, value in response.headers.items():
            match = LIMIT_HEADER.match(name.strip())
            if match and str(value).strip().isdigit():
                kind, window = match.group(1).lower(), (match.group(2) or "").lower()
                parsed.append((window, kind, int(str(value).strip())))
        with self._lock:
            if found:
                self.rate_headers = found
            for window, kind, val in parsed:
                self.windows.setdefault(window, {})[kind] = val

    def running_low(self, reserve):
        """Why to stop optional calls now, or None. Short windows (per second, per minute)
        reset almost at once, and going over them just gets a 429 that get() waits out."""
        with self._lock:
            windows = {w: dict(c) for w, c in self.windows.items()}
        for window, counts in windows.items():
            remaining, limit = counts.get("remaining"), counts.get("limit")
            if remaining is None or window in SHORT_WINDOWS:
                continue
            if limit is not None and limit <= reserve:
                continue
            if remaining <= reserve:
                return (f"only {remaining} API calls remain in the "
                        f"{window + ' ' if window else ''}window")
        return None

    def _rate_wait(self, response, tries):
        """Seconds to wait after a 429 or 503, from the response headers or else a backoff."""
        now = datetime.now(timezone.utc)
        retry_after = response.headers.get("Retry-After", "").strip()
        if retry_after.isdigit():
            return max(1, int(retry_after))
        if retry_after:
            try:    # the other form Retry-After may take: an HTTP date
                when = parsedate_to_datetime(retry_after)
                if when.tzinfo:
                    return max(1, int((when - now).total_seconds()) + 1)
            except (TypeError, ValueError):
                pass
        reset = (response.headers.get("X-RateLimit-Reset")
                 or response.headers.get("X-Rate-Limit-Reset") or "").strip()
        if reset.isdigit():
            # Either a Unix time or the seconds left until the reset
            value = int(reset)
            return max(1, value - int(time.time()) + 1) if value > 1_000_000_000 else max(1, value)
        if reset:
            try:
                when = datetime.fromisoformat(reset.replace("Z", "+00:00"))
                if when.tzinfo:
                    return max(1, int((when - now).total_seconds()) + 1)
            except ValueError:
                pass
        # No hint: back off 2, 4, 8, 16, 30, 30... seconds, with jitter so retries don't line
        # up with the other users of the account
        return min(RATE_BACKOFF_CAP_S, 2 ** (tries + 1)) + random.uniform(0, 1)

    def _give_up(self, path, message):
        with self._lock:
            self.exhausted = message
        raise RateLimitExhausted(f"{path}: {message}")

    def get(self, path, params=None):
        """GET with retries for 429 / 5xx / network errors and one token renewal on 401."""
        with self._lock:
            exhausted = self.exhausted
        if exhausted:
            raise RateLimitExhausted(f"{path}: skipped, {exhausted}")
        renewed = False
        failures = rate_tries = timeouts = 0
        rate_waited = 0.0
        problem = "no attempt made"
        while failures < MAX_ATTEMPTS:
            with self._lock:
                if self.exhausted:
                    raise RateLimitExhausted(f"{path}: skipped, {self.exhausted}")
            late = self.out_of_time()
            if late:
                raise RunDeadlineReached(f"{path}: skipped, {late}" if problem == "no attempt made"
                                         else f"{path}: {problem}, not retried: {late}")
            self._throttle()
            token_used = self._token
            try:
                response = self.session.get(
                    self.base_url + path,
                    params=params,
                    headers={"Authorization": f"Bearer {token_used}"} if token_used else None,
                    timeout=TIMEOUT_S,
                    verify=self.verify,
                    allow_redirects=False)
            except requests.exceptions.SSLError as e:
                raise CentralError(f"{path}: {_tls_problem(self.base_url, e, self.verify)}")
            except requests.RequestException as e:
                problem = type(e).__name__
                failures += 1
                if isinstance(e, requests.exceptions.Timeout):
                    if isinstance(e, requests.exceptions.ReadTimeout):
                        # Central received the request (it just didn't answer in time), so it still
                        # counts against the daily quota
                        with self._lock:
                            self.calls += 1
                            self.retries += 1
                    timeouts += 1
                    if timeouts >= MAX_TIMEOUT_ATTEMPTS:
                        break
                if failures < MAX_ATTEMPTS:
                    self._pause(path, min(RATE_BACKOFF_CAP_S, 2 ** (failures - 1))
                                + random.uniform(0, 1), problem)
                continue

            with self._lock:
                self.calls += 1
            self._read_limits(response)
            status = response.status_code
            if status == 200:
                try:
                    return response.json()
                except ValueError:
                    raise CentralError(f"{path}: the response was not JSON")
            if 300 <= status < 400:
                raise CentralError(
                    f"{path}: unexpected redirect (HTTP {status}) to "
                    f"{response.headers.get('Location', '?')}. Check base_url in central_config.json.")
            if status == 401 and not renewed:
                renewed = True
                with self._lock:
                    self.retries += 1
                # Re-check inside _token_lock so concurrent threads don't refresh twice
                self.fetch_token(force=True, if_token=token_used)
                continue
            if status == 429:
                with self._lock:
                    self.rate_limited += 1
                    self.retries += 1
                    day_rem = self.windows.get("day", {}).get("remaining")
                headers = _rate_header_text(response)
                if day_rem == 0:
                    self._give_up(path, f"the daily API quota is used up; it resets at midnight UTC, "
                                  f"{until_utc_midnight()} from now ({headers})")
                wait = self._rate_wait(response, rate_tries)
                if wait > MAX_RATE_WAIT_S:
                    self._give_up(path, f"API rate limit reached; it resets in about "
                                  f"{max(1, round(wait / 60))} minutes ({headers})")
                if rate_waited + wait > RATE_RETRY_BUDGET_S:
                    self._give_up(
                        path, f"still rate limited (HTTP 429) after {rate_tries + 1} tries over "
                        f"{rate_waited:.0f} seconds ({headers}). If this happens every run, the "
                        f"account's daily API quota is probably used up (it resets at midnight "
                        f"UTC, {until_utc_midnight()} from now) or another tool is using the "
                        f"same Central account heavily.")
                rate_tries += 1
                rate_waited += wait
                self._pause(path, wait, "HTTP 429")
                continue
            if status >= 500:
                problem = f"HTTP {status}"
                failures += 1
                with self._lock:
                    self.retries += 1
                if failures < MAX_ATTEMPTS:
                    wait = self._rate_wait(response, failures - 1) if status == 503 \
                        else min(RATE_BACKOFF_CAP_S, 2 ** (failures - 1)) + random.uniform(0, 1)
                    self._pause(path, min(MAX_RATE_WAIT_S, wait), problem)
                continue
            raise CentralError(f"{path}: {_describe_error(response)}")
        raise CentralError(f"{path}: gave up after {failures} attempts ({problem})")

    def get_page(self, path, params=None):
        """One page as a dict. Central sometimes answers 200 with an empty body (`null`), for
        example for an AP with no radio data yet; that is a page with no items."""
        page = self.get(path, params)
        if page is None:
            return {}
        if isinstance(page, list):
            return {"items": page}
        if not isinstance(page, dict):
            raise CentralError(f"{path}: unexpected response ({type(page).__name__})")
        return page

    def get_all(self, path, params=None, page_size=PAGE_SIZE):
        """Follow the `next` cursor until it runs out. Returns (items, reported total)."""
        params = dict(params or {}, limit=page_size)
        items, seen, total = [], set(), None
        for _ in range(MAX_PAGES):
            page = self.get_page(path, params)
            items.extend(page.get("items") or [])
            total = page.get("total", total)
            cursor = page.get("next")
            if cursor in (None, ""):
                return items, total
            if str(cursor) in seen:
                raise CentralError(f"{path}: the API returned the same page cursor twice")
            seen.add(str(cursor))
            params["next"] = cursor
        raise CentralError(f"{path}: exceeded maximum page limit ({MAX_PAGES})")

    def get_all_by_offset(self, path, page_size=PAGE_SIZE):
        """For the endpoints paged with limit/offset instead of a cursor. Stops at the reported
        total; without one, keeps reading until an empty page (Central may send fewer items per
        page than asked for, so a short page alone doesn't prove it was the last)."""
        items, offset, previous = [], 0, None
        for pages in range(1, MAX_PAGES + 1):
            page = self.get_page(path, {"limit": page_size, "offset": offset})
            batch = page.get("items") or []
            if batch and batch == previous:
                # The API ignored the offset and sent the same page again: that page is all
                # there is to get, so stop rather than read it again up to MAX_PAGES times
                return items
            previous = batch
            items.extend(batch)
            offset += len(batch)
            total = _as_int(page.get("total"))
            if not batch or (total is not None and offset >= total):
                return items
            if total is None and pages >= MAX_PAGES_NO_TOTAL:
                raise CentralError(f"{path}: still more items after {pages} pages and the API "
                                   "reports no total")
        raise CentralError(f"{path}: exceeded maximum page limit ({MAX_PAGES})")


def _as_int(value):
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _tls_problem(url, error, verify=True):
    """Why the HTTPS certificate check failed, and what to do about it (same wording as the
    other collectors)."""
    text = str(error)
    detail = re.search(r"certificate verify failed: ([^(')]+)", text)
    if detail:
        reason = f"CERTIFICATE_VERIFY_FAILED: {detail.group(1).strip()}"
    elif "CERTIFICATE_VERIFY_FAILED" in text:
        reason = "CERTIFICATE_VERIFY_FAILED"
    else:
        reason = type(error).__name__
    return (f"the certificate of {urlsplit(url).hostname} is not trusted by this PC ({reason}). "
            f"If a proxy or private CA signs it, set \"ca_bundle\" in {CONFIG_PATH.name} to the "
            "CA certificate (.pem) that signed it."
            + (f" (ca_bundle is now {verify}: check that it is the right file.)"
               if verify is not True else ""))


def _describe_error(response):
    """Central's documented error body: httpStatusCode, errorCode, message, debugId."""
    try:
        body = response.json()
        parts = [body.get("errorCode"), body.get("message")]
        if body.get("debugId"):
            parts.append(f"debugId {body['debugId']}")
        detail = " - ".join(str(p) for p in parts if p)
    except (ValueError, AttributeError):
        detail = ""
    return f"HTTP {response.status_code}" + (f" {detail}" if detail else "")


def _rate_header_text(response):
    """The rate-limit headers of a 429, so the failure message shows which limit was hit."""
    found = {k: v for k, v in response.headers.items() if RATE_HEADER.search(k)}
    if not found:
        return "Central sent no rate-limit headers"
    return "; ".join(f"{k}: {v}" for k, v in sorted(found.items()))


def next_utc_midnight(now=None):
    now = now or datetime.now(timezone.utc)
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def until_utc_midnight():
    minutes = int((next_utc_midnight() - datetime.now(timezone.utc)).total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60} min"


# --------------------------------------------------------------------------- #
# Daily quota
# --------------------------------------------------------------------------- #
USAGE_LOCK = HERE / "central_api_usage.json.lock"


def _read_usage_unlocked(day):
    try:
        usage = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        usage = {}
    if not isinstance(usage, dict):
        usage = {}
    if usage.get("day") != day:
        usage = {
            "day": day,
            "calls": 0,
            "last_radio_sweep": usage.get("last_radio_sweep"),
            "last_top_clients_end": usage.get("last_top_clients_end"),
        }
    if not isinstance(usage.get("calls"), int):
        usage["calls"] = 0
    return usage


def load_usage(day):
    """API calls this script has made on `day` (UTC), and when it last read the radios."""
    try:
        with file_lock(USAGE_LOCK):
            return _read_usage_unlocked(day)
    except (OSError, TimeoutError):
        return _read_usage_unlocked(day)


def _newer_iso(a, b):
    """Return the newer of two ISO-8601 UTC timestamps, tolerating None."""
    if not a:
        return b
    if not b:
        return a
    try:
        return a if datetime.fromisoformat(a) >= datetime.fromisoformat(b) else b
    except ValueError:
        return max(str(a), str(b))


def save_usage(usage, client):
    """Merge this run's API call delta and timestamps under a file lock."""
    day = usage["day"]
    try:
        with file_lock(USAGE_LOCK):
            current = _read_usage_unlocked(day)
            merged = dict(current, calls=current["calls"] + client.calls)
            for key in ("last_radio_sweep", "last_top_clients_end"):
                newer = _newer_iso(current.get(key), usage.get(key))
                if newer:
                    merged[key] = newer
            atomic_write_json(USAGE_FILE, merged)
            usage["calls"] = current["calls"]
    except (OSError, TimeoutError) as e:
        print(f"Warning: could not save {USAGE_FILE.name}: {e}")


def radio_sweep_skip_reason(client, config, usage, online, now):
    """None if this poll should read the radios, otherwise why not.

    The radio sweep costs one call per online AP, which is most of each poll's calls. First
    enough of the daily quota is set aside for the client collection of every poll left today
    (plus a margin for retries and other tools); the sweep then runs only as often as what is
    left over pays for, spread evenly over the rest of the day."""
    if not online:
        return None
    day = client.windows.get("day", {})
    limit = day.get("limit") or int(config.get("daily_call_limit", DEFAULT_DAILY_LIMIT))
    if day.get("remaining") is not None:
        remaining = day["remaining"]
    else:
        remaining = limit - usage["calls"] - client.calls
    polls_left = max(1, math.ceil((next_utc_midnight(now) - now).total_seconds()
                                  / (POLL_MINUTES * 60)))
    # Exclude transient retries so a single hiccup doesn't distort the rest of the day's budget
    per_poll = max(1, client.calls - client.retries)
    margin = max(int(config.get("rate_limit_reserve", 100)), limit // 10)
    spare = remaining - per_poll * (polls_left - 1) - margin
    sweeps = spare // len(online)
    quota = f"{max(0, remaining)} of {limit} daily API calls left"
    if sweeps < 1:
        return (f"skipped to keep the daily API quota for the client collection ({quota}, "
                f"about {per_poll} needed per poll, resets at midnight UTC)")
    if sweeps >= polls_left:
        return None
    every = math.ceil(polls_left / sweeps) * POLL_MINUTES
    try:
        since = (now - datetime.fromisoformat(usage["last_radio_sweep"])).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        since = None
    if since is not None and 0 <= since < every - POLL_MINUTES / 2:
        return (f"read every {every} minutes to stay within the daily API quota ({quota}); "
                f"next in about {every - since:.0f} minutes")
    return None


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #
def rfc3339(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def collect_clients(client, config):
    # Sorting keeps the order stable while paging, so a client can't be missed between pages
    items, total = client.get_all(CLIENTS_PATH, {
        "filter": config.get("client_filter", DEFAULT_CLIENT_FILTER),
        "sort": "macAddress asc"})
    total_n = _as_int(total)
    if total_n is not None and len(items) < total_n:
        print(f"Warning: the API reported {total_n} clients but returned {len(items)}")
    return items


def online_aps(aps):
    # Skip only APs reported as offline, so an unexpected status can't silently skip them all
    return [ap for ap in aps if isinstance(ap, dict) and ap.get("serialNumber")
            and str(ap.get("status", "")).upper() != "OFFLINE"]


def collect_radios(client, config, aps):
    """One call per online AP, stopping early rather than exhausting the API allowance."""
    budget_s = config.get("max_radio_seconds", 600)
    reserve = config.get("rate_limit_reserve", 100)
    max_workers = max(1, min(5, int(config.get("radio_workers", DEFAULT_RADIO_WORKERS))))
    online = online_aps(aps)
    started = time.monotonic()
    radios, failed, done, empty = [], 0, 0, 0
    stopped = first_error = None
    stop_event = threading.Event()
    state_lock = threading.Lock()

    def fetch_one(ap):
        nonlocal failed, done, empty, stopped, first_error
        if stop_event.is_set():
            return
        if time.monotonic() - started > budget_s:
            with state_lock:
                stopped = stopped or f"reached the {budget_s} second limit"
            stop_event.set()
            return
        low = client.running_low(reserve)
        if low:
            with state_lock:
                stopped = stopped or low
            stop_event.set()
            return
        serial = str(ap["serialNumber"])
        try:
            items, _ = client.get_all(f"{APS_PATH}/{quote(serial, safe='')}/radios", page_size=100)
        except (RateLimitExhausted, RunDeadlineReached) as e:
            with state_lock:
                stopped = stopped or str(e)
            stop_event.set()
            return
        except CentralError as e:
            with state_lock:
                failed += 1
                first_error = first_error or str(e)
            return
        ap_radios = [r for r in items if isinstance(r, dict)]
        for radio in ap_radios:
            radio["serialNumber"] = ap["serialNumber"]
        with state_lock:
            done += 1
            if not ap_radios:
                empty += 1
            radios.extend(ap_radios)

    if max_workers > 1 and len(online) > 1:
        pool = ThreadPoolExecutor(max_workers=max_workers)
        interrupted = False
        try:
            list(pool.map(fetch_one, online))
        except KeyboardInterrupt:
            interrupted = True
            stop_event.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            if not interrupted:
                pool.shutdown()
    else:
        for ap in online:
            fetch_one(ap)
            if stop_event.is_set():
                break

    notes = []
    if empty and radios:
        notes.append(f"{empty} of {done} APs returned no radio data")
    if stopped:
        notes.append(f"stopped after {done} of {len(online)} APs: {stopped}")
    if failed:
        notes.append(f"{failed} of {len(online)} APs could not be read, first error: {first_error}")
    if not online:
        notes.append(f"none of the {len(aps)} APs are online")
    if done and not radios:
        notes.append(f"Central returned no radios for the {done} APs it was asked about")
    readings = [r.get("channelUtilization") for r in radios]
    if radios and all(str(v).strip() in ("", "None", "-1") for v in readings):
        notes.append(f"none of the {len(radios)} radios reported channelUtilization; "
                     f"fields returned: {', '.join(sorted(radios[0]))}")
    return radios, "; ".join(notes) or None, done


def _top_clients_start(usage, now):
    """Continue seamlessly from the previous poll's end time so late polls don't leave a gap,
    clamped to [POLL_MINUTES, POLL_MINUTES * 3] to avoid huge catch-up windows."""
    default_start = now - timedelta(minutes=POLL_MINUTES)
    try:
        prev = datetime.fromisoformat(usage["last_top_clients_end"])
        if prev.tzinfo is None:
            prev = prev.replace(tzinfo=timezone.utc)
        earliest = now - timedelta(minutes=POLL_MINUTES * 3)
        if earliest <= prev < now:
            return prev
    except (KeyError, TypeError, ValueError):
        pass
    return default_start


def collect_metrics(client, config, started, usage):
    """Each metric is fetched on its own, so one failure never loses the others."""
    now = datetime.now(timezone.utc)
    metrics, problems = {"collected_at": started.strftime("%Y-%m-%d %H:%M:%S")}, {}

    def attempt(name, fetch):
        try:
            metrics[name] = fetch()
            return True
        except CentralError as e:
            problems[name] = str(e)
        # A response in a shape we didn't expect is reported too, rather than losing the file
        except (AttributeError, TypeError, KeyError, IndexError, ValueError) as e:
            problems[name] = f"unexpected response: {type(e).__name__}: {e}"
        return False

    attempt("aps", lambda: client.get_all(APS_PATH)[0])
    attempt("tenant_client_health", lambda: client.get(TENANT_HEALTH_PATH))
    attempt("sites_client_health", lambda: client.get_all_by_offset(SITES_HEALTH_PATH))
    attempt("onboarding", lambda: client.get(ONBOARDING_PATH))
    # A wider window than the poll interval: the newest samples can still be filling in, and
    # overlapping samples simply replace each other in the database.
    window_start = rfc3339(now - timedelta(minutes=POLL_MINUTES * 2))
    attempt("usage", lambda: client.get(USAGE_PATH, {
        "filter": f"timestamp gt {window_start} and timestamp lt {rfc3339(now)}"}))
    top_start = _top_clients_start(usage, now)
    # Central rejects a limit outside 1-100 (HTTP 400), which would lose the whole metric
    try:
        top_n = int(config.get("top_clients", 100))
    except (TypeError, ValueError):
        top_n = None
    if top_n is None or not 1 <= top_n <= 100:
        fixed = 100 if top_n is None else max(1, min(100, top_n))
        print(f"Note: top_clients in {CONFIG_PATH.name} is {config.get('top_clients')!r}; "
              f"Central allows 1-100, so {fixed} is used")
        top_n = fixed
    if attempt("top_clients", lambda: client.get_page(TOP_CLIENTS_PATH, {
            "start-at": rfc3339(top_start),
            "end-at": rfc3339(now),
            "limit": top_n}).get("items") or []):
        usage["last_top_clients_end"] = now.isoformat()

    if config.get("collect_radios", True) and metrics.get("aps") and not client.exhausted:
        late = client.out_of_time()
        skip = f"skipped, {late}" if late else None
        try:
            skip = skip or radio_sweep_skip_reason(client, config, usage,
                                                   online_aps(metrics["aps"]),
                                                   datetime.now(timezone.utc))
        except (AttributeError, TypeError, KeyError, ValueError) as e:
            print(f"Warning: could not check the daily API quota: {type(e).__name__}: {e}")
        if skip:
            # No "radios" key: the database keeps the previous readings instead of an empty set
            problems["radios"] = skip
        else:
            done = 0
            try:
                radios, note, done = collect_radios(client, config, metrics["aps"])
            except (AttributeError, TypeError, KeyError, IndexError, ValueError) as e:
                radios, note = [], f"unexpected response: {type(e).__name__}: {e}"
            if done > 0:
                usage["last_radio_sweep"] = datetime.now(timezone.utc).isoformat()
            metrics["radios"] = radios
            if note:
                problems["radios"] = note

    metrics["errors"] = problems
    return metrics


def collect():
    run_started = time.monotonic()
    started = datetime.now()
    stamp = started.strftime("%Y-%m-%d_%H-%M")
    if ((DATA_DIR / f"central_clients_{stamp}.txt").exists()
            or (METRICS_DIR / f"central_metrics_{stamp}.json").exists()):
        # A second run in the same minute: build_db.py loads each file name only once, so a
        # replaced file would never be read. Adding the seconds keeps both runs' files.
        stamp = started.strftime("%Y-%m-%d_%H-%M-%S")
    config = load_config()
    client_id, client_secret = load_credentials()
    max_workers = max(1, min(5, int(config.get("radio_workers", DEFAULT_RADIO_WORKERS))))
    usage = load_usage(datetime.now(timezone.utc).strftime("%Y-%m-%d"))

    with CentralClient(config["base_url"], config.get("token_url", DEFAULT_TOKEN_URL),
                       client_id, client_secret, max_workers=max_workers,
                       verify=tls_verify(config)) as client:
        client.max_run_s = max(60, int(config.get("max_run_seconds", DEFAULT_MAX_RUN_S)))
        client.deadline = run_started + client.max_run_s
        client.fetch_token()

        try:
            clients = collect_clients(client, config)
            clients_file = DATA_DIR / f"central_clients_{stamp}.txt"
            atomic_write_json(clients_file, clients, compact=True)
            print(f"Found {len(clients)} clients")
            print(f"Exported file: {clients_file}")

            metrics = collect_metrics(client, config, started, usage)
            metrics_file = METRICS_DIR / f"central_metrics_{stamp}.json"
            atomic_write_json(metrics_file, metrics, compact=True)
            print(f"Found {len(metrics.get('aps', []))} APs, {len(metrics.get('radios', []))} radios")
            print(f"Exported file: {metrics_file}")
            for name, problem in metrics["errors"].items():
                print(f"Warning - {name}: {problem}")
        finally:
            # Also after a failure, so the calls it made still count against today's quota
            save_usage(usage, client)
            print_api_usage(client, usage)


def print_api_usage(client, usage):
    windows = [f"{counts['remaining']}{' of ' + str(counts['limit']) if 'limit' in counts else ''}"
               f" left {'per ' + window if window else 'in window'}"
               for window, counts in sorted(client.windows.items()) if "remaining" in counts]
    print(f"API calls this run: {client.calls} ({usage['calls'] + client.calls} today, UTC)"
          + (f"; {', '.join(windows)}" if windows else "")
          + (f"; rate limited (HTTP 429) {client.rate_limited} times" if client.rate_limited
             else ""))
    if client.rate_headers:
        print("Rate-limit headers from Central: "
              + "; ".join(f"{k}: {v}" for k, v in sorted(client.rate_headers.items())))
    else:
        print("Rate-limit headers from Central: none sent")


# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #
def setup():
    print("Aruba Central setup\n")
    print("Create the API client in HPE GreenLake: Manage Workspace > Personal API clients.")
    print("The base URL is in Central under Menu > API Gateway > REST API.\n")

    config = {}
    if CONFIG_PATH.exists():
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except ValueError:
            print(f"{CONFIG_PATH.name} is not valid JSON and will be replaced.")

    current = config.get("base_url")
    answer = input(f"API base URL or cluster, e.g. us1 [{current or 'none'}]: ").strip()
    config["base_url"] = normalise_base_url(answer or current or "")
    client_id = input("Client ID: ").strip()
    client_secret = getpass.getpass("Client secret (hidden): ").strip()
    if not client_id or not client_secret:
        raise CentralError("Both the client ID and the client secret are required.")

    print("\nTesting the connection...")
    token_url = require_https(config.get("token_url", DEFAULT_TOKEN_URL), "token URL")
    with CentralClient(config["base_url"], token_url, client_id, client_secret,
                       verify=tls_verify(config)) as client:
        client.fetch_token(force=True, use_cache=False)
        page = client.get(CLIENTS_PATH, {"limit": 1,
                                         "filter": config.get("client_filter", DEFAULT_CLIENT_FILTER)})
    print(f"Connected. Central reports {page.get('total', page.get('count', '?'))} matching clients.")

    keyring = _keyring()
    keyring.set_password(KEYRING_SERVICE, "client_id", client_id)
    keyring.set_password(KEYRING_SERVICE, "client_secret", client_secret)
    atomic_write_json(CONFIG_PATH, config)
    print("Saved the credentials to Windows Credential Manager and the settings to "
          f"{CONFIG_PATH.name}.")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Collect client data from Aruba Central")
    parser.add_argument("--setup", action="store_true",
                        help="store the API credentials and base URL, and test them")
    args = parser.parse_args()
    try:
        setup() if args.setup else collect()
    except (CentralError, ValueError) as e:
        print(f"Aruba Central collection failed: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nStopped (Ctrl-C).", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(130)
