#!/usr/bin/env python3
"""
LibreNMS collector for the Tripp Lite UPS wall view (?view=ups on the dashboard).

Every run writes one file, stamped with the time the run started:

    data_librenms\\ups_YYYY-MM-DD_HH-MM.json
        devices   one entry per UPS: its name, up/down status, uptime, location, and
            availability   LibreNMS's availability (SLA) % over 1, 7, 30 and 365 days
            sensors        its temperature and humidity sensors, with LibreNMS's limits

build_db.py --source ups loads these into their own database (ups.db).

One-time setup (stores the API token in Windows Credential Manager):
    python C_LOGS_librenms.py --setup

Normal run (Timer.py does this every 15 minutes):
    python C_LOGS_librenms.py

The API token is read from the environment first (LIBRENMS_TOKEN), then Windows Credential
Manager. Create it in LibreNMS under Settings (gear) > API > API Settings > Create API access
token. A token for a read-only ("Normal" or "Global Read") user is enough.

librenms_config.json (written by --setup, next to this script) holds the non-secret settings:
    base_url      the LibreNMS address, e.g. https://librenms.example.com
    cert_sha256   the pinned certificate fingerprint, when LibreNMS uses a self-signed one
    ca_bundle     or: a CA certificate file (.pem) that signed LibreNMS's certificate
    allow_http    true only if you accepted sending the token unencrypted during setup
    os            which LibreNMS OS types to collect (default ["poweralert"], the name LibreNMS
                  gives Tripp Lite PowerAlert UPS cards)
    group         or: the name of a LibreNMS device group to collect instead
    hostnames     or: a list of LibreNMS hostnames / device IDs to collect instead

API calls per poll: 1 or 2 for the devices, 1 for all sensors, plus 1 per UPS for
availability.

Exit code: 0 if the UPS list was collected, 1 if not (and then no file is written).
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
import getpass
import hashlib
import json
import os
import random
import socket
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from requests.adapters import HTTPAdapter

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "librenms_config.json"
DATA_DIR = HERE / "data_librenms"
KEYRING_SERVICE = "LibreNMSCollector"
KEYRING_USER = "api_token"

API = "/api/v0"
DEFAULT_OS = ["poweralert"]             # LibreNMS's OS name for Tripp Lite PowerAlert
SENSOR_CLASSES = ("temperature", "humidity")
TIMEOUT_S = (10, 30)                    # connect, read
MAX_ATTEMPTS = 3
MAX_UNREACHABLE = 3                     # abort remaining per-device calls if server stops answering
DEFAULT_WORKERS = 4                     # bounded concurrency for per-device availability calls
DEFAULT_MAX_RUN_S = 660                 # leave margin under Timer.py's 780s collector timeout
USER_AGENT = "WirelessCollector-LibreNMS/1.0"

# Only these device fields are saved. LibreNMS's device records can also hold SNMP
# community strings and SNMPv3 passwords, which must never be written to disk.
DEVICE_FIELDS = ("device_id", "hostname", "sysName", "display", "hardware", "os", "version",
                 "serial", "location", "status", "status_reason", "uptime", "last_polled",
                 "disabled", "ignore")
SENSOR_FIELDS = ("sensor_id", "device_id", "sensor_class", "sensor_descr", "group",
                 "sensor_current", "sensor_limit", "sensor_limit_warn", "sensor_limit_low",
                 "sensor_limit_low_warn", "lastupdate")


class LibreNMSError(Exception):
    """A LibreNMS failure, with a message that is safe to print (never holds the token)."""


class NotFound(LibreNMSError):
    """HTTP 404: LibreNMS's answer for 'nothing here' as well as for unknown endpoints."""


class Unreachable(LibreNMSError):
    """LibreNMS did not answer at all (connection/timeout failure)."""


# --------------------------------------------------------------------------- #
# Settings and credentials
# --------------------------------------------------------------------------- #
def normalise_base_url(value, allow_http=False):
    """'librenms.example.com' or a full URL, without /api/v0 or a trailing slash."""
    value = value.strip().rstrip("/")
    if not value:
        raise LibreNMSError("The LibreNMS address is empty.")
    if "://" not in value:
        value = f"https://{value}"
    if value.lower().endswith(API):
        value = value[:-len(API)]
    parts = urlsplit(value)
    if not parts.hostname or parts.scheme not in ("http", "https"):
        raise LibreNMSError(f"Not a web address: {value}")
    if parts.scheme == "http" and not allow_http and not is_local(parts.hostname):
        raise LibreNMSError(f"The LibreNMS address must start with https://, so the API token "
                            f"is never sent unencrypted (got: {value}). Run --setup to change it.")
    return value


