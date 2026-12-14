#!/usr/bin/env python3
"""
Network monitoring dashboard - live, local, reads the DBs that build_db.py creates.

Three kinds of data, each with its own page and report:
    Wi-Fi          Aruba Master and Aruba Central clients (wifi_clients.db, central_clients.db)
    UPS            Tripp Lite UPS from LibreNMS: up / down, availability, temperature, humidity (ups.db)
    Temperatures   the temperature sensors that C_LOGS_temps.py collects (temps.db)
A data source that isn't set up yet just shows "Not set up yet" on the home page; the others
work without it.

Wi-Fi shows Aruba Master and Aruba Central separately or combined (Data source, in the sidebar).
Combined counts a device seen by both systems once. Wireless utilization, client health and
data usage only exist in Aruba Central, so they appear whenever Central is part of the view.

One-time install:    Install_Dependencies.bat

Login (required): create a file named  .streamlit/secrets.toml  in the folder you run
the dashboard from, containing:

    [auth]
    username = "your-username"
    password = "your-password"

Five wrong passwords from one address lock it out for 5 minutes, doubling each time. A
session is signed out after 8 hours without activity.

Run (same folder as the databases):
    streamlit run dashboard.py

Light / Dark / System is chosen in Streamlit's own menu (top right > Settings).

HTTPS: run  python make_dashboard_cert.py  once; Start_Dashboard.bat then serves the dashboard
over https:// only (see that script for trusting the certificate on other PCs). The links below
use https; without a certificate they are http.

Pages: the home page has a card per data source with its headline numbers and buttons to open
its page or its report. Every page has buttons back, and can be bookmarked:
    https://<this-pc>:8501/                      home
    https://<this-pc>:8501/?page=wifi            Wi-Fi dashboard     ?page=wifi-report    its report
    https://<this-pc>:8501/?page=ups             UPS                 ?page=ups-report     its report
    https://<this-pc>:8501/?page=temps           Temperatures        ?page=temps-report   its report
Temperatures show in Fahrenheit; the sidebar of the UPS and Temperatures pages switches to Celsius.

Wall displays: open one of these in a full-screen browser. They show the current state in large
type, have no controls, and re-read the databases every minute, so they need Timer.py to keep
them up to date.
    https://<this-pc>:8501/?view=wall            Wi-Fi now
    https://<this-pc>:8501/?view=temps           Temperatures now (add &unit=C for Celsius)
They use the normal login, unless a wall key is added to secrets.toml:

    [wall]
    key = "a-long-random-string"

Then  https://<this-pc>:8501/?view=wall&key=a-long-random-string  (or ?view=temps&key=...)
opens that wall view without signing in, so it comes back by itself after a restart. The key
opens only the two wall views, never the pages or reports. Anyone with that link can see the
wall view. There is no UPS wall any more: an old ?view=ups link opens the UPS page, after a
normal sign-in.

UPS needs  python C_LOGS_librenms.py --setup  once, and Temperatures  python C_LOGS_temps.py
--setup; Timer.py then keeps ups.db and temps.db up to date.

Reports: the "report" button on each page. A report covers the full history, one month or one
week (Monday to Sunday). A month or week is compared with the one before it. Each report
downloads as a PDF with its charts, and as an Excel workbook (needs the openpyxl package, which
Install_Dependencies.bat installs). The PDF is printed by Microsoft Edge (part of Windows) or
Google Chrome, run in the background on this PC; nothing is sent anywhere.

The "Refresh data" button runs build_db.py (it must sit next to this file) to load new
source files for every data source that has a data folder, then reloads the dashboard. It can
be used once every 5 minutes.

Optional settings (environment variables):
    WIFI_DB            Aruba Master database       (default: wifi_clients.db)
    WIFI_CENTRAL_DB    Aruba Central database      (default: central_clients.db)
    WIFI_UPS_DB        LibreNMS UPS database       (default: ups.db)
    WIFI_TEMPS_DB      temperature database        (default: temps.db)
    WIFI_BUILD         path to build_db.py         (default: next to dashboard.py)
    WIFI_DATA          Aruba Master source files   (default: build_db.py's own "data" folder)
    WIFI_CENTRAL_DATA  Aruba Central source files  (default: "data_central", next to build_db.py)
    WIFI_UPS_DATA      LibreNMS UPS source files   (default: "data_librenms", next to build_db.py)
    WIFI_TEMPS_DATA    temperature source files    (default: "data_temps", next to build_db.py)
    WIFI_TEMP_WARN_F   temperature warning level, Fahrenheit   (default: 85)
    WIFI_TEMP_BAD_F    temperature critical level, Fahrenheit  (default: 95)
    WIFI_PDF_BROWSER   browser that prints report PDFs (default: Microsoft Edge, else Chrome)
Windows example:  set WIFI_DB=C:\\path\\to\\wifi_clients.db
"""

import hmac
import importlib.util
import inspect
import io
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import escape
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import plotly.io as pio
import streamlit as st


def _quiet_windows_disconnects():
    """Stop "ConnectionResetError: [WinError 10054]" tracebacks filling the command window.

    On Windows, when a browser drops its connection (a wall display reloading, a tab closed,
    a PC going to sleep), asyncio's cleanup calls shutdown() on a socket the other end has
    already reset. That raises before the socket is closed, and asyncio logs the traceback
    as "Exception in callback _ProactorBasePipeTransport._call_connection_lost()". It is a
    known Python bug and harmless, but the socket is never closed. This finishes the cleanup
    instead. The patch is applied once per server, however many sessions run this script."""
    if sys.platform != "win32":
        return
    try:
        from asyncio.proactor_events import _ProactorBasePipeTransport as transport
    except ImportError:
        return
    original = transport._call_connection_lost
    if getattr(original, "_quiet_resets", False):
        return

    def call_connection_lost(self, exc):
        try:
            original(self, exc)
        except (ConnectionResetError, ConnectionAbortedError):
            # The rest of asyncio's cleanup, skipped when shutdown() raised
            sock = getattr(self, "_sock", None)
            if sock is not None:
                sock.close()
                self._sock = None
            server = getattr(self, "_server", None)
            if server is not None:
                server._detach(self)
                self._server = None
            self._called_connection_lost = True

    call_connection_lost._quiet_resets = True
    transport._call_connection_lost = call_connection_lost


_quiet_windows_disconnects()
# Must be the first Streamlit call, so the login page gets the same layout as the dashboard
st.set_page_config(page_title="Network Monitoring", page_icon="📡", layout="wide")

# Errors show a generic message in the browser; the details (file paths, code) go only to the
# dashboard's command window. Older Streamlit versions only know true / false.
for _level in ("none", False):
    try:
        st.set_option("client.showErrorDetails", _level)
        break
    except Exception:
        continue


# --------------------------------------------------------------------------- #
# Authentication
# --------------------------------------------------------------------------- #
def _same(a, b):
    """Constant-time comparison that also works with non-ASCII characters."""
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


# Which page to show comes from the address, so every page can be bookmarked and the browser's
# Back button works: ?page=... for the pages, ?view=... for the two wall displays.
VIEW = st.query_params.get("view")
if VIEW == "ups":
    # The UPS wall was replaced by the UPS page. An old link (and its wall key, which must not
    # open a page) is sent there, behind the normal login. Its &unit= choice is kept.
    if str(st.query_params.get("unit", "")).strip().upper() in ("C", "CELSIUS"):
        st.session_state.setdefault("temp_unit", "\u00b0C")
    st.query_params.from_dict({"page": "ups"})
    VIEW = None
WALL_VIEWS = ("wall", "temps")          # the Wi-Fi wall, and the Temperatures wall
WALL = VIEW in WALL_VIEWS


def wall_key_ok():
    """?view=wall&key=... or ?view=temps&key=... opens that wall view (and nothing else) without
    signing in, when a [wall] key is set in secrets.toml. Leave it out and the wall views need a
    normal login. The key never opens the home page, the data pages or the reports: WALL is only
    true for the two wall views, and a key-opened session is not marked as signed in, so
    following any other address asks for the password."""
    try:
        want = str(st.secrets["wall"]["key"])
    except Exception:
        return False
    return WALL and bool(want) and _same(st.query_params.get("key", ""), want)


LOGIN_MAX_FAILS = 5            # wrong passwords from one address before it is locked out
LOGIN_LOCKOUT_S = 300          # the first lockout; each one after that doubles, up to a day
SESSION_IDLE_S = 8 * 3600      # signed out after this long without using the dashboard


@st.cache_resource
def login_failures():
    """Wrong-password counts per browser address, shared by every session on this server."""
    return {"lock": threading.Lock(), "by_ip": {}}


def client_address():
    """The browser's IP address. Anything else (missing, or an older Streamlit) counts as one
    shared address, so failures are still limited rather than going untracked."""
    try:
        ip = st.context.ip_address
    except Exception:
        return "unknown"
    return ip if isinstance(ip, str) and ip else "unknown"


def password_ok(entered, auth):
    """Checks the password. The comparison takes the same time whatever was typed."""
    return _same(entered, auth.get("password", ""))


def _wait_text(seconds):
    minutes = int(seconds // 60) + 1
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def check_password():
    now = time.time()
    if st.session_state.get("authenticated"):
        if now - st.session_state.get("last_active", now) <= SESSION_IDLE_S:
            st.session_state["last_active"] = now
            return True
        st.session_state.update(authenticated=False, timed_out=True)
    if wall_key_ok():
        return True

    try:
        auth = dict(st.secrets["auth"])
        want_user = auth["username"]
        if not auth.get("password"):
            raise KeyError("password")
    except Exception:
        auth, want_user = {}, None

    _, mid, _ = st.columns([1, 1.2, 1])
    with mid:
        st.title("Network monitoring")
        if want_user is None:
            st.error("Login is not set up yet. Create `.streamlit/secrets.toml` next to this "
                     "script with the lines below, then reload this page.")
            st.code('[auth]\nusername = "your-username"\npassword = "your-password"',
                    language="toml")
            return False
        if st.session_state.pop("timed_out", False):
            st.info(f"You were signed out after {SESSION_IDLE_S // 3600} hours without activity.")
        with st.form("login"):
            user = st.text_input("Username")
            pw = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign in")
        if submitted:
            failures, ip = login_failures(), client_address()
            with failures["lock"]:
                record = failures["by_ip"].setdefault(ip, {"fails": 0, "until": 0.0, "lockouts": 0})
                locked_for = record["until"] - now
            if locked_for > 0:
                st.error(f"Too many wrong passwords. Try again in {_wait_text(locked_for)}.")
                return False
            # '&' (not 'and') so both are always checked, taking the same time either way
            if _same(user, want_user) & password_ok(pw, auth):
                with failures["lock"]:
                    failures["by_ip"].pop(ip, None)
                st.session_state.update(authenticated=True, last_active=now)
                st.rerun()
            with failures["lock"]:
                record["fails"] += 1
                if record["fails"] >= LOGIN_MAX_FAILS:
                    record["fails"] = 0
                    record["lockouts"] += 1
                    record["until"] = now + min(LOGIN_LOCKOUT_S * 2 ** (record["lockouts"] - 1),
                                                86400)
            st.error("Invalid username or password")
    return False


if not check_password():
    st.stop()


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
HERE = Path(__file__).resolve().parent
DB = Path(os.environ.get("WIFI_DB", HERE / "wifi_clients.db"))
CENTRAL_DB = Path(os.environ.get("WIFI_CENTRAL_DB", HERE / "central_clients.db"))
UPS_DB = Path(os.environ.get("WIFI_UPS_DB", HERE / "ups.db"))
TEMPS_DB = Path(os.environ.get("WIFI_TEMPS_DB", HERE / "temps.db"))
MASTER, CENTRAL, COMBINED = "Aruba Master", "Aruba Central", "Combined"
SOURCE_DBS = {MASTER: DB, CENTRAL: CENTRAL_DB}
ALL_SITES = "(all sites)"                       # build_db.py's name for account-wide health rows
HEALTH_COLORS = {"Good": "#10B981", "Fair": "#F59E0B", "Poor": "#EF4444"}
POLL_MIN = 15                                   # API polling interval, minutes
TS_FMT = "%Y-%m-%d %H:%M:%S"
MAX_HOURLY_DAYS = 14                            # hourly bars beyond this are unreadable
# Each new poll changes the cache key, so old results are dropped rather than kept forever
# (matters for a wall display that runs for weeks)
CACHE_MAX = 64

# Chart accent colors (work in both light and dark mode)
PALETTES = {
    "Blue":    ("#3B82F6", "#14B8A6", "#8B5CF6"),
    "Ocean":   ("#0284C7", "#0D9488", "#6366F1"),
    "Forest":  ("#16A34A", "#D97706", "#8B5CF6"),
    "Sunset":  ("#EA580C", "#DB2777", "#7C3AED"),
}
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
CHART_CFG = {"displaylogo": False, "modeBarButtonsToRemove": ["lasso2d", "select2d"],
             "toImageButtonOptions": {"format": "png", "scale": 2}}

# The pages, by their ?page= value. Anything else (or nothing) opens the home page.
HOME, WIFI, WIFI_REPORT = "home", "wifi", "wifi-report"
UPS, UPS_REPORT, TEMPS, TEMPS_REPORT = "ups", "ups-report", "temps", "temps-report"
ASSISTANT = "assistant"
PAGES = (HOME, WIFI, WIFI_REPORT, UPS, UPS_REPORT, TEMPS, TEMPS_REPORT, ASSISTANT)
PAGE = str(st.query_params.get("page", HOME)).strip().lower()
if PAGE not in PAGES:
    PAGE = HOME
UNIT_PAGES = (UPS, UPS_REPORT, TEMPS, TEMPS_REPORT)      # pages with the Temperature unit choice

# Temperatures are shown in Fahrenheit unless Celsius is chosen: on a wall with &unit=C, on a
# page with the sidebar's Temperature unit (remembered for the session, so every page and
# report agrees). temps.db holds Fahrenheit and ups.db Celsius; see f_to_unit / c_to_unit.
DEG_F, DEG_C = "\u00b0F", "\u00b0C"
TEMP_UNIT_PREF = "temp_unit"        # session_state key that outlives the radio button itself
if WALL:
    palette_name = next(iter(PALETTES))
    FAHRENHEIT = str(st.query_params.get("unit", "")).strip().upper() not in ("C", "CELSIUS")
else:
    with st.sidebar:
        st.header("Appearance")
        palette_name = st.selectbox("Chart colors", list(PALETTES), key="palette")
        unit = st.session_state.get(TEMP_UNIT_PREF, DEG_F)
        if PAGE in UNIT_PAGES:
            # A widget's own state is dropped on a page without it, so the choice is copied
            # to TEMP_UNIT_PREF, which is kept for the whole session
            unit = st.radio("Temperature unit", [DEG_F, DEG_C], horizontal=True,
                            index=0 if unit == DEG_F else 1, key="temp_unit_choice")
            st.session_state[TEMP_UNIT_PREF] = unit
        FAHRENHEIT = unit == DEG_F
TEMP_UNIT = DEG_F if FAHRENHEIT else DEG_C

BLUE, TEAL, PURPLE = PALETTES[palette_name]
PALETTE = [BLUE, TEAL, "#F59E0B", PURPLE, "#EF4444", "#10B981", "#EC4899", "#94A3B8"]

# Light / dark follows Streamlit's own menu (top-right > Settings > Light, Dark, System)
try:
    DARK = st.context.theme.type == "dark"
except Exception:
    DARK = False

INK, MUTED = ("#E5E7EB", "#94A3B8") if DARK else ("#0F172A", "#64748B")
GRID, PANEL = ("#2A3350", "#1E293B") if DARK else ("#EEF2F6", "#FFFFFF")
HEAT = [[0, "#1E293B" if DARK else "#F1F5F9"], [1, BLUE]]

# Layout only - no forced text/background colors, so Streamlit's theme stays readable
st.markdown("""<style>
.block-container {padding-top: 2.2rem; max-width: 1500px;}
h1 {font-weight: 650; letter-spacing: -0.5px;}
h2, h3 {word-break: normal; overflow-wrap: normal;}
[data-testid="stMetric"] {border: 1px solid rgba(128,128,128,0.3); border-radius: 10px;
    padding: 14px 16px; min-height: 112px; display: flex; flex-direction: column;
    justify-content: space-between; overflow: hidden;}
[data-testid="stMetricLabel"], [data-testid="stMetricLabel"] * {white-space: normal !important;
    word-break: normal !important; overflow-wrap: break-word !important;
    overflow: visible !important; text-overflow: clip !important;}
[data-testid="stMetricValue"], [data-testid="stMetricValue"] > div {font-weight: 650;
    font-size: clamp(1.1rem, 1.65vw, 1.85rem); white-space: nowrap !important;
    overflow: hidden !important; text-overflow: ellipsis !important;}
[data-testid="stVerticalBlockBorderWrapper"] h3 {font-size: 1.35rem !important;
    white-space: nowrap;}
[data-testid="stButton"] button {white-space: nowrap !important;}
</style>""", unsafe_allow_html=True)


# --------------------------------------------------------------------------- #
# Data access (cached; cache key includes each DB's path and modified time)
# --------------------------------------------------------------------------- #
def db_version(db):
    wal = Path(str(db) + "-wal")
    return (db.stat().st_mtime, wal.stat().st_mtime if wal.exists() else 0)


SQLITE_TIMEOUT_S = 30


def query(db, sql, params=()):
    conn = sqlite3.connect(db, timeout=SQLITE_TIMEOUT_S)
    try:
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_TIMEOUT_S * 1000}")
        conn.execute("PRAGMA query_only = ON")
        return pd.read_sql_query(sql, conn, params=params)
    finally:
        conn.close()


def numeric(df, *cols):
    """Make columns real numbers. A column with no rows or only NULLs comes back from SQLite
    untyped, which breaks sorting and math even though it only means "no data"."""
    return df.assign(**{c: pd.to_numeric(df[c], errors="coerce") for c in cols})


def f_to_unit(f):
    """A Fahrenheit reading (temps.db) in the chosen unit. Works on a number or a column."""
    return f if FAHRENHEIT else (f - 32) * 5 / 9


def c_to_unit(c):
    """A Celsius reading (ups.db, as LibreNMS reports it) in the chosen unit."""
    return c * 9 / 5 + 32 if FAHRENHEIT else c


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def has_table(db, v, name):
    """True if this SQLite file has the table (a new or half-set-up database may not)."""
    return not query(db, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                     (name,)).empty


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def get_bounds(db, v):
    """(first day, last day) with data, or None if this database has no sessions yet."""
    r = query(db, "SELECT MIN(day) AS lo, MAX(day) AS hi FROM client_sessions").iloc[0]
    if not r.lo:
        return None
    return pd.to_datetime(r.lo).date(), pd.to_datetime(r.hi).date()


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def get_max_timestamp(db, v):
    r = query(db, "SELECT MAX(snapshot_ts) AS max_ts FROM snapshots").iloc[0]
    if r.max_ts and pd.notna(r.max_ts):
        return pd.to_datetime(r.max_ts)
    return pd.Timestamp.now().floor("s")


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def has_ap_groups(db, v):
    """True once build_db.py has loaded Aruba Master AP groups into this database."""
    return not query(db, """SELECT 1 FROM sqlite_master
                            WHERE type = 'table' AND name = 'ap_groups'""").empty


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading sessions...")
def load_sessions(db, v, source, start, end):
    """Every role/network assignment that was connected at any point between start and end.

    A session can run for days, so we keep the exact assignment times (a_first / a_last)
    and expand them into hours / days / weeks later.
    """
    # Only Central has these. An Aruba Master DB may not have the empty columns until its
    # next build, so they aren't read from it.
    extras = ("site_name", "client_name", "host_name", "vendor", "snr")
    extra_sql = ", ".join(f"s.{c}" if source == CENTRAL else f"NULL AS {c}" for c in extras)
    site_join = ""
    # Aruba Master has no sites, so its site is the AP group of the session's last AP
    if source != CENTRAL and has_ap_groups(db, v):
        extra_sql = extra_sql.replace("NULL AS site_name", "g.ap_group AS site_name")
        site_join = "LEFT JOIN ap_groups g ON g.ap_name = s.ap_name"
    df = query(db, f"""
        SELECT s.session_id, s.mac, s.name, a.role, a.essid,
               s.first_seen AS s_first, s.last_seen AS s_last,
               a.first_seen AS a_first, a.last_seen AS a_last,
               s.ip, s.ap_name, s.type AS os, {extra_sql}
        FROM client_sessions s
        JOIN session_assignments a ON a.session_id = s.session_id
        {site_join}
        WHERE s.last_seen >= ? AND s.first_seen <= ?
          AND a.last_seen >= ? AND a.first_seen <= ?""", (start, end, start, end))
    for c in ("s_first", "s_last", "a_first", "a_last"):
        df[c] = pd.to_datetime(df[c])
    # a device seen in one poll was there for ~one interval
    df["minutes"] = (df.s_last - df.s_first).dt.total_seconds() / 60 + POLL_MIN
    df["source"] = source
    df["session_id"] = source + ":" + df.session_id.astype(str)    # ids repeat across DBs
    return df


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading activity...")
def load_snapshots(db, v, source, start, end):
    polls = query(db, "SELECT snapshot_ts FROM snapshots WHERE snapshot_ts >= ? AND snapshot_ts <= ?",
                  (start, end))
    counts = query(db, """SELECT snapshot_ts, role, essid, clients FROM snapshot_role_counts
                          WHERE snapshot_ts >= ? AND snapshot_ts <= ?""", (start, end))
    aps = query(db, """SELECT ap_name, essid, SUM(clients) AS total FROM snapshot_counts
                       WHERE snapshot_ts >= ? AND snapshot_ts <= ? GROUP BY ap_name, essid""",
                (start, end))
    for d in (polls, counts):
        d["snapshot_ts"] = pd.to_datetime(d["snapshot_ts"])
    for d in (polls, counts, aps):
        d["source"] = source
    return polls, counts, aps


def stack(frames):
    """Concatenate one frame per source, with a fresh index (expand() relies on it)."""
    return pd.concat([f for f in frames if not f.empty] or frames[:1], ignore_index=True)


# --------------------------------------------------------------------------- #
# Aruba Central metrics (cached the same way)
# --------------------------------------------------------------------------- #
def site_clause(site, column="site_name"):
    return (f" AND {column} = ?", (site,)) if site else ("", ())


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def has_metrics(db, v):
    return not query(db, """SELECT 1 FROM sqlite_master
                            WHERE type = 'table' AND name = 'radio_stats'""").empty


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_sites(db, v):
    return query(db, """SELECT DISTINCT site_name FROM ap_stats WHERE site_name IS NOT NULL
                        ORDER BY site_name""").site_name.tolist()


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading utilization...")
def load_radio_trend(db, v, start, end, site):
    extra, params = site_clause(site)
    df = query(db, f"""
        SELECT snapshot_ts, COALESCE(band, 'unknown') AS band,
               AVG(channel_util) AS avg_util, MAX(channel_util) AS max_util
        FROM radio_stats WHERE snapshot_ts >= ? AND snapshot_ts <= ?{extra}
        GROUP BY snapshot_ts, COALESCE(band, 'unknown')""", (start, end, *params))
    df["snapshot_ts"] = pd.to_datetime(df["snapshot_ts"])
    return numeric(df, "avg_util", "max_util")


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading utilization...")
def load_radio_table(db, v, start, end, site):
    extra, params = site_clause(site)
    df = query(db, f"""
        SELECT COALESCE(MAX(ap_name), serial) AS "AP", MAX(site_name) AS "Site",
               radio_number AS "Radio", MAX(band) AS "Band",
               ROUND(AVG(channel_util), 1) AS "Avg util %", MAX(channel_util) AS "Peak util %",
               ROUND(AVG(tx_util), 1) AS "Avg TX %", ROUND(AVG(rx_util), 1) AS "Avg RX %",
               ROUND(AVG(non_wifi), 1) AS "Avg non-Wi-Fi %",
               ROUND(AVG(noise_floor), 1) AS "Avg noise dBm",
               ROUND(AVG(clients), 1) AS "Avg clients"
        FROM radio_stats WHERE snapshot_ts >= ? AND snapshot_ts <= ?{extra}
        GROUP BY serial, radio_number""", (start, end, *params))
    return numeric(df, "Avg util %", "Peak util %", "Avg TX %", "Avg RX %", "Avg non-Wi-Fi %",
                   "Avg noise dBm", "Avg clients")


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ap_latest(db, v, start, end, site):
    """Each AP at the newest poll in the window."""
    extra, params = site_clause(site)
    df = query(db, f"""
        SELECT snapshot_ts, ap_name, site_name, model, status, clients, cpu_util, memory_util
        FROM ap_stats
        WHERE snapshot_ts = (SELECT MAX(snapshot_ts) FROM ap_stats
                             WHERE snapshot_ts >= ? AND snapshot_ts <= ?){extra}""",
               (start, end, *params))
    return numeric(df, "clients", "cpu_util", "memory_util")


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading client health...")
def load_health(db, v, start, end, site):
    df = query(db, """SELECT snapshot_ts, client_type, health, clients FROM client_health
                      WHERE snapshot_ts >= ? AND snapshot_ts <= ? AND site_name = ?""",
               (start, end, site or ALL_SITES))
    df["snapshot_ts"] = pd.to_datetime(df["snapshot_ts"])
    return df


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_site_health_latest(db, v, start, end):
    """Every site at the newest poll in the window, with Poor / Fair / Good as columns."""
    df = query(db, """
        SELECT site_name, health, SUM(clients) AS clients FROM client_health
        WHERE site_name <> ? AND client_type = 'Wireless'
          AND snapshot_ts = (SELECT MAX(snapshot_ts) FROM client_health
                             WHERE snapshot_ts >= ? AND snapshot_ts <= ?)
        GROUP BY site_name, health""", (ALL_SITES, start, end))
    if df.empty:
        return df
    wide = df.pivot_table(index="site_name", columns="health", values="clients", fill_value=0)
    return wide.reindex(columns=["Poor", "Fair", "Good"], fill_value=0).astype(int).reset_index()


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_onboarding(db, v, start, end):
    df = query(db, """SELECT snapshot_ts, stage, score FROM onboarding_scores
                      WHERE snapshot_ts >= ? AND snapshot_ts <= ?""", (start, end))
    df["snapshot_ts"] = pd.to_datetime(df["snapshot_ts"])
    return df


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading data usage...")
def load_usage(db, v, start, end):
    df = query(db, """SELECT sample_ts, tx_bytes, rx_bytes FROM usage_samples
                      WHERE sample_ts >= ? AND sample_ts <= ?""", (start, end))
    df["sample_ts"] = pd.to_datetime(df["sample_ts"])
    return numeric(df, "tx_bytes", "rx_bytes")


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading data usage...")
def load_top_clients(db, v, start, end):
    df = query(db, """
        SELECT mac, MAX(client_name) AS client_name, MAX(site_name) AS site_name,
               SUM(usage_bytes) AS usage_bytes, COUNT(*) AS polls
        FROM top_clients WHERE snapshot_ts >= ? AND snapshot_ts <= ?
        GROUP BY mac ORDER BY usage_bytes DESC LIMIT 100""", (start, end))
    return numeric(df, "usage_bytes", "polls")


# --------------------------------------------------------------------------- #
# Refresh: runs build_db.py in the background (shared by everyone, 5 min cooldown)
# --------------------------------------------------------------------------- #
COOLDOWN_S = 300
BUILD_TIMEOUT_S = 3600
BUILD_SCRIPT = Path(os.environ.get("WIFI_BUILD", Path(__file__).resolve().with_name("build_db.py")))
BUILD_DATA = os.environ.get("WIFI_DATA")
SPINNER = ('<style>@keyframes wspin{to{transform:rotate(360deg)}}</style>'
           '<span style="display:inline-block;width:14px;height:14px;border:2px solid '
           'rgba(128,128,128,.35);border-top-color:#3B82F6;border-radius:50%;'
           'animation:wspin .9s linear infinite;vertical-align:-2px;margin-right:8px"></span>')


@st.cache_resource
def refresh_ctl():
    """Refresh state shared by every browser session on this server."""
    return {"lock": threading.Lock(), "running": False, "started": 0.0, "ended": 0.0,
            "ok": None, "summary": "", "log": "", "finish_id": 0}


