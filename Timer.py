from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import os
import subprocess
import sys
import threading
import time

from retention import cleanup

# The exact Python running this timer, and scripts by full path. A bare "python" makes Windows
# look in the current folder first, so a planted python.exe there would be run instead.
PYTHON = sys.executable
if os.path.basename(PYTHON).lower() == "pythonw.exe":
    PYTHON = os.path.join(os.path.dirname(PYTHON), "python.exe")
HERE = os.path.dirname(os.path.abspath(__file__))

POLL_MINUTES = 15
COLLECT_TIMEOUT_S = 780     # 13 min ceiling per collector (under the 15-min poll interval)
DB_TIMEOUT_S = 600          # 10 min ceiling per DB build

_PRINT_LOCK = threading.Lock()


def script(name):
    return os.path.join(HERE, name)


def _log(text):
    with _PRINT_LOCK:
        print(text, flush=True)


def run(cmd, timeout=COLLECT_TIMEOUT_S):
    # cwd=HERE: the collectors write to data folders relative to where they run.
    # PYTHONIOENCODING=utf-8 and encoding="utf-8": the scripts print device and host names,
    # which can hold characters the Windows code page doesn't have (an en dash, the ohm sign).
    # Without these the script fails when printing one, and the whole run is lost.
    return subprocess.run(
        cmd,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        cwd=HERE,
        timeout=timeout,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


def _run_job(label, cmd, timeout):
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"\n[{started}] Started {label}"]
    try:
        result = run(cmd, timeout=timeout)
        if result.stdout:
            lines.append(result.stdout.rstrip())
        if result.stderr:
            lines.append(result.stderr.rstrip())
        lines.append(f"[{datetime.now().strftime('%H:%M:%S')}] Completed {label}")
    except subprocess.TimeoutExpired as e:
        lines.append(f"Error: {label} timed out after {timeout}s")
        if e.stdout:
            text = e.stdout.decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else e.stdout
            lines.append(text.rstrip())
        if e.stderr:
            text = e.stderr.decode("utf-8", errors="replace") if isinstance(e.stderr, bytes) else e.stderr
            lines.append(text.rstrip())
    except subprocess.CalledProcessError as e:
        lines.append(f"Error in {label}: exit code {e.returncode}")
        if e.stdout:
            lines.append(e.stdout.rstrip())
        if e.stderr:
            lines.append(e.stderr.rstrip())
    except OSError as e:
        lines.append(f"Error launching {label}: {e}")
    _log("\n".join(lines))


def _master_configured():
    return (os.path.exists(os.path.join(HERE, "master_config.json"))
            or bool(os.environ.get("ARUBA_MASTER_HOST")))


def _central_configured():
    return (os.path.exists(os.path.join(HERE, "central_config.json"))
            or bool(os.environ.get("CENTRAL_BASE_URL")))


def collector_jobs():
    """Enabled API collectors to run in parallel at each poll interval."""
    jobs = []
    if _master_configured():
        jobs.append(("Aruba Master API", [PYTHON, script("C_LOGS_v1.py")]))
    if _central_configured():
        jobs.append(("Aruba Central API", [PYTHON, script("C_LOGS_central.py")]))
    # Tripp Lite UPS for the UPS view. Skipped until  C_LOGS_librenms.py --setup  is run.
    if os.path.exists(os.path.join(HERE, "librenms_config.json")):
        jobs.append(("LibreNMS API", [PYTHON, script("C_LOGS_librenms.py")]))
    # PathSolutions temperature probes. Skipped until  C_LOGS_temps.py --setup  is run.
    if os.path.exists(os.path.join(HERE, "temps_config.json")):
        jobs.append(("PathSolutions API", [PYTHON, script("C_LOGS_temps.py")]))
    return jobs


def Run_Collectors():
    """Run all enabled collectors concurrently so slow servers don't delay the others."""
    jobs = collector_jobs()
    if not jobs:
        _log("No collectors are configured yet. Run --setup on at least one collector.")
        return
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(_run_job, label, cmd, COLLECT_TIMEOUT_S) for label, cmd in jobs]
        for fut in as_completed(futures):
            fut.result()


def db_jobs():
    """Independent SQLite DB builds to run in parallel once collectors finish."""
    builds = []
    if os.path.isdir(os.path.join(HERE, "data")):
        builds.append(("DB (Aruba Master)", [PYTHON, script("build_db.py")]))
    if os.path.isdir(os.path.join(HERE, "data_central")):
        builds.append(("DB (Aruba Central)", [PYTHON, script("build_db.py"), "--source", "central"]))
    if os.path.isdir(os.path.join(HERE, "data_librenms")):
        builds.append(("DB (UPS)", [PYTHON, script("build_db.py"), "--source", "ups"]))
    if os.path.isdir(os.path.join(HERE, "data_temps")):
        builds.append(("DB (Temperatures)", [PYTHON, script("build_db.py"), "--source", "temps"]))
    return builds


