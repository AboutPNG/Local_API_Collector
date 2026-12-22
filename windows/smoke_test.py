"""Exercise the actual installer only on a clean Windows CI runner."""
import base64
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from urllib.request import Request, urlopen

if os.name != "nt" or os.environ.get("GITHUB_ACTIONS") != "true":
    raise SystemExit("Run on a disposable Windows GitHub Actions runner.")

root = Path(os.environ["LOCALAPPDATA"]) / "Local API Collector"
if root.exists():
    raise SystemExit("The smoke test requires a clean install location.")
os.environ["COLLECTOR_GRAFANA_PORT"] = "31379"
url = "http://127.0.0.1:31379/api/"
installer, = Path("dist").resolve().glob("*.exe")
snapshot = root / "data" / "global_user_tables_2025-01-02_12-00.txt"
snapshot.parent.mkdir(parents=True)
snapshot.write_text('[{"MAC":"02:00:00:00:00:01"}]', encoding="ascii")
old = time.time() - 9 * 86400
os.utime(snapshot, (old, old))
subprocess.run([installer, "/S"], timeout=600, check=True)
try:
    for _ in range(150):
        try:
            with urlopen(url + "health", timeout=2) as response:
                if json.load(response)["database"] == "ok" and not snapshot.exists():
                    break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("Grafana or the first collection did not finish.")
    startup = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup"
    assert (startup / "Local API Collector.lnk").is_file()
    with sqlite3.connect(root / "wifi_clients.db") as db:
        assert db.execute("SELECT clients FROM snapshots").fetchall() == [(1,)]
    password = (root / ".grafana/live/initial-password.txt").read_text().strip()
    auth = base64.b64encode(f"admin:{password}".encode()).decode()

    def api(endpoint):
        with urlopen(Request(url + endpoint, headers={"Authorization": "Basic " + auth}), timeout=15) as r:
            return json.load(r)

    assert len(api("search?type=dash-db")) == 5
    for name in ("master", "central", "ups", "temps"):
        assert api(f"datasources/uid/collector-{name}/health")["status"] == "OK"
    print("Verified five dashboards, four data sources, sign-in startup and retained SQLite history.")
finally:
    for path in (root / "logs").glob("*.log"):
        print(path.read_text(encoding="utf-8")[-2000:])
    subprocess.run([root / "runtime/pythonw.exe", root / "windows_app.py", "stop"], timeout=45, check=True)
try:
    urlopen(url + "health", timeout=2)
except OSError:
    print("Grafana stopped.")
else:
    raise RuntimeError("Grafana still running after stop")