def is_local(host):
    return host in ("127.0.0.1", "localhost", "::1")


def check_workers(value):
    try:
        return max(1, min(8, int(value)))
    except (TypeError, ValueError):
        raise LibreNMSError(f"\"workers\" in {CONFIG_PATH.name} should be a whole number from 1 to 8 "
                            f"(got: {value!r}).")


def resolve_ca_bundle(ca_bundle):
    if not ca_bundle:
        return None
    path = Path(ca_bundle)
    if not path.is_absolute():
        path = HERE / path
    if not path.is_file():
        raise LibreNMSError(f"ca_bundle in {CONFIG_PATH.name} points to a file that does not "
                            f"exist: {path}")
    return str(path)


def load_config():
    if not CONFIG_PATH.exists():
        raise LibreNMSError("LibreNMS is not set up yet. Run:  python C_LOGS_librenms.py --setup")
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except ValueError as e:
        raise LibreNMSError(f"{CONFIG_PATH.name} is not valid JSON: {e}")
    if not isinstance(config, dict):
        raise LibreNMSError(f"{CONFIG_PATH.name} must contain a JSON object.")
    config["base_url"] = normalise_base_url(config.get("base_url", ""),
                                            config.get("allow_http") is True)
    workers = config.get("workers")
    config["workers"] = check_workers(DEFAULT_WORKERS if workers is None else workers)
    return config


def _keyring():
    try:
        import keyring
    except ImportError:
        raise LibreNMSError("The 'keyring' package is missing. Run Install_Dependencies.bat, "
                            "or set LIBRENMS_TOKEN.")
    return keyring


def load_token():
    token = os.environ.get("LIBRENMS_TOKEN")
    if token:
        return token
    token = _keyring().get_password(KEYRING_SERVICE, KEYRING_USER)
    if not token:
        raise LibreNMSError("No LibreNMS API token was found for this Windows user. Run:  "
                            "python C_LOGS_librenms.py --setup  as the same user that runs "
                            "Timer.py.")
    return token


