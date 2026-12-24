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
