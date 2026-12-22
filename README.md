# Local API Collector

Grafana displays Wi-Fi, UPS and temperature history from four local SQLite databases.
The collectors and database builder run on the same computer as Grafana.

![Grafana overview with synthetic data](docs/grafana-demo.png)

## Windows 10 and 11 · one-click installation

[Download the x64 installer](https://github.com/AboutPNG/Local_API_Collector/releases/latest/download/Local_API_Collector-1.1.0-Windows-x64.exe)
and double-click it. Setup runs under your Windows account and installs a private Python runtime
and the collector dependencies. It needs internet access for the first Grafana and SQLite plugin
download (about 560 MB). Allow 2.5 GB of free space. The installer is unsigned.

1. Grafana opens in your browser. Sign in as `admin`. In **Start → Local API Collector**,
   open **Initial Grafana password** and use the generated password. Change it in Grafana.
2. On a fresh install, a setup window lists the four collectors. Select each source you use
   and enter its address and credentials. Press Enter to finish. You can return to **Configure
   collectors** from the Start menu. For temperatures, enter your device IDs and names when prompted.
3. Configured sources run immediately and then every quarter hour. New setup selections request
   another poll. Grafana and the timer run in the background while signed in and start again
   automatically at your next Windows sign-in. The desktop shortcut opens the dashboard.

Use **Stop Grafana and collectors** to stop both after the active poll. To disable future
sign-in startup, disable Local API Collector under Windows Startup apps or remove its shortcut
from `shell:startup`. Windows Settings → Apps can uninstall the program. Databases, settings,
saved credentials and Grafana user data are preserved.

**Upgrading** — Back up your current folder and stop any manually launched timer and Grafana.
The installer uses `%LOCALAPPDATA%\Local API Collector`. It reuses settings and data already
in that folder. For a portable installation elsewhere, copy your databases, site configuration,
custom CA files and `temp_devices` into this location while stopped. Keep using the same Windows
account for Credential Manager. The installed Grafana has its own login. The optional Streamlit
reports remain available in the source distribution.

## Seven-day retention

After each scheduled collection and import, the timer removes diagnostic logs under `logs/`
and the live and demo Grafana log directories when their last modification is more than
168 hours old. It also removes collector-generated Wi-Fi, AP, metrics, UPS and temperature
snapshots of that age after checking their corresponding import records in SQLite.
Files without a matching import, unrelated files, settings and SQLite history are kept.

**Back up your SQLite databases regularly.** Once older snapshots expire, `build_db.py --reset`
can only reconstruct history from the remaining files. Stop the timer and Grafana before
copying or replacing database files.

## Portable installation and demo

Download and extract the [source ZIP](https://github.com/AboutPNG/Local_API_Collector/releases/latest).
To try the dashboards without credentials, run `python start_grafana.py --demo`.

From the project directory, run `python start_grafana.py` on x64 Windows or Linux
(Python 3.9 or later). On Windows you can also double-click `Start_Dashboard.bat`.
If you need Python and the collector packages on Windows, run `Install_Dependencies.bat` first.

The first launch downloads [Grafana OSS](https://grafana.com/grafana/download/13.4.1?edition=oss)
and the [SQLite data source](https://grafana.com/grafana/plugins/frser-sqlite-datasource/),
verifies their SHA-256 checksums and installs them under `.grafana/`. Allow about 2.5 GB of
free space during installation. Subsequent starts use the local installation.

- **Live** opens at [127.0.0.1:3000](http://127.0.0.1:3000/). Sign in as `admin` with
  the random password in `.grafana/live/initial-password.txt`.
  Change it in your Grafana profile. The file holds only the initial password.
- **Demo** runs with `python start_grafana.py --demo` at [127.0.0.1:3001](http://127.0.0.1:3001/).
  It allows local guest viewing. The demo generates a day of synthetic readings at launch
  and every 15 minutes in separate databases under `.grafana/demo/`. It never calls the collectors.
- Keep the terminal open. Press Ctrl+C to stop. Use `--no-browser` to skip opening a
  browser, or `--port 3100` to change ports.

Both instances bind to loopback. Keep the project and `.grafana/` private. Live accounts
with data source query access can read the underlying tables, including client identifiers.
The built-in dashboards display aggregate Wi-Fi statistics. Grafana uses read-only SQLite
connections with ATTACH disabled. The launcher initializes missing schemas using `build_db.py`.

## Connect live data

Existing databases appear automatically. For a portable installation, use `Install_Dependencies.bat` on Windows
or install the collector dependencies in a virtual environment on Linux.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-collector.txt
```

In a new Linux terminal, activate the environment again with `source .venv/bin/activate`.
Run the setup command for each source you use. The collectors store site settings in local
`*_config.json` files and use the system credential store for secrets.

| Source | Setup command | Database |
| --- | --- | --- |
| Aruba Master | `python C_LOGS_v1.py --setup` | `wifi_clients.db` |
| Aruba Central | `python C_LOGS_central.py --setup` | `central_clients.db` |
| LibreNMS UPS | `python C_LOGS_librenms.py --setup` | `ups.db` |
| PathSolutions probes | `python C_LOGS_temps.py --setup` | `temps.db` |

For probes, copy `temp_devices/Main.txt.example` to `temp_devices/Main.txt` and list
your devices. Run **`python Timer.py`** in a separate terminal. Its first poll is at
the next quarter hour. Each source runs its own collector followed by `build_db.py`.
For an immediate single cycle, run `python -c "import Timer; Timer.Run_Pipelines()"`
before starting the timer.

## Read the dashboards

The overview links to Aruba Master, Aruba Central, UPS and Temperatures. Dashboard links
preserve the time range. Click a table's filter icon to narrow its rows. The default
range is 24 hours and Grafana refreshes every minute.

- Poll ages always use the current time. Amber starts at 30 minutes and red at 60.
  **Awaiting poll** means the source has no polls. Check the timer output and source setup.
  For older imports, select a date range covering the data.
- Wi-Fi counts stay separate because the same device may appear on both systems.
  Distinct devices count sessions overlapping the selected range once per MAC address.
- UPS sensors report °C and humidity. Probe readings use °F. Set `WIFI_TEMP_WARN_F`
  and `WIFI_TEMP_BAD_F` before launch to change the 85 °F warning and 95 °F critical
  thresholds. Probes with no reading in the last 30 minutes of the selected range
  are excluded from the warmest reading.
- Run Grafana in the collector's time zone. The databases store local times without
  UTC offsets, so repeated times when daylight saving ends can be ambiguous.
- Stop Grafana and the timer before rebuilding with `build_db.py --reset` or replacing
  a database file. Normal ingestion works while Grafana is running.

## Customization and optional Streamlit reports

Edit [grafana_local/dashboards.py](grafana_local/dashboards.py) and restart Grafana to change
the provisioned dashboards. Save personal changes as separate copies in Grafana.
The generated dashboard JSON and provisioning files live under `.grafana/live/`.
Run `python -m unittest discover -s tests -v` to check the dashboards against temporary
databases with empty and synthetic data (SQLite 3.38+).

For the original Streamlit reports, wall displays and optional Copilot Assistant, run
`python -m pip install -r requirements.txt` if you skipped `Install_Dependencies.bat`. Copy
`.streamlit/secrets.toml.example` to `.streamlit/secrets.toml`, set its separate login,
run `python make_dashboard_cert.py` for HTTPS and launch `Start_Streamlit.bat`.

## Build the installer

With Python 3.10+ and NSIS 3 (`makensis` on PATH), run `python windows/build.py` from
the project root. The build checks the embedded Python archive and pinned wheel hashes,
then writes the executable under `dist/`. The Windows workflow installs with `/S` on a
clean runner, checks all four data sources, verifies import and cleanup, then stops the app.
Silent setup skips the browser and interactive source prompts.
