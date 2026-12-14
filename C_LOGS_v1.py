from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import getpass
import hashlib
import json
import os
import random
import socket
import ssl
import sys
import time
import requests
from requests.adapters import HTTPAdapter

HERE = os.path.dirname(os.path.abspath(__file__))
KEYRING_SERVICE = "ArubaMasterCollector"
CONFIG_PATH = os.path.join(HERE, "master_config.json")
DATA_DIR = os.path.join(HERE, "data")
AP_STATUS_DIR = os.path.join(DATA_DIR, "ap_status")
PORT = 4343

USER_AGENT = "WirelessCollector-Master/1.0"
LOGIN_TIMEOUT_S = (5, 15)       # connect, read
CMD_TIMEOUT_S = (10, 45)        # connect, read (global-user-table can be large)
LOGOUT_TIMEOUT_S = (5, 10)
MAX_ATTEMPTS = 3

CERT_CHANGED = ("The Mobility Master's certificate is not the one saved at setup, so the "
                "password was NOT sent.\nIf the certificate was renewed, run: "
                "python C_LOGS_v1.py --setup\nIf it wasn't, something may be intercepting the "
                "connection - check before going further.")


class PinnedCertAdapter(HTTPAdapter):
    """The Master uses a self-signed certificate, so it can't be checked against a CA. Instead
    the exact certificate saved at setup is required, on the same connection that carries the
    password (both direct and via HTTPS_PROXY). Any other certificate stops the request before
    anything is sent."""

    def __init__(self, fingerprint, **kwargs):
        self.fingerprint = fingerprint
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self.fingerprint
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self.fingerprint
        return super().proxy_manager_for(*args, **kwargs)


def resolve_ca_bundle(ca_bundle):
    """Resolve a ca_bundle path relative to this script's folder and verify it exists."""
    if not ca_bundle:
        return None
    path = ca_bundle if os.path.isabs(ca_bundle) else os.path.join(HERE, ca_bundle)
    if not os.path.isfile(path):
        raise FileNotFoundError(
            f"ca_bundle in {os.path.basename(CONFIG_PATH)} does not exist: {path}")
    return path


def make_session(fingerprint=None, ca_bundle=None):
    session = requests.Session()
    session.headers.update({
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })
    if fingerprint:
        session.verify = False      # trust comes from the pinned fingerprint, not a CA
        session.mount("https://", PinnedCertAdapter(fingerprint))
    elif ca_bundle:
        session.verify = resolve_ca_bundle(ca_bundle)
    else:
        session.verify = True       # verify via system CA; run --setup to pin a self-signed cert
    return session


# Lazily initialized in __main__ / setup so importing this module doesn't leak a session
SESSION = None


def _session():
    global SESSION
    if SESSION is None:
        SESSION = make_session()
    return SESSION


def server_fingerprint(device, port=PORT):
    """SHA-256 fingerprint of the certificate the Master presents right now."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((device, port), timeout=10) as sock:
        with context.wrap_socket(sock, server_hostname=device) as tls:
            der = tls.getpeercert(binary_form=True)
    return hashlib.sha256(der).hexdigest()


def pretty_fingerprint(fp):
    return ":".join(fp[i:i + 2] for i in range(0, len(fp), 2)).upper()


def load_config():
    """Host, username and pinned certificate, saved by --setup."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as file:
            data = json.load(file)
            if not isinstance(data, dict):
                print(f"Warning: {os.path.basename(CONFIG_PATH)} must contain a JSON object; ignoring it")
                return {}
            return data
    except FileNotFoundError:
        return {}
    except ValueError:
        print(f"Warning: {os.path.basename(CONFIG_PATH)} is not valid JSON; ignoring it")
        return {}