def _build_one(source, db, data_dir):
    """Run build_db.py for one source. Returns (ok, output lines)."""
    cmd = [sys.executable, str(BUILD_SCRIPT), "--source", source, "--db", str(db.resolve())]
    if data_dir:
        cmd += ["--data-dir", str(data_dir)]
    ok, text = False, ""
    try:
        p = subprocess.run(cmd, cwd=BUILD_SCRIPT.parent, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=BUILD_TIMEOUT_S,
                           env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        ok, text = p.returncode == 0, ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        text = f"build_db.py did not finish within {BUILD_TIMEOUT_S // 60} minutes and was stopped."
    except Exception as e:
        text = f"Could not start build_db.py: {e}"
    return ok, [ln.strip() for ln in text.splitlines() if ln.strip()]


def _run_build(ctl):
    """Runs in a background thread; must not call any st.* function.
    Builds each source that has a data folder; one failing doesn't stop the others."""
    master_dir = Path(BUILD_DATA) if BUILD_DATA else BUILD_SCRIPT.parent / "data"
    central_dir = Path(os.environ.get("WIFI_CENTRAL_DATA", BUILD_SCRIPT.parent / "data_central"))
    ups_dir = Path(os.environ.get("WIFI_UPS_DATA", BUILD_SCRIPT.parent / "data_librenms"))
    temps_dir = Path(os.environ.get("WIFI_TEMPS_DATA", BUILD_SCRIPT.parent / "data_temps"))
    jobs = [(MASTER, "master", DB, Path(BUILD_DATA) if BUILD_DATA else None, master_dir),
            (CENTRAL, "central", CENTRAL_DB, central_dir, central_dir),
            ("UPS", "ups", UPS_DB, ups_dir, ups_dir),
            ("Temperatures", "temps", TEMPS_DB, temps_dir, temps_dir)]
    # With no folder present, run Master anyway so its "folder not found" error is shown
    jobs = [j for j in jobs if j[4].is_dir()] or jobs[:1]

    all_ok, summaries, log = True, [], []
    if len(jobs) > 1:
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            results = list(pool.map(lambda j: _build_one(j[1], j[2], j[3]), jobs))
    else:
        results = [_build_one(j[1], j[2], j[3]) for j in jobs]
    for (label, _, _, _, _), (ok, lines) in zip(jobs, results):
        all_ok = all_ok and ok
        keep = [ln for ln in lines if ln.startswith(("Found", "DB now has"))]
        summaries.append(f"{label}: " + (" | ".join(keep) if (ok and keep)
                                         else (lines[-1] if lines else "no output")))
        log += [f"--- {label} ---", *lines[-15:]]
    with ctl["lock"]:
        ctl.update(running=False, ended=time.time(), ok=all_ok, summary="  \n".join(summaries),
                   log="\n".join(log), finish_id=ctl["finish_id"] + 1)


def start_refresh():
    """Button callback. The cooldown and the 'already running' check are enforced here, so
    a double-click or a second person clicking at the same moment cannot start two builds."""
    ctl = refresh_ctl()
    with ctl["lock"]:
        if ctl["running"] or (ctl["ended"] and time.time() - ctl["ended"] < COOLDOWN_S):
            return
        ctl["running"], ctl["started"] = True, time.time()
    try:
        threading.Thread(target=_run_build, args=(ctl,), daemon=True).start()
    except Exception as e:
        with ctl["lock"]:
            ctl.update(running=False, ended=time.time(), ok=False, summary=str(e), log=str(e),
                       finish_id=ctl["finish_id"] + 1)


def _mmss(sec):
    sec = int(max(0, sec))
    return f"{sec // 60}:{sec % 60:02d}"


def _refresh_state():
    ctl = refresh_ctl()
    with ctl["lock"]:
        s = {k: v for k, v in ctl.items() if k != "lock"}
    now = time.time()
    left = max(0.0, COOLDOWN_S - (now - s["ended"])) if s["ended"] else 0.0
    return s, now, left


def _render_refresh_body(s, now, left, active_mode):
    seen = st.session_state.setdefault("seen_finish", s["finish_id"])
    if s["finish_id"] != seen:
        # A refresh finished: rerun so db_version(db) picks up whichever DBs changed
        # without wiping cached queries for unchanged databases across all open tabs.
        st.session_state["seen_finish"] = s["finish_id"]
        st.rerun()

    # Transition between idle (15s poll) and active (1s ticker) fragments cleanly
    is_active = s["running"] or left > 0
    if is_active != active_mode:
        st.rerun()

    if not BUILD_SCRIPT.exists():
        st.button("Refresh data", disabled=True, key="refresh_btn_missing")
        st.caption(f"build_db.py not found at {BUILD_SCRIPT}. Put it next to dashboard.py "
                   "or set the WIFI_BUILD environment variable.")
        return

    if s["running"]:
        st.button("Refreshing...", disabled=True, key="refresh_btn_running")
        st.markdown(f"{SPINNER}Updating database... {_mmss(now - s['started'])}",
                    unsafe_allow_html=True)
        st.caption("Loading new source files. The dashboard reloads when this finishes.")
    else:
        st.button("Refresh data", disabled=left > 0, on_click=start_refresh, key="refresh_btn_idle",
                  help="Runs build_db.py to load new files, then reloads the dashboard. "
                       "Available once every 5 minutes.")
        if left > 0:
            st.caption(f"Next refresh available in {_mmss(left + 0.99)}")

    if s["ended"] and not s["running"]:
        when = datetime.fromtimestamp(s["ended"]).strftime("%b %d, %H:%M")
        if s["ok"]:
            st.caption(f"Last refreshed {when}" + (f"  \n{s['summary']}" if s["summary"] else ""))
        else:
            st.error(f"Last refresh failed ({when})")
            with st.expander("Details"):
                st.code(s["log"] or s["summary"] or "No output", language=None)


@st.fragment(run_every=1)
def _refresh_panel_active():
    """1-second ticker used only while a build is running or the cooldown is counting down."""
    s, now, left = _refresh_state()
    _render_refresh_body(s, now, left, active_mode=True)


@st.fragment(run_every=15)
def _refresh_panel_idle():
    """Low-frequency check when idle so open tabs don't rerun every second."""
    s, now, left = _refresh_state()
    _render_refresh_body(s, now, left, active_mode=False)


def refresh_panel():
    """Refresh button + status: ticks every 1s only while active, every 15s when idle."""
    s, _, left = _refresh_state()
    if s["running"] or left > 0:
        _refresh_panel_active()
    else:
        _refresh_panel_idle()


# --------------------------------------------------------------------------- #
# Time buckets
# --------------------------------------------------------------------------- #
def bucket_start(s, grain):
    """Start of the hour / day / week that each timestamp falls in."""
    if grain == "Hour":
        return s.dt.floor("h")
    if grain == "Day":
        return s.dt.floor("D")
    return s.dt.to_period("W").dt.start_time          # weeks start on Monday


def bucket_step(grain):
    return {"Hour": pd.Timedelta(hours=1), "Day": pd.Timedelta(days=1),
            "Week": pd.Timedelta(days=7)}[grain]


def all_periods(lo, hi, grain):
    first = bucket_start(pd.Series([lo]), grain).iloc[0]
    return pd.date_range(first, hi, freq=bucket_step(grain))


def expand(df, grain, lo, hi):
    """One row per (assignment, bucket it was connected in), so a device that stays
    connected for 3 days counts on each of those days (and in each of those hours)."""
    d = df[["mac", "name", "role", "essid", "source", "a_first", "a_last"]].copy()
    d["a_first"] = d.a_first.clip(lower=lo)
    d["a_last"] = d.a_last.clip(upper=hi)
    d = d[d.a_first <= d.a_last]
    step = bucket_step(grain)
    b0, b1 = bucket_start(d.a_first, grain), bucket_start(d.a_last, grain)
    n = ((b1 - b0) // step + 1).clip(lower=1).astype(int)
    out = d.loc[d.index.repeat(n.to_numpy())]
    k = out.groupby(level=0).cumcount().to_numpy()
    out = out.assign(period=b0.loc[out.index].to_numpy()
                     + pd.to_timedelta(k * step.value, unit="ns").to_numpy())
    return out.drop(columns=["a_first", "a_last"])


# --------------------------------------------------------------------------- #
# Clients connected at once
# --------------------------------------------------------------------------- #
def merged_intervals(d):
    """Merge each device's overlapping or touching (start, end) intervals into one."""
    d = d.sort_values(["mac", "start"])
    prev_end = d.groupby("mac").end.cummax().groupby(d.mac).shift()
    group = (prev_end.isna() | (d.start > prev_end)).cumsum()
    return d.groupby(group).agg(mac=("mac", "first"), start=("start", "min"), end=("end", "max"))


def devices_in_both(times, sess):
    """At each time, how many devices were in a session on both systems at once.

    Per-poll device lists aren't stored, so this comes from the session intervals. It is exact
    when nothing overlaps (0), and otherwise close: a session can bridge a short absence, so a
    device bouncing between the systems can be counted as in both for that gap.
    """
    d = sess[["source", "mac"]].assign(start=sess.a_first.dt.round(f"{POLL_MIN}min"),
                                       end=sess.a_last.dt.round(f"{POLL_MIN}min"))
    sources = d.source.unique()
    if len(sources) < 2:
        return np.zeros(len(times), dtype=int)
    a = merged_intervals(d[d.source == sources[0]])
    b = merged_intervals(d[d.source == sources[1]])
    j = a.merge(b, on="mac", suffixes=("_a", "_b"))
    j = j.assign(start=j[["start_a", "start_b"]].max(axis=1), end=j[["end_a", "end_b"]].min(axis=1))
    j = j[j.start <= j.end]
    t = times.to_numpy()
    return (np.searchsorted(np.sort(j.start.to_numpy()), t, side="right")
            - np.searchsorted(np.sort(j.end.to_numpy()), t, side="left"))


def concurrent_clients(polls, snap, sess, combined):
    """Clients connected at every poll (polls with nobody connected count as 0)."""
    per = (polls.merge(snap.groupby(["source", "snapshot_ts"], as_index=False).clients.sum(),
                       on=["source", "snapshot_ts"], how="left").fillna({"clients": 0}))
    if not combined:
        return per[["snapshot_ts", "clients"]]
    # The two systems' polls land a moment apart, so line them up on the poll interval
    per["snapshot_ts"] = per.snapshot_ts.dt.round(f"{POLL_MIN}min")
    wide = per.pivot_table(index="snapshot_ts", columns="source", values="clients", aggfunc="max")
    # The overlap can't exceed what the smaller system reported, and is 0 if a system has no
    # poll at that time (its session may bridge a failed poll, but it reported nobody)
    in_both = np.minimum(devices_in_both(wide.index, sess), wide.min(axis=1, skipna=False).fillna(0))
    return (wide.sum(axis=1) - in_both).rename("clients").rename_axis("snapshot_ts").reset_index()


# --------------------------------------------------------------------------- #
# Chart styling
# --------------------------------------------------------------------------- #
def style(fig, title, height=380, unified=False):
    fig.update_layout(
        template="plotly_dark" if DARK else "plotly_white", height=height,
        margin=dict(l=8, r=8, t=60, b=8),
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        hoverlabel=dict(bgcolor=PANEL, font=dict(color=INK)),
        title=dict(text=title, x=0, font=dict(size=17, color=INK)),
        font=dict(family="Segoe UI, Inter, Arial, sans-serif", size=13, color=INK),
        legend=dict(orientation="h", y=-0.14, x=0, title=None),
        hovermode="x unified" if unified else "closest")
    fig.update_xaxes(showgrid=False, title=None, automargin=True)
    fig.update_yaxes(gridcolor=GRID, zeroline=False, title=None, automargin=True)
    return fig


def show(fig):
    st.plotly_chart(fig, config=CHART_CFG, theme=None)


def fit_one_period(fig, periods, grain):
    """With a single time bucket, Plotly zooms the axis to fractions of a second, a line has
    nothing to connect and a bar has no width. Show that one hour / day / week properly."""
    found = pd.Series(periods).dropna().unique()
    if len(found) != 1:
        return fig
    period, step = pd.Timestamp(found[0]), bucket_step(grain)
    label = {"Hour": f"{period:%b %d %H:%M}", "Day": f"{period:%b %d}",
             "Week": f"Week of {period:%b %d}"}[grain]
    fig.update_xaxes(range=[period - step / 2, period + step / 2], tickvals=[period], ticktext=[label])
    fig.update_traces(mode="lines+markers", marker_size=10, selector=dict(type="scatter"))
    fig.update_traces(width=step.total_seconds() * 1000 * 0.6, selector=dict(type="bar"))
    return fig


# Control characters (not tab or line breaks), which an Excel file can't hold. Devices can
# report names that end in one, such as a NUL after a Windows host name.
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def defused(df):
    """Text cells that Excel won't run as a formula. Host and client names are chosen by whoever
    owns the device, so one starting with = + - @ could otherwise run when the file is opened.
    Invisible control characters are removed, since Excel files can't contain them."""
    def defuse(value):
        if not isinstance(value, str):
            return value
        value = CONTROL_CHARS.sub("", value)
        if value[:1] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + value
        return value
    return df.apply(lambda col: col if pd.api.types.is_numeric_dtype(col)
                    or pd.api.types.is_datetime64_any_dtype(col) else col.map(defuse))


def csv_safe(df):
    return defused(df).to_csv(index=False)


def hbar(counts, label_col, value_col, title, color=BLUE, n=10, fmt=",.0f"):
    d = numeric(counts, value_col).dropna(subset=[value_col]).nlargest(n, value_col).sort_values(value_col)
    # Plotly reads a little HTML in labels (links included), and some labels are device names
    # chosen by their owners, so show them as plain text
    d = d.assign(**{label_col: d[label_col].astype(str).map(lambda s: escape(s, quote=False))})
    top = float(d[value_col].max()) if len(d) else 0.0
    fig = px.bar(d, x=value_col, y=label_col, orientation="h", text=value_col,
                 color_discrete_sequence=[color])
    fig.update_traces(texttemplate=f"%{{x:{fmt}}}", textposition="outside", cliponaxis=False)
    fig.update_xaxes(visible=False, range=[0, (top or 1) * 1.3])      # room for labels
    fig.update_yaxes(showgrid=False)
    fig = style(fig, title, height=max(260, 34 * len(d) + 90))
    fig.update_layout(margin=dict(l=8, r=30, t=60, b=8))
    return fig


# --------------------------------------------------------------------------- #
# Users and devices, Wireless utilization, Client health, Data usage
# --------------------------------------------------------------------------- #
def fmt_bytes(n):
    n = 0.0 if pd.isna(n) else float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000:
            return f"{n:,.1f} {unit}"
        n /= 1000
    return f"{n:,.1f} PB"


def in_grain(df, ts_col, grain, value_cols, how="mean", by=()):
    """Roll a time series up to the selected trend interval."""
    keys = [*by, "period"]
    return df.assign(period=bucket_start(df[ts_col], grain)).groupby(keys, as_index=False)[value_cols].agg(how)


def pick_site(sites, key):
    """A site filter for a Central tab. Returns None for all sites."""
    if len(sites) < 2:
        return None
    picked = st.selectbox("Site", ["All sites", *sites], key=key)
    return None if picked == "All sites" else picked


ALL_COLUMNS = "All columns"


def search_rows(table, text, field):
    """Rows where `text` appears (any case) in the chosen column, or in any column.
    A MAC also matches when typed with other separators, such as aabb.ccdd.eeff or AA-BB-..."""
    cols = list(table.columns) if field == ALL_COLUMNS else [field]
    as_text = table[cols].astype("string").fillna("")
    hit = as_text.apply(lambda col: col.str.contains(text, case=False, regex=False)).any(axis=1)

    hex_digits = re.sub(r"[^0-9a-f]", "", text.lower())
    looks_like_mac = (re.fullmatch(r"[0-9A-Fa-f:.\-\s]+", text.strip())
                      and (field == "MAC" or re.search(r"[:\-]", text) or len(hex_digits) == 12))
    if "MAC" in cols and hex_digits and looks_like_mac:
        bare = table["MAC"].astype("string").fillna("").str.replace(":", "").str.lower()
        hit |= bare.str.contains(hex_digits, regex=False)
    return hit


def render_users(sess):
    """One row per user + device, from the latest session of each."""
    last = sess.sort_values("s_last").groupby(["name", "mac"], dropna=False, as_index=False).agg(
        First_seen=("s_first", "min"), Last_seen=("s_last", "max"), Visits=("session_id", "nunique"),
        **{c: (c, "last") for c in ("ip", "ap_name", "essid", "role", "os", "vendor", "host_name",
                                    "client_name", "site_name", "snr")})
    sources = sess.groupby("mac").source.agg(lambda s: ", ".join(sorted(s.unique())))
    last["Source"] = last.mac.map(sources)
    last["Devices"] = last.groupby("name", dropna=False).mac.transform("nunique")
    last.loc[last.name.isna(), "Devices"] = 1       # unnamed devices aren't one person's devices
    last["User"] = last.name.fillna("(no username)")

    named = last[last.name.notna()]
    per_user = named.groupby("name").mac.nunique()
    k = st.columns(4)
    k[0].metric("Named users", f"{len(per_user):,}")
    k[1].metric("Avg devices per user", f"{per_user.mean():,.1f}" if len(per_user) else "-")
    k[2].metric("Users with 2+ devices", f"{(per_user >= 2).sum():,}")
    k[3].metric("Devices with no username", f"{last.name.isna().sum():,}",
                help="Common on networks without a user login, such as PSK or open networks.")

    table = last.rename(columns={
        "mac": "MAC", "ip": "IP", "ap_name": "AP", "essid": "Network", "role": "Role", "os": "OS",
        "vendor": "Vendor", "host_name": "Host name", "client_name": "Client name",
        "site_name": "Site", "snr": "SNR", "First_seen": "First seen", "Last_seen": "Last seen"})
    table = table.dropna(axis=1, how="all")         # Aruba Master has no site, vendor or SNR
    leading = ["User", "Devices", "MAC", "Client name", "Host name", "OS", "Vendor", "Network",
               "Role", "AP", "Site", "SNR", "IP", "Last seen", "First seen", "Visits", "Source"]
    table = table[[c for c in leading if c in table]]

    c_text, c_field = st.columns([3, 1])
    with c_field:
        field = st.selectbox("Search in", [ALL_COLUMNS, *table.columns], key="user_search_field")
    with c_text:
        search = st.text_input(
            "Find a user, device or MAC address", key="user_search",
            placeholder=("Any part of a user, MAC, IP, OS, network, AP..." if field == ALL_COLUMNS
                         else f"Any part of the {field}"))
    if search.strip():
        table = table[search_rows(table, search.strip(), field)]
    table = table.sort_values(["Devices", "User", "MAC"], ascending=[False, True, True])
    show_table(table, hide_index=True)
    st.download_button("Download CSV", csv_safe(table), "wifi_users_devices.csv",
                       "text/csv", key="users_csv")
    st.caption("One row per user and device. Details are from the most recent visit in this time range.")


def render_utilization(db, v, start, end, grain):
    site = pick_site(load_sites(db, v), "util_site")
    trend = load_radio_trend(db, v, start, end, site)
    table = load_radio_table(db, v, start, end, site)
    aps = load_ap_latest(db, v, start, end, site)
    if trend.empty and aps.empty:
        st.info("No utilization data in this time range.")
        return

    online = aps[aps.status.astype(str).str.upper() == "ONLINE"]
    has_readings = table["Avg util %"].notna().any()
    k = st.columns(4)
    k[0].metric("Avg channel utilization", f"{trend.avg_util.mean():,.1f}%" if has_readings else "-")
    k[1].metric("Radios that peaked at 80%+",
                f"{(table['Peak util %'] >= 80).sum():,}" if has_readings else "-",
                help="80% is a common rule of thumb for a congested channel, not an Aruba limit.")
    k[2].metric("APs online", f"{len(online):,} of {len(aps):,}")
    k[3].metric("Avg AP CPU", f"{online.cpu_util.mean():,.0f}%" if online.cpu_util.notna().any() else "-")

    if not has_readings:
        st.warning("Central gave no channel utilization readings for this time range. Run "
                   "`python C_LOGS_central.py` and look for a line starting `Warning - radios`, "
                   "which gives the reason.")
        return

    c1, c2 = st.columns([3, 2])
    with c1:
        t = in_grain(trend.dropna(subset=["avg_util"]), "snapshot_ts", grain, ["avg_util"], by=["band"])
        fig = px.line(t, x="period", y="avg_util", color="band", color_discrete_sequence=PALETTE,
                      labels={"avg_util": "Utilization %", "band": "Band"})
        fig.update_yaxes(rangemode="tozero")
        show(style(fit_one_period(fig, t.period, grain), "Average channel utilization by band", unified=True))
    with c2:
        d = table.dropna(subset=["Avg util %"]).assign(
            Label=lambda x: x["AP"].astype(str) + " / " + x["Band"].fillna(x["Radio"].astype(str)).astype(str))
        show(hbar(d, "Label", "Avg util %", "Busiest radios (avg utilization %)", color=PURPLE))
    with st.expander("All radios"):
        show_table(table.sort_values("Avg util %", ascending=False), hide_index=True)
        st.download_button("Download CSV", csv_safe(table), "wifi_radio_utilization.csv",
                           "text/csv", key="radio_csv")


def render_health(db, v, start, end, grain, sess):
    st.caption("Central reports health as counts of clients rated Poor, Fair or Good, for the "
               "account and per site. It has no health score per client, so the table at the "
               "bottom uses each client's signal-to-noise ratio instead.")
    site = pick_site(load_sites(db, v), "health_site")
    health = load_health(db, v, start, end, site)
    health = health[health.client_type == "Wireless"]
    if health.empty:
        st.info("No client health data in this time range.")
    else:
        newest = health[health.snapshot_ts == health.snapshot_ts.max()]
        counts = newest.groupby("health").clients.sum()
        rated = int(counts.sum())
        k = st.columns(3)
        for slot, level in zip(k, ("Good", "Fair", "Poor")):
            n = int(counts.get(level, 0))
            slot.metric(f"{level} now", f"{n:,}" + (f" ({n / rated:.0%})" if rated else ""))
        t = in_grain(health, "snapshot_ts", grain, ["clients"], by=["health"])
        fig = px.bar(t, x="period", y="clients", color="health", color_discrete_map=HEALTH_COLORS,
                     category_orders={"health": ["Good", "Fair", "Poor"]},
                     labels={"clients": "Clients", "health": "Health"})
        show(style(fit_one_period(fig, t.period, grain), "Wireless client health (average clients per poll)",
                   unified=True))

    c1, c2 = st.columns(2)
    onboarding = load_onboarding(db, v, start, end)
    with c1:
        if onboarding.empty:
            st.info("No onboarding scores in this time range.")
        else:
            t = in_grain(onboarding, "snapshot_ts", grain, ["score"], by=["stage"])
            fig = px.line(t, x="period", y="score", color="stage", color_discrete_sequence=PALETTE,
                          labels={"score": "Score %", "stage": "Stage"})
            fig.update_yaxes(range=[0, 100])
            show(style(fit_one_period(fig, t.period, grain), "Client onboarding score (whole account)",
                       unified=True))
    with c2:
        sites = load_site_health_latest(db, v, start, end)
        if not sites.empty:
            st.markdown("**Sites by poor wireless health, latest poll**")
            sites = sites.assign(share=sites.Poor / sites[["Poor", "Fair", "Good"]].sum(axis=1).replace(0, np.nan))
            sites = sites.sort_values("share", ascending=False)
            sites["Poor %"] = (sites.pop("share") * 100).round(1)
            show_table(sites.rename(columns={"site_name": "Site"}), hide_index=True)

    latest = sess[sess.source == CENTRAL]
    latest = latest[latest.s_last == latest.s_last.max()].drop_duplicates("mac")
    latest = latest.assign(SNR=pd.to_numeric(latest.snr, errors="coerce")).dropna(subset=["SNR"])
    if not latest.empty:
        st.markdown("**Clients with the weakest signal, latest poll**")
        weak = latest.nsmallest(25, "SNR").rename(columns={
            "name": "User", "mac": "MAC", "client_name": "Client name", "ap_name": "AP",
            "essid": "Network", "site_name": "Site"})
        show_table(weak[["User", "Client name", "MAC", "SNR", "AP", "Network", "Site"]], hide_index=True)


def render_usage(db, v, start, end, grain):
    usage = load_usage(db, v, start, end)
    top = load_top_clients(db, v, start, end)
    if usage.empty and top.empty:
        st.info("No data usage in this time range.")
        return
    tx, rx = usage.tx_bytes.sum(), usage.rx_bytes.sum()
    k = st.columns(3)
    k[0].metric("Total data", fmt_bytes(tx + rx))
    k[1].metric("Transmitted (TX)", fmt_bytes(tx))
    k[2].metric("Received (RX)", fmt_bytes(rx))
    c1, c2 = st.columns([3, 2])
    with c1:
        if not usage.empty:
            t = in_grain(usage, "sample_ts", grain, ["tx_bytes", "rx_bytes"], how="sum")
            t = t.assign(TX=t.tx_bytes / 1e9, RX=t.rx_bytes / 1e9)
            fig = px.line(t.melt("period", ["TX", "RX"], var_name="Direction", value_name="GB"),
                          x="period", y="GB", color="Direction", color_discrete_sequence=[BLUE, TEAL])
            show(style(fit_one_period(fig, t.period, grain), f"Data used per {grain.lower()} (GB)", unified=True))
    with c2:
        if not top.empty:
            d = top.assign(GB=(top.usage_bytes / 1e9).round(2),
                           Client=top.client_name.fillna(top.mac))
            show(hbar(d, "Client", "GB", "Top clients by data (GB)", color=TEAL))
    if not top.empty:
        with st.expander("Top clients"):
            d = top.assign(Data=top.usage_bytes.map(fmt_bytes)).rename(columns={
                "client_name": "Client name", "mac": "MAC", "site_name": "Site",
                "polls": "Polls in top list"})
            show_table(d[["Client name", "MAC", "Site", "Data", "Polls in top list"]], hide_index=True)
    st.caption("Totals are for the whole account, so they aren't affected by the sidebar filters. "
               "Central only names the top 100 clients each poll, so a client's total counts just "
               "the polls it made that list.")


# --------------------------------------------------------------------------- #
# Wall view (?view=wall): one full-screen page for a wall display that updates itself
# --------------------------------------------------------------------------- #
WALL_REFRESH_S = 60         # how often the wall re-reads the databases
WALL_STALE_MIN = 30         # data older than this is flagged (polls run every POLL_MIN)
WALL_CHART_H = 330          # clients and busiest radios
WALL_USAGE_H = 220          # data usage strip along the bottom (all fits a 1600x900 screen)
BUSY_UTIL = 80              # channel utilization counted as busy, %
WALL_TOP_APS = 8            # APs in the "Highest actively used APs" chart
# Wall chrome: no sidebar, toolbar or footer, and the whole screen width
WALL_CHROME_CSS = """
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"],
[data-testid="collapsedControl"], header[data-testid="stHeader"], [data-testid="stToolbar"],
footer {display: none !important;}
.block-container {padding: 1.2rem 2rem 0.5rem !important; max-width: none !important;}
"""
# The header and tiles, shared by both walls and (resized, see PAGE_TILE_CSS) the pages
TILE_CSS = """
.wall-head {display: flex; justify-content: space-between; align-items: baseline;
    flex-wrap: wrap; gap: 4px 24px; margin-bottom: 14px;}
.wall-title {font-size: clamp(1.6rem, 2.4vw, 2.6rem); font-weight: 700;}
.wall-clock {font-size: clamp(1.1rem, 1.7vw, 1.9rem); opacity: .85;
    font-variant-numeric: tabular-nums;}
.wall-fresh {font-size: clamp(0.95rem, 1.2vw, 1.3rem); opacity: .75;}
.wall-fresh.stale {opacity: 1; color: #F59E0B; font-weight: 650;}
.wall-grid {display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 12px; margin-bottom: 8px;}
.wall-tile {border: 1px solid rgba(128,128,128,.3); border-left: 6px solid #3B82F6;
    border-radius: 12px; padding: 10px 14px;}
.wall-label {font-size: clamp(0.9rem, 1.1vw, 1.2rem); opacity: .75;}
.wall-value {font-size: clamp(1.8rem, 3vw, 3.6rem); font-weight: 700; line-height: 1.15;
    white-space: nowrap; font-variant-numeric: tabular-nums;}
.wall-of {font-size: .5em; opacity: .7; font-weight: 600;}
.wall-sub {font-size: clamp(0.85rem, 1vw, 1.15rem); opacity: .75; line-height: 1.3;
    min-height: 2.6em; overflow: hidden; display: -webkit-box; -webkit-box-orient: vertical;
    -webkit-line-clamp: 2;}
.wall-good {border-left-color: #10B981;}
.wall-warn {border-left-color: #F59E0B;} .wall-warn .wall-value {color: #F59E0B;}
.wall-bad {border-left-color: #EF4444;} .wall-bad .wall-value {color: #EF4444;}
.wall-off {border-left-color: rgba(128,128,128,.45);}
"""
WALL_CSS = f"<style>{WALL_CHROME_CSS}{TILE_CSS}</style>"


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ap_clients(db, v, ts):
    """Clients on each AP at one poll, all networks together."""
    df = query(db, """SELECT ap_name, SUM(clients) AS clients FROM snapshot_counts
                      WHERE snapshot_ts = ? AND ap_name <> 'unknown' GROUP BY ap_name""", (ts,))
    return numeric(df, "clients")


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_radio_latest(db, v, start, end):
    """Every radio at the newest radio poll in the window."""
    df = query(db, """
        SELECT COALESCE(ap_name, serial) AS ap,
               COALESCE(band, 'radio ' || radio_number) AS band, channel_util
        FROM radio_stats
        WHERE snapshot_ts = (SELECT MAX(snapshot_ts) FROM radio_stats
                             WHERE snapshot_ts >= ? AND snapshot_ts <= ?)""", (start, end))
    return numeric(df, "channel_util")


def short(source):
    """'Aruba Master' -> 'Master', so six tiles fit across the screen."""
    return source.replace("Aruba ", "")


def tile(label, value, sub="", state="", accent=None, of=""):
    # The accent ties a tile to its line on the chart; a warning color takes its place
    css = f' style="border-left-color: {accent}"' if accent and not state else ""
    of_html = f'<span class="wall-of"> / {escape(of)}</span>' if of else ""
    return (f'<div class="wall-tile {"wall-" + state if state else ""}"{css}>'
            f'<div class="wall-label">{escape(label)}</div>'
            f'<div class="wall-value">{escape(value)}{of_html}</div>'
            f'<div class="wall-sub">{escape(sub)}</div></div>')


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_master_aps(db, v, start, end):
    """The Master's AP database at its newest poll in the window, or None if this database
    has never had AP status loaded (C_LOGS_v1.py collects it, build_db.py loads it)."""
    if query(db, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ap_status'").empty:
        return None
    df = query(db, """
        SELECT snapshot_ts, ap_name, is_up FROM ap_status
        WHERE snapshot_ts = (SELECT MAX(snapshot_ts) FROM ap_status
                             WHERE snapshot_ts >= ? AND snapshot_ts <= ?)""", (start, end))
    df["snapshot_ts"] = pd.to_datetime(df["snapshot_ts"])
    return df


def ap_tile(label, names, is_up, ts, now):
    """APs up out of all known, naming the ones that are down."""
    if not len(names):
        return tile(label, "-", "no AP data in the last 24 hours", "off")
    up = int(is_up.sum())
    if now - pd.Timestamp(ts) > pd.Timedelta(minutes=WALL_STALE_MIN):
        return tile(label, f"{up:,}", f"no new AP data since {pd.Timestamp(ts):%a %H:%M}", "warn",
                    of=f"{len(names):,}")
    down = sorted(names[~is_up].fillna("unnamed").astype(str))
    sub = "all up" if not down else (f"down: {', '.join(down[:3])}"
                                         + (f" +{len(down) - 3} more" if len(down) > 3 else ""))
    return tile(label, f"{up:,}", sub, "bad" if down else "good", of=f"{len(names):,}")


def wall_show(fig, title, legend=False, height=WALL_CHART_H):
    fig = style(fig, title, height=height)
    # Legend top right, beside the title, so it doesn't take height from the chart
    fig.update_layout(font_size=16, title_font_size=22, showlegend=legend,
                      legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1))
    st.plotly_chart(fig, config={"staticPlot": True}, theme=None)


def wall_usage(usage, hi):
    """Central's account-wide TX / RX as average Mbps per poll interval, for the last 24 hours.
    The newest interval is left out until its samples have all arrived, so it can't show as a
    false drop."""
    u = usage.dropna(subset=["sample_ts"]).sort_values("sample_ts")
    if u.empty:
        return u
    step = u.sample_ts.diff().median()
    complete_to = u.sample_ts.max() + (step if pd.notna(step) else pd.Timedelta(0))
    width = pd.Timedelta(minutes=POLL_MIN)
    bins = (u.assign(period=u.sample_ts.dt.floor(width))
            .groupby("period")[["tx_bytes", "rx_bytes"]].sum(min_count=1))
    bins = bins[(bins.index + width <= complete_to) & (bins.index >= hi - pd.Timedelta(hours=24))]
    to_mbps = 8 / width.total_seconds() / 1e6
    return (pd.DataFrame({"period": bins.index, "TX": bins.tx_bytes * to_mbps,
                          "RX": bins.rx_bytes * to_mbps})
            .melt("period", var_name="Direction", value_name="Mbps"))


def wall_clients_tile(source, conc, newest, stale, accent):
    """One system's clients at its newest poll, and at the same time yesterday."""
    label = f"{short(source)} clients now"
    if conc.empty:
        return tile(label, "-", "no polls in the last 24 hours", "off")
    row = conc.iloc[-1]
    now_n = int(row.clients)
    if stale:
        return tile(label, f"{now_n:,}", f"no new data since {newest:%a %H:%M}", "warn")

    target = row.snapshot_ts - pd.Timedelta(hours=24)
    gap = (conc.snapshot_ts - target).abs()
    if gap.min() > pd.Timedelta(minutes=POLL_MIN):
        return tile(label, f"{now_n:,}", "no poll this time yesterday", accent=accent)
    was = int(conc.loc[gap.idxmin(), "clients"])
    pct = (now_n - was) / was if was else None
    change = "" if pct is None else " (no change)" if abs(pct) < 0.005 else f" ({pct:+.0%})"
    return tile(label, f"{now_n:,}", f"{was:,} this time yesterday{change}", accent=accent)


@st.fragment(run_every=WALL_REFRESH_S)
def render_wall():
    now = pd.Timestamp.now()
    versions = {n: db_version(p) for n, p in SOURCE_DBS.items() if p.exists()}
    bounds = {n: get_bounds(str(SOURCE_DBS[n]), v) for n, v in versions.items()}
    active = [n for n, b in bounds.items() if b]
    def head(fresh_html=""):
        return ('<div class="wall-head"><div class="wall-title">Wi-Fi now</div>' + fresh_html
                + f'<div class="wall-clock">{now:%a %d %b  %H:%M}</div></div>')

    if not active:
        st.markdown(head(), unsafe_allow_html=True)
        st.warning("The databases don't have any client data yet. Check that Timer.py is running.")
        return

    combined = len(active) > 1
    newest = {n: get_max_timestamp(str(SOURCE_DBS[n]), versions[n]) for n in active}
    # The window ends at the newest poll, not the clock, so the cached results stay valid
    # until new data arrives instead of being reloaded every minute
    hi = max(newest.values())
    lo = hi - pd.Timedelta(hours=24, minutes=2 * POLL_MIN)
    start, end = lo.strftime(TS_FMT), hi.strftime(TS_FMT)

    stale = [n for n in active if now - newest[n] > pd.Timedelta(minutes=WALL_STALE_MIN)]
    if stale:
        fresh_html = ('<div class="wall-fresh stale">'
                      + escape(", ".join(f"{n} data is from {newest[n]:%a %H:%M}" for n in stale))
                      + " - check that Timer.py is running</div>")
    else:
        fresh_html = f'<div class="wall-fresh">Updated {hi:%H:%M}</div>'
    st.markdown(head(fresh_html), unsafe_allow_html=True)

    # Each system on its own, so neither hides the other and a stalled one is easy to spot
    colors = {MASTER: BLUE, CENTRAL: TEAL}
    sess = stack([load_sessions(str(SOURCE_DBS[n]), versions[n], n, start, end) for n in active])
    conc, tiles = {}, []
    for n in active:
        polls, snap, _ = load_snapshots(str(SOURCE_DBS[n]), versions[n], n, start, end)
        conc[n] = (concurrent_clients(polls, snap, sess, False).sort_values("snapshot_ts")
                   .assign(source=n))
        tiles.append(wall_clients_tile(n, conc[n], newest[n], n in stale, colors[n]))

    today = sess[sess.s_last >= hi.normalize()] if len(sess) else sess
    per_source = today.groupby("source").mac.nunique() if len(today) else pd.Series(dtype=int)
    tiles.append(tile("Devices today", f"{today.mac.nunique():,}",
                      "  ·  ".join(f"{short(n)} {per_source.get(n, 0):,}"
                                   for n in active) if combined else
                      f"{today.name.nunique():,} named users"))

    mv = versions.get(MASTER) if MASTER in active else None
    master_aps = load_master_aps(str(DB), mv, start, end) if mv is not None else None
    if master_aps is not None:                      # None until AP status is first collected
        tiles.append(ap_tile(f"{short(MASTER)} APs up", master_aps.ap_name,
                             master_aps.is_up.astype(bool),
                             master_aps.snapshot_ts.max() if len(master_aps) else None, now))

    cv = versions.get(CENTRAL) if CENTRAL in active else None
    cdb = str(CENTRAL_DB)
    radios = usage = pd.DataFrame()
    if cv is not None and has_metrics(cdb, cv):
        # Usage samples run slightly past the poll that collected them
        usage = wall_usage(load_usage(cdb, cv, start, (hi + pd.Timedelta(minutes=POLL_MIN))
                                      .strftime(TS_FMT)), hi)
        aps = load_ap_latest(cdb, cv, start, end, None)
        tiles.append(ap_tile(f"{short(CENTRAL)} APs up", aps.ap_name,
                             aps.status.astype(str).str.upper() == "ONLINE",
                             aps.snapshot_ts.max() if len(aps) else None, now))

        radios = load_radio_latest(cdb, cv, start, end).dropna(subset=["channel_util"])
        if radios.empty:
            tiles.append(tile("Channel utilization", "-", "no radio readings", "off"))
        else:
            busy = int((radios.channel_util >= BUSY_UTIL).sum())
            tiles.append(tile("Channel utilization", f"{radios.channel_util.mean():.0f}%",
                              f"{busy:,} radio{'s' if busy != 1 else ''} at {BUSY_UTIL}%+",
                              "warn" if busy else "good"))
    st.markdown('<div class="wall-grid">' + "".join(tiles) + "</div>", unsafe_allow_html=True)

    c1, c2 = st.columns([3, 2])
    with c1:
        day = pd.concat(conc.values(), ignore_index=True)
        day = day[day.snapshot_ts >= hi - pd.Timedelta(hours=24)]
        if day.empty:
            st.info("No polls in the last 24 hours.")
        else:
            fig = px.line(day, x="snapshot_ts", y="clients", color="source",
                          color_discrete_map=colors, labels={"source": ""})
            fig.update_traces(line_width=4)
            fig.update_yaxes(rangemode="tozero")
            wall_show(fig, "Clients connected, last 24 hours", legend=combined)
    with c2:
        # Both systems' APs in one list, each at its system's newest poll. A system that has
        # stopped reporting is left out (the header flags it), unless none are current.
        current = [n for n in active if n not in stale] or active
        per_ap = pd.concat([load_ap_clients(str(SOURCE_DBS[n]), versions[n],
                                            newest[n].strftime(TS_FMT)) for n in current],
                           ignore_index=True)
        per_ap = per_ap.groupby("ap_name", as_index=False).clients.sum()
        if per_ap.clients.sum() > 0:
            wall_show(hbar(per_ap, "ap_name", "clients", "", color=PURPLE, n=WALL_TOP_APS),
                      "Highest actively used APs (clients now)")
        else:
            st.info("No clients on any AP at the newest poll.")

    if not usage.empty:
        fig = px.line(usage, x="period", y="Mbps", color="Direction",
                      color_discrete_map={"TX": PURPLE, "RX": "#F59E0B"})
        fig.update_traces(line_width=4)
        fig.update_yaxes(rangemode="tozero")
        wall_show(fig, f"Aruba Central data usage, last 24 hours (average Mbps per {POLL_MIN} min)",
                  legend=True, height=WALL_USAGE_H)


# --------------------------------------------------------------------------- #
# UPS (ups.db): Tripp Lite UPS from LibreNMS. Shared by the home page, the UPS page and its report
# --------------------------------------------------------------------------- #
UPS_SLA_TARGET = 99.9       # availability below this is flagged, %
UPS_OTHER_SENSORS = 3       # extra sensors listed per card, beyond the main two
UPS_TOP_LINES = 8           # UPS drawn in the temperature chart unless some are picked
# Status cards, sized for a normal page
UPS_CSS = """<style>
.ups-grid {display: grid; grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr));
    gap: 12px; margin: 4px 0 14px;}
.ups-card {border: 1px solid rgba(128,128,128,.3); border-left: 5px solid #10B981;
    border-radius: 10px; padding: 8px 14px 10px; min-width: 0;}
.ups-card.warn {border-left-color: #F59E0B;}
.ups-card.bad {border-left-color: #EF4444;}
.ups-head {display: flex; justify-content: space-between; align-items: baseline; gap: 10px;}
.ups-name {font-size: 1.05rem; font-weight: 650; min-width: 0;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;}
.ups-state {font-size: .9rem; font-weight: 650; white-space: nowrap;}
.ups-state.up {color: #10B981;} .ups-state.down {color: #EF4444;} .ups-state.unknown {opacity: .6;}
.ups-vals {display: flex; gap: 26px; margin: 2px 0;}
.ups-val {font-size: 1.7rem; font-weight: 650; line-height: 1.15;
    white-space: nowrap; font-variant-numeric: tabular-nums;}
.ups-val.warn {color: #F59E0B;} .ups-val.bad {color: #EF4444;} .ups-val.off {opacity: .45;}
.ups-unit {font-size: .55em; opacity: .7; font-weight: 600;}
.ups-cap {font-size: .8rem; opacity: .7; white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis; max-width: 16em;}
.ups-line {font-size: .85rem; line-height: 1.4; margin-top: 2px;
    font-variant-numeric: tabular-nums; overflow-wrap: anywhere;}
.ups-line .dim {opacity: .7;}
.ups-line .warn {color: #F59E0B; font-weight: 650;} .ups-line .bad {color: #EF4444; font-weight: 650;}
</style>"""
SEVERITY = {"": 0, "off": 0, "warn": 1, "bad": 2}


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ups(db, v):
    """Every UPS at the newest poll, and its sensors at that poll."""
    status = query(db, """SELECT * FROM ups_status
                          WHERE snapshot_ts = (SELECT MAX(snapshot_ts) FROM ups_status)""")
    if status.empty:
        return status, pd.DataFrame()
    sensors = query(db, "SELECT * FROM ups_sensors WHERE snapshot_ts = ?",
                    (str(status.snapshot_ts.iloc[0]),))
    status = numeric(status, "is_up", "uptime_s", "avail_1d", "avail_7d", "avail_30d", "avail_365d")
    status["snapshot_ts"] = pd.to_datetime(status.snapshot_ts)
    sensors = numeric(sensors, "value", "limit_high", "limit_low", "warn_high", "warn_low")
    sensors["snapshot_ts"] = pd.to_datetime(sensors.snapshot_ts)
    return status, sensors


def sensor_level(row):
    """'bad' past LibreNMS's alert limit, 'warn' past its warning limit, '' otherwise."""
    v = row["value"]
    if pd.isna(v):
        return "off"
    if (pd.notna(row["limit_high"]) and v > row["limit_high"]) or \
            (pd.notna(row["limit_low"]) and v < row["limit_low"]):
        return "bad"
    if (pd.notna(row["warn_high"]) and v > row["warn_high"]) or \
            (pd.notna(row["warn_low"]) and v < row["warn_low"]):
        return "warn"
    return ""


def inside_ups(row):
    """A sensor inside the UPS itself (LibreNMS's group "UPS", or its battery temperature),
    rather than an environment probe in the room."""
    return (str(row.get("sensor_group") or "").strip().upper() == "UPS"
            or "battery" in str(row.get("descr") or "").lower())


def main_sensor(rows):
    """The reading for the room: an environment probe rather than the UPS's own internal
    sensor, when the UPS has one. None if it has neither."""
    if rows.empty:
        return None
    probes = rows[~rows.apply(inside_ups, axis=1)]
    return (probes if len(probes) else rows).sort_values("sensor_id").iloc[0]


def sensor_text(cls, value):
    if pd.isna(value):
        return "-"
    if cls == "temperature":
        return f"{c_to_unit(value):.1f}"
    return f"{value:.0f}"


def sensor_caption(row):
    descr = str(row.get("descr") or row["sensor_class"]).strip()
    return f"{descr} (inside UPS)" if inside_ups(row) and "ups" not in descr.lower() else descr


def floor_pct(p):
    """99.996 shows as 99.99%, never as 100%: an SLA figure must not round up."""
    if pd.isna(p):
        return "-"
    p = np.floor(float(p) * 100) / 100
    return f"{p:.2f}".rstrip("0").rstrip(".") + "%"


def fmt_uptime(seconds):
    if pd.isna(seconds) or seconds <= 0:
        return "-"
    s = int(seconds)
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m"


def ups_card(dev, sensors):
    """One UPS: name and status, its temperature and humidity, availability and uptime."""
    worst = 0
    if dev.is_up == 1:
        state_html = '<span class="ups-state up">\u25cf Up</span>'
    elif dev.is_up == 0:
        state_html = '<span class="ups-state down">\u25cf Down</span>'
        worst = 2
    else:
        state_html = '<span class="ups-state unknown">Status unknown</span>'

    # A UPS that stopped answering still has LibreNMS's last readings: shown dimmed, not judged
    stale = dev.is_up == 0
    last = "last: " if stale else ""
    values, used = [], set()
    for cls, unit, missing in (("temperature", TEMP_UNIT, "no temperature sensor"),
                               ("humidity", "%", "no humidity sensor")):
        main = main_sensor(sensors[sensors.sensor_class == cls])
        if main is None:
            values.append(f'<div><div class="ups-val off">-</div>'
                          f'<div class="ups-cap">{escape(missing)}</div></div>')
            continue
        used.add(main.sensor_id)
        lvl = "off" if stale else sensor_level(main)
        worst = max(worst, SEVERITY[lvl])
        values.append(f'<div><div class="ups-val {lvl}">{sensor_text(cls, main.value)}'
                      f'<span class="ups-unit">{escape(unit)}</span></div>'
                      f'<div class="ups-cap">{escape(last + sensor_caption(main))}</div></div>')

    others = []
    for _, s in sensors[~sensors.sensor_id.isin(used)].sort_values(
            ["sensor_class", "sensor_id"], ascending=[False, True]).iterrows():
        lvl = "" if stale else sensor_level(s)
        worst = max(worst, SEVERITY[lvl])
        unit = TEMP_UNIT if s.sensor_class == "temperature" else "%"
        others.append(f'<span class="{lvl or "dim"}">{escape(sensor_caption(s))} '
                      f'{sensor_text(s.sensor_class, s.value)}{escape(unit)}</span>')
    more = len(others) - UPS_OTHER_SENSORS
    others = others[:UPS_OTHER_SENSORS] + ([f'<span class="dim">+{more} more</span>'] if more > 0 else [])

    sla_low = pd.notna(dev.avail_30d) and dev.avail_30d < UPS_SLA_TARGET
    worst = max(worst, 1 if sla_low else 0)
    sla = (f'<span class="dim">SLA</span> 24h {floor_pct(dev.avail_1d)} '
           f'<span class="dim">\u00b7</span> 7d {floor_pct(dev.avail_7d)} '
           f'<span class="dim">\u00b7</span> '
           f'<span class="{"warn" if sla_low else ""}">30d {floor_pct(dev.avail_30d)}</span>')

    if dev.is_up == 0:
        reason = f" ({dev.status_reason})" if isinstance(dev.status_reason, str) and dev.status_reason else ""
        first = f'<span class="bad">Not responding to LibreNMS{escape(reason)}</span>'
    else:
        up_for = fmt_uptime(dev.uptime_s)
        first = f"Up {up_for}" if up_for != "-" else '<span class="dim">Uptime unknown</span>'
    where = dev.location if isinstance(dev.location, str) and dev.location else ""
    first += f' <span class="dim">\u00b7 {escape(where)}</span>' if where else ""

    level = {0: "", 1: "warn", 2: "bad"}[worst]
    lines = [first, sla] + ([" <span class=\"dim\">\u00b7</span> ".join(others)] if others else [])
    return (f'<div class="ups-card {level}">'
            f'<div class="ups-head"><div class="ups-name" title="{escape(dev["name"])}">'
            f'{escape(dev["name"])}</div>{state_html}</div>'
            f'<div class="ups-vals">{"".join(values)}</div>'
            + "".join(f'<div class="ups-line">{ln}</div>' for ln in lines) + "</div>"), worst


# --------------------------------------------------------------------------- #
# Navigation and sidebar pieces shared by every page
# --------------------------------------------------------------------------- #
def open_page(page):
    """Open another page. The page is part of the address (?page=...), so it can be bookmarked
    and the browser's Back button returns to the page before. Any other query parameter (such
    as a wall key) is dropped on the way."""
    st.query_params.from_dict({} if page == HOME else {"page": page})
    st.rerun()


_BTN_HAS_WIDTH = "width" in inspect.signature(st.button).parameters
_BTN_STRETCH = {"width": "stretch"} if _BTN_HAS_WIDTH else {"use_container_width": True}


def nav_button(label, page, key, disabled=False, help=None, stretch=False):
    """A button that opens a page. key must be unique on the page it is shown on."""
    extra = _BTN_STRETCH if stretch else {}
    if st.button(label, key=key, disabled=disabled, help=help, **extra):
        open_page(page)


def top_bar(title, left, right=None):
    """The row every data page and report starts with: buttons back on the left (each a
    (label, page)), the page title, and an optional (label, page) button on the right."""
    # Size each button column generously so labels ("← Home", "Temperatures report") never clip
    def fit(label):
        return max(1.6, 0.75 + 0.14 * len(label))
    widths = [fit(label) for label, _ in left] + [5.5] + ([fit(right[0])] if right else [])
    cols = st.columns(widths, vertical_alignment="center")
    for i, (label, page) in enumerate(left):
        with cols[i]:
            nav_button(label, page, key=f"top_{page}_{i}")
    with cols[len(left)]:
        st.title(title, anchor=False)
    if right:
        with cols[-1]:
            nav_button(right[0], right[1], key=f"top_{right[1]}_right")


def sidebar_footer(sign_out=True):
    """The end of every page's sidebar: Copilot launcher, Refresh data, then Sign out."""
    if not WALL and PAGE != ASSISTANT:
        st.divider()
        nav_button("\U0001F916 Copilot Assistant", ASSISTANT, key="sidebar_assistant", stretch=True,
                   help="Ask Microsoft Copilot Studio about PII-free Wi-Fi, UPS, and temperature metrics.")
    refresh_panel()
    if sign_out:
        sign_out_button()


def pick_time_range(prefix, lo_day, hi_day, max_ts):
    """The UPS and Temperatures pages' Time range. The 'Last ...' choices count back from the
    newest data, like the Wi-Fi dashboard. Returns (start, end, text describing it)."""
    preset = st.selectbox(
        "Time range", ["Last 24 hours", "Last 7 days", "Last 30 days", "Custom date range"],
        key=f"{prefix}_range", help="The 'Last ...' choices count back from the newest reading.")
    if preset == "Custom date range":
        picked = st.date_input("Date range", (max(lo_day, hi_day - pd.Timedelta(days=6)), hi_day),
                               min_value=lo_day, max_value=hi_day, key=f"{prefix}_dates")
        if not isinstance(picked, (tuple, list)) or len(picked) != 2:
            st.info("Pick an end date to continue.")
            sidebar_footer()
            st.stop()
        lo = pd.Timestamp(picked[0])
        hi = min(pd.Timestamp(picked[1]) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1), max_ts)
        return lo, hi, f"{picked[0]:%b %d, %Y} to {picked[1]:%b %d, %Y}"
    hours = {"Last 24 hours": 24, "Last 7 days": 168, "Last 30 days": 720}[preset]
    lo = max_ts - pd.Timedelta(hours=hours)
    return lo, max_ts, f"{lo:%b %d, %Y %H:%M} to {max_ts:%b %d, %Y %H:%M}"


def pick_source(ready):
    """The Data source choice. Returns (what was picked, the sources it covers)."""
    view = (st.radio("Data source", [COMBINED, *ready], key="data_source",
                     help="Combined counts a device seen by both systems once.")
            if len(ready) > 1 else ready[0])
    return view, (ready if view == COMBINED else [view])


def sign_out_button():
    st.divider()
    if st.button("Sign out"):
        cli = st.session_state.pop("copilot_client", None)
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass
        st.session_state.pop("copilot_messages", None)
        st.session_state.pop("copilot_pending_prompt", None)
        st.session_state["authenticated"] = False
        st.rerun()


# --------------------------------------------------------------------------- #
# Reports (Reports page): the full history, one month or one week, shown on screen and
# downloadable as a PDF and an Excel workbook
# --------------------------------------------------------------------------- #
REPORT_FULL, REPORT_MONTH, REPORT_WEEK = "Full history", "Monthly", "Weekly"
REPORT_DAILY_MAX_DAYS = 120         # a full-history report longer than this is charted by week
BUSY_RADIO_UTIL = 80                # a radio that peaked at this channel utilization is "busy", %
HAS_XLSX = importlib.util.find_spec("openpyxl") is not None
EXPORT_INK, EXPORT_MUTED, EXPORT_GRID = "#0F172A", "#64748B", "#E2E8F0"
PDF_TIMEOUT_S = 180
PDF_CHART_H = 290                   # chart height in the PDF, pixels


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_known_macs(db, v, before):
    """Devices seen before this time, to count the ones that are new in a report."""
    return set(query(db, "SELECT DISTINCT mac FROM client_sessions WHERE first_seen < ?",
                     (before,)).mac)


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading AP availability...")
def load_ap_availability(db, v, start, end):
    """Per AP: how many Central polls it was in, and how many of those it was online."""
    df = query(db, """
        SELECT COALESCE(MAX(ap_name), serial) AS "AP", MAX(site_name) AS "Site",
               COUNT(*) AS "Polls", SUM(UPPER(status) = 'ONLINE') AS "Online polls"
        FROM ap_stats WHERE snapshot_ts >= ? AND snapshot_ts <= ? GROUP BY serial""",
               (start, end))
    df = numeric(df, "Polls", "Online polls")
    return df.assign(**{"Online %": (100 * df["Online polls"] / df["Polls"]).round(2)})


def period_label(p):
    """'November 2026' for a month, 'Nov 30 - Dec 06, 2026' for a week."""
    if p.freqstr.startswith("M"):
        return f"{p.start_time:%B %Y}"
    a, b = p.start_time, p.end_time
    return f"{a:%b %d}{', ' + str(a.year) if a.year != b.year else ''} - {b:%b %d, %Y}"


def report_periods(kind, lo_day, hi_day):
    """The months, or weeks (Monday to Sunday, like the dashboard), that have data, newest first."""
    freq = "M" if kind == REPORT_MONTH else "W-SUN"
    return list(pd.period_range(pd.Timestamp(lo_day), pd.Timestamp(hi_day), freq=freq))[::-1]


def report_window(kind, period, lo_day, max_ts):
    """(start, end, title) of the report, and (start, end, label) of the stretch it is compared
    with, or None. A month or week still in progress is compared with the same number of days
    at the start of the one before, so a half-finished week isn't measured against a whole one."""
    if kind == REPORT_FULL:
        return pd.Timestamp(lo_day), max_ts, REPORT_FULL, None
    start, full_end = period.start_time, period.end_time.floor("s")
    end = min(full_end, max_ts)
    in_progress = end < full_end
    title = period_label(period) + (" (so far)" if in_progress else "")
    prev = period - 1
    p_lo = prev.start_time
    p_hi = prev.end_time.floor("s")
    if in_progress:
        p_hi = min(p_hi, p_lo + (end - start))
    if p_lo < pd.Timestamp(lo_day):             # no data for all of it: no fair comparison
        return start, end, title, None
    partial = p_hi < prev.end_time.floor("s")
    label = f"{p_lo:%b %d} - {p_hi:%b %d}" if partial else period_label(prev)
    return start, end, title, (p_lo, p_hi, label, partial)


def report_activity(active, versions, lo, hi):
    """Sessions, polls and clients-at-once for the report window, or None with no activity."""
    start, end = lo.strftime(TS_FMT), hi.strftime(TS_FMT)
    sess = stack([load_sessions(str(SOURCE_DBS[n]), versions[n], n, start, end) for n in active])
    if sess.empty:
        return None
    snapshots = [load_snapshots(str(SOURCE_DBS[n]), versions[n], n, start, end) for n in active]
    polls, snap, ap_tot = (stack([s[i] for s in snapshots]) for i in range(3))
    return {"lo": lo, "hi": hi, "sess": sess, "polls": polls, "ap_tot": ap_tot,
            "conc": concurrent_clients(polls, snap, sess, len(active) > 1),
            "daily": expand(sess, "Day", lo, hi)}


def report_central(versions, lo, hi):
    """Aruba Central's own metrics for the window, or None if there are none."""
    v = versions.get(CENTRAL)
    db = str(CENTRAL_DB)
    if v is None or not has_metrics(db, v):
        return None
    start, end = lo.strftime(TS_FMT), hi.strftime(TS_FMT)
    health = load_health(db, v, start, end, None)
    c = {"trend": load_radio_trend(db, v, start, end, None),
         "radios": load_radio_table(db, v, start, end, None),
         "health": health[health.client_type == "Wireless"],
         "onboarding": load_onboarding(db, v, start, end),
         "usage": load_usage(db, v, start, end),
         "top": load_top_clients(db, v, start, end),
         "avail": load_ap_availability(db, v, start, end)}
    return c if any(not df.empty for df in c.values()) else None


def kpi(label, value, text, note="", help=None, points=False, diff=None):
    """One headline number. points: a percentage, so a change is shown in points, not %.
    diff: a unit such as a temperature's, so a change is shown as the difference in it."""
    return {"label": label, "value": value, "text": text, "note": note, "help": help,
            "points": points, "diff": diff, "change": None}


def activity_kpis(a, known=None):
    sess, conc, daily = a["sess"], a["conc"], a["daily"]
    per_day = daily.groupby("period").mac.nunique()
    visits = sess.drop_duplicates("session_id")
    out = [kpi("Unique devices", sess.mac.nunique(), f"{sess.mac.nunique():,}"),
           kpi("Unique users", sess.name.nunique(), f"{sess.name.nunique():,}",
               help="Devices that sent a username. Networks without a user login (PSK or open) "
                    "have none.")]
    if known is not None:
        new = int((~pd.Series(sess.mac.unique()).isin(known)).sum())
        out.append(kpi("New devices", new, f"{new:,}", "never seen before this period"))
    if len(per_day):
        out.append(kpi("Avg devices per day", per_day.mean(), f"{per_day.mean():,.0f}"))
        day = per_day.idxmax()
        out.append(kpi("Busiest day", per_day.max(), f"{per_day.max():,}", f"devices on {day:%a %b %d}"))
    if len(conc):
        at = conc.snapshot_ts[conc.clients.idxmax()]
        out.append(kpi("Peak connected at once", conc.clients.max(), f"{conc.clients.max():,.0f}",
                       f"{at:%a %b %d, %H:%M}"))
    out.append(kpi("Visits", len(visits), f"{len(visits):,}",
                   help="Times a device connected. A visit ends after an hour without being seen."))
    out.append(kpi("Typical visit length", visits.minutes.median(),
                   f"{visits.minutes.median():,.0f} min", "median",
                   help=f"Median time a device stayed connected. Polls run every ~{POLL_MIN} minutes."))
    return out


def central_kpis(c):
    out = []
    trend, radios, avail, health = c["trend"], c["radios"], c["avail"], c["health"]
    if trend.avg_util.notna().any():
        util = trend.avg_util.mean()
        out.append(kpi("Avg channel utilization", util, f"{util:,.1f}%", points=True))
        busy = int((radios["Peak util %"] >= BUSY_RADIO_UTIL).sum())
        out.append(kpi(f"Radios that peaked at {BUSY_RADIO_UTIL}%+", busy, f"{busy:,}",
                       f"of {radios['Peak util %'].notna().sum():,} radios",
                       help="80% is a common rule of thumb for a congested channel."))
    if avail.Polls.sum():
        pct = 100 * avail["Online polls"].sum() / avail.Polls.sum()
        out.append(kpi("AP availability", pct, f"{pct:,.2f}%", f"{len(avail):,} APs", points=True,
                       help="Share of polls in which each AP was online, across all APs."))
    if health.clients.sum():
        good = 100 * health.loc[health.health == "Good", "clients"].sum() / health.clients.sum()
        out.append(kpi("Clients in good health", good, f"{good:,.1f}%", "average over the period",
                       points=True))
    overall = c["onboarding"].loc[c["onboarding"].stage == "overall", "score"]
    if len(overall):
        out.append(kpi("Onboarding score", overall.mean(), f"{overall.mean():,.1f}%",
                       "average, whole account", points=True))
    usage = c["usage"]
    if len(usage):
        tx, rx = usage.tx_bytes.sum(), usage.rx_bytes.sum()
        out.append(kpi("Data used", tx + rx, fmt_bytes(tx + rx),
                       f"{fmt_bytes(tx)} sent, {fmt_bytes(rx)} received"))
    return out


def add_changes(kpis, before):
    """Fill in each headline number's change from the same number in the earlier period."""
    old = {k["label"]: k["value"] for k in before}
    for k in kpis:
        was, now = old.get(k["label"]), k["value"]
        if was is None or pd.isna(was) or pd.isna(now):
            continue
        if k["points"]:
            k["change"] = f"{round(now - was, 1) + 0.0:+,.1f} pts"     # + 0.0: no "-0.0"
        elif k.get("diff"):
            k["change"] = f"{round(now - was, 1) + 0.0:+,.1f}{k['diff']}"
        elif was:
            k["change"] = f"{(now - was) / was:+.0%}"
    return kpis


def period_table(a, freq, central=None):
    """One row per day (freq 'D') or month ('M') of the report window."""
    lo, hi, daily, conc = a["lo"], a["hi"], a["daily"], a["conc"]

    def per(s):
        return s.dt.to_period(freq).dt.start_time

    visits = a["sess"].drop_duplicates("session_id")
    visits = visits[visits.s_first >= lo]
    idx = pd.period_range(lo, hi, freq=freq).start_time
    t = pd.DataFrame({
        "Unique devices": daily.groupby(per(daily.period)).mac.nunique(),
        "Unique users": daily.groupby(per(daily.period)).name.nunique(),
        "Visits started": visits.groupby(per(visits.s_first)).size(),
    }).reindex(idx).fillna(0).astype(int)
    at_once = conc.groupby(per(conc.snapshot_ts)).clients
    t["Peak at once"] = at_once.max().reindex(idx)
    t["Avg at once"] = at_once.mean().round(1).reindex(idx)
    if central is not None:
        usage, trend = central["usage"], central["trend"]
        if len(usage):
            gb = (usage.tx_bytes + usage.rx_bytes).groupby(per(usage.sample_ts)).sum() / 1e9
            t["Data used (GB)"] = gb.round(2).reindex(idx)
        if trend.avg_util.notna().any():
            t["Avg channel util %"] = trend.groupby(per(trend.snapshot_ts)).avg_util.mean().round(1).reindex(idx)
    first = "Date" if freq == "D" else "Month"
    return t.rename_axis(first).reset_index()


def device_table(a):
    """One row per device seen in the report window (Excel only: it can be thousands long)."""
    sess = a["sess"].sort_values("s_last")
    d = sess.groupby("mac").agg(
        User=("name", "last"), Network=("essid", "last"), Role=("role", "last"), OS=("os", "last"),
        Vendor=("vendor", "last"), **{"Client name": ("client_name", "last"),
                                      "Last AP": ("ap_name", "last"), "Site": ("site_name", "last"),
                                      "First seen": ("s_first", "min"), "Last seen": ("s_last", "max"),
                                      "Visits": ("session_id", "nunique"),
                                      "Source": ("source", lambda s: ", ".join(sorted(s.unique())))})
    d["Days active"] = a["daily"].groupby("mac").period.nunique().reindex(d.index).fillna(0).astype(int)
    d = d.rename_axis("MAC").reset_index().dropna(axis=1, how="all")
    lead = ["User", "MAC", "Client name", "OS", "Vendor", "Network", "Role", "Last AP", "Site",
            "Days active", "Visits", "First seen", "Last seen", "Source"]
    return d[[c for c in lead if c in d]].sort_values(["Days active", "Visits"], ascending=False)


# Report charts -------------------------------------------------------------- #
def fig_devices(a, grain):
    lo, hi = a["lo"], a["hi"]
    tr = a["daily"] if grain == "Day" else expand(a["sess"], grain, lo, hi)
    t = tr.groupby("period").agg(Devices=("mac", "nunique"), Users=("name", "nunique"))
    t = t.reindex(all_periods(lo, hi, grain), fill_value=0).rename_axis("period").reset_index()
    long = t.melt("period", var_name="Metric", value_name="Count")
    # A line for every report; a short one (a week or a month) also marks each day
    fig = px.line(long, x="period", y="Count", color="Metric", color_discrete_sequence=[BLUE, TEAL],
                  markers=len(t) <= 45)
    return style(fit_one_period(fig, t.period, grain), f"Unique devices and users per {grain.lower()}",
                 unified=True)


def fig_at_once(a, grain):
    conc = a["conc"]
    if conc.empty:
        return None
    p = (conc.assign(period=bucket_start(conc.snapshot_ts, grain)).groupby("period").clients
         .agg(Peak="max", Average="mean").reset_index())
    fig = px.line(p.melt("period", var_name="Metric", value_name="Clients"), x="period", y="Clients",
                  color="Metric", color_discrete_sequence=[BLUE, MUTED], markers=len(p) <= 45)
    return style(fit_one_period(fig, p.period, grain), f"Clients connected at once, per {grain.lower()}",
                 unified=True)


def fig_busiest_times(a):
    conc = a["conc"]
    heat = (conc.assign(dow=conc.snapshot_ts.dt.day_name(), hour=conc.snapshot_ts.dt.hour)
            .pivot_table(index="dow", columns="hour", values="clients", aggfunc="mean")
            .reindex(index=DAYS, columns=range(24)).dropna(how="all")) if len(conc) else pd.DataFrame()
    if heat.empty:
        return None
    dow, hr = heat.stack().idxmax()
    fig = px.imshow(heat, aspect="auto", color_continuous_scale=HEAT,
                    labels=dict(x="Hour of day", y="", color="Avg clients"))
    fig.update_xaxes(dtick=2)
    fig.update_layout(coloraxis_colorbar=dict(title=None, thickness=12))
    return style(fig, f"Busiest time: {dow}s around {hr:02d}:00<br><sup>average clients connected</sup>")


def fig_utilization(c, grain):
    t = c["trend"].dropna(subset=["avg_util"])
    if t.empty:
        return None
    t = in_grain(t, "snapshot_ts", grain, ["avg_util"], by=["band"])
    fig = px.line(t, x="period", y="avg_util", color="band", color_discrete_sequence=PALETTE,
                  labels={"avg_util": "Utilization %", "band": "Band"}, markers=t.period.nunique() <= 45)
    fig.update_yaxes(rangemode="tozero")
    return style(fit_one_period(fig, t.period, grain), f"Average channel utilization by band, per {grain.lower()}",
                 unified=True)


def fig_health(c, grain):
    if c["health"].empty:
        return None
    t = in_grain(c["health"], "snapshot_ts", grain, ["clients"], by=["health"])
    fig = px.bar(t, x="period", y="clients", color="health", color_discrete_map=HEALTH_COLORS,
                 category_orders={"health": ["Good", "Fair", "Poor"]},
                 labels={"clients": "Clients", "health": "Health"})
    return style(fit_one_period(fig, t.period, grain), "Wireless client health (average clients per poll)",
                 unified=True)


def fig_usage(c, grain):
    if c["usage"].empty:
        return None
    t = in_grain(c["usage"], "sample_ts", grain, ["tx_bytes", "rx_bytes"], how="sum")
    t = t.assign(Sent=t.tx_bytes / 1e9, Received=t.rx_bytes / 1e9)
    fig = px.bar(t.melt("period", ["Sent", "Received"], var_name="Direction", value_name="GB"),
                 x="period", y="GB", color="Direction", color_discrete_sequence=[BLUE, TEAL])
    return style(fit_one_period(fig, t.period, grain), f"Data used per {grain.lower()} (GB)", unified=True)


# Report layout -------------------------------------------------------------- #
# A report is a list of (heading, blocks). A block is one of:
#   ("kpis", [kpi, ...])   ("fig", figure)   ("table", DataFrame)   ("note", text)
#   ("row", [block, ...])  blocks side by side
def build_report(kind, title, view, active, versions, lo, hi, compare, lo_day):
    a = report_activity(active, versions, lo, hi)
    if a is None:
        return None
    combined = len(active) > 1
    central = report_central(versions, lo, hi) if CENTRAL in active else None
    days = (hi - lo).days + 1
    grain = "Day" if kind != REPORT_FULL or days <= REPORT_DAILY_MAX_DAYS else "Week"

    # New devices only mean something when there is history before the period
    def known_before(t):
        if kind == REPORT_FULL or t.date() <= lo_day:
            return None
        return set().union(*(load_known_macs(str(SOURCE_DBS[n]), versions[n], t.strftime(TS_FMT))
                             for n in active))

    kpis = activity_kpis(a, known_before(lo))
    c_kpis = central_kpis(central) if central else []
    compared_with = None
    if compare:
        p_lo, p_hi, p_label, partial = compare
        before = report_activity(active, versions, p_lo, p_hi)
        if before is not None:
            add_changes(kpis, activity_kpis(before, known_before(p_lo)))
            compared_with = p_label
        p_central = report_central(versions, p_lo, p_hi) if central else None
        if p_central:
            add_changes(c_kpis, central_kpis(p_central))
            compared_with = p_label
    change_note = ([("note", f"Changes are compared with {compared_with}"
                     + (", the same days of the previous "
                        f"{'month' if kind == REPORT_MONTH else 'week'}, because this one is still "
                        "in progress." if compare[3] else "."))] if compared_with else [])

    sections = [("Summary", [("kpis", kpis), *change_note])]
    if combined:
        s = a["sess"]
        by_source = s.groupby("source").agg(**{
            "Unique devices": ("mac", "nunique"), "Unique users": ("name", "nunique"),
            "Visits": ("session_id", "nunique")})
        polls = a["polls"].groupby("source").snapshot_ts.agg(["count", "min", "max"]).rename(
            columns={"count": "Polls", "min": "First poll", "max": "Last poll"})
        both = s.groupby("mac").source.nunique()
        sections[0][1].append(("table", by_source.join(polls).rename_axis("Source").reset_index()))
        sections[0][1].append(("note", f"{(both > 1).sum():,} devices were seen by both systems; "
                                       "they are counted once in the totals above."))

    # A week is shown hour by hour; the full history and a month day by day
    activity_grain = "Hour" if kind == REPORT_WEEK else grain
    at_once_fig, busiest_fig = ("fig", fig_at_once(a, activity_grain)), ("fig", fig_busiest_times(a))
    over_time = [("fig", fig_devices(a, activity_grain)),
                 ("row", [b for b in (at_once_fig, busiest_fig) if b[1] is not None])]
    sections.append(("Activity over time", over_time))

    n_polls = max(len(a["conc"]), 1)
    aps = a["ap_tot"].groupby("ap_name", as_index=False).total.sum()
    aps["Avg clients"] = (aps.total / n_polls).round(1)
    by_role = a["sess"].groupby("role").mac.nunique().reset_index(name="Devices")
    by_net = a["sess"].groupby("essid").mac.nunique().reset_index(name="Devices")
    sections.append(("Who and where", [("row", [
        ("fig", hbar(by_role, "role", "Devices", "Devices by role")),
        ("fig", hbar(by_net, "essid", "Devices", "Devices by network", color=TEAL)),
        ("fig", hbar(aps, "ap_name", "Avg clients", "Busiest access points (avg clients)", color=PURPLE))])]))

    table_freq = "M" if kind == REPORT_FULL else "D"
    per_period = period_table(a, table_freq, central)
    sections.append(("Per month" if table_freq == "M" else "Per day", [("table", per_period)]))

    sheets = {"Per month" if table_freq == "M" else "Per day": per_period}
    if kind == REPORT_FULL:
        sheets["Per day"] = period_table(a, "D", central)
    sheets["Roles"] = by_role.rename(columns={"role": "Role"}).sort_values("Devices", ascending=False)
    sheets["Networks"] = by_net.rename(columns={"essid": "Network"}).sort_values("Devices", ascending=False)
    sheets["Access points"] = (aps.rename(columns={"ap_name": "AP", "total": "Client polls"})
                               .sort_values("Avg clients", ascending=False))
    sheets["Devices"] = device_table(a)

    if central:
        radios = central["radios"].dropna(subset=["Avg util %"])
        perf = [("kpis", c_kpis), *change_note]
        util_fig = fig_utilization(central, grain)
        if util_fig is not None:
            busiest = radios.assign(Label=lambda x: x["AP"].astype(str) + " / "
                                    + x["Band"].fillna(x["Radio"].astype(str)).astype(str))
            perf.append(("row", [("fig", util_fig),
                                 ("fig", hbar(busiest, "Label", "Avg util %",
                                              "Busiest radios (avg utilization %)", color=PURPLE))]))
        avail = central["avail"]
        down = avail[avail["Online %"] < 100].nsmallest(10, "Online %")
        health_fig = fig_health(central, grain)
        row = [("fig", health_fig)] if health_fig is not None else []
        if len(avail):
            row.append(("table", down[["AP", "Site", "Online %", "Polls"]]) if len(down) else
                       ("note", "Every access point was online at every poll in this period."))
        if row:
            perf.append(("row", row))
        if len(down):
            perf.append(("note", "The table lists the access points with the lowest availability "
                                 "(share of polls in which they were online)."))
        sections.append(("Wireless performance (Aruba Central)", perf))

        top = central["top"]
        usage_fig = fig_usage(central, grain)
        use_row = [("fig", usage_fig)] if usage_fig is not None else []
        if len(top):
            d = top.assign(GB=(top.usage_bytes / 1e9).round(2), Client=top.client_name.fillna(top.mac))
            use_row.append(("fig", hbar(d, "Client", "GB", "Top clients by data (GB)", color=TEAL)))
        if use_row:
            sections.append(("Data usage (Aruba Central)", [
                ("row", use_row),
                ("note", "Data totals are for the whole Aruba Central account. Central only names "
                         "the top 100 clients each poll, so a client's total counts just the "
                         "polls it made that list.")]))
        sheets["Radios"] = radios.sort_values("Avg util %", ascending=False)
        sheets["AP availability"] = avail.sort_values("Online %")
        if len(top):
            sheets["Top clients"] = top.assign(GB=(top.usage_bytes / 1e9).round(3)).rename(columns={
                "mac": "MAC", "client_name": "Client name", "site_name": "Site",
                "polls": "Polls in top list"}).drop(columns="usage_bytes")

    notes = [f"Unique devices and users count each device or user once, however many times they "
             f"connected. 'At once' figures come from the polls, which run every ~{POLL_MIN} minutes.",
             "Busiest access points follow each poll's client counts. A device that roams counts on "
             "each AP it was on."]
    if combined:
        notes.append("Combined adds Aruba Master and Aruba Central together and counts a device "
                     "seen by both once. Clients at once subtract devices that were in a session on "
                     "both systems at that time, which is a close estimate.")
    if kind == REPORT_FULL and grain == "Week":
        notes.append(f"Charts are by week because the history is longer than "
                     f"{REPORT_DAILY_MAX_DAYS} days. The Excel file has every day.")
    sections.append(("Notes", [("note", n) for n in notes]))

    first_poll = a["polls"].snapshot_ts.min() if len(a["polls"]) else lo
    last_poll = a["polls"].snapshot_ts.max() if len(a["polls"]) else hi
    return {"name": "Wi-Fi usage report", "slug": "wifi",
            "kind": kind, "title": title, "source": view, "sections": sections, "sheets": sheets,
            "kpis": kpis + c_kpis, "compared_with": compared_with,
            "generated": pd.Timestamp.now().floor("s"),
            "covers": f"{first_poll:%b %d, %Y %H:%M} to {last_poll:%b %d, %Y %H:%M}"}


def report_heading(rep):
    kind = "" if rep["kind"] == REPORT_FULL else f"{rep['kind']} report: "
    return f"{kind}{rep['title']}"


def report_meta(rep):
    return (f"Data from {rep['covers']}  |  Source: {rep['source']}  |  "
            f"Created {rep['generated']:%b %d, %Y %H:%M}")


def for_screen(df):
    """Dates written out, so a table reads the same on screen as in the HTML report."""
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[col]):
            fmt = {"Date": "%a %b %d, %Y", "Week of": "%a %b %d, %Y",
                   "Month": "%B %Y"}.get(col, "%Y-%m-%d %H:%M")
            out[col] = out[col].dt.strftime(fmt)
        elif out[col].dtype == object:
            # Times in a column that also holds text (e.g. "no readings in this period")
            out[col] = out[col].map(lambda x: x.strftime("%Y-%m-%d %H:%M")
                                    if isinstance(x, (pd.Timestamp, datetime)) and not pd.isna(x) else x)
    return out


