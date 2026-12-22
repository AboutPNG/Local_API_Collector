"""Grafana dashboards generated at startup. SQL uses the collector's local wall time."""
import math
import os
from textwrap import dedent

PLUGIN = "frser-sqlite-datasource"
SOURCES = {"master": "Aruba Master", "central": "Aruba Central", "ups": "LibreNMS", "temps": "PathSolutions"}
PAGES = {"overview": "Overview", "master": "Aruba Master", "central": "Aruba Central",
         "ups": "UPS", "temps": "Temperatures"}
COLORS = {"master": "#5794F2", "central": "#2EC9B0", "ups": "#B19AFF", "temps": "#FFB357"}
GREEN, AMBER, RED = "#56CD87", "#FFB357", "#FF677E"
START = "datetime($__from / 1000, 'unixepoch', 'localtime')"
END = "datetime($__to / 1000, 'unixepoch', 'localtime')"
WINDOW = f"BETWEEN {START} AND {END}"
SNAP = f"snapshot_ts {WINDOW}"
TIME = "unixepoch(snapshot_ts, 'utc') AS time"
REDUCE = {"values": False, "calcs": ["lastNotNull"], "fields": ""}


def limit(name, default):
    try:
        value = float(os.getenv(name, default))
        return value if math.isfinite(value) else default
    except ValueError:
        return default


WARN = limit("WIFI_TEMP_WARN_F", 85)
BAD = max(WARN, limit("WIFI_TEMP_BAD_F", 95))


def latest(table):
    return f"snapshot_ts = (SELECT max(snapshot_ts) FROM {table} WHERE {SNAP})"


def thresholds(warn, bad):
    return {"mode": "absolute", "steps": [{"color": color, "value": value}
            for color, value in [(GREEN, None), (AMBER, warn), (RED, bad)]
            if color == GREEN or value is not None and not (color == AMBER and warn == bad)]}


def datasource(source):
    return {"type": PLUGIN, "uid": "collector-" + source}


def target(source, sql, series=False, ref="A"):
    return {"refId": ref, "datasource": datasource(source), "rawQueryText": dedent(sql).strip(),
            "timeColumns": ["time"] if series else [], "queryType": "time series" if series else "table"}


def override(name, **properties):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": k, "value": v} for k, v in properties.items()]}


def panel(kind, title, source, sql, unit="short", description="", series=False, overrides=None):
    return {"type": kind, "title": title, "description": description, "datasource": datasource(source),
            "targets": [target(source, sql, series)],
            "fieldConfig": {"defaults": {"unit": unit, "noValue": "—"}, "overrides": overrides or []},
            "options": {}}


def stat(title, source, sql, unit="short", *, spark=False, levels=None, description=""):
    item = panel("stat", title, source, sql, unit, description, spark)
    defaults = item["fieldConfig"]["defaults"]
    defaults.update(decimals=1 if unit in ("fahrenheit", "percent", "celsius") else 0,
                    color={"mode": "fixed", "fixedColor": COLORS[source]})
    if levels:
        defaults.update(color={"mode": "thresholds"}, thresholds=thresholds(*levels))
    item["options"] = {"reduceOptions": REDUCE, "textMode": "value", "justifyMode": "center",
                       "graphMode": "area" if spark else "none", "colorMode": "value",
                       "wideLayout": True, "orientation": "horizontal"}
    return item


def trend(title, source, sql, unit="short", *, colors=None, levels=None, description=""):
    overrides = [override(name, color={"mode": "fixed", "fixedColor": color})
                 for name, color in (colors or {}).items()]
    item = panel("timeseries", title, source, sql, unit, description, True, overrides)
    defaults = item["fieldConfig"]["defaults"]
    custom = {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 16, "gradientMode": "opacity",
              "showPoints": "auto", "pointSize": 4, "spanNulls": False, "insertNulls": 1800000}
    defaults.update(color={"mode": "palette-classic"}, custom=custom)
    if unit in ("short", "bytes", "percent"):
        custom["axisSoftMin"] = 0
    if levels:
        defaults["thresholds"] = thresholds(*levels)
        custom["thresholdsStyle"] = {"mode": "dashed"}
    item["options"] = {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                       "tooltip": {"mode": "multi", "sort": "desc"}}
    return item