def atomic_write_json(path, payload, compact=False):
    """Write-then-rename, so a dashboard refresh can never load half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as file:
        if compact:
            json.dump(payload, file, separators=(",", ":"))
        else:
            json.dump(payload, file, indent=1)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# HTTPS: the normal certificate check, or a pinned self-signed certificate
# --------------------------------------------------------------------------- #
class PinnedCertAdapter(HTTPAdapter):
    """Accepts exactly one certificate, by its SHA-256 fingerprint (direct and via proxy)."""

    def __init__(self, fingerprint, **kwargs):
        self.fingerprint = fingerprint
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self.fingerprint
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self.fingerprint
        return super().proxy_manager_for(*args, **kwargs)


def server_fingerprint(base_url):
    """SHA-256 fingerprint of the certificate the server presents right now."""
    parts = urlsplit(base_url)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((parts.hostname, parts.port or 443), timeout=10) as sock:
        with context.wrap_socket(sock, server_hostname=parts.hostname) as tls:
            der = tls.getpeercert(binary_form=True)
    return hashlib.sha256(der).hexdigest()


def pretty_fingerprint(fp):
    return ":".join(fp[i:i + 2] for i in range(0, len(fp), 2)).upper()


# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #
def _retry_delay(attempt, response=None):
    """Seconds to wait before retry: honor Retry-After when sent, else exponential backoff + jitter."""
    if response is not None:
        ra = response.headers.get("Retry-After", "").strip()
        if ra.isdigit():
            return min(30, max(1, int(ra)))
        if ra:
            try:
                when = parsedate_to_datetime(ra)
                if when.tzinfo:
                    return min(30, max(1, int((when - datetime.now(timezone.utc)).total_seconds()) + 1))
            except (TypeError, ValueError):
                pass
    return min(30, 2 ** (attempt - 1)) + random.uniform(0, 1)


class LibreNMS:
    def __init__(self, base_url, token, cert_sha256=None, ca_bundle=None,
                 max_workers=DEFAULT_WORKERS, deadline=None):
        self.base_url = base_url
        self.calls = 0
        self.deadline = deadline
        self._lock = threading.Lock()
        self._pause_until = 0.0
        self.session = requests.Session()
        pool_size = max(4, int(max_workers) + 2)
        self.session.headers.update({
            "X-Auth-Token": token,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        if cert_sha256:
            self.verify = False         # the fingerprint check replaces CA verification
            self.session.verify = False
            self.session.mount("https://", PinnedCertAdapter(
                cert_sha256, pool_connections=pool_size, pool_maxsize=pool_size))
        else:
            adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
            self.session.mount("https://", adapter)
            self.session.mount("http://", adapter)
            self.verify = resolve_ca_bundle(ca_bundle) if ca_bundle else True
            self.session.verify = self.verify

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.session.close()

    def _pause_all(self, seconds):
        with self._lock:
            self._pause_until = max(self._pause_until, time.monotonic() + seconds)

    def _wait(self, seconds, stop_event=None):
        if seconds <= 0:
            return False
        if self.deadline is not None and time.monotonic() + seconds >= self.deadline:
            return True
        if stop_event is not None:
            return stop_event.wait(seconds)
        time.sleep(seconds)
        return False

    def get(self, path, params=None, stop_event=None):
        url = f"{self.base_url}{API}{path}"
        last = None
        last_unreachable = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if stop_event is not None and stop_event.is_set():
                raise Unreachable(f"{path} skipped (stopping)")
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise Unreachable(f"{path} skipped (run deadline reached)")
            with self._lock:
                wait_pause = self._pause_until - time.monotonic()
            if wait_pause > 0 and self._wait(wait_pause, stop_event):
                raise Unreachable(f"{path} skipped (stopping)")
            try:
                # No redirects: the token is a custom header, which requests would pass on
                # to wherever a redirect points, even a different server or plain http
                r = self.session.get(url, params=params, timeout=TIMEOUT_S,
                                     verify=self.verify, allow_redirects=False)
            except requests.exceptions.SSLError as e:
                if "ingerprint" in str(e):
                    raise LibreNMSError(
                        "LibreNMS's certificate has CHANGED since setup, so nothing was sent. "
                        "If it was renewed on purpose, run  python C_LOGS_librenms.py --setup  "
                        "again to trust the new one.")
                raise LibreNMSError(
                    f"LibreNMS's certificate is not trusted ({type(e).__name__}). Run  "
                    "python C_LOGS_librenms.py --setup  to pin it.")
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last = f"{type(e).__name__}: {e}"
                last_unreachable = True
                if attempt < MAX_ATTEMPTS and self._wait(_retry_delay(attempt), stop_event):
                    break
                continue
            except requests.exceptions.RequestException as e:
                last = f"{type(e).__name__}: {e}"
                last_unreachable = False
                if attempt < MAX_ATTEMPTS and self._wait(_retry_delay(attempt), stop_event):
                    break
                continue

            with self._lock:
                self.calls += 1

            if r.status_code == 429 or r.status_code in (502, 503, 504):
                # Rate-limiting or gateway errors are server-wide: pause all workers and trip
                # the circuit breaker rather than hammering every remaining UPS.
                delay = _retry_delay(attempt, r)
                self._pause_all(delay)
                last = f"HTTP {r.status_code} from {path}"
                last_unreachable = True
                if attempt < MAX_ATTEMPTS and self._wait(delay, stop_event):
                    break
                continue
            if r.status_code >= 500:
                last = f"HTTP {r.status_code} from {path}"
                last_unreachable = False
                if attempt < MAX_ATTEMPTS and self._wait(_retry_delay(attempt, r), stop_event):
                    break
                continue
            if r.status_code in (401, 403):
                raise LibreNMSError(f"LibreNMS refused the API token (HTTP {r.status_code}). "
                                    "Run  python C_LOGS_librenms.py --setup  with a valid token.")
            if 300 <= r.status_code < 400:
                raise LibreNMSError(f"LibreNMS redirected {path} to "
                                    f"{r.headers.get('Location', '?')}. Run --setup with that "
                                    "address instead.")
            body = self._json(r, path)
            if r.status_code == 404:
                raise NotFound(_message(body) or f"{path} not found")
            if r.status_code >= 400 or body.get("status") == "error":
                raise LibreNMSError(f"{path}: HTTP {r.status_code}: "
                                    f"{_message(body) or 'error'}")
            return body
        err_cls = Unreachable if last_unreachable else LibreNMSError
        raise err_cls(f"{path} failed after {MAX_ATTEMPTS} attempts ({last})")

    @staticmethod
    def _json(r, path):
        try:
            body = r.json()
        except ValueError:
            raise LibreNMSError(f"{path}: HTTP {r.status_code}, not a JSON reply. Is the "
                                "address the LibreNMS web address?")
        # Some endpoints (device groups) wrap the reply in a one-item list
        if isinstance(body, list) and len(body) == 1 and isinstance(body[0], dict):
            body = body[0]
        if not isinstance(body, dict):
            raise LibreNMSError(f"{path}: unexpected reply ({type(body).__name__})")
        return body


def _message(body):
    return str(body.get("message") or "").strip()[:200]


def as_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def as_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #
def list_devices(api, config):
    """The UPS devices to collect, chosen by hostnames, device group or OS (in that order)."""
    hostnames = [str(h).strip() for h in config.get("hostnames") or [] if str(h).strip()]
    group = str(config.get("group") or "").strip()
    found = []
    if hostnames:
        for host in hostnames:
            try:
                found += api.get(f"/devices/{quote(host, safe='')}").get("devices") or []
            except NotFound:
                print(f"Warning - LibreNMS has no device named {host}")
    elif group:
        try:
            members = api.get(f"/devicegroups/{quote(group, safe='')}").get("devices") or []
        except NotFound:
            raise LibreNMSError(f"LibreNMS has no device group named '{group}' (or it is empty).")
        wanted = sorted({as_int(d.get("device_id")) for d in members
                         if isinstance(d, dict) and as_int(d.get("device_id")) is not None})
        # Fetch member devices directly for small groups so we don't download every device
        # (and SNMP credential field) in LibreNMS just to filter down to a few UPSes
        if len(wanted) <= 25:
            for dev_id in wanted:
                try:
                    found += api.get(f"/devices/{dev_id}").get("devices") or []
                except NotFound:
                    pass
        else:
            wanted_set = set(wanted)
            found = [d for d in api.get("/devices", {"type": "all"}).get("devices") or []
                     if as_int(d.get("device_id")) in wanted_set]
    else:
        for os_name in config.get("os") or DEFAULT_OS:
            try:
                found += api.get("/devices", {"type": "os", "query": os_name}).get("devices") or []
            except NotFound:
                pass

    devices, seen = [], set()
    for d in found:
        dev_id = as_int(d.get("device_id")) if isinstance(d, dict) else None
        if dev_id is None or dev_id in seen or str(d.get("disabled")) in ("1", "True", "true"):
            continue
        seen.add(dev_id)
        device = {k: d.get(k) for k in DEVICE_FIELDS}
        device["device_id"] = dev_id
        device["name"] = device_name(d)
        devices.append(device)
    return devices


def device_name(d):
    """LibreNMS's display name, unless it's a template like '{{ $sysName }}'."""
    for key in ("display", "sysName", "hostname"):
        value = str(d.get(key) or "").strip()
        if value and "{{" not in value:
            return value
    return f"device {d.get('device_id')}"


def slim_sensor(s):
    out = {k: s.get(k) for k in SENSOR_FIELDS}
    out["sensor_id"], out["device_id"] = as_int(s.get("sensor_id")), as_int(s.get("device_id"))
    for k in ("sensor_current", "sensor_limit", "sensor_limit_warn", "sensor_limit_low",
              "sensor_limit_low_warn"):
        out[k] = as_float(s.get(k))
    return out


def wanted_sensor(s, ids):
    return (isinstance(s, dict) and as_int(s.get("device_id")) in ids
            and str(s.get("sensor_class") or "").lower() in SENSOR_CLASSES
            and str(s.get("sensor_deleted") or "0") in ("0", "False", "false"))


def collect_sensors(api, devices, problems):
    """Every temperature and humidity sensor of these devices. Requests only the wanted
    sensor classes first to avoid downloading every sensor in LibreNMS, falling back to the
    unfiltered endpoint and finally per-device endpoints on older LibreNMS versions."""
    ids = {d["device_id"] for d in devices}
    # 1. Try class-filtered bulk endpoints (/resources/sensors/temperature, .../humidity)
    filtered, class_supported = [], True
    for cls in SENSOR_CLASSES:
        try:
            rows = api.get(f"/resources/sensors/{cls}").get("sensors") or []
            filtered.extend(slim_sensor(s) for s in rows if wanted_sensor(s, ids))
        except NotFound:
            class_supported = False
            break
    if class_supported:
        return filtered

    # 2. Fall back to unfiltered bulk endpoint
    try:
        everything = api.get("/resources/sensors").get("sensors") or []
        return [slim_sensor(s) for s in everything if wanted_sensor(s, ids)]
    except NotFound:
        pass

    # 3. Legacy per-device fallback with circuit breaker
    sensors = []
    unreachable_in_a_row = 0
    for d in devices:
        if unreachable_in_a_row >= MAX_UNREACHABLE:
            problems[f"{d['name']} sensors"] = (
                f"skipped: LibreNMS did not answer the last {MAX_UNREACHABLE} requests")
            continue
        for cls in SENSOR_CLASSES:
            base = f"/devices/{d['device_id']}/health/device_{cls}"
            try:
                listed = api.get(base).get("graphs") or []
                unreachable_in_a_row = 0
            except NotFound:
                unreachable_in_a_row = 0
                continue                        # this UPS has no sensor of this kind
            except Unreachable as e:
                unreachable_in_a_row += 1
                problems[f"{d['name']} {cls}"] = str(e)
                if unreachable_in_a_row >= MAX_UNREACHABLE:
                    break
                continue
            except LibreNMSError as e:
                unreachable_in_a_row = 0
                problems[f"{d['name']} {cls}"] = str(e)
                continue
            for item in listed:
                sensor_id = as_int(item.get("sensor_id")) if isinstance(item, dict) else None
                if sensor_id is None:
                    continue
                try:
                    detail = api.get(f"{base}/{sensor_id}").get("graphs") or []
                    unreachable_in_a_row = 0
                except Unreachable as e:
                    unreachable_in_a_row += 1
                    problems[f"{d['name']} sensor {sensor_id}"] = str(e)
                    if unreachable_in_a_row >= MAX_UNREACHABLE:
                        break
                    continue
                except LibreNMSError as e:
                    unreachable_in_a_row = 0
                    problems[f"{d['name']} sensor {sensor_id}"] = str(e)
                    continue
                sensors += [slim_sensor(s) for s in detail if wanted_sensor(s, ids)]
    return sensors


def collect_availability_all(api, devices, problems, max_workers=DEFAULT_WORKERS):
    """Fetch per-UPS availability concurrently with a circuit breaker on server outage."""
    results = {}
    state_lock = threading.Lock()
    stop_event = threading.Event()
    unreachable_in_a_row = 0

    def fetch_one(device):
        nonlocal unreachable_in_a_row
        dev_id = device["device_id"]
        if stop_event.is_set():
            with state_lock:
                problems[f"{device['name']} availability"] = (
                    f"skipped: LibreNMS did not answer the last {MAX_UNREACHABLE} devices")
                results[dev_id] = []
            return
        try:
            rows = api.get(f"/devices/{dev_id}/availability", stop_event=stop_event).get("availability") or []
            parsed = [{"duration": as_int(r.get("duration")),
                       "availability_perc": as_float(r.get("availability_perc"))}
                      for r in rows if isinstance(r, dict)]
            with state_lock:
                unreachable_in_a_row = 0
                results[dev_id] = parsed
        except Unreachable as e:
            with state_lock:
                problems[f"{device['name']} availability"] = str(e)
                results[dev_id] = []
                unreachable_in_a_row += 1
                if unreachable_in_a_row >= MAX_UNREACHABLE:
                    stop_event.set()
        except LibreNMSError as e:
            with state_lock:
                unreachable_in_a_row = 0
                problems[f"{device['name']} availability"] = str(e)
                results[dev_id] = []

    workers = max(1, min(8, int(max_workers)))
    if workers > 1 and len(devices) > 1:
        pool = ThreadPoolExecutor(max_workers=workers)
        interrupted = False
        try:
            list(pool.map(fetch_one, devices))
        except KeyboardInterrupt:
            interrupted = True
            stop_event.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            if not interrupted:
                pool.shutdown()
    else:
        for device in devices:
            fetch_one(device)
    return results


def collect():
    run_started = time.monotonic()
    started = datetime.now()
    config = load_config()
    workers = config["workers"]
    max_run_s = max(60, int(config.get("max_run_seconds", DEFAULT_MAX_RUN_S)))
    with LibreNMS(config["base_url"], load_token(), config.get("cert_sha256"),
                  config.get("ca_bundle"), max_workers=workers,
                  deadline=run_started + max_run_s) as api:
        devices = list_devices(api, config)
        problems = {}
        sensors = collect_sensors(api, devices, problems) if devices else []
        sensors_by_device = {}
        for s in sensors:
            sensors_by_device.setdefault(s["device_id"], []).append(s)
        avail_by_device = collect_availability_all(api, devices, problems, max_workers=workers) \
            if devices else {}
        for device in devices:
            device["availability"] = avail_by_device.get(device["device_id"], [])
            device["sensors"] = sensors_by_device.get(device["device_id"], [])
        api_calls = api.calls

    out = DATA_DIR / f"ups_{started:%Y-%m-%d_%H-%M}.json"
    if out.exists():
        out = DATA_DIR / f"ups_{started:%Y-%m-%d_%H-%M-%S}.json"
        if out.exists():
            out = DATA_DIR / f"ups_{started:%Y-%m-%d_%H-%M-%S}_{os.getpid()}.json"
    atomic_write_json(out, {"collected_at": started.strftime("%Y-%m-%d %H:%M:%S"),
                            "devices": devices, "errors": problems}, compact=True)
    down = sum(1 for d in devices if str(d.get("status")) in ("0", "False", "false"))
    print(f"Found {len(devices)} UPS devices ({down} down), {len(sensors)} temperature / "
          f"humidity sensors")
    print(f"Exported file: {out}")
    if not devices:
        print("Warning - no devices matched. Run  python C_LOGS_librenms.py --setup  to choose "
              "which devices to collect.")
    for name, problem in problems.items():
        print(f"Warning - {name}: {problem}")
    print(f"API calls this run: {api_calls}")


# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #
def ask_yes(prompt):
    return input(prompt).strip().lower() in ("y", "yes")


def setup_tls(config):
    """Check LibreNMS's certificate. A self-signed one can be pinned by its fingerprint.
    A hand-configured "ca_bundle" is preserved when the certificate verifies against it."""
    config.pop("cert_sha256", None)
    ca_bundle = config.pop("ca_bundle", None)
    if ca_bundle:
        try:
            ca_path = resolve_ca_bundle(ca_bundle)
            requests.get(config["base_url"] + "/", timeout=TIMEOUT_S, allow_redirects=False,
                         verify=ca_path)
            config["ca_bundle"] = ca_bundle
            print(f"LibreNMS's certificate is trusted through \"ca_bundle\" ({ca_bundle}), which is kept.")
            return
        except requests.exceptions.SSLError:
            print(f"LibreNMS's certificate was not signed by \"ca_bundle\" ({ca_bundle}).")
        except requests.exceptions.RequestException as e:
            raise LibreNMSError(f"Could not reach {config['base_url']}: {type(e).__name__}: {e}")
        except (LibreNMSError, OSError) as e:
            print(f"\"ca_bundle\" ({ca_bundle}) could not be used: {e}")
    try:
        requests.get(config["base_url"] + "/", timeout=TIMEOUT_S, allow_redirects=False, verify=True)
        print("LibreNMS's certificate is trusted by this PC.")
        return
    except requests.exceptions.SSLError:
        pass
    except requests.exceptions.RequestException as e:
        raise LibreNMSError(f"Could not reach {config['base_url']}: {type(e).__name__}: {e}")

    print("\nLibreNMS's certificate is not signed by an authority this PC trusts (it is "
          "probably self-signed).")
    try:
        fingerprint = server_fingerprint(config["base_url"])
    except OSError as e:
        raise LibreNMSError(f"Could not read the certificate: {e}")
    print(f"Its SHA-256 fingerprint is:\n  {pretty_fingerprint(fingerprint)}")
    print(f"To check it, open {config['base_url']} in a browser and compare it with the "
          "certificate's SHA-256 fingerprint.")
    if not ask_yes("Trust this exact certificate? [y/N]: "):
        raise LibreNMSError("Not trusted. Nothing was saved. (Or put the CA certificate that "
                            "signed it in librenms_config.json as \"ca_bundle\".)")
    config["cert_sha256"] = fingerprint


def choose_devices(api, config):
    everything = api.get("/devices", {"type": "all"}).get("devices") or []
    by_os = {}
    for d in everything:
        by_os.setdefault(str(d.get("os") or "?"), []).append(d)
    tripp = sorted(n for n in by_os if n.startswith("poweralert") or "tripp" in n.lower())
    print(f"\nLibreNMS has {len(everything)} devices.")
    if tripp:
        for n in tripp:
            names = ", ".join(device_name(d) for d in by_os[n][:5])
            more = f" +{len(by_os[n]) - 5} more" if len(by_os[n]) > 5 else ""
            print(f"  OS {n}: {len(by_os[n])} devices ({names}{more})")
    else:
        print("None are detected as Tripp Lite (OS 'poweralert'). OS types in LibreNMS:")
        print("  " + ", ".join(f"{n} ({len(v)})" for n, v in sorted(by_os.items())))

    default = tripp or config.get("os") or DEFAULT_OS
    print("\nWhich devices should be collected?")
    print(f"  Enter               OS {', '.join(default)}")
    print("  os:NAME[,NAME]      other LibreNMS OS types")
    print("  group:NAME          a LibreNMS device group")
    print("  host:NAME[,NAME]    these hostnames")
    answer = input("> ").strip()
    for key in ("os", "group", "hostnames"):
        config.pop(key, None)
    kind, _, value = answer.partition(":")
    values = [v.strip() for v in value.split(",") if v.strip()]
    if not answer:
        config["os"] = list(default)
    elif kind.lower() == "os" and values:
        config["os"] = values
    elif kind.lower() == "group" and value.strip():
        config["group"] = value.strip()
    elif kind.lower() in ("host", "hosts", "hostname", "hostnames") and values:
        config["hostnames"] = values
    else:
        raise LibreNMSError(f"Didn't understand '{answer}'. Nothing was saved.")


def setup():
    print("LibreNMS setup (Tripp Lite UPS wall view)\n")
    print("Create the API token in LibreNMS: Settings (gear) > API > API Settings > "
          "Create API access token.\n")

    config = {}
    if CONFIG_PATH.exists():
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except ValueError:
            print(f"{CONFIG_PATH.name} is not valid JSON and will be replaced.")

    current = config.get("base_url")
    answer = input(f"LibreNMS address, e.g. https://librenms.example.com "
                   f"[{current or 'none'}]: ").strip() or current or ""
    config.pop("allow_http", None)
    try:
        config["base_url"] = normalise_base_url(answer)
    except LibreNMSError:
        url = normalise_base_url(answer, allow_http=True)
        if not url.lower().startswith("http://"):
            raise
        print("\nWARNING: this address is plain http. The API token would be sent "
              "unencrypted, so anyone on the network path could read it and use LibreNMS's API. "
              "Use https if LibreNMS supports it.")
        if input("Type  yes  to use http anyway: ").strip().lower() != "yes":
            raise LibreNMSError("Nothing was saved.")
        config["base_url"], config["allow_http"] = url, True

    if config["base_url"].startswith("https://"):
        setup_tls(config)

    token = getpass.getpass("API token (hidden): ").strip()
    if not token:
        raise LibreNMSError("The API token is required.")

    print("\nTesting the connection...")
    with LibreNMS(config["base_url"], token, config.get("cert_sha256"), config.get("ca_bundle")) as api:
        choose_devices(api, config)
        devices = list_devices(api, config)
    print(f"Connected. {len(devices)} devices match: "
          + ", ".join(d["name"] for d in devices[:10]) + (" ..." if len(devices) > 10 else ""))

    _keyring().set_password(KEYRING_SERVICE, KEYRING_USER, token)
    atomic_write_json(CONFIG_PATH, config)
    print("Saved the token to Windows Credential Manager and the settings to "
          f"{CONFIG_PATH.name}.")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Collect Tripp Lite UPS data from LibreNMS")
    parser.add_argument("--setup", action="store_true",
                        help="store the API token and LibreNMS address, and test them")
    args = parser.parse_args()
    try:
        setup() if args.setup else collect()
    except LibreNMSError as e:
        print(f"LibreNMS collection failed: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nStopped (Ctrl-C).", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(130)