# What an empty cell means in these columns, on screen. Any other empty cell shows as "-".
MISSING_MEANS = {"Back up": "still down", "Reason": ""}
_DF_HAS_PLACEHOLDER = "placeholder" in inspect.signature(st.dataframe).parameters


def show_table(df, **kwargs):
    """st.dataframe, but an empty cell shows as "-" (or what it means, e.g. a down event with
    no 'Back up' time is "still down") instead of Streamlit's "None"."""
    df = df.copy()
    for col, text in MISSING_MEANS.items():
        if col in df.columns and not pd.api.types.is_datetime64_any_dtype(df[col]):
            df[col] = df[col].astype(object).where(df[col].notna(), text)
    if _DF_HAS_PLACEHOLDER:
        return st.dataframe(df, placeholder="-", **kwargs)
    # Older Streamlit has no placeholder: fill the text columns only, so number columns keep
    # their number formatting (an empty number still shows as "None" there)
    for col in df.columns:
        if not (pd.api.types.is_numeric_dtype(df[col]) or pd.api.types.is_datetime64_any_dtype(df[col])
                or pd.api.types.is_bool_dtype(df[col])):
            df[col] = df[col].astype(object).where(df[col].notna(), "-")
    return st.dataframe(df, **kwargs)


def show_block(block):
    kind, body = block
    if kind == "kpis":
        for i in range(0, len(body), 4):
            for col, k in zip(st.columns(4), body[i:i + 4]):
                with col:
                    st.metric(k["label"], k["text"], delta=k["change"], delta_color="off", help=k["help"])
                    if k["note"]:
                        # Notes can name a device or UPS; shown as written, not as Markdown
                        st.caption(md_escape(k["note"]))
    elif kind == "fig":
        show(body)
    elif kind == "table":
        show_table(for_screen(body), hide_index=True)
    elif kind == "note":
        st.caption(md_escape(body))
    elif kind == "row" and body:
        for col, b in zip(st.columns(len(body)), body):
            with col:
                show_block(b)


