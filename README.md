# Wireless Collector

Collects Wi-Fi, UPS and temperature data from network systems every 15 minutes, loads it into
local SQLite databases, and shows it on a Streamlit dashboard (pages, reports and wall displays).

| Script | What it does |
| --- | --- |
| `C_LOGS_v1.py` | Aruba Master (Mobility Conductor) Wi-Fi clients and AP status |
| `C_LOGS_central.py` | Aruba Central Wi-Fi clients, radios and usage |
| `C_LOGS_librenms.py` | Tripp Lite UPS status and sensors from LibreNMS |
| `C_LOGS_temps.py` | PathSolutions temperature probes |
| `build_db.py` | Loads the collected files into the SQLite databases |
| `Timer.py` | Runs every configured collector, then `build_db.py`, every 15 minutes |
| `dashboard.py` | The Streamlit dashboard |
| `copilot_client.py` | Optional Assistant page (Copilot Studio), sends no personal data |
| `make_dashboard_cert.py` | Makes the HTTPS certificate for the dashboard |

## Setup (Windows)

1. Run `Install_Dependencies.bat` (installs Python and the packages if needed).
2. Set up each source you use, once. Each stores its password or token in Windows Credential
   Manager and its address in a `*_config.json` next to the script:

   ```
   python C_LOGS_v1.py --setup
   python C_LOGS_central.py --setup
   python C_LOGS_librenms.py --setup
   python C_LOGS_temps.py --setup
   ```

   For temperatures, also copy `temp_devices/Main.txt.example` to `temp_devices/Main.txt` and
   list your probes.
3. Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` and set the dashboard login.
4. `python make_dashboard_cert.py` so the dashboard uses HTTPS.
5. Start `python Timer.py` to collect, and `Start_Dashboard.bat` to open the dashboard.

The folder can live anywhere and be run by any Windows user: the scripts and the launcher work
from their own folder.

## Not in this repository

Passwords, tokens, certificates and keys, site settings (`*_config.json`, `temp_devices/*.txt`),
collected data and databases are all in `.gitignore`. Keep them only on the machine that runs
the collector.
