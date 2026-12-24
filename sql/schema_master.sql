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
