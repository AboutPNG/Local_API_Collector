"""Dashboard contract tests. No Grafana install, network or collector credentials needed."""
import json
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
import sqlite3
import tempfile
import unittest

from build_db import TS_FMT, ingest, ingest_ups, ingest_temps
from grafana_local.dashboards import dashboards, HOTTEST, PROBES
from grafana_local.demo import populate
from start_grafana import DATABASES, prepare_databases, provision


class GrafanaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = {k: self.root / v.name for k, v in DATABASES.items()}
        prepare_databases(self.paths)
        self.end = datetime.now().replace(microsecond=0)
        self.bounds = {"__from": int((self.end - timedelta(days=1)).timestamp()) * 1000,
                       "__to": int(self.end.timestamp()) * 1000}

    def run_sql(self, source, sql):
        with closing(sqlite3.connect(self.paths[source].as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, self.bounds).fetchall()

    def test_dashboard_queries(self):
        for demo in (False, True):
            if demo:
                populate(self.paths)
            pages = dashboards(demo)
            self.assertEqual(len({page["uid"] for page in pages}), 5)
            for page in pages:
                self.assertEqual(page["title"].startswith("DEMO"), demo)
                for panel in page["panels"]:
                    for target in panel["targets"]:
                        source = target["datasource"]["uid"].removeprefix("collector-")
                        with self.subTest(source=source, title=panel["title"], demo=demo):
                            rows = self.run_sql(source, target["rawQueryText"])
                            if demo:
                                self.assertTrue(rows)
                            if target["timeColumns"]:
                                times = [row[0] for row in rows]
                                self.assertEqual(times, sorted(times))
                                for ts in times:
                                    self.assertLessEqual(ts * 1000, self.bounds["__to"])
                                    self.assertGreaterEqual(ts * 1000, self.bounds["__from"] - 300000)

    def test_provisioning(self):
        provision(self.root, self.paths, False)
        config = self.root / "provisioning" / "datasources" / "collector.yaml"
        sources = json.loads(config.read_text(encoding="utf-8"))["datasources"]
        self.assertEqual(len(sources), 4)
        for ds in sources:
            self.assertFalse(ds["editable"])
            opts = ds["jsonData"]
            self.assertIn("query_only(1)", opts["pathOptions"])
            self.assertEqual(opts["attachLimit"], 0)
            self.assertIn(Path(opts["path"]), self.paths.values())
        self.assertEqual(len(list((self.root / "dashboards").glob("*.json"))), 5)

    def test_collector_files_reach_overview(self):
        stamp = self.end.strftime("%Y%m%d_%H%M%S")
        with redirect_stdout(StringIO()):
            for source, key in (("master", "MAC"), ("central", "macAddress")):
                data = self.root / source
                data.mkdir()
                client = {key: "02:00:00:00:00:01"}
                (data / f"{stamp}.txt").write_text(json.dumps([client, client]), encoding="utf-8")
                ingest(data, self.paths[source], workers=1, batch_files=1, gap_minutes=60, source=source)
            ups = [{"device_id": n, "status": status} for n, status in enumerate([1, 1, 0, None])]
            (self.root / f"ups_{stamp}.json").write_text(json.dumps({"devices": ups}), encoding="utf-8")
            ingest_ups(self.root, self.paths["ups"])
            sample = {"pollTime": int(self.end.timestamp()), "oid0_1": 0, "oid1_1": 79}
            temps = {"devices": [{"device_id": "A", "ok": True, "data": [sample]}]}
            (self.root / f"temps_{stamp}.json").write_text(json.dumps(temps), encoding="utf-8")
            ingest_temps(self.root, self.paths["temps"])
        for panel, expected in zip(dashboards()[0]["panels"], (1, 1, 2, 79)):
            target = panel["targets"][0]
            source = target["datasource"]["uid"].removeprefix("collector-")
            self.assertEqual(self.run_sql(source, target["rawQueryText"])[-1][-1], expected)

    def test_zero_poll_is_not_missing_and_restart_preserves_history(self):
        ts = self.end.strftime(TS_FMT)
        with closing(sqlite3.connect(self.paths["master"])) as db, db:
            db.execute("INSERT INTO snapshots VALUES (?,0)", (ts,))
            db.execute("INSERT INTO snapshots VALUES (?,30)", ((self.end - timedelta(days=2)).strftime(TS_FMT),))
        prepare_databases(self.paths)
        query = dashboards()[0]["panels"][0]["targets"][0]["rawQueryText"]
        self.assertEqual(self.run_sql("master", query), [(int(self.end.timestamp()), 0)])
        self.assertEqual(self.run_sql("master", "SELECT count(*) FROM snapshots"), [(2,)])

    def test_stale_and_missing_probes_excluded_from_hottest(self):
        poll = self.end.strftime(TS_FMT)
        with closing(sqlite3.connect(self.paths["temps"])) as db, db:
            for name, minutes, value in [("hot", 3, 92), ("cold", 1, 68), ("old", 31, 105), ("missing", 0, None)]:
                db.execute("INSERT INTO temp_devices VALUES (?,?,?,?)", (name, name, "North", poll))
                db.execute("INSERT INTO temp_poll_status VALUES (?,?,?,NULL)", (poll, name, value is not None))
                if value is not None:
                    ts = (self.end - timedelta(minutes=minutes)).strftime(TS_FMT)
                    db.execute("INSERT INTO temp_readings VALUES (?,?,?)", (name, ts, value))
        self.assertEqual(self.run_sql("temps", HOTTEST), [(92,)])
        states = dict(self.run_sql("temps", PROBES + " SELECT device_id,state FROM probes"))
        self.assertEqual(states["old"], "Stale")
        self.assertEqual(states["missing"], "Missing")