def atomic_write_json(path, payload, compact=False):
    """Write-then-rename, so a dashboard refresh can never ingest half a file."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as file:
        if compact:
            json.dump(payload, file, separators=(",", ":"))
        else:
            json.dump(payload, file, indent=1)
    os.replace(tmp, path)


def save_config(config):
    atomic_write_json(CONFIG_PATH, config, compact=False)


def _retry_sleep(attempt, response=None):
    """Exponential backoff with jitter, honoring Retry-After (seconds or HTTP-date)."""
    if response is not None:
        ra = response.headers.get("Retry-After", "").strip()
        if ra.isdigit():
            time.sleep(min(30, max(1, int(ra))))
            return
        if ra:
            try:
                when = parsedate_to_datetime(ra)
                if when.tzinfo:
                    wait = int((when - datetime.now(timezone.utc)).total_seconds()) + 1
                    time.sleep(min(30, max(1, wait)))
                    return
            except (TypeError, ValueError):
                pass
    time.sleep(min(30, 2 ** attempt) + random.uniform(0, 1))


def login(device, username, password):
    url = f"https://{device}:{PORT}/v1/api/login"
    # A dict, so a password containing & = + or % is sent exactly as typed
    credentials = {"username": username, "password": password}
    sess = _session()

    for attempt in range(MAX_ATTEMPTS):
        try:
            response = sess.post(
                url,
                data=credentials,
                timeout=LOGIN_TIMEOUT_S,
                verify=sess.verify,
                allow_redirects=False,
            )
        except requests.exceptions.SSLError as i:
            if "ingerprint" in str(i):
                print(CERT_CHANGED, file=sys.stderr)
            else:
                print(
                    f"Login TLS error ({type(i).__name__}): the Master's certificate is not "
                    "trusted. Run: python C_LOGS_v1.py --setup",
                    file=sys.stderr,
                )
            return None, None
        except requests.exceptions.RequestException as i:
            print(f"Login attempt {attempt + 1}/{MAX_ATTEMPTS} failed: {type(i).__name__}: {i}",
                  file=sys.stderr)
            if attempt + 1 < MAX_ATTEMPTS:
                _retry_sleep(attempt)
            continue

        if 300 <= response.status_code < 400:
            print(f"Login failed: unexpected redirect (HTTP {response.status_code}) to "
                  f"{response.headers.get('Location', '?')}", file=sys.stderr)
            return None, None
        if response.status_code in (429, 500, 502, 503, 504):
            print(f"Login attempt {attempt + 1}/{MAX_ATTEMPTS} failed: HTTP {response.status_code}",
                  file=sys.stderr)
            if attempt + 1 < MAX_ATTEMPTS:
                _retry_sleep(attempt, response)
            continue
        if response.status_code != 200:
            print(f"Login failed: HTTP {response.status_code}", file=sys.stderr)
            return None, None

        try:
            result = response.json()["_global_result"]
        except (ValueError, KeyError, TypeError) as i:
            print(f"Login failed: unexpected response ({type(i).__name__})", file=sys.stderr)
            return None, None
        # A wrong username or password is HTTP 200 with status "1" and no token, not an error code
        token = result.get("X-CSRF-Token") if isinstance(result, dict) else None
        if not isinstance(result, dict) or str(result.get("status")) != "0" or not token:
            detail = result.get("status_str") if isinstance(result, dict) else None
            print(f"Login rejected by the Mobility Master{': ' + str(detail) if detail else ''}. "
                  "Check the username and password (python C_LOGS_v1.py --setup).", file=sys.stderr)
            return None, None
        return token, response.cookies

    return None, None


class _CommandUnavailable(Exception):
    """Server unreachable or returning 5xx/429 (don't waste time retrying fallback commands)."""


def show_global_users(device, token, cookies, command, raise_on_outage=False):
    url = f"https://{device}:{PORT}/v1/configuration/showcommand"
    params = {"command": command}
    headers = {"X-CSRF-Token": token}
    sess = _session()
    saw_outage = False

    for attempt in range(MAX_ATTEMPTS):
        try:
            response = sess.get(
                url,
                params=params,
                headers=headers,
                timeout=CMD_TIMEOUT_S,
                verify=sess.verify,
                allow_redirects=False,
            )
        except requests.exceptions.RequestException as i:
            saw_outage = True
            print(f"API error for '{command}' (attempt {attempt + 1}/{MAX_ATTEMPTS}): "
                  f"{type(i).__name__}: {i}", file=sys.stderr)
            if attempt + 1 < MAX_ATTEMPTS:
                _retry_sleep(attempt)
            continue

        if 300 <= response.status_code < 400:
            print(f"API error for '{command}': unexpected redirect (HTTP {response.status_code})",
                  file=sys.stderr)
            return None
        if response.status_code in (429, 500, 502, 503, 504):
            saw_outage = True
            print(f"API error for '{command}' (attempt {attempt + 1}/{MAX_ATTEMPTS}): "
                  f"HTTP {response.status_code}", file=sys.stderr)
            if attempt + 1 < MAX_ATTEMPTS:
                _retry_sleep(attempt, response)
            continue
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError as i:
                print(f"API error for '{command}': response was not JSON ({i})", file=sys.stderr)
                return None
        print(f"API error for '{command}': HTTP {response.status_code}", file=sys.stderr)
        return None
    if saw_outage and raise_on_outage:
        raise _CommandUnavailable(command)
    return None


AP_COMMANDS = ("show ap database long", "show ap database")   # long adds serial numbers


def find_ap_list(data):
    """The AP rows from a 'show ap database' response, or None if it has none."""
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("AP Database"), list):
        return data["AP Database"]
    for value in data.values():
        if isinstance(value, list) and value and isinstance(value[0], dict) and "Status" in value[0]:
            return value
    return None


