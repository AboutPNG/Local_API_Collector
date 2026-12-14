#!/usr/bin/env python3
"""
Microsoft Copilot Studio (Direct Line 3.0) client and PII-sanitized network context builder.

Used by dashboard.py (?page=assistant) so signed-in users can ask Copilot Studio questions
about Wi-Fi, UPS, and temperature monitoring data without ever transmitting PII.

PII Protection (two layers):
  1. Schema-level exclusion: SQL queries NEVER select MAC addresses, usernames, client/host
     names, or client IP addresses. Only aggregate counts, site/AP/UPS/probe infrastructure
     names, internal infrastructure IPs/serials (if present), and health/sensor metrics are
     queried.
  2. Outbound scrubber: every dictionary key, text value, and user prompt is recursively
     scrubbed to remove MAC addresses, email addresses, phone/SSN patterns, DOMAIN\\user
     patterns, and any disallowed PII field names before leaving this server.

Configuration in .streamlit/secrets.toml (either direct_line_secret OR token_endpoint):

    [copilot]
    direct_line_secret = "your-direct-line-secret"
    # OR: token_endpoint = "https://<env>.environment.api.powerplatform.com/powervirtualagents/botsbyschema/.../directline/token?api-version=2022-03-01-preview"
    # Optional:
    # base_url = "https://directline.botframework.com/v3/directline"
    # ca_bundle = "proxy_ca.pem"
    # poll_timeout_s = 45
    # include_context_in_text = true
"""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import random
import re
import sqlite3
import time
from urllib.parse import urlsplit

import requests

HERE = Path(__file__).resolve().parent

DEFAULT_DIRECT_LINE_URL = "https://directline.botframework.com/v3/directline"
USER_AGENT = "WirelessCollector-Copilot/1.0"
TIMEOUT_S = (10, 30)
MAX_ATTEMPTS = 3
DEFAULT_POLL_TIMEOUT_S = 45
SQLITE_TIMEOUT_S = 30
TEMP_WARN_F_DEFAULT = 85.0
TEMP_BAD_F_DEFAULT = 95.0
TEMP_STALE_MIN_DEFAULT = 60


class CopilotError(Exception):
    """Safe-to-display Copilot Studio / Direct Line error (never contains secrets or tokens)."""


# --------------------------------------------------------------------------- #
# Layer 2: Outbound PII Scrubber
# --------------------------------------------------------------------------- #
# Keys that must NEVER appear in any outbound JSON payload (case-insensitive)
BLOCKED_PII_KEYS = frozenset({
    "mac", "macaddress", "mac_address", "bssid",
    "username", "user_name", "user", "account", "login",
    "clientname", "client_name", "hostname", "host_name", "client_ip", "clientip",
    "email", "email_address", "mail", "upn", "phone", "ssn",
})

# Regexes for structural PII in free text (user prompts or unexpected DB text)
RE_MAC_COLON = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
RE_MAC_DOT = re.compile(r"\b(?:[0-9A-Fa-f]{4}\.){2}[0-9A-Fa-f]{4}\b")
RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
RE_DOMAIN_USER = re.compile(r"\b[A-Za-z0-9_\-]{2,32}\\[A-Za-z0-9._\-]{2,64}\b")
RE_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
RE_PHONE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")
RE_KEYED_USER = re.compile(
    r"(?i)\b(user(?:name)?|client[_\s]?name|host[_\s]?name|email)\s*[:=]\s*([^\s,;]+)"
)


def sanitize_text(text):
    """Scrub PII patterns from text. Returns (cleaned_text, list_of_redacted_categories)."""
    if text is None:
        return "", []
    s = str(text)
    found = []

    def _sub(pattern, repl, label, value):
        new_val, count = pattern.subn(repl, value)
        if count:
            found.append(label)
        return new_val

    s = _sub(RE_EMAIL, "[REDACTED-EMAIL]", "email address", s)
    s = _sub(RE_MAC_COLON, "[REDACTED-MAC]", "MAC address", s)
    s = _sub(RE_MAC_DOT, "[REDACTED-MAC]", "MAC address", s)
    s = _sub(RE_SSN, "[REDACTED-ID]", "SSN/ID", s)
    s = _sub(RE_PHONE, "[REDACTED-PHONE]", "phone number", s)
    s = _sub(RE_DOMAIN_USER, "[REDACTED-USER]", "domain username", s)
    s = _sub(RE_KEYED_USER, r"\1=[REDACTED]", "user identifier", s)

    # Deduplicate labels while preserving order
    return s, list(dict.fromkeys(found))


