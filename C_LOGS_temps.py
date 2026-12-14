#!/usr/bin/env python3
"""
PathSolutions collector for the temperature view: the temperature probes in the server rooms
and closets, as PathSolutions TotalView graphs them.

Every run writes one file, stamped with the time the run started:

    data_temps\\temps_YYYY-MM-DD_HH-MM.json
        collected_at   when the run started
        duration       how far back each device's graph data goes (e.g. 1h)
        devices        one entry per device: its ID, name, group, whether the poll worked
                       (ok / error), and data, PathSolutions's samples exactly as it sent them

build_db.py --source temps loads these into their own database (temps.db).

One-time setup (stores the API token in Windows Credential Manager):
    python C_LOGS_temps.py --setup

Normal run (Timer.py does this every 15 minutes):
    python C_LOGS_temps.py

The API token is read from the environment first (TEMPS_API_TOKEN), then Windows Credential
Manager. It is the bearer token PathSolutions issues for its REST API.

The devices to poll are listed in the temp_devices folder, one text file per group. The group
shown on the dashboard is the file name: temp_devices\\Main.txt is "Main", Branch.txt is "Branch".
One device per line, as  device_id:friendly name  (PathSolutions's device ID, then the name to
show). Blank lines, lines without a ':' and lines starting with # are ignored. To add a group,
add a file; to add a device, add a line. No setup is needed afterwards.

temps_config.json (written by --setup, next to this script) holds the non-secret settings:
    base_url      the PathSolutions address, e.g. https://pathsolutions.example.com
    cert_sha256   the pinned certificate fingerprint, when PathSolutions uses a self-signed one
    ca_bundle     or: a CA certificate file (.pem) that signed PathSolutions's certificate
    allow_http    true only if you accepted sending the token unencrypted during setup
    device_files  which files in temp_devices to poll, e.g. ["Main.txt"] (default: all *.txt)
    duration      how much graph data to ask for per device (default "1h"; if your PathSolutions
                  server accepts shorter windows like "30m", setting that cuts overlap traffic).
                  Runs are 15 minutes apart; build_db.py keeps each sample once.
    workers       concurrent worker threads for polling devices, 1-8 (default 4)

The certificate is always checked. If a run fails with "certificate is not trusted"
(CERTIFICATE_VERIFY_FAILED), run --setup to pin PathSolutions's certificate, or set
"ca_bundle" to the CA certificate that signed it.

API calls per poll: 1 per device (up to 3 tries in all if one fails; once 3 devices in a row
get no answer from the server at all, the rest are skipped for this run).

Exit code: 0 if at least one device was collected, 1 if none were (and then no file is
written, so a failed run can never look like every probe went quiet).
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
import getpass
import hashlib
import json
import os
import random
import re
import socket
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "temps_config.json"
DATA_DIR = HERE / "data_temps"
DEVICES_DIR = HERE / "temp_devices"
KEYRING_SERVICE = "PathSolutionsTempCollector"
KEYRING_USER = "api_token"
TOKEN_ENV = "TEMPS_API_TOKEN"

ENDPOINT = "/api/DevicesGraphData.json"
OID_NAME = "Temperature"
DEFAULT_DURATION = "1h"
TIMEOUT_S = (10, 30)                    # connect, read
MAX_ATTEMPTS = 3
MAX_UNREACHABLE = 3     # give up the run after this many devices in a row fail server-wide
DEFAULT_WORKERS = 4     # bounded concurrency across temperature probes
DEFAULT_MAX_RUN_S = 660 # leave margin under Timer.py's 780s collector timeout
MIN_CALL_GAP_S = 0.05   # light pacing (<= 20 req/s) so workers don't burst-flood the server
USER_AGENT = "WirelessCollector-Temps/1.0"


class TempsError(Exception):
    """A failure that stops the whole run, with a message that is safe to print (never holds
    the token)."""


class DeviceError(Exception):
    """One device failed; the others are still polled."""


class Unreachable(DeviceError):
    """The server didn't answer at all (not just an error for this one device)."""