def Run_DB():
    """Load the new files into each independent database concurrently."""
    builds = db_jobs()
    if not builds:
        return
    with ThreadPoolExecutor(max_workers=len(builds)) as pool:
        futures = [pool.submit(_run_job, label, cmd, DB_TIMEOUT_S) for label, cmd in builds]
        for fut in as_completed(futures):
            fut.result()


def pipeline_specs():
    """Independent per-source (collect -> build_db) pipelines. Each source ingests into its
    own SQLite DB immediately once its collector finishes, so fast sources (Master, UPS, Temps)
    update the dashboard in seconds without waiting for Aruba Central's radio sweep."""
    specs = []
    if _master_configured() or os.path.isdir(os.path.join(HERE, "data")):
        collect = ("Aruba Master API", [PYTHON, script("C_LOGS_v1.py")]) if _master_configured() else None
        specs.append((collect, ("DB (Aruba Master)", [PYTHON, script("build_db.py")]), "data"))
    if _central_configured() or os.path.isdir(os.path.join(HERE, "data_central")):
        collect = ("Aruba Central API", [PYTHON, script("C_LOGS_central.py")]) if _central_configured() else None
        specs.append((collect, ("DB (Aruba Central)", [PYTHON, script("build_db.py"), "--source", "central"]),
                      "data_central"))
    if os.path.exists(os.path.join(HERE, "librenms_config.json")) or os.path.isdir(os.path.join(HERE, "data_librenms")):
        collect = ("LibreNMS API", [PYTHON, script("C_LOGS_librenms.py")]) \
            if os.path.exists(os.path.join(HERE, "librenms_config.json")) else None
        specs.append((collect, ("DB (UPS)", [PYTHON, script("build_db.py"), "--source", "ups"]),
                      "data_librenms"))
    if os.path.exists(os.path.join(HERE, "temps_config.json")) or os.path.isdir(os.path.join(HERE, "data_temps")):
        collect = ("PathSolutions API", [PYTHON, script("C_LOGS_temps.py")]) \
            if os.path.exists(os.path.join(HERE, "temps_config.json")) else None
        specs.append((collect, ("DB (Temperatures)", [PYTHON, script("build_db.py"), "--source", "temps"]),
                      "data_temps"))
    return specs


def _run_pipeline(collect_job, db_job, data_subdir):
    if collect_job is not None:
        _run_job(collect_job[0], collect_job[1], COLLECT_TIMEOUT_S)
    if os.path.isdir(os.path.join(HERE, data_subdir)):
        _run_job(db_job[0], db_job[1], DB_TIMEOUT_S)


def Run_Pipelines():
    """Run all configured (collect -> DB ingest) pipelines concurrently."""
    specs = pipeline_specs()
    if not specs:
        _log("No collectors or data folders are configured yet. Run --setup on at least one collector.")
        return
    with ThreadPoolExecutor(max_workers=len(specs)) as pool:
        futures = [pool.submit(_run_pipeline, c, d, folder) for c, d, folder in specs]
        for fut in as_completed(futures):
            fut.result()


def next_poll_time(now=None):
    """Next 15-minute boundary. Computes in UTC when called with no argument so DST fall-back
    never causes a double poll or 1-hour skip."""
    if now is None:
        now = datetime.now(timezone.utc)
    next_min = ((now.minute // POLL_MINUTES) + 1) * POLL_MINUTES
    if next_min >= 60:
        return (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return now.replace(minute=next_min, second=0, microsecond=0)


def main(*, immediate=False, stop=None, wake=None):
    stop = stop or threading.Event()
    wake = wake or threading.Event()
    # The timer's own window or log file may not have every character the scripts print;
    # show a ? for those instead of stopping on them.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    print(f"Started {POLL_MINUTES} min timer", flush=True)
    while not stop.is_set():
        try:
            if not immediate:
                now = datetime.now(timezone.utc)
                wake.wait(max(0, (next_poll_time(now) - now).total_seconds()))
            wake.clear()
            if stop.is_set():
                break
            immediate = False
            Run_Pipelines()
            cleanup(HERE, log=_log)
        except KeyboardInterrupt:
            print("\nTimer stopped by user.", flush=True)
            break
        except Exception as e:
            _log(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Unexpected timer error: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