# Report files ---------------------------------------------------------------- #
@st.cache_resource
def plotly_js():
    """Plotly's script, put inside each HTML report so its charts work without internet."""
    from plotly.offline import get_plotlyjs
    return get_plotlyjs()


def for_export(fig):
    """A copy of a chart in light colors, since a report file may be printed."""
    f = go.Figure(fig)
    # Shorter than on screen, so two rows of charts fit on a PDF page
    f.update_layout(height=min(f.layout.height or PDF_CHART_H, PDF_CHART_H),
                    legend=dict(y=-0.24, yanchor="top"))       # clear of two-line date labels
    f.update_layout(template="plotly_white", paper_bgcolor="white", plot_bgcolor="white",
                    font_color=EXPORT_INK, title_font_color=EXPORT_INK,
                    hoverlabel=dict(bgcolor="white", font=dict(color=EXPORT_INK)))
    f.update_yaxes(gridcolor=EXPORT_GRID)
    if f.layout.coloraxis.colorscale:
        f.update_layout(coloraxis_colorscale=[[0, "#F1F5F9"], [1, BLUE]])
    return f


REPORT_CSS = """
body {font-family: "Segoe UI", Inter, Arial, sans-serif; color: #0F172A; margin: 0; background: #fff;
      -webkit-print-color-adjust: exact; print-color-adjust: exact;}
main {padding: 0;}
h1 {font-size: 28px; font-weight: 650; margin: 0 0 4px; letter-spacing: -0.4px;}
h2 {font-size: 19px; font-weight: 650; margin: 24px 0 10px; padding-bottom: 6px;
    border-bottom: 2px solid #E2E8F0;}
.meta {color: #64748B; font-size: 13px; margin-bottom: 8px;}
.kpis {display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin: 8px 0 12px;}
.kpi {background: #fff; border: 1px solid #E2E8F0; border-radius: 10px; padding: 12px 14px;}
.kpi .label {font-size: 12.5px; color: #64748B;}
.kpi .value {font-size: 26px; font-weight: 650; margin: 2px 0;}
.kpi .note, .kpi .change {font-size: 12px; color: #64748B;}
.kpi .change {font-weight: 600; color: #334155;}
.chart {background: #fff; border: 1px solid #E2E8F0; border-radius: 10px; padding: 4px 8px;
        margin-bottom: 12px; break-inside: avoid;}
.kpis, .row {break-inside: avoid;}
.row {display: grid; gap: 12px; align-items: start;}
.row > div {min-width: 0;}
table.tbl {border-collapse: collapse; width: 100%; font-size: 13px; background: #fff;
           margin-bottom: 12px;}
table.tbl th {text-align: left; background: #F1F5F9; font-weight: 600;}
table.tbl th, table.tbl td {padding: 6px 10px; border-bottom: 1px solid #E2E8F0;}
table.tbl td.num, table.tbl th.num {text-align: right;}
.note {color: #475569; font-size: 13px; margin: 4px 0 8px;}
h2 {break-after: avoid;}
table.tbl tr {break-inside: avoid;}
@page {size: A4 landscape; margin: 12mm;}
"""


# Fit every chart to its box once the page has loaded
RESIZE_JS = """
window.addEventListener('load', function () {
  document.querySelectorAll('.js-plotly-plot').forEach(function (p) { Plotly.Plots.resize(p); });
});
"""


def table_html(df):
    df = for_screen(df)
    num = [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]
    # The same decimals down a column (0, 1 or 2: as many as its values need)
    places = {c: next((n for n in (0, 1) if np.allclose(df[c].dropna(), df[c].dropna().round(n))), 2)
              for c in num}
    head = "".join(f'<th class="{"num" if c in num else ""}">{escape(str(c))}</th>' for c in df.columns)
    rows = []
    for rec in df.itertuples(index=False):
        cells = []
        for c, v in zip(df.columns, rec):
            if pd.isna(v):
                text = "-"
            elif c in num:
                text = f"{v:,.{places[c]}f}"
            else:
                text = str(v)
            cells.append(f'<td class="{"num" if c in num else ""}">{escape(text)}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return f'<table class="tbl"><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table>'


def block_html(block):
    kind, body = block
    if kind == "kpis":
        cards = "".join(
            f'<div class="kpi"><div class="label">{escape(k["label"])}</div>'
            f'<div class="value">{escape(k["text"])}</div>'
            + (f'<div class="note">{escape(k["note"])}</div>' if k["note"] else "")
            + (f'<div class="change">{escape(k["change"])}</div>' if k["change"] else "")
            + "</div>" for k in body)
        return f'<div class="kpis">{cards}</div>'
    if kind == "fig":
        fig = for_export(body)
        # A fixed box height, or fitting the chart to its box on load stretches it to 450 px
        return ('<div class="chart">' + pio.to_html(
            fig, full_html=False, include_plotlyjs=False, config={"staticPlot": True},
            default_height=f"{fig.layout.height}px") + "</div>")
    if kind == "table":
        return table_html(body)
    if kind == "note":
        return f'<p class="note">{escape(body)}</p>'
    if kind == "row":
        # Fixed columns, so a chart drawn before the next one has loaded already has its width
        return (f'<div class="row" style="grid-template-columns: repeat({len(body)}, minmax(0, 1fr))">'
                + "".join(f"<div>{block_html(b)}</div>" for b in body) + "</div>")
    return ""


def report_html(rep):
    heading = escape(report_heading(rep))
    body = "".join(f"<h2>{escape(title)}</h2>" + "".join(block_html(b) for b in blocks)
                   for title, blocks in rep["sections"])
    return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escape(rep['name'])} - {heading}</title><style>{REPORT_CSS}</style>"
            f'<script type="text/javascript">{plotly_js()}</script></head>'
            f"<body><main><h1>{escape(rep['name'])}</h1><div class=\"meta\"><b>{heading}</b></div>"
            f'<div class="meta">{escape(report_meta(rep))}</div>{body}</main>'
            f"<script>{RESIZE_JS}</script></body></html>")


PDF_PAGE_WIDTH_PX = 1032            # A4 landscape less the 12 mm margins, at 96 pixels per inch


def pdf_browser():
    """Microsoft Edge (part of Windows) or Google Chrome, which print the report to PDF.
    WIFI_PDF_BROWSER picks another Chromium-based browser. On Windows only the usual install
    folders are searched, never the current folder, so a planted msedge.exe can't be run."""
    chosen = os.environ.get("WIFI_PDF_BROWSER")
    if chosen:
        return chosen if Path(chosen).is_file() else None
    for base in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
        root = os.environ.get(base)
        for exe in (("Microsoft", "Edge", "Application", "msedge.exe"),
                    ("Google", "Chrome", "Application", "chrome.exe")):
            if root and Path(root, *exe).is_file():
                return str(Path(root, *exe))
    if sys.platform != "win32":
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser", "chrome"):
            if shutil.which(name):
                return shutil.which(name)
    return None


def report_pdf(rep, browser):
    """The report as PDF bytes: the HTML report, printed by the browser running in the background.
    It uses its own empty profile, so an open Edge or Chrome window is left alone."""
    tmp = tempfile.mkdtemp(prefix="wifi_report_")
    try:
        page, pdf = Path(tmp, "report.html"), Path(tmp, "report.pdf")
        page.write_text(report_html(rep), encoding="utf-8")
        cmd = [browser, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
               "--disable-extensions", f"--user-data-dir={Path(tmp, 'profile')}",
               f"--window-size={PDF_PAGE_WIDTH_PX},1400", "--virtual-time-budget=15000",
               "--no-pdf-header-footer", "--print-to-pdf-no-header",   # newer / older browsers
               f"--print-to-pdf={pdf}", page.as_uri()]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=PDF_TIMEOUT_S)
        if not pdf.is_file() or pdf.stat().st_size == 0:
            raise RuntimeError(f"{Path(browser).name} made no PDF (exit code {p.returncode}).\n"
                               + "\n".join(((p.stderr or "") + (p.stdout or "")).splitlines()[-15:]))
        return pdf.read_bytes()
    finally:
        # The browser can hold its profile files for a moment after it exits (on Windows)
        shutil.rmtree(tmp, ignore_errors=True)


def report_xlsx(rep):
    """An Excel workbook: a summary sheet, then one sheet per table."""
    from openpyxl.styles import Font
    info = pd.DataFrame([("Report", report_heading(rep)), ("Data from", rep["covers"]),
                         ("Source", rep["source"]),
                         ("Created", f"{rep['generated']:%Y-%m-%d %H:%M}")], columns=["", " "])
    summary = pd.DataFrame([(k["label"], k["text"], k["note"], k["change"] or "") for k in rep["kpis"]],
                           columns=["Measure", "Value", "Detail",
                                    f"Change vs {rep['compared_with']}" if rep["compared_with"]
                                    else "Change"])
    day_formats = {"Date": "ddd yyyy-mm-dd", "Week of": "ddd yyyy-mm-dd", "Month": "mmmm yyyy"}
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        # The summary's notes can name a device or UPS (e.g. "at Server Room"), so it is defused
        # like the tables. The change column is left as it is: it is always our own signed number
        # ("+5%", "-1.2 pts"), and defusing it would put a visible ' in front of each one.
        change = summary.columns[3]
        summary = defused(summary).assign(**{change: summary[change]})
        defused(info).to_excel(xw, sheet_name="Summary", index=False, header=False)
        summary.to_excel(xw, sheet_name="Summary", index=False, startrow=len(info) + 1)
        for name, df in rep["sheets"].items():
            defused(df).to_excel(xw, sheet_name=name[:31], index=False)
        for ws in xw.book.worksheets:
            for col in ws.columns:
                fmt = day_formats.get(col[0].value) if ws.title != "Summary" else None
                for cell in col[1:] if fmt else ():
                    cell.number_format = fmt
                longest = max((len(str(c.value)) for c in col if c.value is not None), default=8)
                if fmt:
                    longest = 16
                ws.column_dimensions[col[0].column_letter].width = min(max(longest + 2, 9), 60)
            if ws.title != "Summary":
                ws.freeze_panes = "A2"
        summary_ws = xw.book["Summary"]
        summary_ws["A1"].font = Font(bold=True)
        summary_ws.column_dimensions["A"].width = 30
    return buf.getvalue()