# --------------------------------------------------------------------------- #
# Settings, credentials and device lists
# --------------------------------------------------------------------------- #
def normalise_base_url(value, allow_http=False):
    """'pathsolutions.example.com' or a full URL, without /api/... or a trailing slash."""
    value = value.strip().rstrip("/")
    if not value:
        raise TempsError("The PathSolutions address is empty.")
    if "://" not in value:
        value = f"https://{value}"
    for suffix in (ENDPOINT, "/api"):
        if value.lower().endswith(suffix.lower()):
            value = value[:-len(suffix)]
    parts = urlsplit(value)
    if not parts.hostname or parts.scheme not in ("http", "https"):
        raise TempsError(f"Not a web address: {value}")
    if parts.scheme == "http" and not allow_http and not is_local(parts.hostname):
        raise TempsError(f"The PathSolutions address must start with https://, so the API token "
                         f"is never sent unencrypted (got: {value}). Run --setup to change it.")
    return value


def is_local(host):
    return host in ("127.0.0.1", "localhost", "::1")


def resolve_ca_bundle(ca_bundle):
    if not ca_bundle:
        return None
    path = Path(ca_bundle)
    if not path.is_absolute():
        path = HERE / path
    if not path.is_file():
        raise TempsError(f"ca_bundle in {CONFIG_PATH.name} points to a file that does not "
                         f"exist: {path}")
    return str(path)


def load_config():
    if not CONFIG_PATH.exists():
        raise TempsError("PathSolutions is not set up yet. Run:  python C_LOGS_temps.py --setup")
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except ValueError as e:
        raise TempsError(f"{CONFIG_PATH.name} is not valid JSON: {e}")
    if not isinstance(config, dict):
        raise TempsError(f"{CONFIG_PATH.name} must contain a JSON object.")
    config["base_url"] = normalise_base_url(config.get("base_url", ""),
                                            config.get("allow_http") is True)
    config["duration"] = check_duration(config.get("duration") or DEFAULT_DURATION)
    workers = config.get("workers")
    config["workers"] = check_workers(DEFAULT_WORKERS if workers is None else workers)
    return config


def check_workers(value):
    """"workers" as a whole number, kept within 1-8."""
    try:
        return max(1, min(8, int(value)))
    except (TypeError, ValueError):
        raise TempsError(f"\"workers\" in {CONFIG_PATH.name} should be a whole number from 1 to 8 "
                         f"(got: {value!r}).")


def check_duration(value):
    value = str(value).strip()
    if not re.fullmatch(r"\d+[A-Za-z]+", value):
        raise TempsError(f"\"duration\" in {CONFIG_PATH.name} should look like 1h (got: {value}).")
    return value


def _keyring():
    try:
        import keyring
    except ImportError:
        raise TempsError("The 'keyring' package is missing. Run Install_Dependencies.bat, "
                         f"or set {TOKEN_ENV}.")
    return keyring


def load_token():
    token = os.environ.get(TOKEN_ENV)
    if token:
        return token
    token = _keyring().get_password(KEYRING_SERVICE, KEYRING_USER)
    if not token:
        raise TempsError("No PathSolutions API token was found for this Windows user. Run:  "
                         "python C_LOGS_temps.py --setup  as the same user that runs Timer.py.")
    return token


def atomic_write_json(path, payload, compact=False):
    """Write-then-rename, so a dashboard refresh can never load half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # The process ID makes the temporary name unique, so two runs at once can't collide
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as file:
        if compact:
            json.dump(payload, file, separators=(",", ":"))
        else:
            json.dump(payload, file, indent=1)
    os.replace(tmp, path)


def decode_text(raw):
    """Bytes from a file or the API as text. PowerShell and some PathSolutions versions write
    UTF-16 (with or without a byte order mark) instead of UTF-8."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if len(raw) >= 2 and (raw[0] == 0) != (raw[1] == 0):       # UTF-16 without a BOM
        return raw.decode("utf-16-be" if raw[0] == 0 else "utf-16-le")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Not UTF-8: most likely a file saved by Notepad or Excel in the Windows code page.
        # (latin-1 would turn its curly quotes and dashes into invisible control characters.)
        return raw.decode("cp1252", errors="replace")


def device_files(config):
    """The device list files to poll: those named in the config, else every *.txt."""
    if not DEVICES_DIR.is_dir():
        raise TempsError(f"The device list folder is missing: {DEVICES_DIR}")
    wanted = config.get("device_files")
    if not wanted:
        return sorted(DEVICES_DIR.glob("*.txt"), key=lambda p: p.name.lower())
    if isinstance(wanted, str):         # "Main" written by hand instead of ["Main"]
        wanted = [wanted]
    files = []
    for name in wanted:
        name = str(name).strip()
        path = DEVICES_DIR / (name if name.lower().endswith(".txt") else f"{name}.txt")
        if path.parent != DEVICES_DIR:
            raise TempsError(f"\"device_files\" must be file names in {DEVICES_DIR.name} "
                             f"(got: {name}).")
        if not path.is_file():
            raise TempsError(f"{CONFIG_PATH.name} lists {name}, but {path} doesn't exist.")
        files.append(path)
    return files