def table(title, source, sql, description="", overrides=None):
    item = panel("table", title, source, sql, "none", description, overrides=overrides)
    item["fieldConfig"]["defaults"]["custom"] = {"filterable": True, "align": "auto", "minWidth": 80}
    item["options"] = {"showHeader": True, "cellHeight": "sm"}
    for name in ("Polled (local)", "Last down (local)", "Sample (local)"):
        if name in sql:
            item["fieldConfig"]["overrides"].append(override(name, **{"custom.width": 178}))
    return item


def status_color(column="State"):
    mapping = {state: {"color": color, "index": i} for i, (state, color) in enumerate([
        ("Online", GREEN), ("OK", GREEN), ("Offline", RED), ("Critical", RED),
        ("Warning", AMBER), ("Stale", AMBER), ("Unknown", AMBER), ("Missing", AMBER)])}
    return override(column, mappings=[{"type": "value", "options": mapping}],
                    **{"custom.cellOptions": {"type": "color-text"}})


def board(key, demo, rows):
    panels, y = [], 0
    for height, *items in rows:
        width = 24 // len(items)
        for x, item in enumerate(items):
            item.update(id=len(panels)+1, gridPos={"x": x*width, "y": y, "w": width, "h": height})
            panels.append(item)
        y += height
    links = [{"type": "link", "title": name, "url": f"/d/collector-{page}/{page}",
              "keepTime": True, "targetBlank": False, "icon": "dashboard"}
             for page, name in PAGES.items() if page != key]
    return {"uid": "collector-" + key, "title": ("DEMO · " if demo else "") + PAGES[key],
            "schemaVersion": 39, "tags": ["collector"], "editable": False,
            "time": {"from": "now-24h", "to": "now"}, "timezone": "browser",
            "refresh": "1m", "links": links, "panels": panels}


def freshness(source):
    table_name, column = {"master": ("snapshots", "snapshot_ts"), "central": ("snapshots", "snapshot_ts"),
                          "ups": ("ups_status", "snapshot_ts"), "temps": ("temp_poll_status", "collected_at")}[source]
    item = stat(f"{SOURCES[source]} · poll age", source,
                f"SELECT (unixepoch('now') - unixepoch(max({column}), 'utc')) / 60 AS age FROM {table_name}",
                "m", levels=(30, 60), description="Live age regardless of time range. Check Timer.py after 30 min.")
    item["fieldConfig"]["defaults"]["mappings"] = [{"type": "special", "options": {
        "match": "null", "result": {"text": "Awaiting poll", "color": "#A7B4C9"}}}]
    item["options"]["text"] = {"valueSize": 22}
    return item


def wifi_clients(source):
    return f'SELECT {TIME}, clients AS "{SOURCES[source]}" FROM snapshots WHERE {SNAP} ORDER BY time'


USAGE = f"""SELECT unixepoch(sample_ts, 'utc') AS time, tx_bytes AS Transmitted, rx_bytes AS Received
            FROM usage_samples WHERE sample_ts {WINDOW} ORDER BY time"""
UPS_TREND = f"""SELECT {TIME}, sum(is_up IS 1) AS Online, sum(is_up IS 0) AS Offline,
                sum(is_up IS NULL) AS Unknown FROM ups_status WHERE {SNAP} GROUP BY snapshot_ts ORDER BY time"""
TEMPS = f"""SELECT unixepoch(ts, 'utc') / 300 * 300 AS time, max(temp_f) AS High, avg(temp_f) AS Average,
            min(temp_f) AS Low FROM temp_readings WHERE ts {WINDOW} GROUP BY time ORDER BY time"""