def file_slug(rep):
    """The download's file name, e.g. wifi_report_november_2026 or temps_report_full_history."""
    if rep["kind"] == REPORT_FULL:
        return f"{rep['slug']}_report_full_history"
    return (f"{rep['slug']}_report_"
            + re.sub(r"[^0-9A-Za-z]+", "_", rep["title"].replace("(so far)", "")).strip("_").lower())


def report_pdf_button(rep, slug, key):
    """Create PDF, then Download PDF. Printing takes a few seconds, so it only happens when
    asked for; the PDF is kept for this report until the report or the data changes."""
    saved = st.session_state.get("report_pdf")
    slot = st.empty()               # Download PDF takes Create PDF's place once it's ready
    if not (saved and saved[0] == key):
        browser = pdf_browser()
        if browser is None:
            slot.button("Create PDF", disabled=True, key="report_pdf_missing",
                      help="Needs Microsoft Edge or Google Chrome on the PC running the dashboard.")
            return
        if not slot.button("Create PDF", key="report_pdf_make",
                         help="Makes a PDF of this report, with its charts. Takes a few seconds."):
            return
        with st.spinner("Creating the PDF..."):
            try:
                st.session_state["report_pdf"] = (key, report_pdf(rep, browser))
            except Exception as e:
                # Details to the dashboard's command window only, like other errors
                print(f"Report PDF failed: {type(e).__name__}: {e}", file=sys.stderr)
                st.error("The PDF could not be created. The dashboard's command window has the details.")
                return
        saved = st.session_state["report_pdf"]
    slot.download_button("Download PDF", saved[1], f"{slug}.pdf", "application/pdf",
                         key="report_pdf_download")


def report_choice(prefix, lo_day, hi_day):
    """The sidebar's Report type and month / week. Returns (kind, period or None)."""
    kind = st.radio("Report type", [REPORT_FULL, REPORT_MONTH, REPORT_WEEK], key=f"{prefix}_report_kind",
                    help="Full history covers everything from the first reading to the newest. "
                         "Weeks run Monday to Sunday.")
    period = None
    if kind != REPORT_FULL:
        options = report_periods(kind, lo_day, hi_day)
        period = st.selectbox("Month" if kind == REPORT_MONTH else "Week", options,
                              format_func=period_label, key=f"{prefix}_report_period_{kind}")
    return kind, period


def show_report(rep, pdf_key, xlsx_help):
    """A built report on screen: heading, PDF and Excel buttons, then its sections.
    pdf_key: everything the report depends on, so a PDF made earlier is reused only while
    it still matches."""
    st.subheader(report_heading(rep))
    st.caption(report_meta(rep))
    slug = file_slug(rep)
    c1, c2, _ = st.columns([1, 1, 2])
    with c1:
        # Kept until the report, the data or this program changes (so an update isn't hidden
        # behind a PDF made by the previous version)
        report_pdf_button(rep, slug, (*pdf_key, palette_name, TEMP_UNIT,
                                      Path(__file__).stat().st_mtime))
    with c2:
        try:
            xlsx = report_xlsx(rep) if HAS_XLSX else None
        except Exception as e:
            # A problem with the workbook mustn't take the report down with it. Details go to
            # the dashboard's command window only, like other errors.
            print(f"Report Excel file failed: {type(e).__name__}: {e}", file=sys.stderr)
            st.button("Download Excel", disabled=True, key="report_xlsx_failed",
                      help="The Excel file could not be created. The dashboard's command window "
                           "has the details.")
        else:
            if xlsx is not None:
                st.download_button("Download Excel", xlsx, f"{slug}.xlsx",
                                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                   key="report_xlsx", help=xlsx_help)
            else:
                st.button("Download Excel", disabled=True, key="report_xlsx_missing",
                          help="Needs the openpyxl package: run Install_Dependencies.bat.")

    for heading, blocks in rep["sections"]:
        st.header(heading, divider="gray")
        for block in blocks:
            show_block(block)


def render_wifi_report():
    """?page=wifi-report: the Wi-Fi usage report."""
    top_bar("Wi-Fi usage report", [("\u2190 Back to Wi-Fi", WIFI), ("\u2190 Home", HOME)])
    versions, bounds, ready = wifi_data_or_stop()
    with st.sidebar:
        st.header("Report")
        view, active = pick_source(ready)
        lo_day = min(bounds[n][0] for n in active)
        hi_day = max(bounds[n][1] for n in active)
        max_ts = max(get_max_timestamp(str(SOURCE_DBS[n]), versions[n]) for n in active)
        kind, period = report_choice("wifi", lo_day, hi_day)
        sidebar_footer()

    lo, hi, title, compare = report_window(kind, period, lo_day, max_ts)
    with st.spinner("Building the report..."):
        rep = build_report(kind, title, view, active, versions, lo, hi, compare, lo_day)
    if rep is None:
        st.subheader(title)
        st.warning("No Wi-Fi activity was recorded in this period.")
        return
    show_report(rep, ("wifi", view, kind, str(period), tuple(sorted(versions.items()))),
                "Every table in the report, plus one row per device and (for full history) every day.")


# --------------------------------------------------------------------------- #
# Wi-Fi dashboard (?page=wifi)
# --------------------------------------------------------------------------- #
def wifi_versions():
    """{source: db_version} for each Wi-Fi database that exists."""
    return {name: db_version(path) for name, path in SOURCE_DBS.items() if path.exists()}


def wifi_data_or_stop():
    """(versions, bounds, ready) of the Wi-Fi databases. Without any Wi-Fi data it says so,
    finishes the sidebar (so Refresh data and Sign out are still there) and stops the page.
    Only the Wi-Fi pages need this: home, UPS and Temperatures work without Wi-Fi data."""
    versions = wifi_versions()
    if not versions:
        st.error(f"Database not found: {DB.resolve()}\n\nClick Refresh data in the sidebar to build "
                 "it with build_db.py, or set the WIFI_DB environment variable to the database path.")
    else:
        bounds = {name: get_bounds(str(SOURCE_DBS[name]), v) for name, v in versions.items()}
        ready = [name for name, b in bounds.items() if b]
        if ready:
            return versions, bounds, ready
        st.warning("The databases don't have any client data yet.")
    with st.sidebar:
        sidebar_footer()
    st.stop()


def render_wifi():
    """?page=wifi: the Wi-Fi usage dashboard."""
    top_bar("Wi-Fi usage", [("\u2190 Home", HOME)], ("\U0001F4C4 Wi-Fi report", WIFI_REPORT))
    versions, bounds, ready = wifi_data_or_stop()
    with st.sidebar:
        st.header("Filters")
        view, active = pick_source(ready)
        combined = len(active) > 1
        newest_polls = {name: get_max_timestamp(str(SOURCE_DBS[name]), versions[name]) for name in active}
        lo_day = min(bounds[name][0] for name in active)
        hi_day = max(bounds[name][1] for name in active)
        max_ts = max(newest_polls.values())
        preset = st.selectbox(
            "Time range", ["Custom date range", "Last 1 hour", "Last 24 hours", "Last 7 days"],
            help="The 'Last ...' choices count back from the newest poll in the database.")

        if preset == "Custom date range":
            picked = st.date_input("Date range", (max(lo_day, hi_day - pd.Timedelta(days=29)), hi_day),
                                   min_value=lo_day, max_value=hi_day)
            if not isinstance(picked, (tuple, list)) or len(picked) != 2:
                st.info("Pick an end date to continue.")
                sidebar_footer()        # Refresh data and Sign out, as on every page
                st.stop()
            win_lo = pd.Timestamp(picked[0])
            win_hi = min(pd.Timestamp(picked[1]) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1),
                         max_ts)
            display_range = f"{picked[0]:%b %d, %Y} to {picked[1]:%b %d, %Y}"
        else:
            hours = {"Last 1 hour": 1, "Last 24 hours": 24, "Last 7 days": 168}[preset]
            win_hi, win_lo = max_ts, max_ts - pd.Timedelta(hours=hours)
            display_range = f"{win_lo:%b %d, %Y %H:%M} to {win_hi:%b %d, %Y %H:%M}"

        # Default trend interval depends on how wide the window is (and resets when it changes)
        narrow = (win_hi - win_lo) <= pd.Timedelta(days=2)
        grain = st.radio("Trend interval", ["Hour", "Day", "Week"], index=0 if narrow else 1,
                         horizontal=True, key=f"grain_{preset}_{narrow}")
        sidebar_footer(sign_out=False)

    start_ts, end_ts = win_lo.strftime(TS_FMT), win_hi.strftime(TS_FMT)
    sess = stack([load_sessions(str(SOURCE_DBS[n]), versions[n], n, start_ts, end_ts) for n in active])
    if sess.empty:
        st.warning("No activity in this time range. Widen the range in the sidebar.")
        with st.sidebar:
            sign_out_button()       # the rest of the footer (Refresh data) is already there
        st.stop()
    snapshots = [load_snapshots(str(SOURCE_DBS[n]), versions[n], n, start_ts, end_ts) for n in active]
    polls, snap, ap_tot = (stack([s[i] for s in snapshots]) for i in range(3))

    with st.sidebar:
        essids = st.multiselect("Network (ESSID)", sorted(sess.essid.dropna().unique()),
                                placeholder="All networks")
        roles = st.multiselect("User role", sorted(sess.role.dropna().unique()),
                               placeholder="All roles")
        sign_out_button()

    if essids:
        sess, snap = sess[sess.essid.isin(essids)], snap[snap.essid.isin(essids)]
        ap_tot = ap_tot[ap_tot.essid.isin(essids)]
    if roles:
        sess, snap = sess[sess.role.isin(roles)], snap[snap.role.isin(roles)]
    if sess.empty:
        st.warning("Nothing matches these filters.")
        st.stop()

    conc = concurrent_clients(polls, snap, sess, combined)

    # Hourly bars over a month are unreadable and slow, so cap the hourly view
    t_lo = win_lo
    if grain == "Hour" and (win_hi - win_lo) > pd.Timedelta(days=MAX_HOURLY_DAYS):
        t_lo = win_hi - pd.Timedelta(days=MAX_HOURLY_DAYS)

    st.caption(display_range
               + f"  |  Source: {view}"
               + (f"  |  Networks: {', '.join(essids)}" if essids else "")
               + (f"  |  Roles: {', '.join(roles)}" if roles else ""))
    if combined:
        devices_per_source = sess.groupby("source").mac.unique()
        shared = set(devices_per_source.iloc[0]).intersection(*devices_per_source.iloc[1:])
        st.caption("  |  ".join(f"{n}: {sess[sess.source == n].mac.nunique():,} devices, newest poll "
                                f"{newest_polls[n]:%b %d %H:%M}" for n in active)
                   + f"  |  Seen by both: {len(shared):,} (counted once)")
        behind = [n for n in active if max_ts - newest_polls[n] > pd.Timedelta(hours=1)]
        if behind:
            st.warning(f"{', '.join(behind)} is more than an hour behind the newest data. Check that "
                       "its collector is running, since Combined only includes what was collected.")

    per_day = expand(sess, "Day", win_lo, win_hi).groupby("period").mac.nunique()
    visits = sess.drop_duplicates("session_id")
    peak = conc.clients.max() if len(conc) else 0
    k = st.columns(5)
    k[0].metric("Unique devices", f"{sess.mac.nunique():,}")
    k[1].metric("Unique users", f"{sess.name.nunique():,}")
    k[2].metric("Avg devices per day", f"{per_day.mean():,.0f}")
    k[3].metric("Peak connected at once", f"{peak:,.0f}")
    k[4].metric("Typical visit length", f"{visits.minutes.median():,.0f} min",
                help=f"Median time a device stayed connected. Polls run every ~{POLL_MIN} minutes.")

    # 1. Trend ------------------------------------------------------------------ #
    trend_sites = sorted(sess.site_name.dropna().unique())
    with_sites = [n for n in active if sess.loc[sess.source == n, "site_name"].notna().any()]
    c_split, c_site = st.columns([3, 2]) if trend_sites else (st.container(), None)
    with c_split:
        split = st.radio("Break the trend down by",
                         ["Total", *(["Source"] if combined else []), "Network", "Role"], horizontal=True)
    picked_sites = []
    if c_site is not None:
        with c_site:
            picked_sites = st.multiselect(
                "Sites", trend_sites, placeholder="All sites", key="trend_sites",
                help="Filters this chart only. Each device counts under the site it was last seen at "
                     "during each visit."
                     + (" Aruba Master sites are the AP group of the device's AP." if MASTER in with_sites
                        else ""))
    trend_sess = sess[sess.site_name.isin(picked_sites)] if picked_sites else sess
    tr = expand(trend_sess, grain, t_lo, win_hi)
    tr = tr[tr.period >= bucket_start(pd.Series([t_lo]), grain).iloc[0]].copy()
    if split == "Total":
        t = tr.groupby("period").agg(Devices=("mac", "nunique"), Users=("name", "nunique"))
        t = t.reindex(all_periods(t_lo, win_hi, grain), fill_value=0).rename_axis("period").reset_index()
        fig = px.line(t.melt("period", var_name="Metric", value_name="Count"), x="period", y="Count",
                      color="Metric", markers=len(t) <= 60, color_discrete_sequence=[BLUE, TEAL])
    else:
        col = {"Network": "essid", "Role": "role", "Source": "source"}[split]
        top = tr.groupby(col).mac.nunique().nlargest(7).index
        tr["Group"] = tr[col].where(tr[col].isin(top), "Other")
        t = tr.groupby(["period", "Group"]).mac.nunique().reset_index(name="Devices")
        fig = px.bar(t, x="period", y="Devices", color="Group", color_discrete_sequence=PALETTE)
    trend_title = f"Unique devices per {grain.lower()}" + (f" at {', '.join(picked_sites)}" if picked_sites else "")
    show(style(fit_one_period(fig, t.period, grain), trend_title, unified=True))
    no_sites = [n for n in active if n not in with_sites]
    if picked_sites and combined and no_sites:
        st.caption(f"{', '.join(no_sites)} has no site data in this range, so only "
                   f"{', '.join(with_sites)} devices are shown while sites are picked."
                   + (" Aruba Master gets sites from its AP groups once C_LOGS_v1.py has collected "
                      "AP status." if MASTER in no_sites else ""))
    if t_lo != win_lo:
        st.caption(f"Hourly view shows the most recent {MAX_HOURLY_DAYS} days of the selected range. "
                   "Switch to Day or Week to see all of it.")

    # 2. Busiest times + peak load ------------------------------------------------ #
    c1, c2 = st.columns([3, 2])
    conc["dow"], conc["hour"] = conc.snapshot_ts.dt.day_name(), conc.snapshot_ts.dt.hour
    heat = (conc.pivot_table(index="dow", columns="hour", values="clients", aggfunc="mean")
            .reindex(index=DAYS, columns=range(24)).dropna(how="all"))
    with c1:
        if heat.empty:
            st.info("No polls in this range, so there is no busiest-time chart.")
        else:
            dow, hr = heat.stack().idxmax()
            fig = px.imshow(heat, aspect="auto", color_continuous_scale=HEAT,
                            labels=dict(x="Hour of day", y="", color="Avg clients"))
            fig.update_xaxes(dtick=2)
            fig.update_layout(coloraxis_colorbar=dict(title=None, thickness=12))
            show(style(fig, f"Busiest time: {dow}s around {hr:02d}:00 (average clients connected)"))

    p = (conc.assign(period=bucket_start(conc.snapshot_ts, grain)).groupby("period").clients
         .agg(Peak="max", Average="mean").reset_index())
    fig = px.line(p.melt("period", var_name="Metric", value_name="Clients"), x="period", y="Clients",
                  color="Metric", color_discrete_sequence=[BLUE, MUTED])
    with c2:
        show(style(fit_one_period(fig, p.period, grain), "Clients connected at once", unified=True))

    # 3. Who and where ------------------------------------------------------------ #
    c3, c4, c5 = st.columns(3)
    by_role = sess.groupby("role").mac.nunique().reset_index(name="Devices")
    by_net = sess.groupby("essid").mac.nunique().reset_index(name="Devices")
    n_polls = max(len(conc), 1)
    aps = ap_tot.groupby("ap_name", as_index=False).total.sum()
    aps["Avg clients"] = (aps.total / n_polls).round(1)
    with c3:
        show(hbar(by_role, "role", "Devices", "Devices by role"))
    with c4:
        show(hbar(by_net, "essid", "Devices", "Devices by network", color=TEAL))
    with c5:
        show(hbar(aps, "ap_name", "Avg clients", "Busiest access points (avg clients)", color=PURPLE))
    st.caption("Access point chart follows the network filter only; role is not recorded per AP."
               + (" If both systems report the same AP, its clients are counted from each." if combined else ""))
    if combined:
        st.caption("Connected-at-once charts add the two systems together and subtract devices that "
                   "were in a session on both at that time, which is a close estimate. A device on "
                   "both systems counts as one visit on each.")

    # 4. Detail table ------------------------------------------------------------- #
    with st.expander("Detail by role and network"):
        keys = ["source", "role", "essid"] if combined else ["role", "essid"]
        d = (sess.groupby(keys).agg(Devices=("mac", "nunique"), Users=("name", "nunique"),
                                    Visits=("session_id", "nunique"),
                                    AvgVisitMin=("minutes", "mean"))
             .round({"AvgVisitMin": 0}).reset_index().sort_values("Devices", ascending=False))
        show_table(d, hide_index=True)
        st.download_button("Download CSV", csv_safe(d), "wifi_role_network_detail.csv",
                           "text/csv")

    # 5. Users and Aruba Central metrics ------------------------------------------- #
    st.divider()
    central_ver = versions.get(CENTRAL) if CENTRAL in active else None
    central_db = str(CENTRAL_DB)
    show_metrics = central_ver is not None and has_metrics(central_db, central_ver)
    metric_tabs = ["Wireless utilization", "Client health", "Data usage"] if show_metrics else []
    tabs = st.tabs(["Users and devices", *metric_tabs])
    with tabs[0]:
        render_users(sess)
    if show_metrics:
        with tabs[1]:
            render_utilization(central_db, central_ver, start_ts, end_ts, grain)
        with tabs[2]:
            render_health(central_db, central_ver, start_ts, end_ts, grain, sess)
        with tabs[3]:
            render_usage(central_db, central_ver, start_ts, end_ts, grain)
        if combined:
            st.caption("Wireless utilization, client health and data usage come from Aruba Central "
                       "only. Aruba Master doesn't provide them through this collector.")


# --------------------------------------------------------------------------- #
# Pages shared by UPS and Temperatures
# --------------------------------------------------------------------------- #
UPS_SETUP = "python C_LOGS_librenms.py --setup"
TEMPS_SETUP = "python C_LOGS_temps.py --setup"


def stop_not_set_up(what, setup):
    """A data page whose database isn't there yet: say how to set it up, finish the sidebar
    and stop."""
    st.info(f"{what} is not set up yet. On the dashboard PC run  `{setup}`  once, then let "
            "Timer.py run (or click Refresh data in the sidebar once files have been collected).")
    with st.sidebar:
        sidebar_footer()
    st.stop()


def stale_warning(newest, what):
    """A warning when the newest data is older than the walls allow (Timer.py has stopped)."""
    if pd.Timestamp.now() - newest > pd.Timedelta(minutes=WALL_STALE_MIN):
        st.warning(f"The newest {what} data is from {newest:%a %b %d, %H:%M}. Check that Timer.py "
                   "is running.")


def metric_row(items):
    """Headline numbers side by side. Each item is (label, value, note under it, help)."""
    for col, (label, value, note, help_text) in zip(st.columns(len(items)), items):
        with col:
            st.metric(label, value, help=help_text)
            if note:
                st.caption(md_escape(note))     # can be a device or UPS name


def series_grain(lo, hi):
    """How finely a chart over this window is drawn: every reading up to 2 days, hourly up to
    45 days, daily beyond that (so a long range stays quick and readable)."""
    days = (hi - lo) / pd.Timedelta(days=1)
    return "raw" if days <= 2 else "hour" if days <= 45 else "day"


def plain(text):
    """Text for a Plotly label or legend. Plotly reads a little HTML (links included) and names
    here come from the devices' own settings, so they are shown as plain text."""
    return escape(str(text), quote=False)


# Characters Streamlit's Markdown acts on: emphasis, code, links, headings, lists, tables,
# tags, :colour[...] and emoji codes, and $...$ (a formula)
MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$:])")


def md_escape(text):
    """A device name or error message for Streamlit text that reads Markdown (st.caption,
    st.info, a metric's label): each character Markdown would act on is escaped, so it shows
    exactly as written (e.g. "Rack $1 - $2" isn't turned into a formula). Not for HTML output,
    which uses escape()."""
    return MD_SPECIAL.sub(r"\\\1", str(text))


def report_grain(kind, lo, hi):
    """Report charts: per hour for a week, per day for a month or a short full history, and
    per week for a full history longer than REPORT_DAILY_MAX_DAYS."""
    if kind == REPORT_WEEK:
        return "Hour"
    return "Day" if (hi - lo).days + 1 <= REPORT_DAILY_MAX_DAYS else "Week"


def change_note(compared_with, kind, compare):
    """The 'Changes are compared with ...' line under a report's headline numbers."""
    if not compared_with:
        return []
    return [("note", f"Changes are compared with {compared_with}"
             + (", the same days of the previous "
                f"{'month' if kind == REPORT_MONTH else 'week'}, because this one is still "
                "in progress." if compare[3] else "."))]


# --------------------------------------------------------------------------- #
# UPS page (?page=ups) and report (?page=ups-report)
# --------------------------------------------------------------------------- #
SENSOR_GRAINS = {"raw": 19, "hour": 13, "day": 10}      # characters of the timestamp kept


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ups_bounds(db, v):
    """(first poll, newest poll) in ups.db, or None before the first poll."""
    r = query(db, "SELECT MIN(snapshot_ts) AS lo, MAX(snapshot_ts) AS hi FROM ups_status").iloc[0]
    if pd.isna(r.lo) or not r.lo:
        return None
    return pd.Timestamp(r.lo), pd.Timestamp(r.hi)


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ups_devices(db, v):
    """Every UPS ever polled, with its name and location at its newest poll."""
    df = query(db, """
        SELECT s.device_id, s.name, s.location FROM ups_status s
        JOIN (SELECT device_id, MAX(snapshot_ts) AS ts FROM ups_status GROUP BY device_id) m
          ON m.device_id = s.device_id AND m.ts = s.snapshot_ts""")
    df = numeric(df, "device_id")
    df["name"] = df["name"].fillna(df.device_id.astype(str)).astype(str)
    df["location"] = df["location"].fillna("").astype(str)
    return df.drop_duplicates("device_id")


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading UPS availability...")
def load_ups_availability(db, v, start, end):
    """Per UPS: its polls in the window, and in how many it was up or down. A poll where
    LibreNMS didn't know the status counts towards neither."""
    df = query(db, """
        SELECT device_id, COUNT(*) AS polls, COUNT(is_up) AS known,
               COALESCE(SUM(is_up = 1), 0) AS up, COALESCE(SUM(is_up = 0), 0) AS down
        FROM ups_status WHERE snapshot_ts >= ? AND snapshot_ts <= ? GROUP BY device_id""",
               (start, end))
    return numeric(df, "device_id", "polls", "known", "up", "down")


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ups_daily(db, v, start, end):
    """Per UPS and day: polls with a known status, and how many of them it was up."""
    df = query(db, """
        SELECT substr(snapshot_ts, 1, 10) AS day, device_id, COUNT(is_up) AS known,
               COALESCE(SUM(is_up = 1), 0) AS up
        FROM ups_status WHERE snapshot_ts >= ? AND snapshot_ts <= ?
        GROUP BY substr(snapshot_ts, 1, 10), device_id""", (start, end))
    df = numeric(df, "device_id", "known", "up")
    df["day"] = pd.to_datetime(df["day"], format="%Y-%m-%d")
    return df


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ups_down(db, v, start, end):
    """Every poll in the window where a UPS was down, with the poll after it and the status
    of the poll before it (so the polls can be joined into down events)."""
    df = query(db, """
        SELECT device_id, snapshot_ts, status_reason, next_ts, prev_up FROM (
            SELECT device_id, snapshot_ts, is_up, status_reason,
                   LEAD(snapshot_ts) OVER (PARTITION BY device_id ORDER BY snapshot_ts) AS next_ts,
                   LAG(is_up) OVER (PARTITION BY device_id ORDER BY snapshot_ts) AS prev_up
            FROM ups_status
            WHERE snapshot_ts >= ? AND snapshot_ts <= ? AND is_up IS NOT NULL)
        WHERE is_up = 0""", (start, end))
    df = numeric(df, "device_id", "prev_up")
    for c in ("snapshot_ts", "next_ts"):
        df[c] = pd.to_datetime(df[c], format=TS_FMT)
    return df


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_ups_status_at(db, v, end):
    """Each UPS's LibreNMS availability figures at the last poll up to `end`."""
    df = query(db, """
        SELECT device_id, avail_1d, avail_7d, avail_30d, avail_365d FROM ups_status
        WHERE snapshot_ts = (SELECT MAX(snapshot_ts) FROM ups_status WHERE snapshot_ts <= ?)""",
               (end,))
    return numeric(df, "device_id", "avail_1d", "avail_7d", "avail_30d", "avail_365d")


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading UPS sensors...")
def load_ups_sensor_series(db, v, start, end, grain):
    """Temperature and humidity sensors over the window: every reading (grain 'raw'), or the
    average, lowest and highest per hour or per day. Temperatures are Celsius, as stored."""
    n = SENSOR_GRAINS[grain]
    df = query(db, f"""
        SELECT substr(snapshot_ts, 1, {n}) AS bucket, sensor_id, MAX(device_id) AS device_id,
               MAX(sensor_class) AS sensor_class, MAX(descr) AS descr,
               MAX(sensor_group) AS sensor_group, AVG(value) AS value, MIN(value) AS vmin,
               MAX(value) AS vmax, COUNT(value) AS n
        FROM ups_sensors
        WHERE snapshot_ts >= ? AND snapshot_ts <= ? AND sensor_class IN ('temperature', 'humidity')
        GROUP BY sensor_id, substr(snapshot_ts, 1, {n})""", (start, end))
    df = numeric(df, "sensor_id", "device_id", "value", "vmin", "vmax", "n")
    pad = {19: "", 13: ":00:00", 10: " 00:00:00"}[n]
    df["snapshot_ts"] = pd.to_datetime(df.bucket.astype(str) + pad, format=TS_FMT)
    return df.drop(columns="bucket")


def ups_ready():
    """(db, version, (first poll, newest poll)) of ups.db, or None until it has a poll."""
    if not UPS_DB.exists():
        return None
    db, v = str(UPS_DB), db_version(UPS_DB)
    if not (has_table(db, v, "ups_status") and has_table(db, v, "ups_sensors")):
        return None
    bounds = load_ups_bounds(db, v)
    return (db, v, bounds) if bounds else None


def main_sensor_ids(series):
    """The sensor_id of each UPS's main temperature and main humidity sensor (see main_sensor)."""
    meta = series.drop_duplicates("sensor_id")[["sensor_id", "device_id", "sensor_class",
                                                  "descr", "sensor_group"]]
    return {main_sensor(rows).sensor_id for _, rows in meta.groupby(["device_id", "sensor_class"])}


def ups_mains(series, devices):
    """Only each UPS's main sensors, named after their UPS."""
    if series.empty:
        return series.assign(UPS=pd.Series(dtype=str), location=pd.Series(dtype=str))
    m = series[series.sensor_id.isin(main_sensor_ids(series))]
    return m.merge(devices.rename(columns={"name": "UPS"}), on="device_id", how="left")


def weighted_avg(values, counts):
    """The average of per-bucket averages, weighted by how many readings each one has."""
    total = counts.sum()
    return (values * counts).sum() / total if total else np.nan


def ups_down_events(down, devices):
    """Each spell a UPS was reported down: from its first down poll to the next poll where it
    was up. A spell still going at the end of the window has no 'Back up' time and is counted
    up to one poll interval after its last down poll."""
    cols = ["UPS", "Location", "Down from", "Back up", "Minutes", "Reason", "device_id"]
    if down.empty:
        return pd.DataFrame(columns=cols)
    d = down.sort_values(["device_id", "snapshot_ts"]).reset_index(drop=True)
    d["run"] = (d.prev_up.isna() | (d.prev_up != 0)).cumsum()
    first = d.groupby("run").head(1).set_index("run")
    last = d.groupby("run").tail(1).set_index("run")
    ev = pd.DataFrame({"device_id": first.device_id, "Down from": first.snapshot_ts,
                       "Back up": last.next_ts, "Reason": first.status_reason.astype("object")})
    ends = ev["Back up"].fillna(last.snapshot_ts + pd.Timedelta(minutes=POLL_MIN))
    ev["Minutes"] = ((ends - ev["Down from"]).dt.total_seconds() / 60).round(0)
    names = devices.set_index("device_id")
    ev["UPS"] = ev.device_id.map(names["name"]).fillna(ev.device_id.astype(str))
    ev["Location"] = ev.device_id.map(names["location"])
    return ev[cols].sort_values("Down from", ascending=False).reset_index(drop=True)


