# Local API Collector

Grafana displays Wi-Fi, UPS and temperature history from four local SQLite databases.
The collectors and database builder run on the same computer as Grafana.

![Grafana overview with synthetic data](docs/grafana-demo.png)

## Quick start

Download and extract the [latest release](https://github.com/AboutPNG/Local_API_Collector/releases/latest).
To preview the dashboards without API credentials, open a terminal in the extracted folder
and run `python start_grafana.py --demo`. The browser opens when Grafana is ready.

**Upgrading from Streamlit** — Back up your project folder and stop the timer and dashboard.
Update the program files in place, keeping your databases, settings and device lists.
Restart `Timer.py` and open `Start_Dashboard.bat` for Grafana or `Start_Streamlit.bat`
for the original reports. Grafana has a separate login.

## Open Grafana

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

Existing databases appear automatically. For new data, use the Windows installer above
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
`python -m pip install -r requirements.txt` if you skipped the Windows installer. Copy
`.streamlit/secrets.toml.example` to `.streamlit/secrets.toml`, set its separate login,
run `python make_dashboard_cert.py` for HTTPS and launch `Start_Streamlit.bat`.