def collect_ap_status(device, token, cookies):
    """Every AP the Master knows about with its Up / Down status. Returns (command, rows)."""
    for command in AP_COMMANDS:
        try:
            aps = find_ap_list(show_global_users(device, token, cookies, command, raise_on_outage=True))
        except _CommandUnavailable:
            return None, None
        if aps is not None:
            return command, aps
    return None, None


def save_ap_status(command, aps, timestamp):
    """.json, not .txt: build_db.py reads every .txt under data as a client list."""
    filename = os.path.join(AP_STATUS_DIR, f"master_aps_{timestamp}.json")
    atomic_write_json(filename, {"command": command, "aps": aps}, compact=True)
    up = sum(str(ap.get("Status", "")).lower().startswith("up") for ap in aps)
    print(f"Found {len(aps)} APs: {up} up, {len(aps) - up} down")
    print(f"Exported file: {filename}")


def logout(device, token, cookies=None):
    url = f"https://{device}:{PORT}/v1/api/logout"
    headers = {"X-CSRF-Token": token}
    sess = _session()

    try:
        response = sess.post(
            url,
            headers=headers,
            timeout=LOGOUT_TIMEOUT_S,
            verify=sess.verify,
            allow_redirects=False,
        )
        if response.status_code != 200:
            print(f"Warning: logout returned HTTP {response.status_code}", file=sys.stderr)
    except requests.exceptions.RequestException as i:
        print(f"Warning: logout error ({type(i).__name__}: {i})", file=sys.stderr)


def load_password(username):
    """Environment variable first, then Windows Credential Manager."""
    env_pw = os.environ.get("ARUBA_MASTER_PASSWORD")
    if env_pw:
        return env_pw

    try:
        import keyring
        password = keyring.get_password(KEYRING_SERVICE, username)
    except Exception as i:
        print(f"Could not read Windows Credential Manager: {type(i).__name__}")
        password = None

    return password or None