def overview(demo):
    clients = trend("Connected clients", "master", wifi_clients("master"),
                    colors={SOURCES[s]: COLORS[s] for s in ("master", "central")},
                    description="Counts are separate. A device seen by both controllers appears in both lines.")
    clients["datasource"] = {"type": "datasource", "uid": "-- Mixed --"}
    clients["targets"].append(target("central", wifi_clients("central"), True, "B"))
    page = board("overview", demo, [
        (4, stat("Master · clients", "master", wifi_clients("master"), spark=True),
         stat("Central · clients", "central", wifi_clients("central"), spark=True),
         stat("UPS · online", "ups", f"""SELECT {TIME}, sum(is_up IS 1) AS online FROM ups_status
                  WHERE {SNAP} GROUP BY snapshot_ts ORDER BY time""", spark=True),
         stat("Warmest probe", "temps", HOTTEST, "fahrenheit", levels=(WARN, BAD),
              description="Highest latest reading among probes reporting in the last 30 minutes of the range.")),
        (3, *(freshness(s) for s in SOURCES)),
        (8, clients, trend("Central · traffic per sample", "central", USAGE, "bytes",
                           colors={"Transmitted": COLORS["central"], "Received": COLORS["master"]})),
        (8, trend("UPS · device status", "ups", UPS_TREND,
                  colors={"Online": GREEN, "Offline": RED, "Unknown": AMBER}),
         trend("Probe temperatures", "temps", TEMPS, "fahrenheit", levels=(WARN, BAD),
               colors={"High": AMBER, "Average": COLORS["central"], "Low": COLORS["master"]})),
    ])
    for item in page["panels"][:4]:
        item["options"]["text"] = {"valueSize": 38}
    return page


def wireless(source, demo):
    central = source == "central"
    aps = "ap_stats" if central else "ap_status"
    online = "upper(status)='ONLINE'" if central else "is_up=1"
    offline = "upper(status)='OFFLINE'" if central else "is_up=0"
    site = "site_name" if central else "ap_group"
    extra = ', clients AS Clients, round(cpu_util,1) AS "CPU %", round(memory_util,1) AS "Memory %"' if central else ''
    rows = [
        (4, stat("Connected clients", source, wifi_clients(source), spark=True),
         stat("Peak clients", source, f"SELECT max(clients) FROM snapshots WHERE {SNAP}"),
         stat("APs online", source, f"SELECT sum({online}) FROM {aps} WHERE {latest(aps)}"),
         stat("APs offline", source, f"SELECT sum({offline}) FROM {aps} WHERE {latest(aps)}", levels=(1, 1)),
         freshness(source), stat("Distinct devices", source, f"""SELECT count(DISTINCT mac)
             FROM client_sessions WHERE last_seen >= {START} AND first_seen <= {END}
             HAVING EXISTS (SELECT 1 FROM snapshots WHERE {SNAP})""",
             description="Unique MAC addresses in sessions overlapping the selected time range.")),
        (8, trend("Client count", source, wifi_clients(source), colors={SOURCES[source]: COLORS[source]}),
         trend("Access points", source, f"""SELECT {TIME}, sum({online}) AS Online, sum({offline}) AS Offline
               FROM {aps} WHERE {SNAP} GROUP BY snapshot_ts ORDER BY time""", colors={"Online": GREEN, "Offline": RED})),
        (8, table("Networks · latest poll", source, f"""SELECT essid AS SSID, role AS Role, clients AS Clients
               FROM snapshot_role_counts WHERE {latest('snapshots')} ORDER BY clients DESC"""),
         table("Busiest APs · latest poll", source, f"""SELECT ap_name AS "Access point", sum(clients) AS Clients
               FROM snapshot_counts WHERE {latest('snapshots')} GROUP BY ap_name ORDER BY Clients DESC LIMIT 20""")),
        (9, table("Access point inventory · latest status", source, f"""SELECT ap_name AS "Access point",
               {site} AS Site, CASE WHEN {online} THEN 'Online' WHEN {offline} THEN 'Offline' ELSE 'Unknown' END AS State,
               model AS Model, status AS Detail{extra}, snapshot_ts AS "Polled (local)"
               FROM {aps} WHERE {latest(aps)} ORDER BY State, Site, ap_name""", overrides=[status_color()])),
    ]
    if central:
        rows.extend([
            (8, trend("Channel utilization", source, f"""SELECT {TIME}, avg(channel_util) AS Average,
                      max(channel_util) AS Peak FROM radio_stats WHERE {SNAP} GROUP BY snapshot_ts ORDER BY time""",
                      "percent", colors={"Average": COLORS[source], "Peak": AMBER}),
             trend("Wireless client health", source, f"""SELECT {TIME},
                   max(CASE health WHEN 'Good' THEN clients END) AS Good,
                   max(CASE health WHEN 'Fair' THEN clients END) AS Fair,
                   max(CASE health WHEN 'Poor' THEN clients END) AS Poor
                   FROM client_health WHERE site_name='(all sites)' AND lower(client_type)='wireless'
                   AND {SNAP} GROUP BY snapshot_ts ORDER BY time""", colors={"Good": GREEN, "Fair": AMBER, "Poor": RED})),
            (8, trend("Onboarding scores", source, f"""SELECT {TIME},
                   max(CASE lower(stage) WHEN 'overall' THEN score END) AS Overall,
                   max(CASE lower(stage) WHEN 'assoc' THEN score END) AS Association,
                   max(CASE lower(stage) WHEN 'auth' THEN score END) AS Authentication,
                   max(CASE lower(stage) WHEN 'dhcp' THEN score END) AS DHCP,
                   max(CASE lower(stage) WHEN 'dns' THEN score END) AS DNS
                   FROM onboarding_scores WHERE {SNAP} GROUP BY snapshot_ts ORDER BY time""", "percent"),
             trend("Traffic per sample", source, USAGE, "bytes")),
            (9, table("Radios · latest poll", source, f"""SELECT site_name AS Site, ap_name AS "Access point",
                    band AS Band, channel AS Channel, clients AS Clients, round(channel_util,1) AS "Utilization %",
                    round(noise_floor,1) AS "Noise dBm", round(retries,1) AS "Retries %"
                    FROM radio_stats WHERE {latest('radio_stats')} ORDER BY channel_util DESC""")),
        ])
    return board(source, demo, rows)