def read_device_file(path):
    """[(device_id, name)] from one  device_id:friendly name  file."""
    devices = []
    for line in decode_text(path.read_bytes()).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        device_id, _, name = line.partition(":")
        device_id, name = device_id.strip(), name.strip()
        if device_id:
            devices.append((device_id, name or device_id))
    return devices


def list_devices(config):
    """Every device to poll, as dicts with device_id, name and group (the file's name)."""
    devices, seen = [], {}
    for path in device_files(config):
        group = path.stem
        for device_id, name in read_device_file(path):
            if device_id in seen:
                print(f"Warning - device {device_id} ({name}) is listed in both {seen[device_id]} "
                      f"and {path.name}; polled once, as {seen[device_id]}")
                continue
            seen[device_id] = path.name
            devices.append({"device_id": device_id, "name": name, "group": group})
    return devices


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
    """Honor Retry-After when present, else exponential backoff with jitter."""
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


class PathSolutions:
    def __init__(self, base_url, token, cert_sha256=None, ca_bundle=None,
                 duration=DEFAULT_DURATION, max_workers=DEFAULT_WORKERS, deadline=None):
        self.base_url = base_url
        self.duration = duration
        self.calls = 0
        self.deadline = deadline
        self._lock = threading.Lock()
        self._last_call = 0.0
        self._pause_until = 0.0
        self.session = requests.Session()
        pool_size = max(4, int(max_workers) + 2)
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        if cert_sha256:
            self.verify = False         # the fingerprint check replaces it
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

    def _wait(self, seconds, stop_event=None):
        """Wait up to `seconds`, returning True early if stop_event fires or deadline passes."""
        if seconds <= 0:
            return False
        if self.deadline is not None and time.monotonic() + seconds >= self.deadline:
            return True
        if stop_event is not None:
            return stop_event.wait(seconds)
        time.sleep(seconds)
        return False

    def _pace(self, stop_event=None):
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._pause_until, self._last_call + MIN_CALL_GAP_S)
            self._last_call = scheduled
        wait = scheduled - now
        return self._wait(wait, stop_event)

    def _pause_all(self, seconds):
        with self._lock:
            self._pause_until = max(self._pause_until, time.monotonic() + seconds)

    def graph_data(self, device_id, should_stop=None, stop_event=None):
        """One device's temperature samples: the API's "data" list, unmodified.
        should_stop / stop_event: stop waiting or retrying immediately when the run gives up."""
        params = {"d": device_id, "OidName": OID_NAME, "Duration": self.duration}
        last = None

        def stopped():
            return ((stop_event is not None and stop_event.is_set())
                    or (should_stop is not None and should_stop())
                    or (self.deadline is not None and time.monotonic() >= self.deadline))

        for attempt in range(1, MAX_ATTEMPTS + 1):
            if last is not None and stopped():
                break
            if self._pace(stop_event):
                last = last or Unreachable("stopped before request")
                break
            if stopped():
                last = last or Unreachable("stopped before request")
                break
            try:
                # No redirects: a redirect would mean the address is wrong, and the token should
                # only ever go to the server named in the config
                r = self.session.get(f"{self.base_url}{ENDPOINT}", params=params,
                                     timeout=TIMEOUT_S, verify=self.verify, allow_redirects=False)
            except requests.exceptions.SSLError as e:
                if "ingerprint" in str(e):
                    raise TempsError(
                        "PathSolutions's certificate has CHANGED since setup, so nothing was "
                        "sent. If it was renewed on purpose, run  python C_LOGS_temps.py --setup  "
                        "again to trust the new one.")
                reason = "CERTIFICATE_VERIFY_FAILED" if "CERTIFICATE_VERIFY_FAILED" in str(e) \
                    else type(e).__name__
                raise TempsError(
                    f"PathSolutions's certificate is not trusted by this PC ({reason}). Run  "
                    "python C_LOGS_temps.py --setup  to pin it, or set \"ca_bundle\" in "
                    f"{CONFIG_PATH.name} to the CA certificate (.pem) that signed it.")
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last = Unreachable(f"could not reach PathSolutions ({type(e).__name__})")
                if attempt < MAX_ATTEMPTS and self._wait(_retry_delay(attempt), stop_event):
                    break
                continue
            except requests.exceptions.RequestException as e:
                last = DeviceError(f"{type(e).__name__}: {str(e)[:200]}")
                if attempt < MAX_ATTEMPTS and self._wait(_retry_delay(attempt), stop_event):
                    break
                continue

            with self._lock:
                self.calls += 1

            if r.status_code in (401, 403):
                raise TempsError(f"PathSolutions refused the API token (HTTP {r.status_code}). "
                                 "Run  python C_LOGS_temps.py --setup  with a valid token.")
            if 300 <= r.status_code < 400:
                raise TempsError(f"PathSolutions redirected the API to "
                                 f"{r.headers.get('Location', '?')}. Run --setup with that "
                                 "address instead.")
            if r.status_code == 429 or r.status_code in (502, 503, 504):
                # Rate-limiting or gateway errors affect the whole server: pause all workers
                # and treat as Unreachable so the circuit breaker stops hammering the server.
                delay = _retry_delay(attempt, r)
                self._pause_all(delay)
                last = Unreachable(f"HTTP {r.status_code}")
                if attempt < MAX_ATTEMPTS and self._wait(delay, stop_event):
                    break
                continue
            if r.status_code >= 500:
                last = DeviceError(f"HTTP {r.status_code}")
                if attempt < MAX_ATTEMPTS and self._wait(_retry_delay(attempt, r), stop_event):
                    break
                continue
            if r.status_code >= 400:
                raise DeviceError(f"HTTP {r.status_code}")
            return parse_reply(r.content)
        raise last


