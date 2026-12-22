from contextlib import closing, redirect_stdout
from datetime import datetime
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import build_db
import Timer
from retention import WEEK, cleanup


class RetentionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = int(time.time())
        self.old = self.now - WEEK - 1
        self.stamp = datetime.fromtimestamp(self.old).strftime("%Y-%m-%d_%H-%M-%S")
        self.master = self.root / "wifi_clients.db"

    def write(self, name, content, mtime=None):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        when = self.old if mtime is None else mtime
        os.utime(path, (when, when))
        return path

    def clean(self):
        return cleanup(self.root, now=self.now, log=lambda _: None)

    def test_all_six_exports_require_committed_imports(self):
        paths = [
            self.write(f"data/global_user_tables_{self.stamp}.txt", '[{"MAC":"02:00:00:00:00:01"}]'),
            self.write(f"data/ap_status/master_aps_{self.stamp}.json", '{"aps":[{"name":"AP","status":"Up"}]}'),
            self.write(f"data_central/central_clients_{self.stamp}.txt", "[]"),
            self.write(f"data_central/metrics/central_metrics_{self.stamp}.json", '{"aps":[{"serialNumber":"1"}]}'),
            self.write(f"data_librenms/ups_{self.stamp}_123.json", '{"devices":[{"device_id":1,"status":1}]}'),
            self.write(f"data_temps/temps_{self.stamp}.json", json.dumps({"devices":[
                {"device_id":"p", "ok":True, "data":[{"pollTime":self.old, "oid0_1":75}]}]})),
        ]
        self.assertEqual(self.clean(), 0)
        central = self.root / "central_clients.db"
        with redirect_stdout(StringIO()):
            build_db.ingest(self.root / "data", self.master, 1, 5, 60)
            build_db.ingest_ap_status(self.root / "data", self.master)
            build_db.ingest(self.root / "data_central", central, 1, 5, 60, "central")
            build_db.ingest_metrics(self.root / "data_central", central)
            build_db.ingest_ups(self.root / "data_librenms", self.root / "ups.db")
            build_db.ingest_temps(self.root / "data_temps", self.root / "temps.db")
        self.assertEqual(self.clean(), 6)
        self.assertFalse(any(p.exists() for p in paths))
        self.assertEqual(self.clean(), 0)
        for db, table in [(self.master, "snapshots"), (central, "ap_stats"),
                          (self.root / "ups.db", "ups_status"), (self.root / "temps.db", "temp_readings")]:
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)

    def test_preserve_failed_skipped_changed_and_unrelated_files(self):
        bad = self.write(f"data/global_user_tables_{self.stamp}.txt", "invalid")
        skipped = self.write("data/global_user_tables_2022-01-01_00-00.txt", "[]")
        changed = self.write("data/global_user_tables_2023-01-01_00-00.txt", "[]")
        other = self.write("data/notes.txt", "[]")
        with redirect_stdout(StringIO()):
            build_db.ingest(self.root / "data", self.master, 1, 5, 60)
        with closing(sqlite3.connect(self.master)) as db, db:
            db.execute("DELETE FROM snapshots WHERE snapshot_ts='2022-01-01 00:00:00'")
        self.write(changed.relative_to(self.root), "new content")
        self.assertEqual(self.clean(), 0)
        self.assertTrue(all(p.is_file() for p in (bad, skipped, changed, other)))

    def test_log_boundary_and_scope(self):
        for name in ("logs/collector-2020-01-01.log", ".grafana/live/logs/grafana.log.2020-01-01.001",
                     ".grafana/demo/logs/grafana.log.1.gz"):
            self.write(name, "old")
        keep = [self.write("logs/boundary.log", "boundary", self.now - WEEK),
                self.write("logs/recent.log", "recent", self.now - 100),
                self.write("temp_devices/Main.txt", "example"),
                self.write(".grafana/live/initial-password.txt", "secret"),
                self.write("logs/readme.txt", "unrelated"), self.write("other/other.log", "unrelated")]
        self.assertEqual(self.clean(), 3)
        self.assertTrue(all(p.exists() for p in keep))

    def test_linked_folders_are_excluded(self):
        victim = self.write("other/other.log", "unrelated")
        try:
            (self.root / "logs").symlink_to(victim.parent, target_is_directory=True)
        except OSError:
            self.skipTest("Creating symlinks requires permission")
        self.assertEqual(self.clean(), 0)
        self.assertTrue(victim.exists())

    def test_immediate_poll_then_cleanup(self):
        stop = threading.Event()
        with patch.object(Timer, "Run_Pipelines", side_effect=stop.set) as poll, \
                patch.object(Timer, "cleanup") as expire, redirect_stdout(StringIO()):
            Timer.main(immediate=True, stop=stop)
        poll.assert_called_once()
        expire.assert_called_once()