def power(demo):
    def count(title, condition, levels=None):
        return stat(title, "ups", f"SELECT sum({condition}) FROM ups_status WHERE {latest('ups_status')}", levels=levels)

    def sensors(title, kind, unit):
        return trend(title, "ups", f"""SELECT unixepoch(s.snapshot_ts, 'utc') AS time,
            u.name || ' / ' || coalesce(s.descr, s.sensor_class) || ' #' || s.sensor_id AS sensor, s.value AS Reading
            FROM ups_sensors s JOIN ups_status u USING (snapshot_ts,device_id)
            WHERE s.snapshot_ts {WINDOW} AND s.sensor_class='{kind}' ORDER BY time,sensor""", unit)

    return board("ups", demo, [
        (4, count("Online", "is_up IS 1"), count("Offline", "is_up IS 0", (1, 1)),
         count("Unknown", "is_up IS NULL", (1, 5)), freshness("ups")),
        (8, trend("UPS availability · device counts", "ups", UPS_TREND,
                  colors={"Online": GREEN, "Offline": RED, "Unknown": AMBER}),
         table("Offline polls in range", "ups", f"""SELECT name AS UPS, count(*) AS Polls,
              max(snapshot_ts) AS "Last down (local)" FROM ups_status WHERE {SNAP} AND is_up=0
              GROUP BY device_id,name ORDER BY Polls DESC""")),
        (8, table("UPS inventory · latest poll", "ups", f"""SELECT name AS UPS, location AS Location,
             CASE is_up WHEN 1 THEN 'Online' WHEN 0 THEN 'Offline' ELSE 'Unknown' END AS State,
             status_reason AS Reason, uptime_s AS Uptime, avail_1d AS "1 day", avail_7d AS "7 days",
             avail_30d AS "30 days", snapshot_ts AS "Polled (local)" FROM ups_status
             WHERE {latest('ups_status')} ORDER BY is_up IS 1, name""", "Availability percentages come from LibreNMS.",
             [status_color(), override("Uptime", unit="s"),
              *(override(label, unit="percent", decimals=2) for label in ("1 day", "7 days", "30 days"))])),
        (8, sensors("UPS temperature", "temperature", "celsius"), sensors("Humidity", "humidity", "percent")),
        (8, table("Sensor limits · latest poll", "ups", f"""SELECT u.name AS UPS, s.descr AS Sensor,
               CASE s.sensor_class WHEN 'temperature' THEN '°C' WHEN 'humidity' THEN '%' ELSE s.sensor_class END AS Unit,
               round(value,1) AS Reading, CASE WHEN value IS NULL THEN 'Missing'
                   WHEN value>limit_high OR value<limit_low THEN 'Critical'
                   WHEN value>warn_high OR value<warn_low THEN 'Warning' ELSE 'OK' END AS State,
               warn_high AS "Warn above", limit_high AS "High limit", warn_low AS "Warn below", limit_low AS "Low limit"
               FROM ups_sensors s JOIN ups_status u USING (device_id,snapshot_ts)
               WHERE s.{latest('ups_status')} ORDER BY State='OK', UPS""", overrides=[status_color()])),
    ])