def floor2(pct):
    """A percentage cut (not rounded) to 2 decimals, so 99.996 never shows as 100."""
    return np.floor(pct * 100) / 100


def ups_availability_table(avail, devices, status=None, libre=None):
    """One row per UPS: polls, down polls, availability over the window and (when given) its
    status now and LibreNMS's own availability figures."""
    t = avail.merge(devices, on="device_id", how="left")
    t["Availability %"] = floor2(100 * t.up / t.known.replace(0, np.nan))
    out = pd.DataFrame({"UPS": t["name"].fillna(t.device_id.astype(str)), "Location": t["location"],
                        "Polls": t.polls, "Down polls": t.down,
                        "Availability %": t["Availability %"]})
    if status is not None:
        now = status.set_index("device_id")
        state = t.device_id.map(now.is_up)
        polled = t.device_id.isin(now.index)
        out.insert(2, "Status now", np.select([~polled, state == 1, state == 0],
                                              ["Not in newest poll", "Up", "Down"], "Unknown"))
        out.insert(3, "Up for", t.device_id.map(now.uptime_s).map(fmt_uptime))
    if libre is not None:
        lib = libre.set_index("device_id")
        for col, label in (("avail_1d", "LibreNMS 24h %"), ("avail_7d", "LibreNMS 7d %"),
                           ("avail_30d", "LibreNMS 30d %"), ("avail_365d", "LibreNMS 365d %")):
            out[label] = floor2(t.device_id.map(lib[col]))
    out["Below target"] = np.where(out["Availability %"] < UPS_SLA_TARGET, "Yes", "")
    return out.sort_values(["Availability %", "UPS"], na_position="last").reset_index(drop=True)


def ups_sensor_table(series, devices):
    """One row per sensor: lowest, average and highest reading over the window."""
    if series.empty:
        return pd.DataFrame()
    g = series.assign(total=series.value * series.n).groupby("sensor_id").agg(
        device_id=("device_id", "first"), sensor_class=("sensor_class", "first"),
        descr=("descr", "first"), sensor_group=("sensor_group", "first"),
        lo=("vmin", "min"), hi=("vmax", "max"), total=("total", "sum"), n=("n", "sum"))
    g["avg"] = g.total / g.n.replace(0, np.nan)
    temp = g.sensor_class == "temperature"
    for c in ("lo", "avg", "hi"):
        g[c] = np.where(temp, c_to_unit(g[c]), g[c]).round(1)
    g = g.reset_index().merge(devices, on="device_id", how="left")
    g["Sensor"] = g.apply(sensor_caption, axis=1)
    g["Unit"] = np.where(g.sensor_class == "temperature", TEMP_UNIT, "%")
    out = g.rename(columns={"name": "UPS", "location": "Location", "sensor_class": "Type",
                            "lo": "Lowest", "avg": "Average", "hi": "Highest", "n": "Readings"})
    out["Type"] = out.Type.str.capitalize()
    return out[["UPS", "Location", "Sensor", "Type", "Unit", "Lowest", "Average", "Highest",
                "Readings"]].sort_values(["Type", "Highest"], ascending=[False, False])


def ups_lines_fig(mains, cls, title, top=UPS_TOP_LINES):
    """Each UPS's main sensor of one kind, one line per UPS. With more UPS than `top`, only the
    ones with the highest readings are drawn, plus the average of all of them."""
    d = mains[mains.sensor_class == cls].dropna(subset=["value"])
    if d.empty:
        return None
    unit = TEMP_UNIT if cls == "temperature" else "%"
    if cls == "temperature":
        d = d.assign(value=c_to_unit(d.value), vmax=c_to_unit(d.vmax))
    d = d.assign(Series=d.UPS.fillna(d.device_id.astype(str)).map(plain))
    avg_name = None
    if d.device_id.nunique() > top:
        highest = d.groupby("device_id").vmax.max().nlargest(top).index
        avg_name = "Average, all UPS"
        avg = d.groupby("snapshot_ts", as_index=False).value.mean().assign(Series=avg_name)
        d = pd.concat([d[d.device_id.isin(highest)], avg], ignore_index=True)
        title += f" ({top} highest and the average of all {mains.device_id.nunique()})"
    # SVG, not WebGL: thousands of readings would otherwise switch Plotly to WebGL, which
    # headless PDF printing and some display PCs can't draw (the chart comes out blank)
    fig = px.line(d.sort_values("snapshot_ts"), x="snapshot_ts", y="value", color="Series",
                  color_discrete_sequence=PALETTE, labels={"Series": "", "value": unit},
                  render_mode="svg")
    fig.update_traces(line_width=2)
    if avg_name:
        fig.update_traces(line=dict(dash="dot", width=3, color=MUTED), selector=dict(name=avg_name))
    fig.update_yaxes(ticksuffix=unit)
    return style(fig, title, height=400, unified=True)


def render_ups():
    """?page=ups: every UPS's status now, its temperature and humidity, and availability."""
    top_bar("UPS", [("← Home", HOME)], ("\U0001F4C4 UPS report", UPS_REPORT))
    ready = ups_ready()
    if ready is None:
        stop_not_set_up("UPS monitoring", UPS_SETUP)
    db, v, (first, newest) = ready
    status, latest = load_ups(db, v)
    devices = load_ups_devices(db, v)
    names = devices.set_index("device_id")["name"]
    with st.sidebar:
        st.header("Filters")
        win_lo, win_hi, display_range = pick_time_range("ups", first.date(), newest.date(), newest)
        locations = sorted(x for x in devices.location.unique() if x)
        picked_loc = (st.multiselect("Location", locations, placeholder="All locations",
                                     key="ups_locations") if len(locations) > 1 else [])
        picked_ups = st.multiselect("UPS", sorted(names.index, key=lambda i: names[i].lower()),
                                    format_func=lambda i: names.get(i, str(i)),
                                    placeholder="All UPS", key="ups_pick")
        sidebar_footer()

    keep = devices
    if picked_loc:
        keep = keep[keep.location.isin(picked_loc)]
    if picked_ups:
        keep = keep[keep.device_id.isin(picked_ups)]
    if keep.empty:
        st.warning("No UPS matches these filters.")
        return
    ids = set(keep.device_id)
    status = status[status.device_id.isin(ids)]
    latest = latest[latest.device_id.isin(ids)] if len(latest) else latest
    start, end = win_lo.strftime(TS_FMT), win_hi.strftime(TS_FMT)

    st.caption(display_range + f"  |  Newest poll {newest:%b %d, %H:%M}"
               + (f"  |  Locations: {md_escape(', '.join(picked_loc))}" if picked_loc else "")
               + (f"  |  {len(picked_ups):,} UPS picked" if picked_ups else ""))
    stale_warning(newest, "UPS")

    # Status now ---------------------------------------------------------------- #
    cards, mains_now = [], []
    for _, dev in status.iterrows():
        mine = latest[latest.device_id == dev.device_id] if len(latest) else latest
        html, worst = ups_card(dev, mine)
        cards.append((-worst, str(dev["name"]).lower(), html))
        for cls in ("temperature", "humidity"):
            main = main_sensor(mine[mine.sensor_class == cls]) if len(mine) else None
            if main is not None and dev.is_up != 0 and pd.notna(main.value):
                mains_now.append((cls, main.value, str(dev["name"])))
    mains_now = pd.DataFrame(mains_now, columns=["cls", "value", "ups"])
    up, total = int((status.is_up == 1).sum()), len(status)
    items = [("UPS up", f"{up:,} of {total:,}", "", "At the newest poll."),
             ("Down now", f"{int((status.is_up == 0).sum()):,}", "", None)]
    for cls, label, unit in (("temperature", "Warmest now", TEMP_UNIT), ("humidity", "Most humid now", "%")):
        m = mains_now[mains_now.cls == cls]
        if m.empty:
            items.append((label, "-", f"no {cls} readings", None))
        else:
            top = m.loc[m.value.idxmax()]
            items.append((label, f"{sensor_text(cls, top.value)}{unit}", top.ups,
                          "Room probe where the UPS has one, else its own sensor."))
    sla = status.dropna(subset=["avail_30d"])
    if sla.empty:
        items.append(("Lowest SLA, 30 days", "-", "no availability data", None))
    else:
        low = sla.loc[sla.avail_30d.idxmin()]
        items.append(("Lowest SLA, 30 days", floor_pct(low.avail_30d), str(low["name"]),
                      f"LibreNMS's own 30-day availability. The target is {UPS_SLA_TARGET:g}%."))
    metric_row(items)

    st.subheader("Status now")
    if cards:
        st.markdown(UPS_CSS, unsafe_allow_html=True)
        # Problems first, then by name
        st.markdown('<div class="ups-grid">' + "".join(c[2] for c in sorted(cards, key=lambda c: c[:2]))
                    + "</div>", unsafe_allow_html=True)
    else:
        st.info("None of these UPS were in the newest poll.")

    # Trends --------------------------------------------------------------------- #
    grain = series_grain(win_lo, win_hi)
    series = load_ups_sensor_series(db, v, start, end, grain)
    series = series[series.device_id.isin(ids)]
    mains = ups_mains(series, devices)
    every = {"raw": "", "hour": " (hourly average)", "day": " (daily average)"}[grain]
    top = len(picked_ups) if picked_ups else UPS_TOP_LINES
    charts = [f for f in (ups_lines_fig(mains, "temperature", "Temperature" + every, top),
                          ups_lines_fig(mains, "humidity", "Humidity" + every, top)) if f is not None]
    if charts:
        for col, fig in zip(st.columns(len(charts)), charts):
            with col:
                show(fig)
        st.caption("Each UPS's room probe where it has one, else the UPS's own sensor. Pick UPS in "
                   "the sidebar to draw just those.")
    else:
        st.info("No temperature or humidity readings in this time range.")

    # Availability ---------------------------------------------------------------- #
    st.subheader("Availability (SLA)")
    avail = load_ups_availability(db, v, start, end)
    avail = avail[avail.device_id.isin(ids)]
    if avail.empty:
        st.info("No polls in this time range.")
    else:
        table = ups_availability_table(avail, devices, status, status[["device_id", "avail_1d", "avail_7d",
                                                                         "avail_30d", "avail_365d"]])
        show_table(table, hide_index=True)
        st.download_button("Download CSV", csv_safe(table), "ups_availability.csv", "text/csv",
                           key="ups_avail_csv")
        st.caption(f"Availability % is the share of this range's polls (every ~{POLL_MIN} minutes) "
                   "in which LibreNMS had the UPS up; polls with an unknown status are left out. "
                   "The LibreNMS columns are its own figures at the newest poll. Below target: "
                   f"under {UPS_SLA_TARGET:g}% in this range.")

    down = ups_down_events(load_ups_down(db, v, start, end), devices)
    down = down[down.device_id.isin(ids)].drop(columns="device_id")
    with st.expander(f"Down events in this range ({len(down):,})"):
        if down.empty:
            st.caption("No UPS was reported down in this range.")
        else:
            show_table(for_screen(down), hide_index=True)
            st.caption("From the first poll a UPS was down to the next poll it was up, so times are "
                       f"accurate to about {POLL_MIN} minutes.")

    with st.expander("Every sensor in this range"):
        sensors = ups_sensor_table(series, devices)
        if sensors.empty:
            st.caption("No sensor readings in this range.")
        else:
            show_table(sensors, hide_index=True)
            st.download_button("Download CSV", csv_safe(sensors), "ups_sensors.csv", "text/csv",
                               key="ups_sensor_csv")


# UPS report ------------------------------------------------------------------ #
def ups_report_data(db, v, devices, lo, hi):
    """Everything the UPS report needs for one window, or None without polls in it."""
    start, end = lo.strftime(TS_FMT), hi.strftime(TS_FMT)
    avail = load_ups_availability(db, v, start, end)
    if avail.empty or not avail.known.sum():
        return None
    grain = "hour" if (hi - lo).days + 1 <= REPORT_DAILY_MAX_DAYS else "day"
    series = load_ups_sensor_series(db, v, start, end, grain)
    return {"lo": lo, "hi": hi, "grain": grain, "avail": avail, "daily": load_ups_daily(db, v, start, end),
            "down": ups_down_events(load_ups_down(db, v, start, end), devices),
            "series": series, "mains": ups_mains(series, devices),
            "libre": load_ups_status_at(db, v, end)}


def ups_kpis(r):
    a, ev, mains = r["avail"], r["down"], r["mains"]
    pct = 100 * a.up.sum() / a.known.sum()
    per = 100 * a.up / a.known.replace(0, np.nan)
    below = int((per < UPS_SLA_TARGET).sum())
    out = [kpi("UPS monitored", len(a), f"{len(a):,}"),
           kpi("Availability, all UPS", pct, floor_pct(pct), "share of polls with the UPS up",
               points=True, help="Every UPS's polls together. Polls with an unknown status are "
                                 "left out."),
           kpi(f"UPS below {UPS_SLA_TARGET:g}%", below, f"{below:,}", f"of {len(a):,} UPS"),
           kpi("Down events", len(ev), f"{len(ev):,}",
               f"{ev.Minutes.sum() / 60:,.1f} hours down in all" if len(ev) else "")]
    temp = mains[mains.sensor_class == "temperature"].dropna(subset=["value"])
    if len(temp):
        avg = c_to_unit(weighted_avg(temp.value, temp.n))
        out.append(kpi("Average temperature", avg, f"{avg:.1f}{TEMP_UNIT}", "all UPS",
                       diff=TEMP_UNIT))
        top = temp.loc[temp.vmax.idxmax()]
        # The readings are per hour (or per day for a long history), so that's how exact it is
        when = (f"{top.snapshot_ts:%a %b %d}" if r["grain"] == "day"
                else f"{top.snapshot_ts:%a %b %d}, {top.snapshot_ts:%H}:00 to {top.snapshot_ts:%H}:59")
        out.append(kpi("Warmest reading", c_to_unit(top.vmax), f"{c_to_unit(top.vmax):.1f}{TEMP_UNIT}",
                       f"{top.UPS}, {when}", diff=TEMP_UNIT))
    hum = mains[mains.sensor_class == "humidity"].dropna(subset=["vmax"])
    if len(hum):
        top = hum.loc[hum.vmax.idxmax()]
        out.append(kpi("Highest humidity", top.vmax, f"{top.vmax:.0f}%", str(top.UPS), points=True))
    return out


def ups_per_period(r, grain):
    """One row per day (grain 'Day') or week ('Week'): availability and the temperature and
    humidity of every UPS's main sensors."""
    d = r["daily"].assign(period=bucket_start(r["daily"].day, grain))
    t = d.groupby("period")[["known", "up"]].sum()
    t["Availability %"] = floor2(100 * t.up / t.known.replace(0, np.nan))
    t["Down polls"] = t.known - t.up
    mains = r["mains"].dropna(subset=["value"])
    for cls, label, conv in (("temperature", "temperature " + TEMP_UNIT, c_to_unit),
                             ("humidity", "humidity %", lambda x: x)):
        m = mains[mains.sensor_class == cls]
        if m.empty:
            continue
        m = m.assign(period=bucket_start(m.snapshot_ts, grain), total=m.value * m.n)
        g = m.groupby("period").agg(total=("total", "sum"), n=("n", "sum"), hi=("vmax", "max"))
        t[f"Avg {label}"] = conv(g.total / g.n.replace(0, np.nan)).round(1)
        t[f"Max {label}"] = conv(g.hi).round(1)
    first = "Date" if grain != "Week" else "Week of"
    return t.drop(columns=["known", "up"]).rename_axis(first).reset_index()


def fig_ups_availability(per, grain):
    col = per.columns[0]
    d = per.dropna(subset=["Availability %"])
    if d.empty:
        return None
    fig = px.line(d, x=col, y="Availability %", markers=len(d) <= 45,
                  color_discrete_sequence=[BLUE])
    fig.add_hline(y=UPS_SLA_TARGET, line_dash="dash", line_color="#F59E0B",
                  annotation_text=f"Target {UPS_SLA_TARGET:g}%", annotation_position="bottom left",
                  annotation_font_color="#F59E0B")
    fig.update_yaxes(ticksuffix="%", range=[min(d["Availability %"].min(), UPS_SLA_TARGET) - 0.2, 100.05])
    return style(fit_one_period(fig, d[col], "Day" if grain == "Hour" else grain),
                 f"Availability of all UPS, per {'day' if grain == 'Hour' else grain.lower()}")


def fig_ups_env(r, cls, grain):
    """Average and highest of every UPS's main sensor of one kind, per period."""
    m = r["mains"][r["mains"].sensor_class == cls].dropna(subset=["value"])
    if m.empty:
        return None
    m = m.assign(period=bucket_start(m.snapshot_ts, grain), total=m.value * m.n)
    g = m.groupby("period").agg(total=("total", "sum"), n=("n", "sum"), Highest=("vmax", "max"))
    g["Average"] = g.total / g.n.replace(0, np.nan)
    unit = TEMP_UNIT if cls == "temperature" else "%"
    if cls == "temperature":
        g[["Average", "Highest"]] = c_to_unit(g[["Average", "Highest"]])
    long = g[["Average", "Highest"]].reset_index().melt("period", var_name="Metric", value_name="v")
    fig = px.line(long, x="period", y="v", color="Metric", color_discrete_sequence=[BLUE, "#EF4444"],
                  markers=len(g) <= 45, labels={"v": unit, "Metric": ""})
    fig.update_yaxes(ticksuffix=unit)
    name = "Temperature" if cls == "temperature" else "Humidity"
    return style(fit_one_period(fig, long.period, grain), f"{name}, all UPS, per {grain.lower()}",
                 unified=True)


def build_ups_report(kind, title, db, v, devices, lo, hi, compare):
    r = ups_report_data(db, v, devices, lo, hi)
    if r is None:
        return None
    grain = report_grain(kind, lo, hi)
    kpis = ups_kpis(r)
    compared_with = None
    if compare:
        before = ups_report_data(db, v, devices, compare[0], compare[1])
        if before is not None:
            add_changes(kpis, ups_kpis(before))
            compared_with = compare[2]
    sections = [("Summary", [("kpis", kpis), *change_note(compared_with, kind, compare)])]

    per = ups_per_period(r, "Day" if grain == "Hour" else grain)
    table = ups_availability_table(r["avail"], devices, libre=r["libre"])
    table = table.drop(columns=["LibreNMS 24h %", "LibreNMS 7d %", "LibreNMS 365d %"])
    ev = r["down"]
    per_ups = ev.groupby("UPS").agg(**{"Down events": ("Minutes", "size"),
                                      "Minutes down": ("Minutes", "sum")})
    table = table.merge(per_ups, left_on="UPS", right_index=True, how="left").fillna(
        {"Down events": 0, "Minutes down": 0})
    avail_row = [b for b in (("fig", fig_ups_availability(per, grain)),) if b[1] is not None]
    if len(per_ups):
        avail_row.append(("fig", hbar(per_ups.reset_index(), "UPS", "Minutes down",
                                      "Most time down (minutes)", color="#EF4444")))
    worst = table[(table["Availability %"] < 100) | (table["Down events"] > 0)]
    blocks = [("row", avail_row)] if avail_row else []
    blocks.append(("table", worst.head(15)) if len(worst) else
                  ("note", "Every UPS was up at every poll in this period."))
    blocks.append(("note", f"Availability is the share of the period's polls (every ~{POLL_MIN} "
                           "minutes) in which LibreNMS had the UPS up. 'LibreNMS 30d %' is LibreNMS's "
                           "own 30-day figure at the end of the period. The table lists the UPS "
                           "that were down at some point; the Excel file has every UPS."))
    sections.append(("Availability", blocks))
    if len(ev):
        shown = ev.drop(columns="device_id").head(30)
        sections.append(("Down events", [("table", shown)] + (
            [("note", f"The {len(shown)} most recent of {len(ev):,}; the Excel file has them all.")]
            if len(ev) > len(shown) else [])))

    env_row = [("fig", f) for f in (fig_ups_env(r, "temperature", grain), fig_ups_env(r, "humidity", grain))
               if f is not None]
    sensors = ups_sensor_table(r["series"], devices)
    env = [("row", env_row)] if env_row else []
    temps = sensors[sensors.Type == "Temperature"] if len(sensors) else sensors
    if len(temps):
        mains = r["mains"][r["mains"].sensor_class == "temperature"]
        warmest = mains.groupby("UPS", as_index=False).vmax.max()
        warmest["Highest"] = c_to_unit(warmest.vmax).round(1)
        env.append(("row", [("fig", hbar(warmest, "UPS", "Highest",
                                         f"Warmest UPS (highest reading, {TEMP_UNIT})",
                                         color=PURPLE, fmt=".1f")),
                            ("table", sensors[sensors.Type == "Humidity"].drop(columns=["Type", "Unit"])
                             .rename(columns={"Lowest": "Lowest %", "Average": "Average %",
                                              "Highest": "Highest %"}))
                            if (sensors.Type == "Humidity").any() else
                            ("note", "No humidity sensors reported in this period.")]))
    if env:
        env.append(("note", "Charts and the warmest-UPS list use each UPS's room probe where it has "
                            "one, else its own sensor. The Excel file has every sensor."))
        sections.append(("Temperature and humidity", env))

    sections.append(("Per day" if grain != "Week" else "Per week", [("table", per)]))
    sections.append(("Notes", [("note", n) for n in (
        f"LibreNMS polls each UPS every ~{POLL_MIN} minutes; down times are accurate to about one poll.",
        "Temperatures are converted from LibreNMS's Celsius readings." if FAHRENHEIT else
        "Temperatures are LibreNMS's Celsius readings.")]))

    sheets = {"Per day" if grain != "Week" else "Per week": per, "Availability": table,
              "Down events": ev.drop(columns="device_id"), "Sensors": sensors}
    if kind == REPORT_FULL and grain == "Week":
        sheets["Per day"] = ups_per_period(r, "Day")
    return {"name": "UPS report", "slug": "ups", "kind": kind, "title": title,
            "source": "LibreNMS (Tripp Lite UPS)", "sections": sections, "sheets": sheets,
            "kpis": kpis, "compared_with": compared_with,
            "generated": pd.Timestamp.now().floor("s"),
            "covers": f"{lo:%b %d, %Y %H:%M} to {hi:%b %d, %Y %H:%M}"}


def render_ups_report():
    """?page=ups-report: availability, down events and temperatures for a period."""
    top_bar("UPS report", [("← Back to UPS", UPS), ("← Home", HOME)])
    ready = ups_ready()
    if ready is None:
        stop_not_set_up("UPS monitoring", UPS_SETUP)
    db, v, (first, newest) = ready
    with st.sidebar:
        st.header("Report")
        kind, period = report_choice("ups", first.date(), newest.date())
        sidebar_footer()
    lo, hi, title, compare = report_window(kind, period, first.date(), newest)
    if kind == REPORT_FULL:
        lo = first
    with st.spinner("Building the report..."):
        rep = build_ups_report(kind, title, db, v, load_ups_devices(db, v), lo, hi, compare)
    if rep is None:
        st.subheader(title)
        st.warning("No UPS polls were recorded in this period.")
        return
    show_report(rep, ("ups", kind, str(period), v),
                "Every table in the report, with every UPS, down event and sensor.")


# --------------------------------------------------------------------------- #
# Temperatures (temps.db): page (?page=temps), report (?page=temps-report), wall (?view=temps)
# --------------------------------------------------------------------------- #
def _env_number(name, default):
    """A number from an environment variable, or the default if it is missing or not a number."""
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


TEMP_WARN_F = _env_number("WIFI_TEMP_WARN_F", 85)      # warning at or above this, Fahrenheit
TEMP_BAD_F = max(_env_number("WIFI_TEMP_BAD_F", 95), TEMP_WARN_F)   # critical at or above this
TEMP_STALE_MIN = 30         # a device with no reading for this long is "not reporting"
TEMP_SAMPLE_MIN = 5         # the sensors' reading interval, minutes
TEMP_SPELL_GAP_MIN = 2 * TEMP_SAMPLE_MIN + 1    # a hot spell ends after this long below the level
TEMP_TOP_LINES = 8          # devices drawn in the trend chart unless some are picked
WALL_TEMPS_TOP = 6          # devices in the wall's 24-hour chart
WALL_TEMPS_CHART_H = 240    # with ~37 tiles above it, this fits a 1600x900 screen
TEMP_STATES = {"bad": "Critical", "warn": "Warning", "off": "Not reporting", "good": "OK"}
TEMP_ORDER = {"bad": 0, "warn": 1, "off": 2, "good": 3}     # problems first
# The tiles, sized for a normal page (the walls keep TILE_CSS's large type)
PAGE_TILE_CSS = """
.page-tiles .wall-grid {grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px;
    margin-bottom: 14px;}
.page-tiles .wall-tile {padding: 6px 12px; border-left-width: 5px; border-radius: 8px;}
.page-tiles .wall-label {font-size: .82rem; white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis;}
.page-tiles .wall-value {font-size: 1.45rem; line-height: 1.2;}
.page-tiles .wall-sub {font-size: .75rem; min-height: 0; display: block;
    overflow-wrap: anywhere;}
.page-tiles .wall-off .wall-value {opacity: .5;}
"""
# The Temperatures wall: ~36 tiles and a chart on one 1600x900 screen, so smaller tiles than
# the Wi-Fi wall's (scoped to .temps-wall, so the Wi-Fi wall is unchanged)
TEMPS_WALL_CSS = """
.temps-wall .wall-grid {grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 10px;}
.temps-wall .wall-tile {padding: 5px 12px; border-left-width: 5px; border-radius: 10px;}
.temps-wall .wall-label {font-size: clamp(.8rem, .9vw, 1.05rem); white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis;}
.temps-wall .wall-value {font-size: clamp(1.4rem, 2.1vw, 2.4rem);}
.temps-wall .wall-sub {font-size: clamp(.72rem, .8vw, .95rem); min-height: 0; display: block;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;}
.temps-wall .wall-off .wall-value {opacity: .5;}
"""


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_temp_bounds(db, v):
    """(first reading, newest reading) in temps.db, or None before the first one."""
    r = query(db, "SELECT MIN(ts) AS lo, MAX(ts) AS hi FROM temp_readings").iloc[0]
    if pd.isna(r.lo) or not r.lo:
        return None
    return pd.Timestamp(r.lo), pd.Timestamp(r.hi)


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_temp_devices(db, v):
    """Every temperature device, with a label to show (its name, made unique if two share one)
    and last_seen, the newest poll it was listed in."""
    df = query(db, "SELECT device_id, name, device_group, last_seen FROM temp_devices")
    df["device_id"] = df.device_id.astype(str)
    df["name"] = df["name"].fillna(df.device_id).astype(str)
    df["device_group"] = df.device_group.fillna("(no group)").astype(str)
    df["last_seen"] = pd.to_datetime(df.last_seen, format=TS_FMT, errors="coerce")
    twice = df["name"].duplicated(keep=False)
    df["label"] = df["name"].where(~twice, df["name"] + " (" + df.device_id + ")")
    return df


# A probe taken out of the temp_devices lists stays in temps.db (with its history). It counts
# as removed once the newest poll is more than this much newer than the last poll it was in.
TEMP_REMOVED_AFTER = pd.Timedelta(days=1)


def listed_temp_devices(devices, since=None):
    """The devices that were still being polled at or after `since` (a report's or time
    range's start), or by default those in the current lists: polled within
    TEMP_REMOVED_AFTER of the newest poll. One with no last_seen is kept."""
    seen = devices.last_seen
    if since is None:
        since = seen.max() - TEMP_REMOVED_AFTER
    if pd.isna(since):
        return devices
    return devices[seen.isna() | (seen >= since)]


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_temp_latest(db, v):
    """Each device's newest reading (devices that never reported have none)."""
    df = query(db, """
        SELECT r.device_id, r.ts, r.temp_f FROM temp_readings r
        JOIN (SELECT device_id, MAX(ts) AS ts FROM temp_readings GROUP BY device_id) m
          ON m.device_id = r.device_id AND m.ts = r.ts""")
    df["device_id"] = df.device_id.astype(str)
    df["ts"] = pd.to_datetime(df.ts, format=TS_FMT)
    return numeric(df, "temp_f")


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading temperatures...")
def load_temp_raw(db, v, start, end):
    """Every reading in the window (keep the window short: ~290 a day per device)."""
    df = query(db, "SELECT device_id, ts, temp_f FROM temp_readings WHERE ts >= ? AND ts <= ?",
               (start, end))
    df["device_id"] = df.device_id.astype(str)
    df["ts"] = pd.to_datetime(df.ts, format=TS_FMT)
    return numeric(df, "temp_f")


