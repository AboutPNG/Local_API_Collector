"""Launch a private, project-local Grafana instance. Requires only Python's stdlib."""
import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import webbrowser
import zipfile
from contextlib import closing
from pathlib import Path

import build_db
from grafana_local.dashboards import PLUGIN, SOURCES, dashboards

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".grafana"
VERSION = "13.4.1"
BUILD = "50820429376"
SHA256 = {
    "linux": "b5b19a018c5cd20bb94b6fdbe248a1572a04a51b060e9cf4ee16275ccc8f32ba",
    "windows": "01e7d5df278d1da4d50d26c22dc32d384723cdde177685500e3e2d8fe56a5dbc",
}
PLUGIN_VERSION = "4.1.3"
PLUGIN_SHA256 = "bab71b796ecbb230bfe0fa66c32cde8693f4e014db24724c9c14702ff653d7ee"
DATABASES = {"master": build_db.DB_PATH, "central": build_db.CENTRAL_DB_PATH,
             "ups": build_db.UPS_DB_PATH, "temps": build_db.TEMPS_DB_PATH}


def fetch(url, path, expected):
    path.parent.mkdir(exist_ok=True)
    if not path.exists():
        print(f"Downloading {url}", flush=True)
        with urllib.request.urlopen(url, timeout=90) as src, path.with_suffix(".part").open("wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        path.with_suffix(".part").replace(path)
    digest = hashlib.sha256()
    with path.open("rb") as src:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        path.unlink()
        raise SystemExit(f"SHA-256 mismatch for {path.name}. Removed download. Check your connection and retry.")
    return path


def install():
    system = platform.system().lower()
    if system not in SHA256 or platform.machine().lower() not in ("x86_64", "amd64"):
        raise SystemExit("The portable installer supports x64 Linux and Windows.")
    downloads = STATE / "downloads"
    home = STATE / f"grafana-{VERSION}"
    binary = home / "bin" / ("grafana.exe" if system == "windows" else "grafana")
    plugins = STATE / f"plugins-{PLUGIN_VERSION}"
    if not binary.exists():
        url = f"https://dl.grafana.com/grafana/release/{VERSION}/grafana_{VERSION}_{BUILD}_{system}_amd64.tar.gz"
        archive = fetch(url, downloads / f"grafana-{VERSION}-{system}.tar.gz", SHA256[system])
        with tempfile.TemporaryDirectory(dir=STATE) as tmp, tarfile.open(archive) as package:
            # Only regular files from the pinned, checksum-verified distribution.
            for entry in package:
                if entry.isfile() and (Path(tmp) / entry.name).resolve().is_relative_to(Path(tmp)):
                    package.extract(entry, tmp)
            (Path(tmp) / home.name).rename(home)
        archive.unlink()
    if not plugins.exists():
        url = f"https://grafana.com/api/plugins/{PLUGIN}/versions/{PLUGIN_VERSION}/download"
        archive = fetch(url, downloads / f"sqlite-{PLUGIN_VERSION}-{system}.zip", PLUGIN_SHA256)
        with tempfile.TemporaryDirectory(dir=STATE) as tmp, zipfile.ZipFile(archive) as package:
            package.extractall(tmp)
            if system == "linux":
                (Path(tmp) / PLUGIN / "gpx_sqlite-datasource_linux_amd64").chmod(0o755)
            plugins.mkdir()
            (Path(tmp) / PLUGIN).rename(plugins / PLUGIN)
        archive.unlink()
    return binary, plugins


def prepare_databases(paths):
    """Use the ingest schema even for optional sources that haven't polled yet."""
    for source, path in paths.items():
        if path.exists():
            required = {"master": {"snapshots", "ap_status"}, "central": {"snapshots", "ap_stats"},
                        "ups": {"ups_status", "ups_sensors"}, "temps": {"temp_readings", "temp_poll_status"}}
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if required[source] <= tables:
                    continue
        connect = {"ups": build_db.connect_ups, "temps": build_db.connect_temps}.get(source, build_db.connect)
        with build_db.build_lock(path), closing(connect(path)) as conn:
            if source == "master":
                conn.executescript(build_db.AP_STATUS_SCHEMA)
            elif source == "central":
                conn.executescript(build_db.METRICS_SCHEMA)


def write_config(path, data):
    # JSON is a subset of YAML. Quoted paths also work with spaces and backslashes.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def provision(folder, paths, demo):
    config = folder / "provisioning"
    boards = folder / "dashboards"
    sources = [
        {"name": SOURCES[key], "uid": "collector-" + key, "type": PLUGIN, "access": "proxy",
         "editable": False, "jsonData": {"path": path.as_posix().replace("$", "$$"),
         "pathOptions": "_pragma=query_only(1)&_pragma=busy_timeout(5000)", "attachLimit": 0}}
        for key, path in paths.items()
    ]
    write_config(config / "datasources" / "collector.yaml", {"apiVersion": 1, "datasources": sources})
    for board in dashboards(demo):
        write_config(boards / (board["uid"] + ".json"), board)
    provider = {"name": "Collector", "type": "file", "folder": "Local API Collector",
                "allowUiUpdates": False, "disableDeletion": True,
                "options": {"path": boards.as_posix().replace("$", "$$")}}
    write_config(config / "dashboards" / "collector.yaml", {"apiVersion": 1, "providers": [provider]})
    for name in ("alerting", "plugins", "access-control"):
        (config / name).mkdir(exist_ok=True)


def secret(path):
    if not path.exists():
        with path.open("x", encoding="ascii") as dst:
            path.chmod(0o600)
            dst.write(secrets.token_hex(24) + "\n")
    return path.read_text(encoding="ascii").strip()


def run(args, *, stop_event=None, on_ready=None):
    demo = args.demo
    folder = STATE / ("demo" if demo else "live")
    port = args.port or (3001 if demo else 3000)
    url = f"http://127.0.0.1:{port}"
    with socket.socket() as check:
        try:
            check.bind(("127.0.0.1", port))
        except OSError:
            raise SystemExit(f"Port {port} unavailable. If Grafana is running open {url}, or use --port.")
    STATE.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(exist_ok=True)
    (folder / "data").mkdir(exist_ok=True)
    (folder / "logs").mkdir(exist_ok=True)
    binary, plugins = install()
    paths = DATABASES
    if demo:
        from grafana_local.demo import populate
        paths = {key: folder / path.name for key, path in DATABASES.items()}
    prepare_databases(paths)
    if demo:
        populate(paths)
    provision(folder, paths, demo)
    password = folder / "initial-password.txt"
    settings = {
        "PATHS_DATA": folder / "data", "PATHS_LOGS": folder / "logs",
        "PATHS_PROVISIONING": folder / "provisioning", "PATHS_PLUGINS": plugins,
        "SERVER_HTTP_ADDR": "127.0.0.1", "SERVER_HTTP_PORT": port, "SERVER_ROOT_URL": url,
        "USERS_HOME_PAGE": "/d/collector-overview/overview",
        "SECURITY_ADMIN_PASSWORD": secret(password), "SECURITY_SECRET_KEY": secret(folder / "secret.key"),
        "AUTH_LOGIN_COOKIE_NAME": "collector_" + folder.name,
        "AUTH_ANONYMOUS_ENABLED": str(demo).lower(), "AUTH_ANONYMOUS_ORG_ROLE": "Viewer",
        "USERS_ALLOW_SIGN_UP": "false", "ANALYTICS_REPORTING_ENABLED": "false",
        "ANALYTICS_CHECK_FOR_UPDATES": "false", "ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false",
        "PLUGINS_PREINSTALL_DISABLED": "true", "PLUGINS_PUBLIC_KEY_RETRIEVAL_DISABLED": "true",
        "LOG_LEVEL": "warn",
    }
    # Keep ambient Grafana settings and collector API secrets out of the server.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("GF_", "ARUBA_", "CENTRAL_", "LIBRENMS_", "TEMPS_", "WIFI_"))}
    env.update({"GF_" + k: str(v) for k, v in settings.items()})
    print(f"{'DEMO - synthetic data' if demo else 'Local API Collector'}  {url}", flush=True)
    if not demo:
        print(f"Sign in as admin. Initial password stored in {password}", flush=True)
        if not any(p.exists() for p in (ROOT / "master_config.json", ROOT / "central_config.json",
                                       ROOT / "librenms_config.json", ROOT / "temps_config.json")):
            print("For new data, configure your sources and run Timer.py. See README.md.", flush=True)
    if stop_event is None:
        print("Press Ctrl+C to stop Grafana.", flush=True)
    options = {}
    if stop_event is not None:
        env["GF_LOG_MODE"] = "file"
        options.update(creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    with subprocess.Popen([binary, "server"], cwd=binary.parents[1], env=env, **options) as server:
        try:
            if not args.no_browser or on_ready:
                for _ in range(240):
                    if server.poll() is not None or (stop_event and stop_event.is_set()):
                        break
                    try:
                        with urllib.request.urlopen(url + "/api/health", timeout=1):
                            pass
                    except OSError:
                        time.sleep(0.5)
                        continue
                    if not args.no_browser:
                        webbrowser.open(url)
                    if on_ready:
                        on_ready()
                    break
                else:
                    if stop_event is not None:
                        raise RuntimeError("Grafana failed its startup check. See .grafana/live/logs.")
            if stop_event is not None:
                while server.poll() is None:
                    if stop_event.wait(1):
                        return 0
                raise RuntimeError(f"Grafana exited with code {server.returncode}. See .grafana/live/logs.")
            while demo and server.poll() is None:
                try:
                    server.wait(timeout=900)
                except subprocess.TimeoutExpired:
                    populate(paths)
            return server.wait()
        except KeyboardInterrupt:
            if server.poll() is None:
                server.terminate()
            server.wait()
            return 0
        finally:
            if server.poll() is None:
                server.terminate()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="isolated sample data and local guest viewing")
    parser.add_argument("--port", type=int, help="default 3000, or 3001 in demo mode")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    sys.exit(run(parser.parse_args()))
