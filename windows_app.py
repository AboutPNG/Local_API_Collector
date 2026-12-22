"""Per-user Windows startup, setup prompts and orderly shutdown."""
import argparse
import ctypes
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
import webbrowser

import Timer
import start_grafana

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".grafana"
STOP = STATE / "stop.request"
POLL = STATE / "poll.request"
PORT = int(os.environ.get("COLLECTOR_GRAFANA_PORT", "3000"))
URL = f"http://127.0.0.1:{PORT}/"
SOURCES = {
    "1": ("Aruba Master", "C_LOGS_v1.py"),
    "2": ("Aruba Central", "C_LOGS_central.py"),
    "3": ("LibreNMS UPS", "C_LOGS_librenms.py"),
    "4": ("PathSolutions temperatures", "C_LOGS_temps.py"),
}


class DailyLog:
    """Open on each write so yesterday's file never remains locked."""
    def write(self, text):
        path = ROOT / "logs" / f"collector-{datetime.now():%Y-%m-%d}.log"
        with path.open("a", encoding="utf-8") as stream:
            return stream.write(text)

    def flush(self):
        pass


def acquire(handle):
    import msvcrt
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def configure():
    print("Local API Collector | Source setup")
    print("Grafana login: admin. Find the initial password in the Start menu under Local API Collector.")
    print("Only configure the systems you use. Credentials stay in Windows Credential Manager.")
    while True:
        print()
        for key, (name, _) in SOURCES.items():
            print(f"  {key}  {name}")
        choice = input("Choose a source, or press Enter to finish: ").strip()
        if not choice:
            return
        if choice not in SOURCES:
            continue
        if choice == "4" and not any((ROOT / "temp_devices").glob("*.txt")):
            devices = ROOT / "temp_devices" / "Main.txt"
            devices.write_text("# Enter one probe per line as device_id:name\n", encoding="utf-8")
            print("Enter your probes in Notepad. Save the file before continuing.")
            os.startfile(str(devices))
            input("Press Enter when saved: ")
        result = subprocess.run([Timer.PYTHON, str(ROOT / SOURCES[choice][1]), "--setup"], cwd=ROOT)
        if result.returncode == 0:
            POLL.touch()
            print("Setup completed. The running collector will poll again shortly.")
        else:
            print("Setup did not complete. You can retry or choose another source.")


def prepare():
    import cryptography
    import keyring
    import requests
    import sqlite3

    print("Checking embedded Python, SQLite and Windows Credential Manager...")
    if not keyring.get_keyring().priority:
        raise RuntimeError("Windows Credential Manager is unavailable.")
    print("Installing Grafana and SQLite support. The first download is about 560 MB.")
    start_grafana.install()
    start_grafana.prepare_databases(start_grafana.DATABASES)
    print("Ready. Grafana and configured collectors will start now and at sign-in.")


def serve(action):
    stop, wake = threading.Event(), threading.Event()
    STOP.unlink(missing_ok=True)
    POLL.unlink(missing_ok=True)
    timer = threading.Thread(target=Timer.main, kwargs=dict(immediate=True, stop=stop, wake=wake))

    def monitor():
        while not stop.wait(1):
            if STOP.exists():
                stop.set()
                wake.set()
            elif POLL.exists():
                POLL.unlink(missing_ok=True)
                wake.set()

    def ready():
        print("Grafana ready at", URL)
        if action == "first" and not Timer.collector_jobs():
            subprocess.Popen([Timer.PYTHON, str(Path(__file__).resolve()), "configure"],
                             cwd=ROOT, creationflags=subprocess.CREATE_NEW_CONSOLE)

    timer.start()
    threading.Thread(target=monitor, daemon=True).start()
    try:
        return start_grafana.run(argparse.Namespace(port=PORT, demo=False, no_browser=action == "login"),
                                 stop_event=stop, on_ready=ready)
    finally:
        stop.set()
        wake.set()
        timer.join()
        STOP.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "first", "start", "login", "configure", "stop"])
    action = parser.parse_args().action
    os.chdir(ROOT)
    STATE.mkdir(exist_ok=True)
    (ROOT / "logs").mkdir(exist_ok=True)
    if action == "configure":
        configure()
        return 0
    if action == "prepare":
        prepare()
        return 0
    sys.stdout = sys.stderr = DailyLog()
    with (STATE / "application.lock").open("a+b") as handle:
        if action == "stop":
            if not acquire(handle):
                STOP.touch()
                for _ in range(60):
                    time.sleep(0.5)
                    if acquire(handle):
                        break
                else:
                    return 2  # An active collection may still be finishing.
            return 0
        if not acquire(handle):
            if action != "login":
                webbrowser.open(URL)
            return 0
        try:
            return serve(action)
        except (Exception, SystemExit) as error:
            traceback.print_exc()
            ctypes.windll.user32.MessageBoxW(
                None, f"{error}\nSee {ROOT / 'logs'} for details.", "Local API Collector", 0x10)
            return 1


if __name__ == "__main__":
    sys.exit(main())