@st.cache_data(max_entries=CACHE_MAX, show_spinner="Loading temperatures...")
def load_temp_hourly(db, v, start, end):
    """Per device and hour: average, lowest, highest, readings, readings at or above the
    warning and critical levels, and the first and last reading. Small enough for a year of
    history."""
    df = query(db, """
        SELECT device_id, substr(ts, 1, 13) AS hour, AVG(temp_f) AS avg_f, MIN(temp_f) AS min_f,
               MAX(temp_f) AS max_f, COUNT(*) AS n, SUM(temp_f >= ?) AS n_warn,
               SUM(temp_f >= ?) AS n_bad, MIN(ts) AS first_ts, MAX(ts) AS last_ts
        FROM temp_readings WHERE ts >= ? AND ts <= ? AND temp_f IS NOT NULL
        GROUP BY device_id, substr(ts, 1, 13)""", (TEMP_WARN_F, TEMP_BAD_F, start, end))
    df["device_id"] = df.device_id.astype(str)
    df["hour"] = pd.to_datetime(df.hour.astype(str) + ":00:00", format=TS_FMT)
    df["first_ts"] = pd.to_datetime(df.first_ts, format=TS_FMT)
    df["last_ts"] = pd.to_datetime(df.last_ts, format=TS_FMT)
    return numeric(df, "avg_f", "min_f", "max_f", "n", "n_warn", "n_bad")


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_temp_peak(db, v, start, end):
    """The single highest reading in the window: (device_id, time, Fahrenheit), or None."""
    df = query(db, """SELECT device_id, ts, temp_f FROM temp_readings
                      WHERE ts >= ? AND ts <= ? AND temp_f IS NOT NULL
                      ORDER BY temp_f DESC, ts LIMIT 1""", (start, end))
    if df.empty:
        return None
    r = df.iloc[0]
    return str(r.device_id), pd.Timestamp(r.ts), float(r.temp_f)


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_temp_hot(db, v, start, end):
    """Only the readings at or above the warning level (to find the hot spells)."""
    df = query(db, """SELECT device_id, ts, temp_f FROM temp_readings
                      WHERE ts >= ? AND ts <= ? AND temp_f >= ?""", (start, end, TEMP_WARN_F))
    df["device_id"] = df.device_id.astype(str)
    df["ts"] = pd.to_datetime(df.ts, format=TS_FMT)
    return numeric(df, "temp_f")


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_temp_gaps(db, v, start, end):
    """Each time a device went more than TEMP_STALE_MIN minutes between two readings."""
    df = query(db, """
        SELECT device_id, prev_ts, ts FROM (
            SELECT device_id, ts,
                   LAG(ts) OVER (PARTITION BY device_id ORDER BY ts) AS prev_ts
            FROM temp_readings WHERE ts >= ? AND ts <= ?)
        WHERE prev_ts IS NOT NULL AND (julianday(ts) - julianday(prev_ts)) * 1440 > ?""",
               (start, end, TEMP_STALE_MIN))
    df["device_id"] = df.device_id.astype(str)
    for c in ("prev_ts", "ts"):
        df[c] = pd.to_datetime(df[c], format=TS_FMT)
    return df


@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_temp_last_poll(db, v):
    """The newest collector run: (when, its per-device results), or None before the first."""
    if not has_table(db, v, "temp_poll_status"):
        return None
    df = query(db, """SELECT collected_at, device_id, ok, error FROM temp_poll_status
                      WHERE collected_at = (SELECT MAX(collected_at) FROM temp_poll_status)""")
    if df.empty:
        return None
    df["device_id"] = df.device_id.astype(str)
    return pd.Timestamp(df.collected_at.iloc[0]), numeric(df, "ok")


def temps_last_poll():
    """temps.db's newest collector run, (when, per-device results), or None before the first.
    Used when there are no readings yet, to tell a collector that runs but stores nothing
    (every device failing, or every sample dropped) from one that was never set up."""
    if not TEMPS_DB.exists():
        return None
    return load_temp_last_poll(str(TEMPS_DB), db_version(TEMPS_DB))


def no_readings_text(poll):
    """Why there are no readings yet, from the newest run: a sentence for Streamlit's Markdown
    (the error text, which comes from the server, is escaped)."""
    when, results = poll
    failed = results[results.ok != 1]
    answered = len(results) - len(failed)
    if answered:
        text = (f"In the last poll ({when:%b %d, %H:%M}) PathSolutions answered for {answered:,} of "
                f"{len(results):,} devices, but none of their samples had a usable time and a "
                f"temperature of {temp_range_text()} (anything else is dropped as a sensor fault).")
    else:
        # build_db.py records a device that answered with nothing usable as failed, too
        text = (f"None of the {len(results):,} devices sent a usable reading in the last poll "
                f"({when:%b %d, %H:%M}).")
    if len(failed):
        errors = failed.error.fillna("(no detail)").value_counts()
        text += (f" Most common error: {md_escape(errors.index[0])} ({errors.iloc[0]:,} device"
                 f"{'s' if errors.iloc[0] != 1 else ''}).")
    return text


def stop_no_temps(what):
    """A Temperatures page without readings: why (the last poll's errors) if the collector has
    run, else how to set it up. Finishes the sidebar and stops."""
    poll = temps_last_poll()
    if poll is None:
        stop_not_set_up(what, TEMPS_SETUP)
    st.warning("No usable readings yet. " + no_readings_text(poll))
    when, results = poll
    failed = results[results.ok != 1]
    if len(failed):
        devices = load_temp_devices(str(TEMPS_DB), db_version(TEMPS_DB))
        failed = failed.merge(devices, on="device_id", how="left")
        # A table shows the error text as plain text, whatever it contains
        show_table(pd.DataFrame({"Device": failed["label"].fillna(failed.device_id),
                                 "Group": failed.device_group,
                                 "Error": failed.error.fillna("(no detail)")}), hide_index=True)
    with st.sidebar:
        sidebar_footer()
    st.stop()


def temps_ready():
    """(db, version, (first reading, newest reading)) of temps.db, or None until it has one."""
    if not TEMPS_DB.exists():
        return None
    db, v = str(TEMPS_DB), db_version(TEMPS_DB)
    if not (has_table(db, v, "temp_readings") and has_table(db, v, "temp_devices")):
        return None
    bounds = load_temp_bounds(db, v)
    return (db, v, bounds) if bounds else None


def temp_now(db, v):
    """Every device with its newest reading and its state now: 'bad' (critical), 'warn',
    'off' (not reporting: nothing for TEMP_STALE_MIN minutes before the newest reading of
    any device, so a stopped collector shows as old data rather than every device failing)
    or 'good'. Sorted problems first, then hottest first."""
    every = load_temp_devices(db, v)
    devices = listed_temp_devices(every)
    latest = load_temp_latest(db, v)
    # Readings of a device that isn't in temp_devices at all are still shown; removed ones aren't
    latest = latest[~latest.device_id.isin(set(every.device_id) - set(devices.device_id))]
    d = devices.merge(latest, on="device_id", how="outer")
    d["name"] = d["name"].fillna(d.device_id)
    d["label"] = d["label"].fillna(d.device_id)
    d["device_group"] = d.device_group.fillna("(no group)")
    newest = d.ts.max()
    off = d.ts.isna() | d.temp_f.isna() | (newest - d.ts > pd.Timedelta(minutes=TEMP_STALE_MIN))
    d["state"] = np.select([off, d.temp_f >= TEMP_BAD_F, d.temp_f >= TEMP_WARN_F],
                           ["off", "bad", "warn"], "good")
    d["order"] = d.state.map(TEMP_ORDER)
    return d.sort_values(["order", "temp_f", "label"], ascending=[True, False, True]).reset_index(drop=True)


def fmt_temp_f(f, digits=1):
    """'84.3°F' (or the Celsius equivalent) from a Fahrenheit reading; '-' for none."""
    return "-" if pd.isna(f) else f"{f_to_unit(f):.{digits}f}{TEMP_UNIT}"


def fmt_level(f, unit=True):
    """A level set in Fahrenheit (warning, critical) in the chosen unit, with one decimal
    unless it is a whole number: 85°F is '29.4°C', not a rounded-off '29°C'; 95°F is '35°C'."""
    u = round(float(f_to_unit(f)), 1)
    return (f"{u:.0f}" if u == int(u) else f"{u:.1f}") + (TEMP_UNIT if unit else "")


# build_db.py keeps only readings in this range (its TEMP_MIN_F / TEMP_MAX_F); the probes send
# 0 and other nonsense when a reading fails
TEMP_LOAD_MIN_F, TEMP_LOAD_MAX_F = 40, 140


def temp_range_text():
    """'40-140°F' (or '4.4-60°C'): the readings that are kept."""
    return f"{fmt_level(TEMP_LOAD_MIN_F, unit=False)}-{fmt_level(TEMP_LOAD_MAX_F)}"


def temp_tile(row, high=None):
    """A device's tile: its reading now, coloured by state. A device that isn't reporting is
    greyed and shows when it last did."""
    if row.state == "off":
        sub = (f"no reading since {row.ts:%a %H:%M}" if pd.notna(row.ts) else "never reported")
    else:
        sub = TEMP_STATES[row.state] if row.state != "good" else ""
        if high is not None and pd.notna(high):
            sub = (sub + " · " if sub else "") + f"24h high {fmt_temp_f(high)}"
    sub = f"{row.device_group} · {sub}" if sub else row.device_group
    return tile(row.label, fmt_temp_f(row.temp_f), sub, row.state)


def add_temp_limits(fig, label=True):
    """Dashed lines at the warning and critical levels."""
    for f, color, name in ((TEMP_WARN_F, "#F59E0B", "Warning"), (TEMP_BAD_F, "#EF4444", "Critical")):
        extra = (dict(annotation_text=f"{name} {fmt_level(f)}", annotation_position="top left",
                      annotation_font_color=color) if label else {})
        fig.add_hline(y=f_to_unit(f), line_dash="dash", line_color=color, line_width=1.5, **extra)
    return fig


def temp_scale(zmin, zmax):
    """A heatmap colour scale: blue when cool, pale yellow at the warning level, amber up to
    critical and red beyond. zmin < warning < critical < zmax (see temp_heatmap)."""
    def pos(f):
        return (f_to_unit(f) - zmin) / (zmax - zmin)
    w = min(max(pos(TEMP_WARN_F), 0.01), 0.97)
    b = min(max(pos(TEMP_BAD_F), w + 0.01), 0.99)
    return [[0, "#3B82F6"], [w * 0.6, "#5EEAD4"], [w, "#FDE68A"], [b, "#F59E0B"], [1, "#B91C1C"]]


def temp_lines_fig(d, ts_col, val_col, title, top=TEMP_TOP_LINES, height=400, describe=True):
    """The hottest `top` devices as lines, plus each group's average (dotted), with the warning
    and critical levels. d has device_id, label, device_group, the time and Fahrenheit columns.
    describe: add what is drawn to the title, e.g. "(the 8 hottest and each group's average)"."""
    d = d.dropna(subset=[val_col])
    if d.empty:
        return None
    count = d.device_id.nunique()
    n = min(top, count)
    hottest = d.groupby("device_id")[val_col].max().nlargest(n).index
    lines = d[d.device_id.isin(hottest)].assign(Series=lambda x: x.label.map(plain))
    # A group's average only for a group of two or more (one device's average is its own line)
    sizes = d.groupby("device_group").device_id.nunique()
    multi = sizes.index[sizes >= 2]
    groups = (d[d.device_group.isin(multi)].assign(t=lambda x: x[ts_col].dt.floor(f"{TEMP_SAMPLE_MIN}min"))
              .groupby(["device_group", "t"], as_index=False)[val_col].mean()
              .rename(columns={"t": ts_col}))
    groups["Series"] = "Average, " + groups.device_group.map(plain)
    if describe:
        parts = ([f"the {n} hottest"] if n < count else []) + (
            ["each group's average"] if len(multi) > 1
            else [f"the {plain(multi[0])} average"] if len(multi) else [])
        title += f" ({' and '.join(parts)})" if parts else ""
    both = pd.concat([lines, groups], ignore_index=True)
    both["value"] = f_to_unit(both[val_col])
    # SVG, not WebGL (see ups_lines_fig): WebGL charts come out blank where it isn't available
    fig = px.line(both.sort_values(ts_col), x=ts_col, y="value", color="Series",
                  color_discrete_sequence=PALETTE, labels={"Series": "", "value": TEMP_UNIT},
                  render_mode="svg")
    fig.update_traces(line_width=2)
    for name in groups.Series.unique():
        fig.update_traces(line=dict(dash="dot", width=3), selector=dict(name=name))
    fig.update_yaxes(ticksuffix=TEMP_UNIT)
    return add_temp_limits(style(fig, title, height=height, unified=True))


def temp_heatmap(hourly, by_day, title):
    """Device by hour (or by day): the average temperature, coloured against the levels."""
    if hourly.empty:
        return None
    h = hourly.assign(period=hourly.hour.dt.floor("D") if by_day else hourly.hour,
                      total=hourly.avg_f * hourly.n)
    g = h.groupby(["label", "period"]).agg(total=("total", "sum"), n=("n", "sum"))
    g["v"] = f_to_unit(g.total / g.n.replace(0, np.nan))
    wide = g.v.unstack("period")
    wide.index = wide.index.map(plain)
    zmin = min(np.nanmin(wide.to_numpy()), f_to_unit(TEMP_WARN_F - 15))
    zmax = max(np.nanmax(wide.to_numpy()), f_to_unit(TEMP_BAD_F + 5))
    fig = px.imshow(wide, aspect="auto", zmin=zmin, zmax=zmax,
                    color_continuous_scale=temp_scale(zmin, zmax),
                    labels=dict(x="", y="", color=TEMP_UNIT))
    fig.update_layout(coloraxis_colorbar=dict(title=None, thickness=12, ticksuffix=TEMP_UNIT))
    return style(fig, title, height=max(300, 18 * len(wide) + 120))


def temp_device_table(hourly, devices, lo, hi):
    """One row per device over the window: lowest, average and highest, time at or above the
    levels, readings and coverage (readings received / expected every TEMP_SAMPLE_MIN)."""
    expected = max((hi - lo).total_seconds() / 60 / TEMP_SAMPLE_MIN, 1)
    g = hourly.assign(total=hourly.avg_f * hourly.n).groupby("device_id").agg(
        lo=("min_f", "min"), hi=("max_f", "max"), total=("total", "sum"), n=("n", "sum"),
        n_warn=("n_warn", "sum"), n_bad=("n_bad", "sum"), last=("last_ts", "max"))
    g["avg"] = g.total / g.n.replace(0, np.nan)
    t = devices.set_index("device_id")[["label", "device_group"]].join(g, how="outer").reset_index()
    t["label"] = t["label"].fillna(t.device_id)
    out = pd.DataFrame({
        "Device": t["label"], "Group": t.device_group.fillna("(no group)"),
        f"Lowest {TEMP_UNIT}": f_to_unit(t.lo).round(1),
        f"Average {TEMP_UNIT}": f_to_unit(t.avg).round(1),
        f"Highest {TEMP_UNIT}": f_to_unit(t.hi).round(1),
        "Minutes at warning+": t.n_warn.fillna(0) * TEMP_SAMPLE_MIN,
        "Minutes at critical": t.n_bad.fillna(0) * TEMP_SAMPLE_MIN,
        "Readings": t.n.fillna(0).astype(int),
        "Coverage %": (100 * t.n.fillna(0) / expected).clip(upper=100).round(1),
        "Last reading": t["last"], "device_id": t.device_id})
    return out


def temp_spells(hot, devices):
    """Continuous spells at or above the warning level, from the readings at or above it. A
    spell ends when the device is below the level (or silent) for more than
    TEMP_SPELL_GAP_MIN minutes."""
    cols = ["Device", "Group", "Start", "End", "Minutes", f"Peak {TEMP_UNIT}", "Peak at", "Level"]
    if hot.empty:
        return pd.DataFrame(columns=cols)
    h = hot.sort_values(["device_id", "ts"]).reset_index(drop=True)
    gap = h.groupby("device_id").ts.diff()
    h["spell"] = (gap.isna() | (gap > pd.Timedelta(minutes=TEMP_SPELL_GAP_MIN))).cumsum()
    peak = h.loc[h.groupby("spell").temp_f.idxmax()].set_index("spell")
    g = h.groupby("spell").agg(device_id=("device_id", "first"), Start=("ts", "min"), End=("ts", "max"))
    names = devices.set_index("device_id")
    out = pd.DataFrame({
        "Device": g.device_id.map(names["label"]).fillna(g.device_id),
        "Group": g.device_id.map(names["device_group"]).fillna("(no group)"),
        "Start": g.Start, "End": g.End,
        "Minutes": ((g.End - g.Start).dt.total_seconds() / 60 + TEMP_SAMPLE_MIN).round(0),
        f"Peak {TEMP_UNIT}": f_to_unit(peak.temp_f).round(1), "Peak at": peak.ts,
        "Level": np.where(peak.temp_f >= TEMP_BAD_F, "Critical", "Warning")})
    return out.sort_values("Start", ascending=False).reset_index(drop=True)


def temp_gap_table(gaps, table, hourly, lo, hi):
    """Per device: gaps of more than TEMP_STALE_MIN minutes without a reading, the longest,
    the time missing in all, and the device's last reading if it went quiet before the end.
    The time from the start of the period to a device's first reading, and from its last
    reading to the end, count as gaps too; a device with no readings is missing the whole
    period."""
    stale = pd.Timedelta(minutes=TEMP_STALE_MIN)
    t = table.set_index("device_id")
    first = hourly.groupby("device_id").first_ts.min().reindex(t.index)
    last = t["Last reading"]
    edges = pd.concat([pd.DataFrame({"device_id": t.index, "prev_ts": lo, "ts": first.to_numpy()}),
                       pd.DataFrame({"device_id": t.index, "prev_ts": last.to_numpy(), "ts": hi})])
    edges = edges.dropna()
    edges = edges[edges.ts - edges.prev_ts > stale]
    silent = pd.DataFrame({"device_id": t.index[last.isna()], "prev_ts": lo, "ts": hi})
    every = pd.concat([gaps[["device_id", "prev_ts", "ts"]], edges, silent], ignore_index=True)
    g = every.assign(h=(every.ts - every.prev_ts).dt.total_seconds() / 3600).groupby("device_id").h.agg(
        ["count", "max", "sum"])
    quiet = last.isna() | (hi - last > stale)
    since = last.where(quiet).astype(object)
    since[last.isna()] = "no readings in this period"
    out = pd.DataFrame({"Device": t.Device, "Group": t.Group,
                        "Gaps": g["count"].reindex(t.index).fillna(0).astype(int),
                        "Longest gap (h)": g["max"].reindex(t.index).round(1),
                        "Missing (h)": g["sum"].reindex(t.index).fillna(0).round(1),
                        "Quiet at the end since": since})
    out = out[(out.Gaps > 0) | quiet]
    return out.sort_values(["Missing (h)", "Device"], ascending=[False, True]).reset_index(drop=True)


def temp_filters(devices):
    """The sidebar's Group and Device choices. Returns the device_ids to show and a caption."""
    groups = sorted(devices.device_group.unique())
    picked_groups = (st.multiselect("Group", groups, placeholder="All groups", key="temps_groups")
                     if len(groups) > 1 else [])
    labels = devices.set_index("device_id")["label"]
    picked = st.multiselect("Device", sorted(labels.index, key=lambda i: labels[i].lower()),
                            format_func=lambda i: labels.get(i, i), placeholder="All devices",
                            key="temps_devices")
    keep = devices
    if picked_groups:
        keep = keep[keep.device_group.isin(picked_groups)]
    if picked:
        keep = keep[keep.device_id.isin(picked)]
    text = ((f"  |  Groups: {md_escape(', '.join(picked_groups))}" if picked_groups else "")
            + (f"  |  {len(picked):,} devices picked" if picked else ""))
    return set(keep.device_id), text, bool(picked)


def render_temps():
    """?page=temps: every device's temperature now, trends, a heatmap and a per-device table."""
    top_bar("Temperatures", [("← Home", HOME)], ("\U0001F4C4 Temperatures report", TEMPS_REPORT))
    ready = temps_ready()
    if ready is None:
        stop_no_temps("Temperature monitoring")
    db, v, (first, newest) = ready
    devices = load_temp_devices(db, v)
    with st.sidebar:
        st.header("Filters")
        win_lo, win_hi, display_range = pick_time_range("temps", first.date(), newest.date(), newest)
        # Devices removed from the lists before this time range don't appear in it (the
        # Now tiles and counts only show the devices in the current lists; see temp_now)
        devices = listed_temp_devices(devices, win_lo)
        ids, filter_text, picked = temp_filters(devices)
        sidebar_footer()
    now = temp_now(db, v)
    now = now[now.device_id.isin(ids)]
    if now.empty:
        st.warning("No device matches these filters.")
        return
    start, end = win_lo.strftime(TS_FMT), win_hi.strftime(TS_FMT)
    st.caption(display_range + f"  |  Newest reading {newest:%b %d, %H:%M}  |  Warning "
               f"{fmt_level(TEMP_WARN_F)}, critical {fmt_level(TEMP_BAD_F)}" + filter_text)
    stale_warning(newest, "temperature")

    # Now ----------------------------------------------------------------------------- #
    live = now[now.state != "off"]
    hottest = live.loc[live.temp_f.idxmax()] if len(live) else None
    n_warn, n_bad = int((now.state == "warn").sum()), int((now.state == "bad").sum())
    metric_row([
        ("Reporting", f"{len(live):,} of {len(now):,}", "",
         f"Devices with a reading in the {TEMP_STALE_MIN} minutes before the newest one."),
        ("Hottest now", fmt_temp_f(hottest.temp_f) if hottest is not None else "-",
         f"at {hottest.label}" if hottest is not None else "", None),
        ("Average now", fmt_temp_f(live.temp_f.mean()) if len(live) else "-", "of devices reporting", None),
        ("Warning / critical", f"{n_warn:,} / {n_bad:,}", "",
         f"Warning from {fmt_level(TEMP_WARN_F)}, critical from {fmt_level(TEMP_BAD_F)}."),
        ("Not reporting", f"{int((now.state == 'off').sum()):,}", "",
         f"No reading for {TEMP_STALE_MIN}+ minutes.")])
    st.markdown(f"<style>{TILE_CSS}{PAGE_TILE_CSS}</style>", unsafe_allow_html=True)
    st.markdown('<div class="page-tiles"><div class="wall-grid">'
                + "".join(temp_tile(r) for r in now.itertuples()) + "</div></div>",
                unsafe_allow_html=True)

    # Trend and heatmap ------------------------------------------------------------- #
    hourly = load_temp_hourly(db, v, start, end)
    hourly = hourly[hourly.device_id.isin(ids)].merge(
        devices[["device_id", "label", "device_group"]], on="device_id", how="left")
    hourly["label"] = hourly["label"].fillna(hourly.device_id)
    hourly["device_group"] = hourly.device_group.fillna("(no group)")
    if hourly.empty:
        st.info("No readings in this time range.")
    else:
        top = len(ids) if picked else TEMP_TOP_LINES
        if series_grain(win_lo, win_hi) == "raw":
            raw = load_temp_raw(db, v, start, end)
            raw = raw[raw.device_id.isin(ids)].merge(
                devices[["device_id", "label", "device_group"]], on="device_id", how="left")
            raw["label"] = raw["label"].fillna(raw.device_id)
            raw["device_group"] = raw.device_group.fillna("(no group)")
            fig = temp_lines_fig(raw, "ts", "temp_f", "Temperature", top, describe=not picked)
        else:
            fig = temp_lines_fig(hourly, "hour", "avg_f", "Temperature, hourly average", top,
                                 describe=not picked)
        if fig is not None:
            show(fig)
        by_day = (win_hi - win_lo) > pd.Timedelta(days=3)
        fig = temp_heatmap(hourly, by_day, "Average temperature per " + ("day" if by_day else "hour"))
        if fig is not None:
            show(fig)

    # Per device ---------------------------------------------------------------------- #
    st.subheader("Devices")
    table = temp_device_table(hourly, devices[devices.device_id.isin(ids)], max(win_lo, first), win_hi)
    state = now.set_index("device_id")
    table.insert(2, "State", table.device_id.map(state.state).map(TEMP_STATES))
    table.insert(3, f"Now {TEMP_UNIT}", f_to_unit(table.device_id.map(state.temp_f)).round(1))
    table["Last reading"] = table.device_id.map(state.ts)
    table = table.assign(order=table.device_id.map(state.order)).sort_values(
        ["order", f"Now {TEMP_UNIT}"], ascending=[True, False]).drop(columns=["order", "device_id"])
    show_table(for_screen(table), hide_index=True)
    st.download_button("Download CSV", csv_safe(table), "temperatures_devices.csv", "text/csv",
                       key="temps_csv")
    st.caption(f"Lowest, average, highest and minutes at the levels are for the time range "
               f"(readings every ~{TEMP_SAMPLE_MIN} minutes). Coverage is the share of expected "
               "readings that arrived.")

    poll = load_temp_last_poll(db, v)
    if poll is not None:
        when, results = poll
        results = results[results.device_id.isin(ids)]
        failed = results[results.ok != 1].merge(devices, on="device_id", how="left")
        st.caption(f"Last poll {when:%b %d, %H:%M}: {int((results.ok == 1).sum()):,} devices sent "
                   f"readings, {len(failed):,} did not.")
        if len(failed):
            with st.expander(f"Devices that failed the last poll ({len(failed):,})"):
                # A table shows the error text as plain text, whatever it contains
                show_table(pd.DataFrame({"Device": failed["label"].fillna(failed.device_id),
                                           "Group": failed.device_group,
                                           "Error": failed.error.fillna("(no detail)")}),
                             hide_index=True)


# Temperatures report ------------------------------------------------------------ #
def temps_report_data(db, v, devices, lo, hi):
    """Everything the Temperatures report needs for one window, or None without readings."""
    start, end = lo.strftime(TS_FMT), hi.strftime(TS_FMT)
    devices = listed_temp_devices(devices, lo)     # not those removed before the period
    hourly = load_temp_hourly(db, v, start, end)
    if hourly.empty:
        return None
    hourly = hourly.merge(devices[["device_id", "label", "device_group"]], on="device_id", how="left")
    hourly["label"] = hourly["label"].fillna(hourly.device_id)
    hourly["device_group"] = hourly.device_group.fillna("(no group)")
    # Coverage counts from the first reading ever stored when the period starts before it (as
    # on the Temperatures page), so a month the data began in isn't shown as mostly missing
    bounds = load_temp_bounds(db, v)
    lo = max(lo, bounds[0]) if bounds else lo
    table = temp_device_table(hourly, devices, lo, hi)
    return {"lo": lo, "hi": hi, "hourly": hourly, "table": table,
            "peak": load_temp_peak(db, v, start, end),
            "spells": temp_spells(load_temp_hot(db, v, start, end), devices),
            "gaps": temp_gap_table(load_temp_gaps(db, v, start, end), table, hourly, lo, hi)}


def temps_kpis(r, devices):
    h, t, spells = r["hourly"], r["table"], r["spells"]
    expected = max((r["hi"] - r["lo"]).total_seconds() / 60 / TEMP_SAMPLE_MIN, 1)
    avg = weighted_avg(h.avg_f, h.n)
    reporting = int((t.Readings > 0).sum())
    n_warn = int((t["Minutes at warning+"] > 0).sum())
    n_bad = int((t["Minutes at critical"] > 0).sum())
    warn_h = h.n_warn.sum() * TEMP_SAMPLE_MIN / 60
    coverage = min(100.0, 100 * h.n.sum() / (expected * max(len(t), 1)))
    out = [kpi("Devices reporting", reporting, f"{reporting:,}", f"of {len(t):,} devices"),
           kpi("Average temperature", f_to_unit(avg), fmt_temp_f(avg), "all devices", diff=TEMP_UNIT)]
    if r["peak"]:
        dev, when, f = r["peak"]
        name = devices.set_index("device_id")["label"].get(dev, dev)
        out.append(kpi("Peak temperature", f_to_unit(f), fmt_temp_f(f), f"{name}, {when:%a %b %d %H:%M}",
                       diff=TEMP_UNIT))
    out += [kpi("Devices that hit warning", n_warn, f"{n_warn:,}", f"{fmt_level(TEMP_WARN_F)} or more"),
            kpi("Devices that hit critical", n_bad, f"{n_bad:,}", f"{fmt_level(TEMP_BAD_F)} or more"),
            kpi("Time at warning or above", warn_h, f"{warn_h:,.1f} h", "device-hours, all devices"),
            kpi("Hot spells", len(spells), f"{len(spells):,}",
                f"{int((spells.Level == 'Critical').sum()):,} reached critical" if len(spells) else "",
                help=f"Continuous spells at or above {fmt_level(TEMP_WARN_F)}. A spell ends after "
                     f"{TEMP_SPELL_GAP_MIN - 1} minutes below it."),
            kpi("Data coverage", coverage, f"{coverage:,.1f}%", "readings received / expected",
                points=True, help=f"Every device is expected to report every {TEMP_SAMPLE_MIN} minutes.")]
    return out


def temps_per_period(h, grain):
    """One row per day (or week): average, lowest, highest, readings, time at warning+."""
    d = h.assign(period=bucket_start(h.hour, grain), total=h.avg_f * h.n)
    g = d.groupby("period").agg(total=("total", "sum"), n=("n", "sum"), lo=("min_f", "min"),
                                hi=("max_f", "max"), n_warn=("n_warn", "sum"),
                                devices=("device_id", "nunique"))
    out = pd.DataFrame({f"Average {TEMP_UNIT}": f_to_unit(g.total / g.n.replace(0, np.nan)).round(1),
                        f"Lowest {TEMP_UNIT}": f_to_unit(g.lo).round(1),
                        f"Highest {TEMP_UNIT}": f_to_unit(g.hi).round(1),
                        "Devices": g.devices, "Readings": g.n.astype(int),
                        "Minutes at warning+": g.n_warn * TEMP_SAMPLE_MIN})
    return out.rename_axis("Date" if grain != "Week" else "Week of").reset_index()