# Use the latest sample per device. Probe clocks need not be synchronized.
PROBES = f"""WITH probes AS (
    SELECT d.device_id, d.name, d.device_group, p.ok, p.error, p.collected_at, r.ts, r.temp_f,
           CASE WHEN r.ts IS NULL THEN 'Missing' WHEN r.ts < datetime({END}, '-30 minutes') THEN 'Stale'
                WHEN r.temp_f >= {BAD} THEN 'Critical' WHEN r.temp_f >= {WARN} THEN 'Warning' ELSE 'OK' END AS state
    FROM temp_poll_status p JOIN temp_devices d USING (device_id)
    LEFT JOIN temp_readings r ON r.device_id=p.device_id AND r.ts=(
        SELECT max(ts) FROM temp_readings WHERE device_id=p.device_id AND ts {WINDOW})
    WHERE p.collected_at=(SELECT max(collected_at) FROM temp_poll_status WHERE collected_at {WINDOW})
)"""
HOTTEST = PROBES + " SELECT max(temp_f) FROM probes WHERE state NOT IN ('Stale','Missing')"


def temperatures(demo):
    def count(title, condition, levels):
        return stat(title, "temps", PROBES + f" SELECT sum({condition}) FROM probes", levels=levels)

    return board("temps", demo, [
        (4, stat("Warmest reporting", "temps", HOTTEST, "fahrenheit", levels=(WARN, BAD)),
         count(f"Warning · ≥ {WARN:g} °F", "state='Warning'", (1, None)),
         count(f"Critical · ≥ {BAD:g} °F", "state='Critical'", (1, 1)),
         count("Stale or missing", "state IN ('Stale','Missing')", (1, 5))),
        (9, trend("Temperature by probe", "temps", f"""SELECT unixepoch(ts,'utc') AS time,
                  d.name || ' · ' || d.device_id AS probe, temp_f AS Temperature
                  FROM temp_readings JOIN temp_devices d USING (device_id)
                  WHERE ts {WINDOW} ORDER BY time,probe""", "fahrenheit", levels=(WARN, BAD))),
        (9, table("Probes · latest poll", "temps", PROBES + """
                  SELECT name AS Probe, device_group AS "Group", state AS State, temp_f AS Reading,
                  ts AS "Sample (local)", CASE ok WHEN 1 THEN 'OK' ELSE 'Failed' END AS Poll,
                  error AS Error, collected_at AS "Polled (local)" FROM probes
                  ORDER BY state='OK', temp_f DESC""", "Stale means no reading within 30 minutes of the range end.",
                  [status_color(), override("Reading", unit="fahrenheit", decimals=1)])),
        (8, trend("Probe polls", "temps", f"""SELECT unixepoch(collected_at,'utc') AS time,
               sum(ok=1) AS Answered, sum(ok=0) AS Failed FROM temp_poll_status
               WHERE collected_at {WINDOW} GROUP BY collected_at ORDER BY time""",
                  colors={"Answered": GREEN, "Failed": RED}),
         table("Peak temperatures in range", "temps", f"""SELECT d.name AS Probe,
               round(max(temp_f),1) AS "High °F", round(avg(temp_f),1) AS "Avg °F",
               sum(temp_f >= {WARN}) AS "Hot samples" FROM temp_readings JOIN temp_devices d USING(device_id)
               WHERE ts {WINDOW} GROUP BY device_id ORDER BY max(temp_f) DESC""")),
    ])


def dashboards(demo=False):
    return [overview(demo), wireless("master", demo), wireless("central", demo), power(demo), temperatures(demo)]
