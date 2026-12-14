#!/usr/bin/env python3
"""
Build a SQLite database (built into Python - no server, no extra install) from
the JSON API dumps stored as .txt files in ./data

Ingesting needs only the standard library.
Pandas is only needed for the load_*() helpers used for graphing.

De-duplication model: SESSIONS
------------------------------
The API is polled every ~15 min and lists every connected client, so one device
appears in many consecutive polls. Those repeats are merged into ONE row (a
"session"). If the same device (MAC) is not seen for MORE than the session gap
(default 60 minutes) and then shows up again, that is stored as a NEW row.

    08:00 08:15 08:30 ............ (gone 2h) ............ 10:45 11:00
    [------ session 1 ------]                          [-- session 2 --]

A person with several devices simply has several rows (same `name`, different `mac`).

Tables
  client_sessions       one row per device visit (see above)
  session_aps           every AP used during a session (roaming)
  session_assignments   every ROLE + ESSID assigned during a session
  snapshots             total clients for every poll (0 is kept too)
  snapshot_counts       clients per AP + ESSID for every poll
  snapshot_role_counts  clients per ROLE + ESSID for every poll
Views
  daily_devices     one row per device per day (unique devices/day, sessions merged)
  daily_users       devices and sessions per user per day
  user_role_essid   roles/ESSIDs each user's devices were assigned
  role_essid_daily  per day: devices / users / sessions on each role + ESSID

Speed: files are parsed in parallel worker processes, repeats are merged in
memory, and the DB is written in large batched transactions.

Data sources
------------
Each source has its own folder and its own database, with the same tables, so they stay
fully separate and either one can be rebuilt alone. The dashboard combines them when asked.
    --source master    ./data          -> wifi_clients.db      (Aruba Master, the default)
    --source central   ./data_central  -> central_clients.db   (Aruba Central)
    --source ups       ./data_librenms -> ups.db               (Tripp Lite UPS, from LibreNMS)
    --source temps     ./data_temps    -> temps.db             (temperature probes, PathSolutions)

The Central database also gets these tables, loaded from data_central/metrics/*.json:
  ap_stats         per AP, every poll: status, CPU, memory, clients
  radio_stats      per radio, every poll: channel utilization, TX/RX, noise, retries
  client_health    Poor / Fair / Good client counts, for the account and per site
  onboarding_scores  client onboarding score, overall and per stage
  usage_samples    account-wide TX/RX bytes
  top_clients      the clients that used the most data, every poll

The Aruba Master database also gets this table, loaded from data/ap_status/*.json:
  ap_status        every AP in the Master's AP database, every poll: Up / Down, group, model
  ap_groups        each AP's latest group, used by the dashboard as the Master's site

The UPS database (no client data) has these tables, loaded from data_librenms/ups_*.json:
  ups_status       every UPS, every poll: name, up / down, uptime, availability (SLA) %
  ups_sensors      every temperature and humidity sensor on them, every poll

The temperature database (no client data) has these tables, loaded from data_temps/temps_*.json
(written by C_LOGS_temps.py):
  temp_devices     every probe: its latest name and group (Main, Branch, ...) and when last polled
  temp_readings    every temperature sample (degrees F), once each: the 1-hour windows of
                   consecutive polls overlap, and repeats are merged by device and sample time
  temp_poll_status every device, every poll: whether PathSolutions answered, and the error if not

Usage:
    python build_db.py                          # ingest new files from ./data
    python build_db.py --source central         # ingest new files from ./data_central
    python build_db.py --source ups             # ingest new files from ./data_librenms
    python build_db.py --source temps           # ingest new files from ./data_temps
    python build_db.py --session-gap 90         # gap in minutes (default 60)
    python build_db.py --workers 8              # worker processes
    python build_db.py --reset                  # delete the DB and rebuild
    python build_db.py --report                 # role / ESSID summary (no ingest)
    python build_db.py --report --start 2025-03-01 --end 2025-03-31
"""

import argparse
import calendar
import json
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
DB_PATH = HERE / "wifi_clients.db"
CENTRAL_DATA_DIR = HERE / "data_central"    # NOT under ./data: that folder is scanned recursively
CENTRAL_DB_PATH = HERE / "central_clients.db"
UPS_DATA_DIR = HERE / "data_librenms"
UPS_DB_PATH = HERE / "ups.db"
TEMPS_DATA_DIR = HERE / "data_temps"
TEMPS_DB_PATH = HERE / "temps.db"
METRICS_SUBDIR = "metrics"
SCHEMA_VERSION = 5
OLDEST_UPGRADABLE_VERSION = 4               # 4 -> 5 only adds columns, so no rebuild is needed
DEFAULT_GAP_MINUTES = 60
UNKNOWN = "unknown"
TS_FMT = "%Y-%m-%d %H:%M:%S"

# Raw JSON key -> DB column
FIELD_MAP = {
    "AP name": "ap_name",
    "Auth": "auth",
    "Bssid": "bssid",
    "Current switch": "current_switch",
    "Essid": "essid",
    "IP": "ip",
    "MAC": "mac",
    "Name": "name",
    "Phy": "phy",
    "Profile": "profile",
    "Roaming": "roaming",
    "Role": "role",
    "Type": "type",
    "User Type": "user_type",
}

# Raw Aruba Central API key -> DB column (GET /network-monitoring/v1/clients)
CENTRAL_FIELD_MAP = {
    "authenticationType": "auth",
    "bssid": "bssid",
    "clientCategory": "category",
    "clientConnectionType": "user_type",
    "clientName": "client_name",
    "clientOperatingSystem": "type",
    "clientVendor": "vendor",
    "connectedDeviceSerial": "device_serial",
    "connectedDeviceType": "device_type",
    "connectedTo": "ap_name",
    "hostName": "host_name",
    "ipv4": "ip",
    "macAddress": "mac",
    "phyType": "phy",
    "role": "role",
    "siteId": "site_id",
    "siteName": "site_name",
    "snr": "snr",
    "userName": "name",
    "vlanId": "vlan_id",
    "wirelessBand": "band",
    "wlanName": "essid",
}

# Only Aruba Central reports these; they stay empty for Aruba Master
EXTRA_COLS = ["client_name", "host_name", "site_name", "site_id", "vendor", "category",
              "device_serial", "device_type", "band", "vlan_id", "snr"]

# Columns holding the "latest known" value for a device during a session
ATTR_COLS = ["name", "ip", "ap_name", "essid", "bssid", "current_switch", "auth",
             "phy", "profile", "roaming", "role", "type", "user_type", *EXTRA_COLS]
IP_I, AP_I, ESSID_I, ROLE_I = (ATTR_COLS.index(c) for c in ("ip", "ap_name", "essid", "role"))


def _source_spec(field_map, data_dir, db_path):
    by_col = {col: raw for raw, col in field_map.items()}
    return {"data_dir": data_dir, "db": db_path, "mac_key": by_col["mac"],
            "attr_keys": tuple(by_col.get(col) for col in ATTR_COLS)}


SOURCES = {
    "master": _source_spec(FIELD_MAP, DATA_DIR, DB_PATH),
    "central": _source_spec(CENTRAL_FIELD_MAP, CENTRAL_DATA_DIR, CENTRAL_DB_PATH),
}
RECORD_KEYS = {*FIELD_MAP, *CENTRAL_FIELD_MAP}

