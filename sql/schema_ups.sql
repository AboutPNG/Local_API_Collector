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