def fig_temps_over_time(h, grain):
    """Average and highest temperature of all devices, per hour, day or week."""
    d = h.assign(period=bucket_start(h.hour, grain), total=h.avg_f * h.n)
    g = d.groupby("period").agg(total=("total", "sum"), n=("n", "sum"), Highest=("max_f", "max"))
    g["Average"] = g.total / g.n.replace(0, np.nan)
    long = f_to_unit(g[["Average", "Highest"]]).reset_index().melt("period", var_name="Metric",
                                                                   value_name="v")
    fig = px.line(long, x="period", y="v", color="Metric", color_discrete_sequence=[BLUE, "#EF4444"],
                  markers=len(g) <= 45, labels={"v": TEMP_UNIT, "Metric": ""})
    fig.update_yaxes(ticksuffix=TEMP_UNIT)
    fig = style(fit_one_period(fig, long.period, grain),
                f"Average and highest temperature, all devices, per {grain.lower()}", unified=True)
    return add_temp_limits(fig)


def build_temps_report(kind, title, db, v, devices, lo, hi, compare):
    r = temps_report_data(db, v, devices, lo, hi)
    if r is None:
        return None
    grain = report_grain(kind, lo, hi)
    table_grain = "Day" if grain == "Hour" else grain
    kpis = temps_kpis(r, devices)
    compared_with = None
    if compare:
        before = temps_report_data(db, v, devices, compare[0], compare[1])
        if before is not None:
            add_changes(kpis, temps_kpis(before, devices))
            compared_with = compare[2]
    sections = [("Summary", [("kpis", kpis), *change_note(compared_with, kind, compare)])]

    h, t, spells, gaps = r["hourly"], r["table"], r["spells"], r["gaps"]
    hi_col = f"Highest {TEMP_UNIT}"
    hottest = t.dropna(subset=[hi_col])
    row = [("fig", hbar(hottest, "Device", hi_col, f"Hottest devices (highest reading, {TEMP_UNIT})",
                        color="#EF4444", fmt=".1f"))] if len(hottest) else []
    hot_time = t[t["Minutes at warning+"] > 0]
    if len(hot_time):
        row.append(("fig", hbar(hot_time, "Device", "Minutes at warning+",
                                "Most time at warning or above (minutes)", color="#F59E0B")))
    sections.append(("Temperature over time", [("fig", fig_temps_over_time(h, grain)),
                                               *([("row", row)] if row else [])]))

    by_group = h.assign(total=h.avg_f * h.n).groupby("device_group").agg(
        Devices=("device_id", "nunique"), total=("total", "sum"), n=("n", "sum"),
        hi=("max_f", "max"), n_warn=("n_warn", "sum"))
    by_group = pd.DataFrame({
        "Devices": by_group.Devices,
        f"Average {TEMP_UNIT}": f_to_unit(by_group.total / by_group.n.replace(0, np.nan)).round(1),
        hi_col: f_to_unit(by_group.hi).round(1),
        "Minutes at warning+": by_group.n_warn * TEMP_SAMPLE_MIN}).rename_axis("Group").reset_index()
    shown = t.drop(columns=["device_id"]).sort_values([hi_col, "Device"], ascending=[False, True])
    sections.append(("Devices", [("table", by_group), ("table", shown),
                                 ("note", "Coverage is the share of the readings expected every "
                                          f"{TEMP_SAMPLE_MIN} minutes that arrived.")]))

    if len(spells):
        listed = spells.sort_values(["Minutes", f"Peak {TEMP_UNIT}"], ascending=False).head(30)
        sections.append(("Hot spells", [("table", listed), ("note", (
            f"Continuous spells at or above {fmt_level(TEMP_WARN_F)}, longest first"
            + (f": the {len(listed)} longest of {len(spells):,}; the Excel file has them all."
               if len(spells) > len(listed) else ".")
            + f" A spell ends after {TEMP_SPELL_GAP_MIN - 1} minutes below the level or without "
              "readings."))]))
    else:
        sections.append(("Hot spells", [("note", "No device reached the warning level "
                                                 f"({fmt_level(TEMP_WARN_F)}) in this period.")]))

    sections.append(("Data gaps", [("table", gaps.head(30)) if len(gaps) else
                                   ("note", f"Every device reported without a gap of more than "
                                            f"{TEMP_STALE_MIN} minutes."),
                                   *([("note", "Gaps are stretches of more than "
                                               f"{TEMP_STALE_MIN} minutes without a reading, also "
                                               "before a device's first reading and after its last "
                                               "one in the period. 'Quiet at the end since': the "
                                               "device's last reading, when it stopped before the "
                                               "end of the period.")]
                                     if len(gaps) else [])]))
    per = temps_per_period(h, table_grain)
    sections.append(("Per day" if table_grain == "Day" else "Per week", [("table", per)]))
    sections.append(("Notes", [("note", n) for n in (
        f"Warning from {fmt_level(TEMP_WARN_F)}, critical from {fmt_level(TEMP_BAD_F)}. Time "
        f"at a level counts each reading at or above it as {TEMP_SAMPLE_MIN} minutes.",
        f"Readings outside {temp_range_text()} are dropped when they are loaded, as sensor faults.")]))

    per_device_day = h.assign(Date=h.hour.dt.floor("D"), total=h.avg_f * h.n).groupby(
        ["Date", "label", "device_group"]).agg(total=("total", "sum"), n=("n", "sum"),
                                               lo=("min_f", "min"), hi=("max_f", "max")).reset_index()
    per_device_day = pd.DataFrame({
        "Date": per_device_day.Date, "Device": per_device_day["label"], "Group": per_device_day.device_group,
        f"Lowest {TEMP_UNIT}": f_to_unit(per_device_day.lo).round(1),
        f"Average {TEMP_UNIT}": f_to_unit(per_device_day.total / per_device_day.n).round(1),
        hi_col: f_to_unit(per_device_day.hi).round(1), "Readings": per_device_day.n.astype(int)})
    sheets = {"Per day" if table_grain == "Day" else "Per week": per, "Groups": by_group,
              "Devices": shown, "Per device per day": per_device_day, "Hot spells": spells,
              "Data gaps": gaps}
    if table_grain == "Week":
        sheets["Per day"] = temps_per_period(h, "Day")
    return {"name": "Temperatures report", "slug": "temps", "kind": kind, "title": title,
            "source": "Temperature sensors", "sections": sections, "sheets": sheets,
            "kpis": kpis, "compared_with": compared_with,
            "generated": pd.Timestamp.now().floor("s"),
            "covers": f"{lo:%b %d, %Y %H:%M} to {hi:%b %d, %Y %H:%M}"}


def render_temps_report():
    """?page=temps-report: temperatures, hot spells and data gaps for a period."""
    top_bar("Temperatures report", [("← Back to Temperatures", TEMPS), ("← Home", HOME)])
    ready = temps_ready()
    if ready is None:
        stop_no_temps("Temperature monitoring")
    db, v, (first, newest) = ready
    with st.sidebar:
        st.header("Report")
        kind, period = report_choice("temps", first.date(), newest.date())
        sidebar_footer()
    lo, hi, title, compare = report_window(kind, period, first.date(), newest)
    if kind == REPORT_FULL:
        lo = first
    with st.spinner("Building the report..."):
        rep = build_temps_report(kind, title, db, v, load_temp_devices(db, v), lo, hi, compare)
    if rep is None:
        st.subheader(title)
        st.warning("No temperatures were recorded in this period.")
        return
    show_report(rep, ("temps", kind, str(period), v),
                "Every table in the report, plus every device per day, every hot spell and gap.")


# Temperatures wall --------------------------------------------------------------- #
@st.fragment(run_every=WALL_REFRESH_S)
def render_temps_wall():
    now = pd.Timestamp.now()

    def head(fresh_html=""):
        return ('<div class="wall-head"><div class="wall-title">Temperatures now</div>' + fresh_html
                + f'<div class="wall-clock">{now:%a %d %b  %H:%M}</div></div>')

    ready = temps_ready()
    if ready is None:
        st.markdown(head(), unsafe_allow_html=True)
        poll = temps_last_poll()
        if poll is None:
            st.warning(f"There is no temperature data yet. On the dashboard PC run  {TEMPS_SETUP}  "
                       "once, then let Timer.py run.")
        else:
            st.warning("No usable temperature readings yet. " + no_readings_text(poll))
        return
    db, v, (_, newest) = ready
    devices = temp_now(db, v)
    counts = devices.state.value_counts()
    summary = " · ".join(f"{counts[s]:,} {TEMP_STATES[s].lower()}" for s in ("bad", "warn", "off")
                              if counts.get(s, 0))
    if now - newest > pd.Timedelta(minutes=WALL_STALE_MIN):
        fresh_html = (f'<div class="wall-fresh stale">Temperature data is from {newest:%a %H:%M} - '
                      "check that Timer.py is running</div>")
    else:
        fresh_html = (f'<div class="wall-fresh">Updated {newest:%H:%M}'
                      + escape(f"  ·  {summary}" if summary else "  ·  all OK") + "</div>")
    st.markdown(head(fresh_html), unsafe_allow_html=True)

    # The window ends at the newest reading, not the clock, so the cached result stays valid
    # until new data arrives
    lo = newest - pd.Timedelta(hours=24)
    raw = load_temp_raw(db, v, lo.strftime(TS_FMT), newest.strftime(TS_FMT))
    high = raw.groupby("device_id").temp_f.max()
    st.markdown('<div class="temps-wall"><div class="wall-grid">'
                + "".join(temp_tile(r, high.get(r.device_id)) for r in devices.itertuples())
                + "</div></div>", unsafe_allow_html=True)

    raw = raw.merge(devices[["device_id", "label", "device_group"]], on="device_id", how="left")
    raw["label"] = raw["label"].fillna(raw.device_id)
    raw["device_group"] = raw.device_group.fillna("(no group)")
    hottest = high.nlargest(WALL_TEMPS_TOP).index
    d = raw[raw.device_id.isin(hottest)].assign(Series=lambda x: x.label.map(plain))
    if d.empty:
        st.info("No readings in the last 24 hours.")
        return
    d["value"] = f_to_unit(d.temp_f)
    # Color lines by current alert severity so critical probes stay red and normal ones stay cool
    state_by_series = {plain(r.label): r.state for r in devices.itertuples()}
    bad_colors = ["#EF4444", "#DC2626", "#B91C1C"]
    warn_colors = ["#F59E0B", "#D97706", "#EA580C"]
    ok_colors = [BLUE, TEAL, PURPLE, "#0EA5E9", "#10B981", "#64748B"]
    color_map, bi, wi, oi = {}, 0, 0, 0
    ordered_series = [plain(devices.loc[devices.device_id == did, "label"].iloc[0])
                      if (devices.device_id == did).any() else plain(did)
                      for did in hottest]
    for s_name in ordered_series:
        st_name = state_by_series.get(s_name, "good")
        if st_name == "bad":
            color_map[s_name] = bad_colors[bi % len(bad_colors)]; bi += 1
        elif st_name == "warn":
            color_map[s_name] = warn_colors[wi % len(warn_colors)]; wi += 1
        else:
            color_map[s_name] = ok_colors[oi % len(ok_colors)]; oi += 1
    fig = px.line(d.sort_values("ts"), x="ts", y="value", color="Series",
                  category_orders={"Series": ordered_series},
                  color_discrete_map=color_map, labels={"Series": ""}, render_mode="svg")
    fig.update_traces(line_width=3)
    fig.update_yaxes(ticksuffix=TEMP_UNIT)
    add_temp_limits(fig, label=False)
    wall_show(fig, f"Hottest {len(hottest)} devices, last 24 hours", legend=True,
              height=WALL_TEMPS_CHART_H)


# --------------------------------------------------------------------------- #
# Home page (no ?page=): a card per data source with its headline numbers and buttons
# --------------------------------------------------------------------------- #
@st.cache_data(max_entries=CACHE_MAX, show_spinner=False)
def load_wifi_now(db, v):
    """(newest poll, clients connected at it), or None before the first poll."""
    df = query(db, "SELECT snapshot_ts AS ts, clients AS n FROM snapshots "
                   "ORDER BY snapshot_ts DESC LIMIT 1")
    if df.empty or pd.isna(df.iloc[0]["ts"]) or not df.iloc[0]["ts"]:
        return None
    row = df.iloc[0]
    return pd.Timestamp(row["ts"]), int(row["n"])


def home_stale(newest):
    """A short orange line on a card whose data has stopped arriving."""
    if pd.Timestamp.now() - newest > pd.Timedelta(minutes=WALL_STALE_MIN):
        st.caption(f":orange[No new data since {newest:%a %b %d, %H:%M}. Check that Timer.py is running.]")


def home_not_set_up(setup):
    st.info("Not set up yet")
    st.caption(f"On the dashboard PC run  `{setup}`  once, then let Timer.py run.")


def home_buttons(name, page, report, ok):
    # Full-width stacked buttons fit cleanly inside a 1/3-width card without clipping labels
    nav_button("Open dashboard", page, key=f"home_{page}", disabled=not ok, stretch=True,
               help=f"The {name} dashboard")
    nav_button("\U0001F4C4 Report", report, key=f"home_{report}", disabled=not ok, stretch=True,
               help=f"The {name} report: full history, a month or a week, as PDF or Excel")


def home_wifi():
    st.subheader("\U0001F4F6 Wi-Fi")
    st.caption("Aruba Master and Aruba Central clients, utilization and health.")
    now = {}
    for name, v in wifi_versions().items():
        try:
            got = load_wifi_now(str(SOURCE_DBS[name]), v)
        except Exception as e:             # a database that build_db.py hasn't finished making
            print(f"Home page: {name} database not readable: {e}", file=sys.stderr)
            got = None
        if got:
            now[name] = got
    if not now:
        home_not_set_up("python C_LOGS_v1.py --setup")
        st.caption("Aruba Central: `python C_LOGS_central.py`. Then click Refresh data.")
    else:
        if len(now) > 1:
            for name, (_, n) in now.items():
                st.metric(f"{short(name)} clients now", f"{n:,}",
                          help="At the newest poll. A device on both systems counts on each.")
        else:
            st.metric("Clients connected now", f"{next(iter(now.values()))[1]:,}",
                      help="At the newest poll.")
        newest = max(ts for ts, _ in now.values())
        st.metric("Newest poll", f"{newest:%b %d, %H:%M}")
        home_stale(newest)
    home_buttons("Wi-Fi", WIFI, WIFI_REPORT, bool(now))


def home_ups():
    st.subheader("\U0001F50B UPS")
    st.caption("Tripp Lite UPS from LibreNMS: status, availability, temperature and humidity.")
    ready = ups_ready()
    if ready is None:
        home_not_set_up(UPS_SETUP)
    else:
        db, v, (_, newest) = ready
        status, latest = load_ups(db, v)
        up = int((status.is_up == 1).sum())
        down = status[status.is_up == 0]
        st.metric("UPS up", f"{up:,} of {len(status):,}",
                  help="At the newest poll.")
        if len(down):
            down_names = ", ".join(md_escape(n) for n in sorted(down["name"].astype(str))[:4])
            st.caption(":red[Down:] " + down_names
                       + (f" +{len(down) - 4} more" if len(down) > 4 else ""))
        warmest = []
        for _, dev in status[status.is_up != 0].iterrows():
            mine = latest[(latest.device_id == dev.device_id) & (latest.sensor_class == "temperature")]
            main = main_sensor(mine)
            if main is not None and pd.notna(main.value):
                warmest.append((main.value, str(dev["name"])))
        if warmest:
            value, name = max(warmest)
            st.metric("Warmest now", f"{sensor_text('temperature', value)}{TEMP_UNIT}",
                      help="Room probe where the UPS has one, else its own sensor.")
            st.caption(f"at {md_escape(name)}")
        else:
            st.metric("Warmest now", "-")
        home_stale(newest)
    home_buttons("UPS", UPS, UPS_REPORT, ready is not None)


def home_temps():
    st.subheader("\U0001F321️ Temperatures")
    st.caption("The temperature sensors, against the warning and critical levels.")
    ready = temps_ready()
    poll = temps_last_poll() if ready is None else None
    if ready is None and poll is None:
        home_not_set_up(TEMPS_SETUP)
    elif ready is None:
        st.info("No usable readings yet")
        st.caption(no_readings_text(poll))
    else:
        db, v, (_, newest) = ready
        now = temp_now(db, v)
        live = now[now.state != "off"]
        if len(live):
            top = live.loc[live.temp_f.idxmax()]
            st.metric("Hottest now", fmt_temp_f(top.temp_f))
            st.caption(f"at {md_escape(top.label)}")
        else:
            st.metric("Hottest now", "-")
        n_warn, n_bad = int((now.state == "warn").sum()), int((now.state == "bad").sum())
        st.metric("Warning / critical", f"{n_warn:,} / {n_bad:,}",
                  help=f"Warning from {fmt_level(TEMP_WARN_F)}, critical from "
                       f"{fmt_level(TEMP_BAD_F)}.")
        st.metric("Not reporting", f"{int((now.state == 'off').sum()):,} of {len(now):,}",
                  help=f"No reading for {TEMP_STALE_MIN}+ minutes.")
        home_stale(newest)
    home_buttons("Temperatures", TEMPS, TEMPS_REPORT, ready is not None)


def wall_key_set():
    try:
        return bool(str(st.secrets["wall"]["key"]))
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# Copilot Assistant (?page=assistant): Microsoft Copilot Studio (Direct Line)
# --------------------------------------------------------------------------- #
COPILOT_MODULE_PATH = Path(__file__).resolve().with_name("copilot_client.py")


@st.cache_resource
def _load_copilot_module():
    """Load copilot_client.py once per server process so CopilotError and DirectLineClient
    keep identical class identities across Streamlit reruns."""
    if "copilot_client" in sys.modules:
        return sys.modules["copilot_client"]
    spec = importlib.util.spec_from_file_location("copilot_client", COPILOT_MODULE_PATH)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["copilot_client"] = mod
    spec.loader.exec_module(mod)
    return mod


def copilot_config():
    """Read [copilot] settings from .streamlit/secrets.toml (with env var fallbacks)."""
    cfg = {}
    try:
        cfg = dict(st.secrets["copilot"])
    except Exception:
        cfg = {}
    secret = str(cfg.get("direct_line_secret") or os.environ.get("COPILOT_DIRECT_LINE_SECRET") or "").strip()
    token_ep = str(cfg.get("token_endpoint") or os.environ.get("COPILOT_TOKEN_ENDPOINT") or "").strip()
    base_url = str(cfg.get("base_url") or os.environ.get("COPILOT_DIRECT_LINE_URL") or "").strip()
    ca_bundle = cfg.get("ca_bundle") or os.environ.get("COPILOT_CA_BUNDLE") or None
    poll_timeout_s = float(cfg.get("poll_timeout_s") or 45)
    include_ctx = cfg.get("include_context_in_text", True) is not False
    return {
        "configured": bool(secret or token_ep),
        "direct_line_secret": secret,
        "token_endpoint": token_ep,
        "base_url": base_url,
        "ca_bundle": ca_bundle,
        "poll_timeout_s": poll_timeout_s,
        "include_context_in_text": include_ctx,
    }


def _reset_copilot_session():
    cli = st.session_state.pop("copilot_client", None)
    if cli is not None:
        try:
            cli.close()
        except Exception:
            pass
    st.session_state["copilot_messages"] = []
    st.session_state.pop("copilot_pending_prompt", None)


def _copilot_transcript_md(messages):
    lines = ["# Copilot Assistant Transcript",
             f"_Exported {datetime.now():%Y-%m-%d %H:%M}_", ""]
    for msg in messages:
        who = "User" if msg["role"] == "user" else "Copilot"
        lines.append(f"### {who}")
        lines.append(msg["content"])
        lines.append("")
    return "\n".join(lines)


def render_assistant():
    """Dedicated Microsoft Copilot Studio chat page (excluded from Wall views)."""
    top_bar("Copilot Assistant", [("← Home", HOME)])
    mod = _load_copilot_module() if COPILOT_MODULE_PATH.exists() else None
    if mod is None:
        st.error(f"Copilot client module not found at `{COPILOT_MODULE_PATH.name}`.")
        with st.sidebar:
            sidebar_footer()
        return

    cfg = copilot_config()
    window_choices = {"Last 24 hours": 1, "Last 7 days": 7, "Last 30 days": 30}

    with st.sidebar:
        st.header("Copilot context")
        scopes = st.multiselect(
            "Data sources to share",
            ["Wi-Fi", "UPS", "Temperatures"],
            default=["Wi-Fi", "UPS", "Temperatures"],
            key="copilot_scopes",
            help="Only PII-free aggregate counts and infrastructure health are included.",
        )
        win_label = st.selectbox(
            "Time window",
            list(window_choices),
            index=0,
            key="copilot_window",
        )
        if st.button("New conversation", key="copilot_new_chat", **_BTN_STRETCH):
            _reset_copilot_session()
            st.rerun()
        sidebar_footer()

    window_days = window_choices[win_label]
    st.caption(
        "\U0001F512 **PII protection active:** MAC addresses, usernames, client/host names, and "
        "emails are never queried and are automatically scrubbed before anything is sent to "
        "Microsoft Copilot Studio."
    )

    # Build fresh PII-free context from whichever databases exist
    ctx = mod.build_sanitized_context(
        master_db=DB,
        central_db=CENTRAL_DB,
        ups_db=UPS_DB,
        temps_db=TEMPS_DB,
        scopes=scopes or ("Wi-Fi", "UPS", "Temperatures"),
        window_days=window_days,
        temp_warn_f=TEMP_WARN_F,
        temp_bad_f=TEMP_BAD_F,
        temp_stale_min=TEMP_STALE_MIN,
    )

    with st.expander("\U0001F512 Inspect PII-sanitized data shared with Copilot"):
        st.caption("Exact JSON snapshot passed to Copilot Studio (zero MACs, usernames, client/host names, or emails):")
        st.json(ctx)

    if not cfg["configured"]:
        st.info("Microsoft Copilot Studio (Direct Line) is not configured yet.")
        st.markdown(
            "Add a `[copilot]` section to `.streamlit/secrets.toml` with **either** your Direct Line "
            "secret (*Copilot Studio → Settings → Security → Web channel security*) **or** your "
            "Token Endpoint (*Channels → Mobile app → Token Endpoint*), then reload this page:"
        )
        st.code(
            '[copilot]\n'
            'direct_line_secret = "your-direct-line-secret"\n'
            '# Or use a Copilot Studio token endpoint instead of a secret:\n'
            '# token_endpoint = "https://<env>.environment.api.powerplatform.com/.../directline/token?api-version=2022-03-01-preview"\n'
            '# Optional regional Direct Line URL (default: global):\n'
            '# base_url = "https://directline.botframework.com/v3/directline"\n'
            '# ca_bundle = "proxy_ca.pem"\n',
            language="toml",
        )
        return

    messages = st.session_state.setdefault("copilot_messages", [])

    # Starter prompts when the chat is empty
    if not messages:
        st.markdown("##### Quick questions")
        starters = [
            ("Executive health summary",
             "Give me an executive health summary covering Wi-Fi, UPS, and server room temperatures."),
            ("Current alerts & offline devices",
             "List all current alerts, offline APs, down UPS units, and warning/critical or offline temperature probes."),
            ("Wi-Fi utilization & busiest sites",
             "Summarize current Wi-Fi usage, busiest APs, wireless client health by site, and radio channel utilization."),
            ("Hot rooms & temp trends",
             "Which server rooms or closets are running hottest right now or hit warning/critical levels in this window?"),
        ]
        for row_start in (0, 2):
            c1, c2 = st.columns(2)
            for col, (label, prompt_text) in zip((c1, c2), starters[row_start:row_start + 2]):
                with col:
                    if st.button(label, key=f"starter_{row_start}_{label}", **_BTN_STRETCH):
                        st.session_state["copilot_pending_prompt"] = prompt_text
                        st.rerun()

    # Render conversation history
    for msg in messages:
        with st.chat_message(msg["role"]):
            if msg.get("is_error"):
                st.error(msg["content"])
            else:
                st.markdown(msg["content"])
            if msg.get("redacted"):
                st.caption(
                    "\U0001F512 Automatically redacted before sending: "
                    + ", ".join(msg["redacted"])
                )

    if messages:
        st.download_button(
            "Download transcript (.md)",
            _copilot_transcript_md(messages),
            file_name=f"copilot_transcript_{datetime.now():%Y-%m-%d_%H-%M}.md",
            mime="text/markdown",
            key="copilot_download_md",
        )

    typed_prompt = st.chat_input(
        "Ask Copilot about Wi-Fi, UPS, or temperature metrics (no PII is sent)..."
    )
    pending = st.session_state.pop("copilot_pending_prompt", None)
    prompt = typed_prompt or pending

    if prompt:
        clean_user_text, redacted_user = mod.sanitize_text(prompt)
        messages.append({
            "role": "user",
            "content": clean_user_text,
            "redacted": redacted_user,
        })
        with st.chat_message("user"):
            st.markdown(clean_user_text)
            if redacted_user:
                st.caption(
                    "\U0001F512 Automatically redacted before sending: "
                    + ", ".join(redacted_user)
                )

        # Reuse one DirectLineClient per authenticated browser session
        client = st.session_state.get("copilot_client")
        if client is None:
            try:
                client = mod.DirectLineClient(
                    direct_line_secret=cfg["direct_line_secret"],
                    token_endpoint=cfg["token_endpoint"],
                    base_url=cfg["base_url"] or mod.DEFAULT_DIRECT_LINE_URL,
                    ca_bundle=cfg["ca_bundle"],
                    poll_timeout_s=cfg["poll_timeout_s"],
                )
                st.session_state["copilot_client"] = client
            except mod.CopilotError as e:
                messages.append({"role": "assistant", "content": str(e), "is_error": True})
                with st.chat_message("assistant"):
                    st.error(str(e))
                st.rerun()

        with st.chat_message("assistant"):
            with st.spinner("Asking Microsoft Copilot Studio..."):
                try:
                    reply, redacted_all = client.ask(
                        prompt,
                        sanitized_context=ctx,
                        include_context_in_text=cfg["include_context_in_text"],
                    )
                except mod.CopilotError as e:
                    messages.append({"role": "assistant", "content": str(e), "is_error": True})
                    st.error(str(e))
                    st.rerun()
            st.markdown(reply)
            messages.append({"role": "assistant", "content": reply})
        st.rerun()


def render_home():
    """The home page: one card per data source, Copilot Assistant, and wall display addresses."""
    with st.sidebar:
        sidebar_footer()
    st.title("Network monitoring", anchor=False)
    st.caption("Open a data source for its dashboard, or its report for a month, a week or the full "
               "history as a PDF or Excel file.")
    for col, card in zip(st.columns(3), (home_wifi, home_ups, home_temps)):
        with col, st.container(border=True):
            try:
                card()
            except Exception as e:
                # One unreadable database mustn't take the other cards down. Details go to the
                # dashboard's command window only, like other errors.
                print(f"Home page card failed: {type(e).__name__}: {e}", file=sys.stderr)
                st.error("This card could not be loaded. The dashboard's command window has the details.")

    with st.container(border=True):
        c1, c2 = st.columns([3.2, 1.8], vertical_alignment="center")
        with c1:
            st.subheader("\U0001F916 Copilot Assistant")
            cfg = copilot_config()
            status_note = ("Connected via Microsoft Copilot Studio (Direct Line)."
                           if cfg["configured"]
                           else "Not configured yet — open for setup instructions.")
            st.caption(
                "Ask questions and generate summaries across Wi-Fi, UPS, and temperature metrics. "
                "MAC addresses, usernames, client/host names, and emails are stripped before sending. "
                + status_note
            )
        with c2:
            nav_button("Open Assistant", ASSISTANT, key="home_assistant", stretch=True,
                       help="Chat with Microsoft Copilot Studio using PII-free network metrics.")

    with st.expander("Wall displays"):
        st.markdown("Open one of these addresses (after this dashboard's own address) in a full-screen "
                    "browser. They have no controls and update themselves every minute.\n\n"
                    "| Address | Shows |\n|---|---|\n"
                    "| `?view=wall` | Wi-Fi now |\n"
                    "| `?view=temps` | Temperatures now, in Fahrenheit |\n"
                    "| `?view=temps&unit=C` | Temperatures now, in Celsius |")
        if wall_key_set():
            st.caption("Add `&key=` and the [wall] key from .streamlit/secrets.toml to open one without "
                       "signing in. The key opens only these wall views.")
        else:
            st.caption("They ask for the normal sign-in. A [wall] key in .streamlit/secrets.toml lets "
                       "them open without one (see the top of dashboard.py).")


# --------------------------------------------------------------------------- #
# Show the page the address asks for
# --------------------------------------------------------------------------- #
if VIEW == "wall":
    st.markdown(WALL_CSS, unsafe_allow_html=True)
    render_wall()
elif VIEW == "temps":
    st.markdown(WALL_CSS + f"<style>{TEMPS_WALL_CSS}</style>", unsafe_allow_html=True)
    render_temps_wall()
else:
    {HOME: render_home, WIFI: render_wifi, WIFI_REPORT: render_wifi_report,
     UPS: render_ups, UPS_REPORT: render_ups_report,
     TEMPS: render_temps, TEMPS_REPORT: render_temps_report,
     ASSISTANT: render_assistant}[PAGE]()