def parse_reply(content):
    """The "data" list from a reply. Tolerates quirks in PathSolutions replies: UTF-16 or a byte
    order mark, and trailing commas before ] or }."""
    text = decode_text(content).strip()
    try:
        body = json.loads(text)
    except ValueError:
        try:
            body = json.loads(re.sub(r",\s*([\]}])", r"\1", text))
        except ValueError:
            raise DeviceError("the reply was not JSON")
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        raise DeviceError("the reply has no \"data\" list")
    return data


# --------------------------------------------------------------------------- #
# Collection
# --------------------------------------------------------------------------- #
def poll_all(api, devices, max_workers=DEFAULT_WORKERS):
    """Poll every device concurrently (bounded); one failing doesn't stop the others."""
    results = [
        {"device_id": d["device_id"], "name": d["name"], "group": d["group"],
         "ok": False, "error": None, "data": []}
        for d in devices
    ]
    state_lock = threading.Lock()
    stop_event = threading.Event()
    unreachable_in_a_row = 0
    given_up = None
    fatal_error = None

    def poll_one(idx_device):
        nonlocal unreachable_in_a_row, given_up, fatal_error
        idx, d = idx_device
        entry = results[idx]
        if stop_event.is_set():
            with state_lock:
                entry["error"] = given_up or "skipped"
            return
        try:
            data = api.graph_data(d["device_id"], stop_event.is_set, stop_event=stop_event)
            entry["data"] = data
            entry["ok"] = True
            with state_lock:
                unreachable_in_a_row = 0
        except TempsError as e:
            with state_lock:
                fatal_error = fatal_error or e
                given_up = given_up or str(e)
            stop_event.set()
        except Unreachable as e:
            entry["error"] = str(e)
            with state_lock:
                unreachable_in_a_row += 1
                if unreachable_in_a_row >= MAX_UNREACHABLE:
                    # The server is down or overloaded: don't wait out every timeout
                    given_up = given_up or (
                        f"skipped: PathSolutions did not answer the last "
                        f"{MAX_UNREACHABLE} devices")
                    stop_event.set()
        except DeviceError as e:
            entry["error"] = str(e)
            with state_lock:
                unreachable_in_a_row = 0

    workers = max(1, min(8, int(max_workers)))
    if workers > 1 and len(devices) > 1:
        pool = ThreadPoolExecutor(max_workers=workers)
        interrupted = False
        try:
            list(pool.map(poll_one, enumerate(devices)))
        except KeyboardInterrupt:
            # Ctrl-C: drop the devices not started yet, and tell the running ones not to retry
            interrupted = True
            stop_event.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            if not interrupted:
                pool.shutdown()
    else:
        for pair in enumerate(devices):
            poll_one(pair)
    if fatal_error is not None:
        raise fatal_error
    return results


