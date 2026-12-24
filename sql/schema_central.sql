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