# Filename timestamps, e.g. 2025-03-14_13-45-00, 20250314_1345, 20250314T134500
TS_REGEX = re.compile(
    r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})[-_T ]?(\d{2})[-_:]?(\d{2})(?:[-_:]?(\d{2}))?"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS ingested_files (
    file_path   TEXT PRIMARY KEY,      -- relative to the data folder
    size        INTEGER,
    snapshot_ts TEXT,
    records     INTEGER,
    ingested_at TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_ts TEXT PRIMARY KEY,
    clients     INTEGER NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS client_sessions (
    session_id     INTEGER PRIMARY KEY,
    day            TEXT NOT NULL,          -- date the session started, YYYY-MM-DD
    mac            TEXT NOT NULL,          -- AA:BB:CC:DD:EE:FF (upper case)
    name           TEXT,                   -- user/account name (repeats across a person's devices)
    ip             TEXT,
    ap_name        TEXT,                   -- last AP seen in the session
    first_ap       TEXT,                   -- first AP seen in the session
    essid          TEXT,                   -- last ESSID seen in the session
    bssid          TEXT,
    current_switch TEXT,
    auth           TEXT,
    phy            TEXT,
    profile        TEXT,
    roaming        TEXT,
    role           TEXT,                   -- last role seen in the session
    type           TEXT,
    user_type      TEXT,
    first_seen     TEXT NOT NULL,          -- YYYY-MM-DD HH:MM:SS
    last_seen      TEXT NOT NULL,
    snapshots_seen INTEGER NOT NULL,       -- ~15 min polls it appeared in
    client_name    TEXT,                   -- this and below: Aruba Central only
    host_name      TEXT,
    site_name      TEXT,
    site_id        TEXT,
    vendor         TEXT,
    category       TEXT,
    device_serial  TEXT,
    device_type    TEXT,
    band           TEXT,
    vlan_id        TEXT,
    snr            TEXT                    -- latest signal-to-noise ratio seen in the session
);

CREATE TABLE IF NOT EXISTS session_aps (
    session_id INTEGER NOT NULL,
    ap_name    TEXT NOT NULL,
    PRIMARY KEY (session_id, ap_name)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS session_assignments (
    session_id     INTEGER NOT NULL,
    role           TEXT NOT NULL,
    essid          TEXT NOT NULL,
    first_seen     TEXT NOT NULL,
    last_seen      TEXT NOT NULL,
    snapshots_seen INTEGER NOT NULL,
    PRIMARY KEY (session_id, role, essid)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS snapshot_counts (
    snapshot_ts TEXT NOT NULL,
    ap_name     TEXT NOT NULL,
    essid       TEXT NOT NULL,
    clients     INTEGER NOT NULL,
    PRIMARY KEY (snapshot_ts, ap_name, essid)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS snapshot_role_counts (
    snapshot_ts TEXT NOT NULL,
    role        TEXT NOT NULL,
    essid       TEXT NOT NULL,
    clients     INTEGER NOT NULL,
    PRIMARY KEY (snapshot_ts, role, essid)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_sess_mac   ON client_sessions (mac, last_seen);
CREATE INDEX IF NOT EXISTS idx_sess_last  ON client_sessions (last_seen);
CREATE INDEX IF NOT EXISTS idx_sess_first ON client_sessions (first_seen);
CREATE INDEX IF NOT EXISTS idx_sess_day   ON client_sessions (day);
CREATE INDEX IF NOT EXISTS idx_sess_name  ON client_sessions (name);
CREATE INDEX IF NOT EXISTS idx_sess_ap    ON client_sessions (ap_name);
CREATE INDEX IF NOT EXISTS idx_assign_re  ON session_assignments (role, essid);

-- One row per device per day (sessions merged) - use for "unique devices per day"
CREATE VIEW IF NOT EXISTS daily_devices AS
    SELECT day, mac, MAX(name) AS name, COUNT(*) AS sessions,
           MIN(first_seen) AS first_seen, MAX(last_seen) AS last_seen,
           SUM(snapshots_seen) AS snapshots_seen
    FROM client_sessions GROUP BY day, mac;

-- Devices and sessions per user per day (people with more than one device)
CREATE VIEW IF NOT EXISTS daily_users AS
    SELECT day, name, COUNT(DISTINCT mac) AS devices, COUNT(*) AS sessions
    FROM client_sessions WHERE name IS NOT NULL GROUP BY day, name;

-- Which role/ESSID each user's devices were assigned
CREATE VIEW IF NOT EXISTS user_role_essid AS
    SELECT s.name, s.mac, s.day, s.session_id, a.role, a.essid,
           a.first_seen, a.last_seen, a.snapshots_seen
    FROM session_assignments a
    JOIN client_sessions s ON s.session_id = a.session_id;

-- Per day (the day the assignment started): devices / users / sessions per role + ESSID
CREATE VIEW IF NOT EXISTS role_essid_daily AS
    SELECT substr(a.first_seen, 1, 10)  AS day, a.role, a.essid,
           COUNT(DISTINCT s.mac)        AS devices,
           COUNT(DISTINCT s.name)       AS users,
           COUNT(DISTINCT a.session_id) AS sessions,
           SUM(a.snapshots_seen)        AS client_polls
    FROM session_assignments a
    JOIN client_sessions s ON s.session_id = a.session_id
    GROUP BY substr(a.first_seen, 1, 10), a.role, a.essid;
"""

_attr_cols_sql = ", ".join(ATTR_COLS)
_attr_marks = ", ".join("?" * len(ATTR_COLS))

# Sessions are held in memory with their full state, so a plain REPLACE is enough
UPSERT_SESSION = f"""
INSERT OR REPLACE INTO client_sessions
    (session_id, day, mac, {_attr_cols_sql}, first_ap, first_seen, last_seen, snapshots_seen)
VALUES (?, ?, ?, {_attr_marks}, ?, ?, ?, ?)
"""

UPSERT_ASSIGNMENT = """
INSERT INTO session_assignments
    (session_id, role, essid, first_seen, last_seen, snapshots_seen)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT (session_id, role, essid) DO UPDATE SET
    first_seen = MIN(excluded.first_seen, session_assignments.first_seen),
    last_seen  = MAX(excluded.last_seen,  session_assignments.last_seen),
    snapshots_seen = session_assignments.snapshots_seen + excluded.snapshots_seen
"""

SELECT_SESSION_COLS = (f"session_id, day, mac, {_attr_cols_sql}, first_ap, "
                       "first_seen, last_seen, snapshots_seen")


# --------------------------------------------------------------------------- #
# Parsing & sanitizing (runs inside worker processes)
# --------------------------------------------------------------------------- #
def parse_json_records(text: str) -> list[dict]:
    """
    Pull dict records out of a text blob. Handles a normal JSON list, a wrapper
    object holding a list, or bare comma-separated objects like {...}, {...},
    """
    text = text.strip().lstrip("\ufeff")
    if not text:
        return []
    try:
        return _extract_dicts(json.loads(text))
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    records, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n,[]":
            i += 1
        if i >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            i += 1
            continue
        records.extend(_extract_dicts(obj))
        i = end
    return records


def _extract_dicts(obj) -> list[dict]:
    if isinstance(obj, list):
        return [r for item in obj for r in _extract_dicts(item)]
    if isinstance(obj, dict):
        if any(k in obj for k in RECORD_KEYS):
            return [obj]
        return [r for v in obj.values() if isinstance(v, (list, dict))
                for r in _extract_dicts(v)]
    return []


def clean_str(v):
    """Trim whitespace; empty strings / 'null' / 'none' / 'n/a' become NULL."""
    if v is None:
        return None
    s = str(v).strip()
    return None if s.lower() in ("", "null", "none", "n/a") else s


def clean_mac(v):
    """Normalise to AA:BB:CC:DD:EE:FF. Returns None if it isn't a valid MAC."""
    if v is None:
        return None
    s = re.sub(r"[^0-9A-Fa-f]", "", str(v)).upper()
    return ":".join(s[i:i + 2] for i in range(0, 12, 2)) if len(s) == 12 else None


def process_file(path_str: str, source: str = "master"):
    """
    Worker: read one file and return
        (records, skipped_invalid, ap_counts, role_counts, warning, error)
    records = list of tuples: (mac, *values in ATTR_COLS order), one per unique MAC.
    """
    spec = SOURCES[source]
    mac_key, attr_keys = spec["mac_key"], spec["attr_keys"]
    is_central = source == "central"
    try:
        text = Path(path_str).read_text(encoding="utf-8", errors="replace")
        raw = parse_json_records(text)
    except Exception as e:  # unreadable file -> reported by the main process
        return None, 0, None, None, None, f"{type(e).__name__}: {e}"

    by_mac, skipped = {}, 0
    for r in raw:
        # Only connected clients count, even if the collector's filter is widened to include
        # failed ones (which would otherwise show up as connected devices)
        if is_central and r.get("status") not in (None, "Connected"):
            continue
        mac = clean_mac(r.get(mac_key))
        if mac is None:
            skipped += 1
            continue
        vals = [clean_str(r.get(k)) for k in attr_keys]
        if is_central and vals[IP_I] is None:
            vals[IP_I] = clean_str(r.get("ipv6"))
        if vals[IP_I] and vals[IP_I].startswith("0.0.0.0"):
            vals[IP_I] = None
        by_mac[mac] = (mac, *vals)          # duplicate MAC inside one poll: last wins
    records = list(by_mac.values())

    ap_counts, role_counts = {}, {}
    for rec in records:
        v = rec[1:]
        essid = v[ESSID_I] or UNKNOWN
        k1 = (v[AP_I] or UNKNOWN, essid)
        k2 = (v[ROLE_I] or UNKNOWN, essid)
        ap_counts[k1] = ap_counts.get(k1, 0) + 1
        role_counts[k2] = role_counts.get(k2, 0) + 1

    warning = None
    if not records and text.strip() not in ("", "[]", "{}"):
        warning = "no valid records found"
    return records, skipped, ap_counts, role_counts, warning, None


def file_timestamp(path: Path, mtime: float) -> datetime:
    """Collection time: from the filename, else the file's modified time."""
    m = TS_REGEX.search(path.stem)
    if m:
        y, mo, d, h, mi, s = m.groups()
        try:
            return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0))
        except ValueError:
            pass
    return datetime.fromtimestamp(mtime).replace(microsecond=0)


def to_epoch(dt: datetime) -> int:
    """Seconds for a naive timestamp, treated as UTC (immune to DST jumps)."""
    return calendar.timegm(dt.timetuple())


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #
SQLITE_TIMEOUT_S = 30


def _open_sqlite(db_path: Path, cache_kb: int = 65536) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT_S)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_TIMEOUT_S * 1000}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"PRAGMA cache_size = -{cache_kb}")
    return conn


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT_S)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_TIMEOUT_S * 1000}")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    has_tables = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingested_files'"
    ).fetchone()
    if has_tables and version < OLDEST_UPGRADABLE_VERSION:
        conn.close()
        sys.exit(f"{db_path} was created by an older version of this script.\n"
                 f"Run again with --reset to rebuild it from the data folder "
                 f"(needed once, to switch to the session-based tables).")

    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -131072")     # ~128 MB page cache
    if has_tables:                                  # existing rows are untouched
        have = {row[1] for row in conn.execute("PRAGMA table_info(client_sessions)")}
        for col in EXTRA_COLS:
            if col not in have:
                conn.execute(f"ALTER TABLE client_sessions ADD COLUMN {col} TEXT")
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return conn