def setup(default_device, default_username):
    """Save the Master's address, pin its certificate and store the password. Run: --setup"""
    global SESSION
    import keyring

    config = load_config()
    print("Aruba Master setup\n")
    current = config.get("host") or (default_device if default_device not in ("", "IP") else "")
    device = input(f"Mobility Master IP or name [{current or 'none'}]: ").strip() or current
    if not device:
        print("No address entered. Nothing was saved.", file=sys.stderr)
        sys.exit(1)
    current_user = config.get("username") or default_username
    username = input(f"Username [{current_user}]: ").strip() or current_user

    try:
        fingerprint = server_fingerprint(device)
    except OSError as i:
        print(f"Could not connect to {device}:{PORT}: {i}", file=sys.stderr)
        sys.exit(1)
    print(f"\nThe Master's certificate fingerprint (SHA-256) is:\n  {pretty_fingerprint(fingerprint)}")
    old = config.get("cert_sha256")
    if old and old != fingerprint:
        print(f"This is DIFFERENT from the one saved before:\n  {pretty_fingerprint(old)}")
    print("To check it, open https://" + f"{device}:{PORT} in a browser and compare it with the "
          "certificate's SHA-256 fingerprint.")
    if input("Trust this certificate? [y/N]: ").strip().lower() not in ("y", "yes"):
        print("Not trusted. Nothing was saved.", file=sys.stderr)
        sys.exit(1)
    if SESSION is not None:
        SESSION.close()
    SESSION = make_session(fingerprint)

    password = getpass.getpass("Password (hidden): ")
    if not password:
        print("No password entered. Nothing was saved.", file=sys.stderr)
        sys.exit(1)

    print("\nTesting the login...")
    token, cookies = login(device, username, password)
    if not token:
        SESSION.close()
        print("The login failed, so nothing was saved.", file=sys.stderr)
        sys.exit(1)
    try:
        logout(device, token, cookies)
    finally:
        SESSION.close()

    keyring.set_password(KEYRING_SERVICE, username, password)
    save_config({**config, "host": device, "username": username, "cert_sha256": fingerprint})
    print("Login worked. Saved the password to Windows Credential Manager and the address and "
          f"certificate to {os.path.basename(CONFIG_PATH)}.")


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(errors="replace")
    DEFAULT_USER = "admin"

    if "--setup" in sys.argv:
        setup("", DEFAULT_USER)
        sys.exit(0)

    # Environment / settings saved by --setup take priority
    CONFIG = load_config()
    MM_IP = os.environ.get("ARUBA_MASTER_HOST") or CONFIG.get("host") or ""
    USERNAME = os.environ.get("ARUBA_MASTER_USER") or CONFIG.get("username") or DEFAULT_USER
    if MM_IP in ("", "IP"):
        print("The Mobility Master's address isn't set. Run: python C_LOGS_v1.py --setup",
              file=sys.stderr)
        sys.exit(1)
    try:
        SESSION = make_session(CONFIG.get("cert_sha256"), CONFIG.get("ca_bundle"))
    except FileNotFoundError as i:
        print(str(i), file=sys.stderr)
        sys.exit(1)

    PASSWORD = load_password(USERNAME)
    if not PASSWORD:
        SESSION.close()
        print("No Aruba Master password was found for this Windows user. "
              "Run: python C_LOGS_v1.py --setup", file=sys.stderr)
        sys.exit(1)

    try:
        token, cookies = login(MM_IP, USERNAME, PASSWORD)
        if not token:
            # Non-zero, so Timer.py reports it as an error rather than "Completed"
            sys.exit(1)

        started = datetime.now()
        timestamp = started.strftime("%Y-%m-%d_%H-%M")
        if (os.path.exists(os.path.join(DATA_DIR, f"global_user_tables_{timestamp}.txt"))
                or os.path.exists(os.path.join(AP_STATUS_DIR, f"master_aps_{timestamp}.json"))):
            timestamp = started.strftime("%Y-%m-%d_%H-%M-%S")
        global_data = None
        ap_command, ap_list = None, None
        try:
            global_data = show_global_users(
                MM_IP,
                token,
                cookies,
                "show global-user-table list",
            )
            ap_command, ap_list = collect_ap_status(MM_IP, token, cookies)
        finally:
            logout(MM_IP, token, cookies)
    finally:
        SESSION.close()

    # AP status is saved on its own, so a failure here never affects the user list
    if ap_list is None:
        print("Warning: could not read AP status (show ap database)")
    else:
        try:
            save_ap_status(ap_command, ap_list, timestamp)
        except OSError as i:
            print(f"Warning: could not save AP status: {i}")

    if not global_data:
        print("Failed to read global user table from Mobility Master.", file=sys.stderr)
        sys.exit(1)

    # The user list is the list of records (dicts). Keys such as "_meta" and "_data" hold lists of
    # column names, and AOS doesn't promise which key comes first, so those are skipped.
    user_list = None
    for key, value in global_data.items():
        if (not str(key).startswith("_") and isinstance(value, list)
                and all(isinstance(item, dict) for item in value)):
            user_list = value
            break

    if user_list is None:
        print("Unable to find any user list in global command response.", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(user_list)} users")

    controller = {}
    for user in user_list:
        ctrl_key = (
            user.get("Current switch")
            or user.get("current-switch")
            or user.get("Current Switch")
            or "Unknown"
        )
        controller.setdefault(ctrl_key, []).append(user)

    print("\n--- User Counts ---")
    for ctrl, users in controller.items():
        print(f"Controller / IP [{ctrl}]: {len(users)} users")

    filename = os.path.join(DATA_DIR, f"global_user_tables_{timestamp}.txt")
    atomic_write_json(filename, controller, compact=True)
    print(f"\nExported file: {filename}")
