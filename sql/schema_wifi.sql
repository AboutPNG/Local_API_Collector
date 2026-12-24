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