class Session:
    """A device's current visit, kept in memory while it can still be extended."""
    __slots__ = ("id", "day", "mac", "first_seen", "last_seen", "first_ap",
                 "n", "attrs", "last_epoch")

    def __init__(self, sid, ts, epoch, mac, vals):
        self.id, self.mac = sid, mac
        self.day = ts[:10]
        self.first_seen = self.last_seen = ts
        self.first_ap = vals[AP_I]
        self.n = 1
        self.attrs = list(vals)
        self.last_epoch = epoch


class State:
    def __init__(self, next_id: int, gap_seconds: int):
        self.next_id = next_id
        self.gap = gap_seconds
        self.open = {}      # mac -> latest Session (may still be extended)
        self.dirty = {}     # session_id -> Session changed since last flush
        self.aps = set()    # (session_id, ap_name) added since last flush
        self.asg = {}       # (session_id, role, essid) -> [first, last, polls] delta


def load_open_sessions(conn, state: State, since: datetime) -> None:
    """Load sessions from the DB that could still be extended by new data."""
    rows = conn.execute(
        f"SELECT {SELECT_SESSION_COLS} FROM client_sessions "
        f"WHERE last_seen >= ? ORDER BY last_seen", (since.strftime(TS_FMT),))
    n_attr = len(ATTR_COLS)
    for r in rows:
        sid, day, mac = r[0], r[1], r[2]
        attrs = list(r[3:3 + n_attr])
        first_ap, first_seen, last_seen, polls = r[3 + n_attr:]
        s = Session(sid, first_seen, 0, mac, attrs)
        s.day, s.first_ap, s.n = day, first_ap, polls
        s.last_seen = last_seen
        s.last_epoch = to_epoch(datetime.strptime(last_seen, TS_FMT))
        state.open[mac] = s          # ORDER BY last_seen -> newest wins per MAC


def merge_snapshot(ts: str, epoch: int, records: list, st: State) -> None:
    """Fold one poll into the in-memory sessions."""
    gap = st.gap
    for rec in records:
        mac, vals = rec[0], rec[1:]
        ap = vals[AP_I]

        s = st.open.get(mac)
        if s is None or epoch - s.last_epoch > gap:      # first time, or gone > gap: NEW session
            s = Session(st.next_id, ts, epoch, mac, vals)
            st.next_id += 1
            st.open[mac] = s
        else:                                            # same visit: merge the repeat
            s.last_seen = ts
            s.last_epoch = epoch
            s.n += 1
            if s.first_ap is None:
                s.first_ap = ap
            if None in vals:                             # keep older value where new is empty
                cur = s.attrs
                for i, v in enumerate(vals):
                    if v is not None:
                        cur[i] = v
            else:
                s.attrs = list(vals)
        st.dirty[s.id] = s

        if ap:
            st.aps.add((s.id, ap))
        akey = (s.id, vals[ROLE_I] or UNKNOWN, vals[ESSID_I] or UNKNOWN)
        a = st.asg.get(akey)
        if a is None:
            st.asg[akey] = [ts, ts, 1]
        else:
            a[1] = ts
            a[2] += 1


def flush(conn, st: State, snap_rows, ap_rows, role_rows, file_rows) -> None:
    """Write one batch in a single transaction, then evict finished sessions."""
    with conn:
        conn.executemany(UPSERT_SESSION, (
            (s.id, s.day, s.mac, *s.attrs, s.first_ap, s.first_seen, s.last_seen, s.n)
            for s in st.dirty.values()))
        conn.executemany(UPSERT_ASSIGNMENT, (
            (sid, role, essid, a[0], a[1], a[2])
            for (sid, role, essid), a in st.asg.items()))
        conn.executemany("INSERT OR IGNORE INTO session_aps VALUES (?, ?)", st.aps)
        conn.executemany("INSERT OR REPLACE INTO snapshots VALUES (?, ?)", snap_rows)
        conn.executemany("INSERT OR REPLACE INTO snapshot_counts VALUES (?, ?, ?, ?)", ap_rows)
        conn.executemany("INSERT OR REPLACE INTO snapshot_role_counts VALUES (?, ?, ?, ?)", role_rows)
        conn.executemany("INSERT OR REPLACE INTO ingested_files VALUES (?, ?, ?, ?, ?)", file_rows)
    st.dirty.clear()
    st.aps.clear()
    st.asg.clear()