def sanitize_payload(obj):
    """Recursively drop disallowed PII keys and scrub PII patterns from all string values."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            key_norm = str(k).strip().lower()
            if key_norm in BLOCKED_PII_KEYS:
                continue
            cleaned[str(k)] = sanitize_payload(v)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, str):
        cleaned_text, _ = sanitize_text(obj)
        return cleaned_text
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    cleaned_text, _ = sanitize_text(str(obj))
    return cleaned_text


# --------------------------------------------------------------------------- #
# Layer 1: Schema-Safe Aggregate Context Builder (No PII columns ever queried)
# --------------------------------------------------------------------------- #
def _open_ro(db_path: Path):
    conn = sqlite3.connect(db_path, timeout=SQLITE_TIMEOUT_S)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_TIMEOUT_S * 1000}")
    conn.execute("PRAGMA query_only = ON")
    return conn


def _has_table(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _round1(val):
    return round(float(val), 1) if val is not None else None


def _round2(val):
    return round(float(val), 2) if val is not None else None


def _build_wifi_source_summary(db_path: Path, start_str: str, is_central: bool):
    if not db_path.exists():
        return None
    conn = _open_ro(db_path)
    try:
        if not _has_table(conn, "snapshots"):
            return None
        latest_snap = conn.execute(
            "SELECT snapshot_ts, clients FROM snapshots ORDER BY snapshot_ts DESC LIMIT 1"
        ).fetchone()
        if not latest_snap:
            return None
        newest_ts, clients_now = latest_snap[0], int(latest_snap[1] or 0)

        snap_stats = conn.execute(
            "SELECT COUNT(*), AVG(clients), MAX(clients), MIN(clients) FROM snapshots "
            "WHERE snapshot_ts >= ?",
            (start_str,),
        ).fetchone()

        # Aggregate counts ONLY — never select mac, name, ip, client_name, or host_name
        sess_stats = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT mac), COUNT(DISTINCT name) FROM client_sessions "
            "WHERE last_seen >= ?",
            (start_str,),
        ).fetchone()

        by_essid = [
            {"essid": r[0], "avg_clients": _round1(r[1]), "peak_clients": int(r[2] or 0)}
            for r in conn.execute(
                "SELECT essid, AVG(c), MAX(c) FROM ("
                "  SELECT snapshot_ts, essid, SUM(clients) AS c FROM snapshot_role_counts "
                "  WHERE snapshot_ts >= ? GROUP BY snapshot_ts, essid"
                ") GROUP BY essid ORDER BY AVG(c) DESC LIMIT 10",
                (start_str,),
            ).fetchall()
        ]

        by_role = [
            {"role": r[0], "avg_clients": _round1(r[1]), "peak_clients": int(r[2] or 0)}
            for r in conn.execute(
                "SELECT role, AVG(c), MAX(c) FROM ("
                "  SELECT snapshot_ts, role, SUM(clients) AS c FROM snapshot_role_counts "
                "  WHERE snapshot_ts >= ? GROUP BY snapshot_ts, role"
                ") GROUP BY role ORDER BY AVG(c) DESC LIMIT 10",
                (start_str,),
            ).fetchall()
        ]

        busiest_aps = [
            {"ap_name": r[0], "clients_now": int(r[1] or 0)}
            for r in conn.execute(
                "SELECT ap_name, SUM(clients) AS c FROM snapshot_counts "
                "WHERE snapshot_ts = ? AND ap_name <> 'unknown' "
                "GROUP BY ap_name ORDER BY c DESC LIMIT 10",
                (newest_ts,),
            ).fetchall()
        ]

        os_mix = [
            {"os": r[0] or "unknown", "sessions": int(r[1] or 0)}
            for r in conn.execute(
                "SELECT COALESCE(type, 'unknown'), COUNT(*) FROM client_sessions "
                "WHERE last_seen >= ? GROUP BY COALESCE(type, 'unknown') "
                "ORDER BY COUNT(*) DESC LIMIT 8",
                (start_str,),
            ).fetchall()
        ]

        summary = {
            "newest_poll": newest_ts,
            "clients_connected_now": clients_now,
            "window_polls": int(snap_stats[0] or 0),
            "window_avg_clients": _round1(snap_stats[1]),
            "window_peak_clients": int(snap_stats[2] or 0),
            "window_unique_device_count": int(sess_stats[1] or 0),
            "window_unique_user_count": int(sess_stats[2] or 0),
            "window_session_count": int(sess_stats[0] or 0),
            "top_networks": by_essid,
            "top_roles": by_role,
            "busiest_aps_now": busiest_aps,
            "os_distribution_sessions": os_mix,
        }

        if not is_central and _has_table(conn, "ap_status"):
            ap_ts = conn.execute("SELECT MAX(snapshot_ts) FROM ap_status").fetchone()[0]
            if ap_ts:
                ap_rows = conn.execute(
                    "SELECT ap_name, is_up, ap_group, model, ip, switch_ip, serial, status "
                    "FROM ap_status WHERE snapshot_ts = ?",
                    (ap_ts,),
                ).fetchall()
                up_n = sum(1 for r in ap_rows if r[1] == 1)
                down_aps = [
                    {"ap_name": r[0], "group": r[2], "model": r[3], "ip": r[4],
                     "switch_ip": r[5], "serial": r[6], "status": r[7]}
                    for r in ap_rows if r[1] != 1
                ][:15]
                summary["ap_fleet"] = {
                    "snapshot_ts": ap_ts,
                    "total_aps": len(ap_rows),
                    "aps_up": up_n,
                    "aps_down": len(ap_rows) - up_n,
                    "offline_aps": down_aps,
                }

        if is_central:
            if _has_table(conn, "ap_stats"):
                ap_ts = conn.execute("SELECT MAX(snapshot_ts) FROM ap_stats").fetchone()[0]
                if ap_ts:
                    ap_rows = conn.execute(
                        "SELECT serial, ap_name, site_name, model, status, clients, cpu_util, memory_util "
                        "FROM ap_stats WHERE snapshot_ts = ?",
                        (ap_ts,),
                    ).fetchall()
                    online = [r for r in ap_rows if str(r[4] or "").upper() == "ONLINE"]
                    offline = [
                        {"ap_name": r[1], "site": r[2], "model": r[3], "serial": r[0], "status": r[4]}
                        for r in ap_rows if str(r[4] or "").upper() != "ONLINE"
                    ][:15]
                    cpu_vals = [r[6] for r in online if r[6] is not None]
                    mem_vals = [r[7] for r in online if r[7] is not None]
                    summary["ap_fleet"] = {
                        "snapshot_ts": ap_ts,
                        "total_aps": len(ap_rows),
                        "aps_online": len(online),
                        "aps_offline": len(ap_rows) - len(online),
                        "avg_cpu_pct": _round1(sum(cpu_vals) / len(cpu_vals)) if cpu_vals else None,
                        "avg_memory_pct": _round1(sum(mem_vals) / len(mem_vals)) if mem_vals else None,
                        "offline_aps": offline,
                    }

            if _has_table(conn, "radio_stats"):
                by_band = [
                    {"band": r[0], "avg_util_pct": _round1(r[1]), "peak_util_pct": _round1(r[2]),
                     "avg_noise_dbm": _round1(r[3]), "avg_non_wifi_pct": _round1(r[4])}
                    for r in conn.execute(
                        "SELECT COALESCE(band, 'unknown'), AVG(channel_util), MAX(channel_util), "
                        "AVG(noise_floor), AVG(non_wifi) FROM radio_stats "
                        "WHERE snapshot_ts >= ? GROUP BY COALESCE(band, 'unknown')",
                        (start_str,),
                    ).fetchall()
                ]
                busy_radios = [
                    {"ap_name": r[0], "site": r[1], "band": r[2], "avg_util_pct": _round1(r[3]),
                     "peak_util_pct": _round1(r[4])}
                    for r in conn.execute(
                        "SELECT COALESCE(MAX(ap_name), serial), MAX(site_name), MAX(band), "
                        "AVG(channel_util), MAX(channel_util) FROM radio_stats "
                        "WHERE snapshot_ts >= ? GROUP BY serial, radio_number "
                        "ORDER BY AVG(channel_util) DESC LIMIT 8",
                        (start_str,),
                    ).fetchall()
                ]
                summary["radio_utilization"] = {"by_band": by_band, "busiest_radios": busy_radios}

            if _has_table(conn, "client_health"):
                h_ts = conn.execute("SELECT MAX(snapshot_ts) FROM client_health").fetchone()[0]
                if h_ts:
                    health_rows = conn.execute(
                        "SELECT site_name, health, SUM(clients) FROM client_health "
                        "WHERE snapshot_ts = ? AND client_type = 'Wireless' "
                        "GROUP BY site_name, health",
                        (h_ts,),
                    ).fetchall()
                    by_site = {}
                    for site_name, health, cnt in health_rows:
                        by_site.setdefault(site_name, {})[health] = int(cnt or 0)
                    summary["wireless_client_health_now"] = by_site

            if _has_table(conn, "onboarding_scores"):
                o_ts = conn.execute("SELECT MAX(snapshot_ts) FROM onboarding_scores").fetchone()[0]
                if o_ts:
                    summary["onboarding_scores_now"] = {
                        r[0]: _round1(r[1])
                        for r in conn.execute(
                            "SELECT stage, score FROM onboarding_scores WHERE snapshot_ts = ?",
                            (o_ts,),
                        ).fetchall()
                    }

            if _has_table(conn, "usage_samples"):
                u_row = conn.execute(
                    "SELECT SUM(tx_bytes), SUM(rx_bytes) FROM usage_samples WHERE sample_ts >= ?",
                    (start_str,),
                ).fetchone()
                if u_row and (u_row[0] or u_row[1]):
                    tx_gb = (u_row[0] or 0) / 1e9
                    rx_gb = (u_row[1] or 0) / 1e9
                    summary["aggregate_data_usage_gb"] = {
                        "tx_gb": _round2(tx_gb),
                        "rx_gb": _round2(rx_gb),
                        "total_gb": _round2(tx_gb + rx_gb),
                    }

        return summary
    finally:
        conn.close()


def _build_ups_summary(db_path: Path, start_str: str):
    if not db_path.exists():
        return None
    conn = _open_ro(db_path)
    try:
        if not _has_table(conn, "ups_status"):
            return None
        latest_ts = conn.execute("SELECT MAX(snapshot_ts) FROM ups_status").fetchone()[0]
        if not latest_ts:
            return None

        status_rows = conn.execute(
            "SELECT device_id, name, location, hardware, is_up, status_reason, uptime_s, "
            "avail_1d, avail_7d, avail_30d, avail_365d FROM ups_status WHERE snapshot_ts = ?",
            (latest_ts,),
        ).fetchall()

        sensors_by_dev = {}
        if _has_table(conn, "ups_sensors"):
            for r in conn.execute(
                "SELECT device_id, sensor_class, descr, sensor_group, value, limit_high, warn_high "
                "FROM ups_sensors WHERE snapshot_ts = ?",
                (latest_ts,),
            ).fetchall():
                sensors_by_dev.setdefault(r[0], []).append({
                    "class": r[1],
                    "descr": r[2],
                    "group": r[3],
                    "value": _round1(r[4]),
                    "value_f": _round1(r[4] * 9 / 5 + 32) if (r[1] == "temperature" and r[4] is not None) else None,
                    "warn_high": _round1(r[6]),
                    "limit_high": _round1(r[5]),
                })

        down_polls = conn.execute(
            "SELECT device_id, name, COUNT(*) FROM ups_status "
            "WHERE snapshot_ts >= ? AND is_up = 0 GROUP BY device_id, name",
            (start_str,),
        ).fetchall()

        devices = []
        down_now = []
        for r in status_rows:
            dev = {
                "name": r[1],
                "location": r[2],
                "hardware": r[3],
                "status": "Up" if r[4] == 1 else ("Down" if r[4] == 0 else "Unknown"),
                "status_reason": r[5] or None,
                "uptime_hours": _round1((r[6] or 0) / 3600) if r[6] else None,
                "sla_1d_pct": _round2(r[7]),
                "sla_7d_pct": _round2(r[8]),
                "sla_30d_pct": _round2(r[9]),
                "sensors": sensors_by_dev.get(r[0], []),
            }
            devices.append(dev)
            if r[4] == 0:
                down_now.append({"name": r[1], "location": r[2], "reason": r[5]})

        return {
            "newest_poll": latest_ts,
            "total_ups": len(status_rows),
            "ups_up": sum(1 for r in status_rows if r[4] == 1),
            "ups_down": len(down_now),
            "down_now": down_now,
            "window_down_polls_by_ups": [
                {"name": r[1], "down_polls": int(r[2])} for r in down_polls
            ],
            "devices": devices,
        }
    finally:
        conn.close()


def _build_temps_summary(db_path: Path, start_str: str,
                         warn_f: float = TEMP_WARN_F_DEFAULT,
                         bad_f: float = TEMP_BAD_F_DEFAULT,
                         stale_min: int = TEMP_STALE_MIN_DEFAULT):
    if not db_path.exists():
        return None
    conn = _open_ro(db_path)
    try:
        if not (_has_table(conn, "temp_readings") and _has_table(conn, "temp_devices")):
            return None
        newest_ts = conn.execute("SELECT MAX(ts) FROM temp_readings").fetchone()[0]
        if not newest_ts:
            return None

        newest_dt = datetime.strptime(newest_ts, "%Y-%m-%d %H:%M:%S")
        stale_cutoff = (newest_dt - timedelta(minutes=stale_min)).strftime("%Y-%m-%d %H:%M:%S")

        devices = conn.execute(
            "SELECT device_id, name, device_group, last_seen FROM temp_devices"
        ).fetchall()
        latest_by_id = {
            str(r[0]): (r[1], r[2])
            for r in conn.execute(
                "SELECT r.device_id, r.ts, r.temp_f FROM temp_readings r "
                "JOIN (SELECT device_id, MAX(ts) AS ts FROM temp_readings GROUP BY device_id) m "
                "  ON m.device_id = r.device_id AND m.ts = r.ts"
            ).fetchall()
        }
        window_by_id = {
            str(r[0]): (r[1], r[2], r[3], r[4], r[5])
            for r in conn.execute(
                "SELECT device_id, AVG(temp_f), MIN(temp_f), MAX(temp_f), "
                "SUM(temp_f >= ?), SUM(temp_f >= ?) FROM temp_readings "
                "WHERE ts >= ? AND temp_f IS NOT NULL GROUP BY device_id",
                (warn_f, bad_f, start_str),
            ).fetchall()
        }
        last_poll_errors = {}
        if _has_table(conn, "temp_poll_status"):
            lp_ts = conn.execute("SELECT MAX(collected_at) FROM temp_poll_status").fetchone()[0]
            if lp_ts:
                last_poll_errors = {
                    str(r[0]): r[1]
                    for r in conn.execute(
                        "SELECT device_id, error FROM temp_poll_status "
                        "WHERE collected_at = ? AND ok <> 1",
                        (lp_ts,),
                    ).fetchall()
                }

        critical, warning, offline, normal_temps = [], [], [], []
        by_group = {}
        hottest_list = []

        for dev_id, name, group, _ in devices:
            did = str(dev_id)
            label = name or did
            grp = group or "(no group)"
            latest = latest_by_id.get(did)
            win = window_by_id.get(did)
            g_stat = by_group.setdefault(grp, {"probes": 0, "reporting": 0, "critical": 0,
                                               "warning": 0, "temps": [], "max_window_f": None})
            g_stat["probes"] += 1
            if win and win[2] is not None:
                g_stat["max_window_f"] = max(g_stat["max_window_f"] or -999, float(win[2]))

            if not latest or latest[0] < stale_cutoff or latest[1] is None:
                offline.append({
                    "name": label,
                    "group": grp,
                    "last_reading": latest[0] if latest else "never",
                    "last_poll_error": last_poll_errors.get(did),
                })
                continue

            cur_ts, cur_f = latest[0], float(latest[1])
            g_stat["reporting"] += 1
            g_stat["temps"].append(cur_f)
            item = {
                "name": label,
                "group": grp,
                "temp_f": _round1(cur_f),
                "window_avg_f": _round1(win[0]) if win else None,
                "window_high_f": _round1(win[2]) if win else None,
                "window_warn_samples": int(win[3] or 0) if win else 0,
                "window_crit_samples": int(win[4] or 0) if win else 0,
            }
            hottest_list.append(item)
            if cur_f >= bad_f:
                g_stat["critical"] += 1
                critical.append(item)
            elif cur_f >= warn_f:
                g_stat["warning"] += 1
                warning.append(item)
            else:
                normal_temps.append(cur_f)

        all_live_temps = [x["temp_f"] for x in hottest_list if x["temp_f"] is not None]
        hottest_list.sort(key=lambda x: x["temp_f"] if x["temp_f"] is not None else -999, reverse=True)
        group_summary = {
            g: {
                "probes": s["probes"],
                "reporting": s["reporting"],
                "critical": s["critical"],
                "warning": s["warning"],
                "avg_now_f": _round1(sum(s["temps"]) / len(s["temps"])) if s["temps"] else None,
                "max_now_f": _round1(max(s["temps"])) if s["temps"] else None,
                "window_peak_f": _round1(s["max_window_f"]),
            }
            for g, s in sorted(by_group.items())
        }

        return {
            "newest_reading": newest_ts,
            "thresholds_f": {"warning": warn_f, "critical": bad_f},
            "total_probes": len(devices),
            "reporting_now": len(all_live_temps),
            "offline_count": len(offline),
            "critical_count": len(critical),
            "warning_count": len(warning),
            "avg_now_f": _round1(sum(all_live_temps) / len(all_live_temps)) if all_live_temps else None,
            "critical_probes": critical,
            "warning_probes": warning,
            "offline_probes": offline[:15],
            "hottest_probes": hottest_list[:10],
            "by_group": group_summary,
        }
    finally:
        conn.close()


def build_sanitized_context(
    master_db: Path,
    central_db: Path,
    ups_db: Path,
    temps_db: Path,
    scopes=("Wi-Fi", "UPS", "Temperatures"),
    window_days: int = 1,
    temp_warn_f: float = TEMP_WARN_F_DEFAULT,
    temp_bad_f: float = TEMP_BAD_F_DEFAULT,
    temp_stale_min: int = TEMP_STALE_MIN_DEFAULT,
):
    """Build a strictly PII-free summary dict from the local SQLite databases."""
    now = datetime.now()
    start_str = (now - timedelta(days=max(1, int(window_days)))).strftime("%Y-%m-%d %H:%M:%S")
    scope_set = set(scopes)

    ctx = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "window_days": int(window_days),
        "pii_policy": "Aggregated metrics and infrastructure status only; MAC addresses, usernames, client/host names, and emails are excluded and redacted.",
    }
    if "Wi-Fi" in scope_set:
        wifi = {}
        m = _build_wifi_source_summary(master_db, start_str, is_central=False)
        c = _build_wifi_source_summary(central_db, start_str, is_central=True)
        if m:
            wifi["aruba_master"] = m
        if c:
            wifi["aruba_central"] = c
        if wifi:
            ctx["wifi"] = wifi
    if "UPS" in scope_set:
        ups = _build_ups_summary(ups_db, start_str)
        if ups:
            ctx["ups"] = ups
    if "Temperatures" in scope_set:
        temps = _build_temps_summary(
            temps_db, start_str, warn_f=temp_warn_f, bad_f=temp_bad_f, stale_min=temp_stale_min
        )
        if temps:
            ctx["temperatures"] = temps

    # Layer 2 defense-in-depth scrub on the entire dict
    return sanitize_payload(ctx)


def format_context_prompt(user_message: str, context: dict) -> str:
    """Combine a scrubbed user question with the compact PII-free monitoring context."""
    compact_json = json.dumps(context, separators=(",", ":"))
    return (
        f"{user_message}\n\n"
        f"[NETWORK_MONITORING_DATA_NO_PII]\n{compact_json}\n[/NETWORK_MONITORING_DATA_NO_PII]"
    )


# --------------------------------------------------------------------------- #
# Microsoft Copilot Studio Direct Line 3.0 Client
# --------------------------------------------------------------------------- #
def require_https(url: str, what: str) -> str:
    url = str(url or "").strip().rstrip("/")
    if not url:
        raise CopilotError(f"The {what} is empty.")
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1"):
        return url
    raise CopilotError(f"The {what} must use https:// (got: {url}).")


def resolve_ca_bundle(ca_bundle):
    if not ca_bundle:
        return True
    path = Path(str(ca_bundle))
    if not path.is_absolute():
        path = HERE / path
    if not path.is_file():
        raise CopilotError(f"Copilot ca_bundle file does not exist: {path}")
    return str(path)


def _retry_delay(attempt, response=None):
    if response is not None:
        ra = response.headers.get("Retry-After", "").strip()
        if ra.isdigit():
            return min(15, max(1, int(ra)))
        if ra:
            try:
                when = parsedate_to_datetime(ra)
                if when.tzinfo:
                    wait = int((when - datetime.now(timezone.utc)).total_seconds()) + 1
                    return min(15, max(1, wait))
            except (TypeError, ValueError):
                pass
    return min(15, 2 ** (attempt - 1)) + random.uniform(0, 0.5)


def _extract_card_text(attachment: dict) -> list[str]:
    """Pull readable text/facts from Adaptive Cards or Hero/Thumbnail cards."""
    content = attachment.get("content")
    if not isinstance(content, dict):
        return []
    lines = []
    if content.get("title"):
        lines.append(f"**{content['title']}**")
    if content.get("subtitle"):
        lines.append(str(content["subtitle"]))
    if content.get("text"):
        lines.append(str(content["text"]))

    def _walk(items):
        for el in items or []:
            if not isinstance(el, dict):
                continue
            t = el.get("type")
            if t == "TextBlock" and el.get("text"):
                lines.append(str(el["text"]))
            elif t == "FactSet":
                for fact in el.get("facts") or []:
                    if isinstance(fact, dict) and (fact.get("title") or fact.get("value")):
                        lines.append(f"- **{fact.get('title', '')}**: {fact.get('value', '')}")
            for child_key in ("items", "columns", "body"):
                if isinstance(el.get(child_key), list):
                    _walk(el[child_key])

    _walk(content.get("body"))
    return lines


def _extract_activity_reply(activity: dict) -> str:
    parts = []
    text = (activity.get("text") or "").strip()
    if text:
        parts.append(text)
    for att in activity.get("attachments") or []:
        if isinstance(att, dict):
            parts.extend(_extract_card_text(att))
    return "\n\n".join(p for p in parts if p).strip()


class DirectLineClient:
    """Stateful Microsoft Copilot Studio Direct Line v3 client for one chat session."""

    def __init__(
        self,
        direct_line_secret: str = "",
        token_endpoint: str = "",
        base_url: str = DEFAULT_DIRECT_LINE_URL,
        ca_bundle=None,
        poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
        user_id: str = "dashboard-user",
    ):
        if not (direct_line_secret or token_endpoint):
            raise CopilotError(
                "Copilot Studio is not configured. Set direct_line_secret or token_endpoint "
                "under [copilot] in .streamlit/secrets.toml."
            )
        self.secret = str(direct_line_secret or "").strip()
        self.token_endpoint = require_https(token_endpoint, "token_endpoint") if token_endpoint else ""
        self.base_url = require_https(base_url or DEFAULT_DIRECT_LINE_URL, "base_url")
        self.verify = resolve_ca_bundle(ca_bundle)
        self.poll_timeout_s = max(5.0, float(poll_timeout_s))
        self.user_id = user_id

        self.conversation_id = None
        self.token = None
        self.token_expires_at = 0.0
        self.watermark = None
        self.seen_activity_ids = set()

        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })

    def close(self):
        self.session.close()

    def _request(self, method: str, url: str, headers=None, json_body=None, params=None):
        last_err = "no attempt made"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self.session.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body,
                    params=params,
                    timeout=TIMEOUT_S,
                    verify=self.verify,
                    allow_redirects=False,
                )
            except requests.exceptions.SSLError as e:
                raise CopilotError(
                    f"TLS certificate verification failed for Copilot Studio ({type(e).__name__}). "
                    "Set ca_bundle under [copilot] in .streamlit/secrets.toml if a corporate proxy "
                    "re-signs HTTPS."
                )
            except requests.RequestException as e:
                last_err = type(e).__name__
                if attempt < MAX_ATTEMPTS:
                    time.sleep(_retry_delay(attempt))
                continue

            if 300 <= resp.status_code < 400:
                raise CopilotError(
                    f"Copilot Studio endpoint redirected unexpectedly (HTTP {resp.status_code}). "
                    "Check base_url / token_endpoint in .streamlit/secrets.toml."
                )
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {resp.status_code}"
                if attempt < MAX_ATTEMPTS:
                    time.sleep(_retry_delay(attempt, resp))
                continue
            if resp.status_code in (401, 403):
                raise CopilotError(
                    f"Copilot Studio rejected authentication (HTTP {resp.status_code}). "
                    "Check direct_line_secret or token_endpoint in .streamlit/secrets.toml."
                )
            if resp.status_code >= 400:
                raise CopilotError(f"Copilot Studio returned HTTP {resp.status_code}.")
            try:
                return resp.json() if resp.content else {}
            except ValueError:
                raise CopilotError("Copilot Studio returned a non-JSON response.")
        raise CopilotError(f"Could not reach Copilot Studio after {MAX_ATTEMPTS} attempts ({last_err}).")

    def start_conversation(self):
        """Start a new Direct Line conversation (via Copilot Studio token_endpoint or secret)."""
        self.watermark = None
        self.seen_activity_ids.clear()

        if self.token_endpoint:
            # Copilot Studio Token Endpoint returns a short-lived Direct Line token (and optionally conversationId)
            tok_data = self._request("GET", self.token_endpoint)
            token = tok_data.get("token")
            if not token:
                raise CopilotError("Copilot Studio token_endpoint did not return a token.")
            ttl = int(tok_data.get("expires_in") or 1800)
            self.token = token
            self.token_expires_at = time.time() + max(60, ttl - 120)
            if tok_data.get("conversationId"):
                self.conversation_id = tok_data["conversationId"]
                return self.conversation_id
            conv = self._request(
                "POST",
                f"{self.base_url}/conversations",
                headers={"Authorization": f"Bearer {self.token}"},
            )
        else:
            conv = self._request(
                "POST",
                f"{self.base_url}/conversations",
                headers={"Authorization": f"Bearer {self.secret}"},
            )

        self.conversation_id = conv.get("conversationId")
        self.token = conv.get("token") or self.token
        ttl = int(conv.get("expires_in") or 1800)
        self.token_expires_at = time.time() + max(60, ttl - 120)
        if not self.conversation_id or not self.token:
            raise CopilotError("Direct Line did not return a conversationId and token.")
        return self.conversation_id

    def _ensure_session(self):
        if not self.conversation_id or not self.token:
            self.start_conversation()
            return
        if time.time() >= self.token_expires_at:
            try:
                refreshed = self._request(
                    "POST",
                    f"{self.base_url}/tokens/refresh",
                    headers={"Authorization": f"Bearer {self.token}"},
                )
                if refreshed.get("token"):
                    self.token = refreshed["token"]
                    ttl = int(refreshed.get("expires_in") or 1800)
                    self.token_expires_at = time.time() + max(60, ttl - 120)
                    return
            except CopilotError:
                pass
            # Fall back to a clean new conversation if token refresh was rejected
            self.start_conversation()

    def ask(self, user_text: str, sanitized_context: dict = None, include_context_in_text: bool = True):
        """Send a PII-scrubbed user message + sanitized monitoring context and poll for reply.
        Returns (reply_text, redacted_categories)."""
        clean_prompt, redacted = sanitize_text(user_text)
        clean_prompt = clean_prompt.strip()
        if not clean_prompt:
            raise CopilotError("Please enter a question to ask Copilot.")

        safe_ctx = sanitize_payload(sanitized_context) if sanitized_context else None
        outbound_text = (
            format_context_prompt(clean_prompt, safe_ctx)
            if (safe_ctx and include_context_in_text)
            else clean_prompt
        )
        # Final safety scrub over the combined outbound text
        outbound_text, extra_redacted = sanitize_text(outbound_text)
        redacted = list(dict.fromkeys([*redacted, *extra_redacted]))

        self._ensure_session()
        auth_headers = {"Authorization": f"Bearer {self.token}"}
        activity = {
            "type": "message",
            "from": {"id": self.user_id, "name": "Dashboard User"},
            "locale": "en-US",
            "text": outbound_text,
        }
        if safe_ctx:
            activity["channelData"] = {"networkContext": safe_ctx}

        sent = self._request(
            "POST",
            f"{self.base_url}/conversations/{self.conversation_id}/activities",
            headers=auth_headers,
            json_body=activity,
        )
        if sent.get("id"):
            self.seen_activity_ids.add(sent["id"])

        replies = self._poll_replies(auth_headers)
        if not replies:
            raise CopilotError(
                f"Copilot Studio did not respond within {int(self.poll_timeout_s)} seconds."
            )
        return "\n\n".join(replies), redacted

    def _poll_replies(self, auth_headers: dict) -> list[str]:
        deadline = time.monotonic() + self.poll_timeout_s
        interval = 0.5
        replies = []

        while time.monotonic() < deadline:
            params = {"watermark": self.watermark} if self.watermark is not None else None
            data = self._request(
                "GET",
                f"{self.base_url}/conversations/{self.conversation_id}/activities",
                headers=auth_headers,
                params=params,
            )
            if data.get("watermark") is not None:
                self.watermark = str(data["watermark"])

            saw_typing = False
            for act in data.get("activities") or []:
                if not isinstance(act, dict):
                    continue
                act_id = act.get("id")
                if act_id and act_id in self.seen_activity_ids:
                    continue
                if act_id:
                    self.seen_activity_ids.add(act_id)
                sender_id = (act.get("from") or {}).get("id")
                if sender_id == self.user_id:
                    continue
                act_type = act.get("type")
                if act_type == "typing":
                    saw_typing = True
                    continue
                if act_type == "message":
                    text = _extract_activity_reply(act)
                    if text:
                        replies.append(text)

            if replies:
                return replies
            sleep_s = 0.75 if saw_typing else interval
            time.sleep(min(sleep_s, max(0.05, deadline - time.monotonic())))
            interval = min(2.0, interval * 1.25)
        return replies