def collect():
    run_started = time.monotonic()
    started = datetime.now()
    config = load_config()
    devices = list_devices(config)
    if not devices:
        raise TempsError(f"No devices are listed in {DEVICES_DIR} (one  device_id:name  per "
                         "line).")
    workers = config["workers"]
    max_run_s = max(60, int(config.get("max_run_seconds", DEFAULT_MAX_RUN_S)))
    with PathSolutions(config["base_url"], load_token(), config.get("cert_sha256"),
                       config.get("ca_bundle"), config["duration"], max_workers=workers,
                       deadline=run_started + max_run_s) as api:
        results = poll_all(api, devices, max_workers=workers)
        api_calls = api.calls

    ok = [d for d in results if d["ok"]]
    failed = [d for d in results if not d["ok"]]
    samples = sum(len(d["data"]) for d in ok)
    print(f"Polled {len(results)} temperature devices: {len(ok)} OK, {len(failed)} failed, "
          f"{samples} samples")
    for d in failed:
        print(f"Warning - {d['name']} ({d['group']}, {d['device_id']}): {d['error']}")
    print(f"API calls this run: {api_calls}")
    if not ok:
        raise TempsError("No device could be collected, so no file was written.")

    out = DATA_DIR / f"temps_{started:%Y-%m-%d_%H-%M}.json"
    if out.exists():
        # A second run in the same minute (e.g. started by hand): keep both. build_db.py reads
        # the time from collected_at (or the name, with or without seconds).
        out = DATA_DIR / f"temps_{started:%Y-%m-%d_%H-%M-%S}.json"
        if out.exists():
            out = DATA_DIR / f"temps_{started:%Y-%m-%d_%H-%M-%S}_{os.getpid()}.json"
    atomic_write_json(out, {"collected_at": started.strftime("%Y-%m-%d %H:%M:%S"),
                            "duration": config["duration"], "devices": results}, compact=True)
    print(f"Exported file: {out}")


# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #
def ask_yes(prompt):
    return input(prompt).strip().lower() in ("y", "yes")


def setup_tls(config):
    """Check PathSolutions's certificate. A self-signed one can be pinned by its fingerprint.
    A "ca_bundle" set by hand in the config is kept when the certificate checks out with it."""
    config.pop("cert_sha256", None)
    ca_bundle = config.pop("ca_bundle", None)
    if ca_bundle:
        try:
            ca_path = resolve_ca_bundle(ca_bundle)
            requests.get(config["base_url"] + "/", timeout=TIMEOUT_S, allow_redirects=False,
                         verify=ca_path)
            config["ca_bundle"] = ca_bundle
            print(f"PathSolutions's certificate is trusted through \"ca_bundle\" ({ca_bundle}), "
                  "which is kept.")
            return
        except requests.exceptions.SSLError:
            print(f"PathSolutions's certificate was not signed by \"ca_bundle\" ({ca_bundle}).")
        except requests.exceptions.RequestException as e:
            raise TempsError(f"Could not reach {config['base_url']}: {type(e).__name__}: {e}")
        except (TempsError, OSError) as e:            # the file is missing or not a certificate
            print(f"\"ca_bundle\" ({ca_bundle}) could not be used: {e}")
    try:
        requests.get(config["base_url"] + "/", timeout=TIMEOUT_S, allow_redirects=False, verify=True)
        print("PathSolutions's certificate is trusted by this PC.")
        return
    except requests.exceptions.SSLError:
        pass
    except requests.exceptions.RequestException as e:
        raise TempsError(f"Could not reach {config['base_url']}: {type(e).__name__}: {e}")

    print("\nPathSolutions's certificate is not signed by an authority this PC trusts (it is "
          "probably self-signed).")
    try:
        fingerprint = server_fingerprint(config["base_url"])
    except OSError as e:
        raise TempsError(f"Could not read the certificate: {e}")
    print(f"Its SHA-256 fingerprint is:\n  {pretty_fingerprint(fingerprint)}")
    print(f"To check it, open {config['base_url']} in a browser and compare it with the "
          "certificate's SHA-256 fingerprint.")
    if not ask_yes("Trust this exact certificate? [y/N]: "):
        raise TempsError("Not trusted. Nothing was saved. (Or put the CA certificate that "
                         f"signed it in {CONFIG_PATH.name} as \"ca_bundle\".)")
    config["cert_sha256"] = fingerprint


