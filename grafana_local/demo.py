"""Small synthetic installation for exercising Grafana without API credentials."""
from contextlib import closing
from datetime import datetime, timedelta
import math
import random
import sqlite3

from build_db import TS_FMT


def populate(paths):
    rng = random.Random(73)
    end = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=2)
    sites = ["North", "Library", "Commons", "East"]
    for source, path in paths.items():
        with closing(sqlite3.connect(path)) as conn, conn:
            execute = conn.execute
            # This function is used only on the four private demo databases.
            tables = {
                "master": ["snapshots", "snapshot_counts", "snapshot_role_counts", "client_sessions", "ap_status"],
                "central": ["snapshots", "snapshot_counts", "snapshot_role_counts", "client_sessions", "ap_stats",
                            "radio_stats", "client_health", "usage_samples", "onboarding_scores"],
                "ups": ["ups_status", "ups_sensors"],
                "temps": ["temp_devices", "temp_readings", "temp_poll_status"],
            }
            for table in tables[source]:
                execute("DELETE FROM " + table)
            polls = []
            for tick in range(96, -1, -1):
                at = end - timedelta(minutes=tick * 15)
                ts = at.strftime(TS_FMT)
                hour = at.hour + at.minute / 60
                load = math.exp(-((hour - 13) / 5)**2) + 0.22 * math.exp(-((hour - 20) / 2)**2)
                wave = math.sin(tick / 6)
                if source == "temps":
                    for i, site in enumerate(sites):
                        for j in range(2):
                            device = f"{site}-{j+1}"
                            ok = not (i == 3 and j == 1 and tick < 4)
                            execute("INSERT OR REPLACE INTO temp_devices VALUES (?,?,?,?)",
                                    (device, f"{site} IDF {j+1}", site, ts))
                            execute("INSERT INTO temp_poll_status VALUES (?,?,?,?)",
                                    (ts, device, ok, None if ok else "Timeout"))
                            if ok:
                                value = 67 + 2*i + j*3 + load*4 + 2*math.cos(tick/6+i) + rng.random()
                                if i == 1 and j == 1:
                                    value += max(0, 16 - tick*1.25)
                                execute("INSERT INTO temp_readings VALUES (?,?,?)", (device, ts, value))
                elif source == "ups":
                    for i, site in enumerate(sites):
                        up = not (i == 2 and 9 <= tick <= 12 or i == 3 and tick <= 1)
                        execute("""INSERT INTO ups_status
                            (snapshot_ts,device_id,name,location,is_up,status_reason,uptime_s,avail_1d,avail_7d,avail_30d)
                            VALUES (?,?,?,?,?,?,?,?,?,?)""",
                                (ts, i, site + " UPS", site, up, None if up else "ICMP",
                                 572400 + 86400*i - 900*tick, 100 if up else 98, 99.7, 99.9))
                        for j, (kind, value) in enumerate([("temperature", 20+i+wave+load*4),
                                                           ("humidity", 37+i*2-wave*3)]):
                            execute("""INSERT INTO ups_sensors
                                (snapshot_ts,sensor_id,device_id,sensor_class,descr,value,warn_high,limit_high)
                                VALUES (?,?,?,?,?,?,?,?)""",
                                    (ts, i*2+j, i, kind, "Room", value+rng.random() if up else None,
                                     27 if not j else 60, 32 if not j else 70))
                else:
                    central = source == "central"
                    total = 0
                    for i in range(24 if central else 16):
                        site = sites[i % 4]
                        ap = f"{site}-AP-{i+1:02}"
                        up = not (i == 5 and tick < 5 or i == 10 and 29 <= tick <= 36)
                        count = int((3 + 36*load + rng.uniform(-2,3)) * (0.6 + i%5/5)) if up else 0
                        total += count
                        for ssid, n in [("Staff", count - count//3), ("Guest", count//3)]:
                            if n:
                                execute("INSERT INTO snapshot_counts VALUES (?,?,?,?)", (ts, ap, ssid, n))
                        status = "ONLINE" if up else "OFFLINE"
                        if central:
                            execute("INSERT INTO ap_stats VALUES (?,?,?,?,?,?,?,?,?)",
                                    (ts, ap, ap, site, "AP-515", status, count, count+11, 37+i))
                            for radio, band in enumerate(["2.4 GHz", "5 GHz"]):
                                execute("""INSERT INTO radio_stats
                                    (snapshot_ts,serial,radio_number,ap_name,site_name,band,channel,
                                    status,channel_util,noise_floor,clients) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                                        (ts, ap, radio, ap, site, band, 36 if radio else 6, status,
                                         min(100, 6+count*1.3+rng.random()*15) if up else None,
                                         -92+rng.random()*4, count//2))
                        else:
                            execute("""INSERT INTO ap_status (snapshot_ts,ap_name,is_up,status,ap_group,model)
                                    VALUES (?,?,?,?,?,?)""", (ts, ap, up, "Up" if up else "Down", site, "AP-505"))
                    execute("INSERT INTO snapshots VALUES (?,?)", (ts, total))
                    polls.append((ts, total))
                    execute("""INSERT INTO snapshot_role_counts SELECT snapshot_ts,
                            CASE essid WHEN 'Guest' THEN 'Visitor' ELSE 'Employee' END,essid,sum(clients)
                            FROM snapshot_counts WHERE snapshot_ts=? GROUP BY essid""", (ts,))
                    if central:
                        for rating, n in [("Poor", total//35), ("Fair", total//7),
                                          ("Good", total-total//7-total//35)]:
                            execute("INSERT INTO client_health VALUES (?,?,?,?,?)",
                                    (ts, "(all sites)", "Wireless", rating, n))
                        execute("INSERT INTO usage_samples VALUES (?,?,?)",
                                (ts, total*rng.randint(30,50)*10**6, total*rng.randint(8,19)*10**6))
                        for stage in ("overall", "assoc", "auth", "dhcp", "dns"):
                            execute("INSERT INTO onboarding_scores VALUES (?,?,?)",
                                    (ts, stage, 99-rng.random()*4-3*load))
            for device in range(max((n for _, n in polls), default=0)):
                seen = [ts for ts, n in polls if device < n]
                execute("""INSERT INTO client_sessions (day,mac,first_seen,last_seen,snapshots_seen)
                           VALUES (?,?,?,?,?)""",
                        (seen[0][:10], f"demo-{device}", seen[0], seen[-1], len(seen)))