def ingest(data_dir: Path, db_path: Path, workers: int, batch_files: int,
           gap_minutes: int, source: str = "master") -> None:
    if not data_dir.is_dir():
        sys.exit(f"Data folder not found: {data_dir.resolve()}")

    t0 = time.time()
    conn = connect(db_path)
    done = {row[0] for row in conn.execute("SELECT file_path FROM ingested_files")}

    # Fast scan: skip already-ingested filenames before calling stat() to avoid tens of
    # thousands of unnecessary NTFS stat() syscalls on routine 15-minute polls.
    jobs, total = [], 0
    root_str = str(data_dir)
    for dirpath, _, filenames in os.walk(root_str):
        rel_dir = os.path.relpath(dirpath, root_str)
        prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
        for name in filenames:
            if not name.endswith(".txt"):
                continue
            total += 1
            rel = prefix + name
            if rel in done:
                continue
            full_path = os.path.join(dirpath, name)
            p = Path(full_path)
            st_ = os.stat(full_path)
            jobs.append((file_timestamp(p, st_.st_mtime), rel, full_path, st_.st_size))
    jobs.sort(key=lambda j: (j[0], j[1]))       # oldest first
    print(f"Found {total:,} .txt files: {len(jobs):,} new, {total - len(jobs):,} already ingested")
    if not jobs:
        conn.close()
        return

    # Sessions can only be extended forward in time, so new data must not be
    # older than what is already in the DB. If an overlapping run finished late (within
    # the session gap, e.g., same-minute -SS collision), skip and record it with a warning
    # so future polls keep running; genuinely old backfill files still prompt for --reset.
    newest = conn.execute("SELECT MAX(snapshot_ts) FROM snapshots").fetchone()[0]
    if newest and jobs[0][0].strftime(TS_FMT) < newest:
        newest_dt = datetime.strptime(newest, TS_FMT)
        cutoff = newest_dt - timedelta(minutes=gap_minutes)
        backfill = [j for j in jobs if j[0] < cutoff]
        if backfill:
            conn.close()
            sys.exit(f"{len(backfill)} new file(s) are OLDER than the newest data already in the DB "
                     f"({newest}).\nSessions are built in time order, so run with --reset "
                     f"to rebuild the DB from the whole data folder.")
        late_overlap = [j for j in jobs if j[0].strftime(TS_FMT) < newest]
        now_skip = datetime.now().strftime(TS_FMT)
        with conn:
            conn.executemany(
                "INSERT OR IGNORE INTO ingested_files VALUES (?, ?, ?, ?, ?)",
                [(rel, size, ts.strftime(TS_FMT), 0, now_skip) for ts, rel, _, size in late_overlap],
            )
        for ts, rel, _, _ in late_overlap:
            print(f"Warning: skipping late overlapping file {rel} ({ts.strftime(TS_FMT)} < {newest})")
        jobs = [j for j in jobs if j[0].strftime(TS_FMT) >= newest]
        if not jobs:
            conn.close()
            return

    gap = gap_minutes * 60
    next_id = (conn.execute("SELECT MAX(session_id) FROM client_sessions").fetchone()[0] or 0) + 1
    start_id = next_id
    state = State(next_id, gap)
    load_open_sessions(conn, state, jobs[0][0] - timedelta(seconds=gap))

    # Avoid spawning a multi-process pool on routine incremental runs with only 1 new file
    effective_workers = min(max(1, workers), len(jobs))
    pool = ProcessPoolExecutor(max_workers=effective_workers) if effective_workers > 1 else None
    print(f"Session gap: {gap_minutes} min | {effective_workers} worker process"
          f"{'es' if effective_workers > 1 else ''}")
    parse_file = partial(process_file, source=source)

    total_records = bad_macs = files_ok = 0
    try:
        for start in range(0, len(jobs), batch_files):
            chunk = jobs[start:start + batch_files]
            paths = [j[2] for j in chunk]
            if pool:
                cs = max(1, min(32, len(paths) // (effective_workers * 4)))
                results = pool.map(parse_file, paths, chunksize=cs)     # ordered
            else:
                results = map(parse_file, paths)

            snap_rows, ap_rows, role_rows, file_rows = [], [], [], []
            now = datetime.now().strftime(TS_FMT)
            last_epoch = None

            for (ts, rel, _, size), res in zip(chunk, results):
                records, skipped, ap_counts, role_counts, warning, error = res
                if error:
                    print(f"  ! {rel}: {error}")
                    continue
                if warning:
                    print(f"  ! {rel}: {warning}")
                ts_str = ts.strftime(TS_FMT)
                last_epoch = to_epoch(ts)
                merge_snapshot(ts_str, last_epoch, records, state)
                snap_rows.append((ts_str, len(records)))
                ap_rows += [(ts_str, ap, es, n) for (ap, es), n in ap_counts.items()]
                role_rows += [(ts_str, ro, es, n) for (ro, es), n in role_counts.items()]
                file_rows.append((rel, size, ts_str, len(records), now))
                total_records += len(records)
                bad_macs += skipped
                files_ok += 1

            flush(conn, state, snap_rows, ap_rows, role_rows, file_rows)

            # Sessions idle for longer than the gap can never be extended: free memory
            if last_epoch is not None:
                state.open = {m: s for m, s in state.open.items()
                              if last_epoch - s.last_epoch <= gap}

            n_done = min(start + batch_files, len(jobs))
            rate = n_done / max(time.time() - t0, 1e-9)
            print(f"  {n_done:,}/{len(jobs):,} files  ({rate:,.0f} files/s)")
    finally:
        if pool:
            pool.shutdown()

    new_sessions = state.next_id - start_id
    print(f"\nIngested {files_ok:,} files / {total_records:,} sightings in {time.time() - t0:,.1f}s: "
          f"{new_sessions:,} new sessions, "
          f"{total_records - new_sessions:,} repeat sightings merged into existing sessions"
          + (f", {bad_macs:,} records skipped for invalid MAC" if bad_macs else ""))

    n_sess = conn.execute("SELECT COUNT(*) FROM client_sessions").fetchone()[0]
    n_snap = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    if len(jobs) > 10:
        n_dev = conn.execute("SELECT COUNT(DISTINCT mac) FROM client_sessions").fetchone()[0]
        print(f"DB now has {n_sess:,} sessions, {n_dev:,} unique devices, {n_snap:,} snapshots")
    else:
        print(f"DB now has {n_sess:,} sessions, {n_snap:,} snapshots")
    conn.close()


# --------------------------------------------------------------------------- #
# Aruba Central metrics: utilization, client health, data usage
# --------------------------------------------------------------------------- #
ALL_SITES = "(all sites)"       # client_health.site_name for account-wide rows

METRICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingested_metric_files (
    file_path   TEXT PRIMARY KEY,
    size        INTEGER,
    snapshot_ts TEXT,
    ingested_at TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS ap_stats (
    snapshot_ts  TEXT NOT NULL,
    serial       TEXT NOT NULL,
    ap_name      TEXT,
    site_name    TEXT,
    model        TEXT,
    status       TEXT,
    clients      INTEGER,
    cpu_util     REAL,              -- percent
    memory_util  REAL,              -- percent
    PRIMARY KEY (snapshot_ts, serial)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS radio_stats (
    snapshot_ts  TEXT NOT NULL,
    serial       TEXT NOT NULL,
    radio_number INTEGER NOT NULL,
    ap_name      TEXT,
    site_name    TEXT,
    band         TEXT,
    channel      TEXT,
    bandwidth    TEXT,
    status       TEXT,
    channel_util REAL,              -- percent
    tx_util      REAL,              -- percent
    rx_util      REAL,              -- percent
    non_wifi     REAL,              -- non-Wi-Fi interference
    noise_floor  REAL,              -- dBm
    retries      REAL,
    drops        REAL,              -- percent
    channel_quality REAL,           -- percent
    clients      INTEGER,
    PRIMARY KEY (snapshot_ts, serial, radio_number)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS client_health (
    snapshot_ts TEXT NOT NULL,
    site_name   TEXT NOT NULL,      -- '(all sites)' for the whole account
    client_type TEXT NOT NULL,      -- Wireless / Wired
    health      TEXT NOT NULL,      -- Poor / Fair / Good
    clients     INTEGER NOT NULL,
    PRIMARY KEY (snapshot_ts, site_name, client_type, health)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS onboarding_scores (
    snapshot_ts TEXT NOT NULL,
    stage       TEXT NOT NULL,      -- overall / assoc / auth / dhcp / dns
    score       REAL NOT NULL,      -- percent
    PRIMARY KEY (snapshot_ts, stage)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS usage_samples (
    sample_ts TEXT PRIMARY KEY,     -- local time, like every other timestamp in this DB
    tx_bytes  INTEGER,
    rx_bytes  INTEGER
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS top_clients (
    snapshot_ts TEXT NOT NULL,
    mac         TEXT NOT NULL,
    client_name TEXT,
    site_name   TEXT,
    usage_bytes INTEGER,            -- since the previous poll
    PRIMARY KEY (snapshot_ts, mac)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_ap_stats_site ON ap_stats (site_name);
CREATE INDEX IF NOT EXISTS idx_radio_site    ON radio_stats (site_name, snapshot_ts);
CREATE INDEX IF NOT EXISTS idx_top_mac       ON top_clients (mac);
"""


def to_number(v):
    """Central sends many numbers as text, sometimes with a unit: '45', '45.5%', '-95 dBm'."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    m = re.search(r"-?\d+(?:\.\d+)?", str(v)) if v is not None else None
    return float(m.group()) if m else None


def to_percent(v):
    """A percentage, or None if missing. Central uses -1 for 'not available'."""
    n = to_number(v)
    return None if n is None or n < 0 else n


def api_time_to_local(v):
    """An API sample time (RFC 3339 text or epoch seconds/ms) as local time text, or None."""
    n = v if isinstance(v, (int, float)) else (float(v) if re.fullmatch(r"\d+(\.\d+)?", str(v)) else None)
    try:
        if n is not None:
            moment = datetime.fromtimestamp(n / 1000 if n > 1e11 else n)
        else:
            text = re.sub(r"\.\d+", "", str(v)).replace("Z", "+00:00")
            moment = datetime.fromisoformat(text)
            if moment.tzinfo is None:           # the API's times are UTC
                moment = moment.replace(tzinfo=timezone.utc)
            moment = moment.astimezone().replace(tzinfo=None)
    except (ValueError, OverflowError, OSError):
        return None
    return moment.strftime(TS_FMT)


def _health_rows(ts, site, client_types):
    """Flatten clientTypes[].health.groups[] into client_health rows."""
    for ctype in client_types or []:
        groups = (ctype.get("health") or {}).get("groups") or []
        for group in groups:
            count = to_number(group.get("value"))
            if ctype.get("name") and group.get("name") and count is not None:
                yield (ts, site, ctype["name"], str(group["name"]).title(), int(count))


def metric_rows(ts, m):
    """One metrics file -> {table: rows}. A section that failed to collect is just absent."""
    aps = m.get("aps") or []
    ap_info = {ap.get("serialNumber"): ap for ap in aps}
    rows = {table: [] for table in
            ("ap_stats", "radio_stats", "client_health", "onboarding_scores",
             "usage_samples", "top_clients")}

    for ap in aps:
        if ap.get("serialNumber"):
            rows["ap_stats"].append(
                (ts, ap["serialNumber"], clean_str(ap.get("deviceName")),
                 clean_str(ap.get("siteName")), clean_str(ap.get("model")),
                 clean_str(ap.get("status")), to_number(ap.get("clientCount")),
                 to_percent(ap.get("cpuUtilization")), to_percent(ap.get("memoryUtilization"))))

    for r in m.get("radios") or []:
        serial, radio_no = r.get("serialNumber"), to_number(r.get("radioNumber"))
        if not serial or radio_no is None:
            continue
        ap = ap_info.get(serial, {})
        rows["radio_stats"].append(
            (ts, serial, int(radio_no), clean_str(ap.get("deviceName")),
             clean_str(ap.get("siteName")), clean_str(r.get("band")), clean_str(r.get("channel")),
             clean_str(r.get("bandwidth")), clean_str(r.get("status")),
             to_percent(r.get("channelUtilization")), to_percent(r.get("txUtilization")),
             to_percent(r.get("rxUtilization")), to_percent(r.get("nonWifiInterference")),
             to_number(r.get("noiseFloor")), to_percent(r.get("retries")),
             to_percent(r.get("drops")), to_percent(r.get("channelQuality")),
             to_number(r.get("clientCount"))))

    rows["client_health"].extend(_health_rows(
        ts, ALL_SITES, (m.get("tenant_client_health") or {}).get("clientTypes")))
    for site in m.get("sites_client_health") or []:
        if site.get("siteName"):
            rows["client_health"].extend(_health_rows(ts, site["siteName"], site.get("clientTypes")))

    onboarding = m.get("onboarding") or {}
    overall = to_percent(onboarding.get("overallScore"))
    if overall is not None:
        rows["onboarding_scores"].append((ts, "overall", overall))
    for stage in onboarding.get("items") or []:
        score = to_percent(stage.get("score"))
        if stage.get("stage") and score is not None:
            rows["onboarding_scores"].append((ts, stage["stage"], score))

    usage = m.get("usage") or {}
    keys = usage.get("keys") or ["txUsage", "rxUsage"]
    if "txUsage" in keys and "rxUsage" in keys:
        tx_i, rx_i = keys.index("txUsage"), keys.index("rxUsage")
        for sample in usage.get("samples") or []:
            data, when = sample.get("data") or [], api_time_to_local(sample.get("ts"))
            if when and len(data) > max(tx_i, rx_i):
                rows["usage_samples"].append((when, to_number(data[tx_i]), to_number(data[rx_i])))

    for c in m.get("top_clients") or []:
        mac = clean_mac(c.get("macAddress"))
        if mac:
            rows["top_clients"].append((ts, mac, clean_str(c.get("clientName")),
                                        clean_str(c.get("siteName")), to_number(c.get("usage"))))
    return rows


JSON_BATCH_FILES = 500


def _scan_new_json(folder: Path, done: set, prefix: str = "") -> list[Path]:
    """Fast directory scan: filter out already-ingested filenames before sorting or creating Paths."""
    if not folder.is_dir():
        return []
    names = []
    with os.scandir(folder) as it:
        for entry in it:
            name = entry.name
            if name.endswith(".json") and name.startswith(prefix) and name not in done:
                names.append(name)
    names.sort()
    return [folder / n for n in names]


def ingest_metrics(data_dir: Path, db_path: Path) -> None:
    """Load new data_central/metrics/*.json files. These are independent per poll, so unlike
    sessions they can arrive in any order. Files that can't be read are retried next time."""
    conn = connect(db_path)
    conn.executescript(METRICS_SCHEMA)
    done = {row[0] for row in conn.execute("SELECT file_path FROM ingested_metric_files")}
    new = _scan_new_json(data_dir / METRICS_SUBDIR, done)
    print(f"Found {len(new):,} new metrics files")

    loaded, now = 0, datetime.now().strftime(TS_FMT)
    for start in range(0, len(new), JSON_BATCH_FILES):
        with conn:
            for path in new[start:start + JSON_BATCH_FILES]:
                try:
                    metrics = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                    stat = path.stat()
                    ts = file_timestamp(path, stat.st_mtime).strftime(TS_FMT)
                    rows = metric_rows(ts, metrics)
                except (ValueError, OSError, AttributeError, TypeError) as e:
                    print(f"  ! {path.name}: {type(e).__name__}: {e}")
                    continue
                for table, table_rows in rows.items():
                    if table_rows:
                        marks = ", ".join("?" * len(table_rows[0]))
                        conn.executemany(f"INSERT OR REPLACE INTO {table} VALUES ({marks})", table_rows)
                conn.execute("INSERT OR REPLACE INTO ingested_metric_files VALUES (?, ?, ?, ?)",
                             (path.name, stat.st_size, ts, now))
                loaded += 1
    n_radio = conn.execute("SELECT COUNT(*) FROM radio_stats").fetchone()[0]
    print(f"Loaded {loaded:,} metrics files. DB now has {n_radio:,} radio readings")
    conn.close()


# --------------------------------------------------------------------------- #
# Aruba Master AP status (data/ap_status/*.json, from 'show ap database')
# --------------------------------------------------------------------------- #
AP_STATUS_SUBDIR = "ap_status"
AP_STATUS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingested_ap_files (
    file_path   TEXT PRIMARY KEY,
    size        INTEGER,
    snapshot_ts TEXT,
    ingested_at TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS ap_status (
    snapshot_ts TEXT NOT NULL,
    ap_name     TEXT NOT NULL,
    is_up       INTEGER NOT NULL,   -- 1 if Status starts with 'Up'
    status      TEXT,               -- as reported, e.g. 'Up 3d:4h:12m:5s' or 'Down'
    ap_group    TEXT,
    model       TEXT,
    ip          TEXT,
    switch_ip   TEXT,               -- the controller the AP is on
    serial      TEXT,
    flags       TEXT,
    PRIMARY KEY (snapshot_ts, ap_name)
) WITHOUT ROWID;

-- Each AP's group as last reported. The dashboard uses it as the Aruba Master site of the
-- clients on that AP, the way Aruba Central reports a site per client.
CREATE TABLE IF NOT EXISTS ap_groups (
    ap_name   TEXT PRIMARY KEY,
    ap_group  TEXT NOT NULL,
    last_seen TEXT NOT NULL
) WITHOUT ROWID;
"""

UPSERT_AP_GROUP = """
INSERT INTO ap_groups (ap_name, ap_group, last_seen) VALUES (?, ?, ?)
ON CONFLICT (ap_name) DO UPDATE SET ap_group = excluded.ap_group, last_seen = excluded.last_seen
WHERE excluded.last_seen >= ap_groups.last_seen
"""


def _field(low, *names):
    """A value by column name from a pre-lowercased dict."""
    for name in names:
        value = clean_str(low.get(name))
        if value is not None:
            return value
    return None


def ap_status_rows(ts, aps):
    for ap in aps:
        if not isinstance(ap, dict):
            continue
        low = {str(k).strip().lower(): v for k, v in ap.items()}
        name = _field(low, "name", "ap name")
        status = _field(low, "status")
        if name and status:
            yield (ts, name, int(status.lower().startswith("up")), status,
                   _field(low, "group", "ap group"), _field(low, "ap type", "model"),
                   _field(low, "ip address", "ip"), _field(low, "switch ip", "controller ip"),
                   _field(low, "serial #", "serial", "serial number"), _field(low, "flags"))


def ingest_ap_status(data_dir: Path, db_path: Path) -> None:
    """Load new Master AP status files. Like the metrics, each poll stands on its own."""
    folder = data_dir / AP_STATUS_SUBDIR
    if not folder.is_dir():
        return
    conn = connect(db_path)
    conn.executescript(AP_STATUS_SCHEMA)
    with conn:      # AP status loaded before ap_groups existed
        if not conn.execute("SELECT 1 FROM ap_groups LIMIT 1").fetchone():
            conn.execute("""INSERT INTO ap_groups
                            SELECT ap_name, ap_group, MAX(snapshot_ts) FROM ap_status
                            WHERE ap_group IS NOT NULL GROUP BY ap_name""")
    done = {row[0] for row in conn.execute("SELECT file_path FROM ingested_ap_files")}
    new = _scan_new_json(folder, done)
    print(f"Found {len(new):,} new AP status files")

    loaded, now = 0, datetime.now().strftime(TS_FMT)
    for start in range(0, len(new), JSON_BATCH_FILES):
        with conn:
            for path in new[start:start + JSON_BATCH_FILES]:
                try:
                    payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                    stat = path.stat()
                    ts = file_timestamp(path, stat.st_mtime).strftime(TS_FMT)
                    aps = payload.get("aps") if isinstance(payload, dict) else payload
                    rows = list(ap_status_rows(ts, aps or []))
                except (ValueError, OSError, AttributeError, TypeError) as e:
                    print(f"  ! {path.name}: {type(e).__name__}: {e}")
                    continue
                conn.executemany(f"INSERT OR REPLACE INTO ap_status VALUES ({', '.join('?' * 10)})", rows)
                conn.executemany(UPSERT_AP_GROUP, [(r[1], r[4], ts) for r in rows if r[4]])
                conn.execute("INSERT OR REPLACE INTO ingested_ap_files VALUES (?, ?, ?, ?)",
                             (path.name, stat.st_size, ts, now))
                loaded += 1
    if loaded:
        print(f"Loaded {loaded:,} AP status files")
    conn.close()


# --------------------------------------------------------------------------- #
# Tripp Lite UPS from LibreNMS (data_librenms/ups_*.json) -> its own database, ups.db
# --------------------------------------------------------------------------- #
UPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingested_ups_files (
    file_path   TEXT PRIMARY KEY,
    size        INTEGER,
    snapshot_ts TEXT,
    ingested_at TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS ups_status (
    snapshot_ts   TEXT NOT NULL,
    device_id     INTEGER NOT NULL,   -- LibreNMS's device ID
    name          TEXT NOT NULL,      -- LibreNMS's display name
    hostname      TEXT,
    hardware      TEXT,
    location      TEXT,
    is_up         INTEGER,            -- 1 up, 0 down, NULL unknown
    status_reason TEXT,               -- why LibreNMS marks it down, e.g. 'icmp' or 'snmp'
    uptime_s      INTEGER,            -- seconds since the UPS's network card started
    avail_1d      REAL,               -- availability (SLA) %, as LibreNMS calculates it
    avail_7d      REAL,
    avail_30d     REAL,
    avail_365d    REAL,
    PRIMARY KEY (snapshot_ts, device_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS ups_sensors (
    snapshot_ts  TEXT NOT NULL,
    sensor_id    INTEGER NOT NULL,
    device_id    INTEGER NOT NULL,
    sensor_class TEXT NOT NULL,       -- temperature (degrees C) or humidity (%)
    descr        TEXT,
    sensor_group TEXT,                -- e.g. 'EnviroSense' for a probe, 'UPS' for inside the UPS
    value        REAL,
    limit_high   REAL,                -- LibreNMS's alert limits
    limit_low    REAL,
    warn_high    REAL,
    warn_low     REAL,
    PRIMARY KEY (snapshot_ts, sensor_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_ups_status_device  ON ups_status (device_id, snapshot_ts);
CREATE INDEX IF NOT EXISTS idx_ups_sensors_device ON ups_sensors (device_id, snapshot_ts);
"""
AVAILABILITY_COLS = {86400: "avail_1d", 604800: "avail_7d", 2592000: "avail_30d",
                     31536000: "avail_365d"}


def connect_ups(db_path: Path) -> sqlite3.Connection:
    conn = _open_sqlite(db_path)
    conn.executescript(UPS_SCHEMA)
    return conn


def _flag(v):
    s = str(v).strip().lower()
    return 1 if s in ("1", "true") else 0 if s in ("0", "false") else None


def _whole(v):
    n = to_number(v)
    return int(n) if n is not None else None


def ups_rows(ts, payload):
    """One UPS file -> (ups_status rows, ups_sensors rows)."""
    status, sensors = [], []
    for d in payload.get("devices") or []:
        device_id = _whole(d.get("device_id")) if isinstance(d, dict) else None
        if device_id is None:
            continue
        location = d.get("location")
        if isinstance(location, dict):
            location = location.get("location")
        avail = dict.fromkeys(AVAILABILITY_COLS.values())
        for a in d.get("availability") or []:
            col = AVAILABILITY_COLS.get(_whole(a.get("duration"))) if isinstance(a, dict) else None
            if col:
                avail[col] = to_number(a.get("availability_perc"))
        status.append((ts, device_id, clean_str(d.get("name")) or f"device {device_id}",
                       clean_str(d.get("hostname")), clean_str(d.get("hardware")),
                       clean_str(location), _flag(d.get("status")), clean_str(d.get("status_reason")),
                       _whole(d.get("uptime")), *avail.values()))
        for s in d.get("sensors") or []:
            sensor_id = _whole(s.get("sensor_id")) if isinstance(s, dict) else None
            cls = clean_str(s.get("sensor_class")) if isinstance(s, dict) else None
            if sensor_id is None or not cls:
                continue
            sensors.append((ts, sensor_id, device_id, cls.lower(), clean_str(s.get("sensor_descr")),
                            clean_str(s.get("group")), to_number(s.get("sensor_current")),
                            to_number(s.get("sensor_limit")), to_number(s.get("sensor_limit_low")),
                            to_number(s.get("sensor_limit_warn")),
                            to_number(s.get("sensor_limit_low_warn"))))
    return status, sensors


def ingest_ups(data_dir: Path, db_path: Path) -> None:
    """Load new UPS files. Each poll stands on its own, so they can arrive in any order."""
    if not data_dir.is_dir():
        sys.exit(f"Data folder not found: {data_dir.resolve()}\n"
                 "Run  python C_LOGS_librenms.py --setup  and then C_LOGS_librenms.py once.")
    conn = connect_ups(db_path)
    done = {row[0] for row in conn.execute("SELECT file_path FROM ingested_ups_files")}
    new = _scan_new_json(data_dir, done, prefix="ups_")
    print(f"Found {len(new):,} new UPS files")

    loaded, now = 0, datetime.now().strftime(TS_FMT)
    for start in range(0, len(new), JSON_BATCH_FILES):
        with conn:
            for path in new[start:start + JSON_BATCH_FILES]:
                try:
                    payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                    stat = path.stat()
                    ts = file_timestamp(path, stat.st_mtime).strftime(TS_FMT)
                    status, sensors = ups_rows(ts, payload)
                except (ValueError, OSError, AttributeError, TypeError) as e:
                    print(f"  ! {path.name}: {type(e).__name__}: {e}")
                    continue
                conn.executemany(f"INSERT OR REPLACE INTO ups_status VALUES ({', '.join('?' * 13)})",
                                 status)
                conn.executemany(f"INSERT OR REPLACE INTO ups_sensors VALUES ({', '.join('?' * 11)})",
                                 sensors)
                conn.execute("INSERT OR REPLACE INTO ingested_ups_files VALUES (?, ?, ?, ?)",
                             (path.name, stat.st_size, ts, now))
                loaded += 1
    n_ups = conn.execute("SELECT COUNT(DISTINCT device_id) FROM ups_status").fetchone()[0]
    n_read = conn.execute("SELECT COUNT(*) FROM ups_sensors").fetchone()[0]
    print(f"Loaded {loaded:,} UPS files")
    print(f"DB now has {n_ups:,} UPS devices, {n_read:,} sensor readings")
    conn.close()


# --------------------------------------------------------------------------- #
# Temperature probes from PathSolutions (data_temps/temps_*.json) -> its own database, temps.db
# --------------------------------------------------------------------------- #
TEMPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingested_temp_files (
    file_path      TEXT PRIMARY KEY,
    collected_at   TEXT,              -- when the collector's run started
    devices_ok     INTEGER,
    devices_failed INTEGER,
    loaded_at      TEXT
) WITHOUT ROWID;

-- Each probe's name and group (the device list file it is in) from the newest file
CREATE TABLE IF NOT EXISTS temp_devices (
    device_id    TEXT PRIMARY KEY,    -- PathSolutions's device ID
    name         TEXT,
    device_group TEXT,                -- e.g. 'Main' or 'Branch'
    last_seen    TEXT                 -- the newest poll it was in (answered or not)
) WITHOUT ROWID;

-- One row per sample. Consecutive polls ask for overlapping windows, so the same sample
-- arrives several times; it is kept once.
CREATE TABLE IF NOT EXISTS temp_readings (
    device_id TEXT NOT NULL,
    ts        TEXT NOT NULL,          -- the sample's time (PathSolutions's pollTime), local time
    temp_f    REAL,                   -- degrees Fahrenheit
    PRIMARY KEY (device_id, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS temp_poll_status (
    collected_at TEXT NOT NULL,
    device_id    TEXT NOT NULL,
    ok           INTEGER,             -- 1 PathSolutions answered, 0 not
    error        TEXT,                -- why not
    PRIMARY KEY (collected_at, device_id)
) WITHOUT ROWID;

DROP INDEX IF EXISTS idx_temp_readings_ts;
CREATE INDEX IF NOT EXISTS idx_temp_readings_ts_cov ON temp_readings (ts, device_id, temp_f);
"""
# The probes report 0 (and other nonsense) when a reading fails. As in the original temperature
# monitor, a sample counts only if it is a plausible room temperature in degrees F.
TEMP_MIN_F, TEMP_MAX_F = 40, 140
TEMP_OIDS = ("oid0_1", "oid1_1")      # the first probe, else the second

UPSERT_TEMP_DEVICE = """
INSERT INTO temp_devices (device_id, name, device_group, last_seen) VALUES (?, ?, ?, ?)
ON CONFLICT(device_id) DO UPDATE SET
    name = excluded.name, device_group = excluded.device_group, last_seen = excluded.last_seen
WHERE excluded.last_seen >= temp_devices.last_seen
"""


def connect_temps(db_path: Path) -> sqlite3.Connection:
    conn = _open_sqlite(db_path)
    conn.executescript(TEMPS_SCHEMA)
    return conn


def pick_temp(sample):
    """The sample's temperature, or None if neither probe reads 40-140 F."""
    for oid in TEMP_OIDS:
        v = sample.get(oid)
        if isinstance(v, (int, float)) and not isinstance(v, bool) \
                and TEMP_MIN_F <= v <= TEMP_MAX_F:
            return float(v)
    return None


HOLLOW_TEMP_POLL = "answered, but sent no usable readings"


def why_no_temp(sample):
    """Why pick_temp found no temperature: 'out of range' if a probe sent a number outside
    40-140 F, else 'not a number'."""
    for oid in TEMP_OIDS:
        v = sample.get(oid)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return "out of range"
    return "not a number"


def temps_rows(ts, payload, dropped=None):
    """One temperature file -> (temp_devices rows, temp_readings rows, temp_poll_status rows).
    dropped: a dict that counts the samples left out, by reason (each under the first problem
    found: 'no usable time', 'out of range' or 'not a number').

    PathSolutions sends pollTime as epoch seconds (a number). api_time_to_local reads a number,
    or text made only of digits, as epoch seconds (milliseconds above 1e11) and turns it into
    this PC's local time. It also accepts date-time text, read as UTC when it has no time zone
    (as Aruba Central sends it); PathSolutions has not been seen sending text, so that case is
    unverified."""
    devices, readings, status = [], [], []
    dropped = {} if dropped is None else dropped
    for d in payload.get("devices") or []:
        device_id = clean_str(d.get("device_id")) if isinstance(d, dict) else None
        if device_id is None:
            continue
        ok = d.get("ok") is True
        devices.append((device_id, clean_str(d.get("name")) or device_id,
                        clean_str(d.get("group")), ts))
        error = None if ok else clean_str(d.get("error"))
        kept = len(readings)
        for sample in d.get("data") or []:
            if not isinstance(sample, dict):
                reason = "not a number"
            elif sample.get("pollTime") is None or isinstance(sample["pollTime"], bool):
                reason = "no usable time"
            else:
                temp = pick_temp(sample)
                sample_ts = api_time_to_local(sample["pollTime"]) if temp is not None else None
                if sample_ts:
                    readings.append((device_id, sample_ts, temp))
                    continue
                reason = why_no_temp(sample) if temp is None else "no usable time"
            dropped[reason] = dropped.get(reason, 0) + 1
        if ok and len(readings) == kept:
            # It answered, but with nothing to store (an empty list, or only faulty values):
            # recorded as a failed poll, so the dashboard lists it instead of counting it as fine
            ok, error = False, HOLLOW_TEMP_POLL
        status.append((ts, device_id, int(ok), error))
    return devices, readings, status


def ingest_temps(data_dir: Path, db_path: Path) -> None:
    """Load new temperature files. They can arrive in any order: samples are keyed by their own
    time, and a device's name and group only change when a newer file says so."""
    if not data_dir.is_dir():
        sys.exit(f"Data folder not found: {data_dir.resolve()}\n"
                 "Run  python C_LOGS_temps.py --setup  and then C_LOGS_temps.py once.")
    conn = connect_temps(db_path)
    done = {row[0] for row in conn.execute("SELECT file_path FROM ingested_temp_files")}
    new = _scan_new_json(data_dir, done, prefix="temps_")
    print(f"Found {len(new):,} new temperature files")

    loaded, now, dropped = 0, datetime.now().strftime(TS_FMT), {}
    for start in range(0, len(new), JSON_BATCH_FILES):
        with conn:
            for path in new[start:start + JSON_BATCH_FILES]:
                try:
                    payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                    try:
                        ts = datetime.strptime(str(payload.get("collected_at")), TS_FMT)
                    except ValueError:
                        ts = file_timestamp(path, path.stat().st_mtime)
                    ts = ts.strftime(TS_FMT)
                    file_dropped = {}
                    devices, readings, status = temps_rows(ts, payload, file_dropped)
                except (ValueError, OSError, AttributeError, TypeError) as e:
                    print(f"  ! {path.name}: {type(e).__name__}: {e}")
                    continue
                conn.executemany(UPSERT_TEMP_DEVICE, devices)
                # Readings are immutable per (device_id, ts); IGNORE avoids rewriting B-tree pages
                # and WAL churn for the ~75% overlapping samples across consecutive 1h polls.
                conn.executemany("INSERT OR IGNORE INTO temp_readings VALUES (?, ?, ?)", readings)
                conn.executemany("INSERT OR REPLACE INTO temp_poll_status VALUES (?, ?, ?, ?)",
                                 status)
                n_ok = sum(row[2] for row in status)
                conn.execute("INSERT OR REPLACE INTO ingested_temp_files VALUES (?, ?, ?, ?, ?)",
                             (path.name, ts, n_ok, len(status) - n_ok, now))
                loaded += 1
                for reason, n in file_dropped.items():
                    dropped[reason] = dropped.get(reason, 0) + n
    n_dev = conn.execute("SELECT COUNT(*) FROM temp_devices").fetchone()[0]
    n_read = conn.execute("SELECT COUNT(*) FROM temp_readings").fetchone()[0]
    n_polls = conn.execute("SELECT COUNT(*) FROM ingested_temp_files").fetchone()[0]
    print(f"Loaded {loaded:,} temperature files")
    if dropped:
        # Consecutive polls overlap, so a bad sample is usually counted once per file it is in
        print(f"Dropped {sum(dropped.values()):,} samples: "
              + ", ".join(f"{n:,} {reason}" for reason, n in sorted(dropped.items()))
              + f" (kept: a time and {TEMP_MIN_F}-{TEMP_MAX_F} F)")
    print(f"DB now has {n_dev:,} temperature devices, {n_read:,} readings from {n_polls:,} polls")
    conn.close()


# --------------------------------------------------------------------------- #
# Reporting (stdlib only)
# --------------------------------------------------------------------------- #
def _range_clause(col: str, start, end):
    where, params = [], []
    if start:
        where.append(f"{col} >= ?")
        params.append(str(start))
    if end:
        e = str(end)
        where.append(f"{col} <= ?")
        params.append(e + "\uffff" if len(e) <= 10 else e)   # bare date = whole day
    return (" WHERE " + " AND ".join(where)) if where else "", params


def print_role_report(db_path: Path, start=None, end=None) -> None:
    """Summary of every role + ESSID combination: devices, users and activity."""
    conn = connect(db_path)
    where, params = _range_clause("a.first_seen", start, end)
    rows = conn.execute(f"""
        SELECT a.role, a.essid,
               COUNT(DISTINCT s.mac)        AS devices,
               COUNT(DISTINCT s.name)       AS users,
               COUNT(DISTINCT a.session_id) AS sessions,
               SUM(a.snapshots_seen)        AS polls,
               MIN(substr(a.first_seen, 1, 10)), MAX(substr(a.first_seen, 1, 10))
        FROM session_assignments a
        JOIN client_sessions s ON s.session_id = a.session_id
        {where}
        GROUP BY a.role, a.essid
        ORDER BY devices DESC""", params).fetchall()
    conn.close()

    if not rows:
        print("No role/ESSID data for that range.")
        return
    hdr = ("Role", "ESSID", "Devices", "Users", "Sessions", "Polls", "First day", "Last day")
    table = [hdr] + [tuple(str(x) for x in r) for r in rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(hdr))]
    for n, r in enumerate(table):
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)))
        if n == 0:
            print("  ".join("-" * w for w in widths))


# --------------------------------------------------------------------------- #
# Reading helpers for graphing (require pandas)
# --------------------------------------------------------------------------- #
def _read(source: str, ts_cols, date_col: str, db_path, start, end, order: str):
    import pandas as pd
    where, params = _range_clause(date_col, start, end)
    conn = sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT_S)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_TIMEOUT_S * 1000}")
    try:
        df = pd.read_sql_query(f"SELECT * FROM {source}{where} ORDER BY {order}",
                               conn, params=params)
    finally:
        conn.close()
    for c in ts_cols:
        df[c] = pd.to_datetime(df[c])
    return df


def load_sessions(db_path: Path = DB_PATH, start=None, end=None):
    """One row per device visit. Adds `duration_min` (first to last sighting).
    start/end: 'YYYY-MM-DD' (filters on the day the session started)."""
    df = _read("client_sessions", ("day", "first_seen", "last_seen"), "day",
               db_path, start, end, "first_seen, mac")
    df["duration_min"] = (df["last_seen"] - df["first_seen"]).dt.total_seconds() / 60
    return df


def load_daily(db_path: Path = DB_PATH, start=None, end=None):
    """One row per device per day (that day's sessions merged)."""
    return _read("daily_devices", ("day", "first_seen", "last_seen"), "day",
                 db_path, start, end, "day, mac")


def load_snapshots(db_path: Path = DB_PATH, start=None, end=None):
    """Clients per AP + ESSID for every 15-min poll."""
    return _read("snapshot_counts", ("snapshot_ts",), "snapshot_ts",
                 db_path, start, end, "snapshot_ts")


def load_totals(db_path: Path = DB_PATH, start=None, end=None):
    """Total clients for every 15-min poll (includes polls with 0 clients)."""
    return _read("snapshots", ("snapshot_ts",), "snapshot_ts",
                 db_path, start, end, "snapshot_ts")


def load_role_snapshots(db_path: Path = DB_PATH, start=None, end=None):
    """Clients per ROLE + ESSID for every 15-min poll (time series)."""
    return _read("snapshot_role_counts", ("snapshot_ts",), "snapshot_ts",
                 db_path, start, end, "snapshot_ts")


def load_role_essid_daily(db_path: Path = DB_PATH, start=None, end=None):
    """Per day: devices / users / sessions for each role + ESSID."""
    return _read("role_essid_daily", ("day",), "day", db_path, start, end, "day, role, essid")


def load_user_roles(db_path: Path = DB_PATH, start=None, end=None):
    """Every role + ESSID each user's devices were assigned, per session."""
    return _read("user_role_essid", ("day", "first_seen", "last_seen"), "day",
                 db_path, start, end, "day, name, mac, first_seen")


# --------------------------------------------------------------------------- #
LOCK_WAIT_S = 1800


@contextmanager
def build_lock(db_path: Path):
    """One build per database at a time. Timer.py and the dashboard's Refresh button can both
    start a build; two at once would each read the same open sessions and write them twice.
    The second one waits here. The OS drops the lock if a build crashes, so it can't go stale."""
    lock_file = open(str(db_path) + ".lock", "a+")
    waited = False
    started = time.monotonic()
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() - started > LOCK_WAIT_S:
                lock_file.close()
                sys.exit(f"Another build_db.py has been updating {db_path} for over "
                         f"{LOCK_WAIT_S // 60} minutes; giving up.")
            if not waited:
                print(f"Another build_db.py is updating {db_path}; waiting for it to finish...")
                waited = True
            time.sleep(2)
    try:
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file, fcntl.LOCK_UN)
        finally:
            lock_file.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Build the SQLite DB from ./data/*.txt")
    ap.add_argument("--source", choices=[*sorted(SOURCES), "ups", "temps"], default="master",
                    help="which system's data to load (default master)")
    ap.add_argument("--data-dir", type=Path,
                    help="default: data / data_central / data_librenms / data_temps, by source")
    ap.add_argument("--db", type=Path,
                    help="default: wifi_clients.db / central_clients.db / ups.db / temps.db, "
                         "by source")
    ap.add_argument("--session-gap", type=int, default=DEFAULT_GAP_MINUTES, metavar="MIN",
                    help="minutes a device must be missing before its next sighting "
                         "counts as a new entry (default 60)")
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 1,
                    help="worker processes for parsing (default: all CPU cores; 1 = no pool)")
    ap.add_argument("--batch-files", type=int, default=500,
                    help="files merged per DB transaction (default 500)")
    ap.add_argument("--reset", action="store_true",
                    help="delete the existing DB and rebuild from scratch")
    ap.add_argument("--report", action="store_true",
                    help="print a role/ESSID summary and exit (no ingest)")
    ap.add_argument("--start", help="report start date, YYYY-MM-DD")
    ap.add_argument("--end", help="report end date, YYYY-MM-DD")
    args = ap.parse_args()
    if args.source in ("ups", "temps"):             # no client data, so none of the rest applies
        if args.report:
            sys.exit(f"--report is for client data; it doesn't apply to --source {args.source}.")
        if args.source == "ups":
            args.db, ingest_only = args.db or UPS_DB_PATH, ingest_ups
            args.data_dir = args.data_dir or UPS_DATA_DIR
        else:
            args.db, ingest_only = args.db or TEMPS_DB_PATH, ingest_temps
            args.data_dir = args.data_dir or TEMPS_DATA_DIR
        with build_lock(args.db):
            if args.reset:
                for suffix in ("", "-wal", "-shm"):
                    Path(str(args.db) + suffix).unlink(missing_ok=True)
            ingest_only(args.data_dir, args.db)
        sys.exit(0)
    args.data_dir = args.data_dir or SOURCES[args.source]["data_dir"]
    args.db = args.db or SOURCES[args.source]["db"]

    if args.report:
        print_role_report(args.db, args.start, args.end)
        sys.exit(0)

    with build_lock(args.db):
        if args.reset:
            for suffix in ("", "-wal", "-shm"):
                Path(str(args.db) + suffix).unlink(missing_ok=True)
        ingest(args.data_dir, args.db, args.workers, args.batch_files, args.session_gap, args.source)
        if args.source == "central":
            ingest_metrics(args.data_dir, args.db)
        else:
            ingest_ap_status(args.data_dir, args.db)