def choose_device_files(config):
    files = sorted(DEVICES_DIR.glob("*.txt"), key=lambda p: p.name.lower()) \
        if DEVICES_DIR.is_dir() else []
    if not files:
        raise TempsError(f"No device lists found. Put one  device_id:name  per line in a .txt "
                         f"file in {DEVICES_DIR}, then run --setup again.")
    print(f"\nDevice lists in {DEVICES_DIR.name}:")
    for path in files:
        print(f"  {path.stem:<12} {len(read_device_file(path))} devices")
    print("Which groups should be collected?")
    print("  Enter               all of them (and any list added later)")
    print("  NAME[,NAME]         only these")
    answer = input("> ").strip()
    config.pop("device_files", None)
    if not answer:
        return
    by_name = {p.stem.lower(): p.name for p in files}
    chosen = []
    for name in (v.strip() for v in answer.split(",") if v.strip()):
        key = name[:-4] if name.lower().endswith(".txt") else name
        if key.lower() not in by_name:
            raise TempsError(f"There is no group named '{name}'. Nothing was saved.")
        chosen.append(by_name[key.lower()])
    config["device_files"] = chosen


def setup():
    print("PathSolutions setup (temperature view)\n")
    print("The API token is the bearer token PathSolutions issues for its REST API.\n")

    config = {}
    if CONFIG_PATH.exists():
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except ValueError:
            print(f"{CONFIG_PATH.name} is not valid JSON and will be replaced.")

    current = config.get("base_url")
    answer = input(f"PathSolutions address, e.g. https://pathsolutions.example.com "
                   f"[{current or 'none'}]: ").strip() or current or ""
    config.pop("allow_http", None)
    try:
        config["base_url"] = normalise_base_url(answer)
    except TempsError:
        url = normalise_base_url(answer, allow_http=True)
        if not url.lower().startswith("http://"):
            raise
        print("\nWARNING: this address is plain http. The API token would be sent "
              "unencrypted, so anyone on the network path could read it and use PathSolutions's "
              "API. Use https if PathSolutions supports it.")
        if input("Type  yes  to use http anyway: ").strip().lower() != "yes":
            raise TempsError("Nothing was saved.")
        config["base_url"], config["allow_http"] = url, True

    if config["base_url"].startswith("https://"):
        setup_tls(config)

    token = getpass.getpass("API token (hidden): ").strip()
    if not token:
        raise TempsError("The API token is required.")

    choose_device_files(config)
    devices = list_devices(config)
    if not devices:
        raise TempsError("The chosen device lists are empty. Nothing was saved.")
    config["duration"] = check_duration(config.get("duration") or DEFAULT_DURATION)

    print(f"\nTesting the connection with {devices[0]['name']} ({devices[0]['device_id']})...")
    with PathSolutions(config["base_url"], token, config.get("cert_sha256"),
                       config.get("ca_bundle"), config["duration"]) as api:
        try:
            data = api.graph_data(devices[0]["device_id"])
            print(f"Connected. {devices[0]['name']} sent {len(data)} samples. "
                  f"{len(devices)} devices will be polled.")
        except Unreachable as e:
            # Before DeviceError (its parent): the server itself didn't answer, so this says
            # nothing about the device
            reason = str(e) if str(e).startswith("could not reach") \
                else f"could not reach PathSolutions ({e})"
            print(f"The test failed: {reason}.")
            if not ask_yes("Save the settings anyway? [y/N]: "):
                raise TempsError("Nothing was saved.")
        except DeviceError as e:
            print(f"PathSolutions answered, but not for {devices[0]['name']}: {e}")
            if not ask_yes("Save the settings anyway? [y/N]: "):
                raise TempsError("Nothing was saved.")

    _keyring().set_password(KEYRING_SERVICE, KEYRING_USER, token)
    atomic_write_json(CONFIG_PATH, config)
    print("Saved the token to Windows Credential Manager and the settings to "
          f"{CONFIG_PATH.name}.")


if __name__ == "__main__":
    # Device names can hold any character (an en dash, the ohm sign). When the output is
    # captured or redirected to a file, its encoding may not have them; print a ? instead of
    # failing the whole run.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Collect temperatures from PathSolutions")
    parser.add_argument("--setup", action="store_true",
                        help="store the API token and PathSolutions address, and test them")
    args = parser.parse_args()
    try:
        setup() if args.setup else collect()
    except TempsError as e:
        print(f"Temperature collection failed: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        # Exit now: a normal exit would wait for requests still in progress (up to their
        # timeouts). A data file is only ever replaced whole, so nothing is left half-written.
        print("\nStopped (Ctrl-C).", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(130)
