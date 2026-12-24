# Wireless API Blood v2.0.0-blood.1

This is a prerelease. Try the demo before connecting live devices. The [stable Python release](https://github.com/AboutPNG/Local_API_Collector/releases/tag/v1.1.0) remains available separately.

A standalone Blood 0.0.22 port of Local API Collector. The application polls Aruba Master, Aruba Central, LibreNMS UPS devices and PathSolutions temperature probes. It imports snapshots into four local SQLite databases and provisions five Grafana dashboards. The application and tests run without Python or Streamlit.

## Start with sample data

Run commands from the project root. The executable looks for SQL and dashboard templates and stores its state in the working directory.

```sh
./wireless demo
```

The demo opens [Grafana on port 3001](http://127.0.0.1:3001/). It generates a rolling day of readings every 15 minutes in `.grafana/demo` and enables anonymous viewing on loopback. It never polls a collector. Press Ctrl+C to stop. Use `--no-browser` or `--port 3100` as needed.

The workspace has its own Blood compiler. For a fresh checkout, [install Blood](https://github.com/anomalyco/blood#get-started). Use the sqlite3 shell with JSON, readfile, writefile and zipfile support (tested with 3.55.0), curl with header_json support, tar, unzip, and sha256sum on x64 Linux. Install secret-tool for desktop credential storage, OpenSSL for legacy fingerprints and certificate creation, and a Chromium-based browser for PDF output.

```sh
export PATH="$PWD/.toolchain/bin:$PATH"
blood check
blood test
blood test --release
blood lint
blood build -o wireless
./wireless --version
./wireless --help
```

On first dashboard launch without cached binaries, the application downloads Grafana OSS 13.4.1 and frser-sqlite-datasource 4.1.3, checks the original project's SHA-256 digests and extracts both under `.grafana`. Allow about 2.5 GB. The application uses the system curl TLS implementation. No Grafana download is needed for imports, tests or static reports.

## Configure the collectors

Run `./wireless setup` for the interactive prompts or specify a source. Use the full base URL including the port where appropriate. Setup writes settings without testing the remote account. Run one poll to verify it. The four jobs run independently.

| Source | Settings | Environment overrides for credentials | SQLite history |
| --- | --- | --- | --- |
| master | master_config.json | ARUBA_MASTER_USER and ARUBA_MASTER_PASSWORD | wifi_clients.db |
| central | central_config.json | CENTRAL_CLIENT_ID and CENTRAL_CLIENT_SECRET | central_clients.db |
| ups | librenms_config.json | LIBRENMS_TOKEN | ups.db |
| temps | temps_config.json | TEMPS_API_TOKEN | temps.db |

```sh
./wireless setup master --url https://master.example.org:4343 --user monitor
./wireless setup central --url us1
./wireless setup ups --url https://ups.example.org
./wireless setup temps --url https://probes.example.org
./wireless poll master
./wireless poll
```

Use `--env-only` to skip storing secrets and supply them through the environment on each run. Linux uses Secret Service via secret-tool. Windows uses the built-in PowerShell SecureString cmdlets for per-user DPAPI storage under `.state`. Re-enter credentials when moving from Windows Credential Manager. Site settings in [examples](examples) can be copied to the corresponding config filename. Remove example CA paths or provide the actual files. Keep all secrets out of config files.

- **Master** supports `host`, `username` and the ARUBA_MASTER_HOST override with the default port 4343. It logs out after collecting the user and AP tables.
- **Central** accepts a region or CENTRAL_BASE_URL, OAuth token_url, client_filter, top_clients, collect_radios, max_radio_seconds, daily_call_limit and rate_limit_reserve. It pages by cursor or offset, throttles calls and tracks a UTC daily budget in central_api_usage.json.
- **UPS** selects hostnames, group or OS in that order. The default is poweralert. Only selected fields from LibreNMS responses are persisted.
- **Probes** read UTF-8 `ID:name` lines from `temp_devices/*.txt`. See [Main.txt.example](temp_devices/Main.txt.example). The filename is the group. Use device_files to select groups and duration to change the lookback. Repeated IDs are polled once.
- **Transport** uses HTTPS by default. A ca_bundle may name a private CA. For a legacy cert_sha256 pin, OpenSSL checks the current leaf fingerprint and curl enforces the verified public key in place of CA trust. Confirm fingerprints independently. The alternative pinned_public_key setting supplements normal CA checks. HTTP is accepted on loopback for tests and by explicit allow_http for UPS or probes. HTTP exposes tokens in transit.

## Operate and migrate

```sh
./wireless start                       # live Grafana plus immediate poll and timer
./wireless wake                        # request another cycle
./wireless stop                        # stop after the current collection
./wireless dashboard --wall central    # standalone Grafana kiosk
./wireless timer --immediate           # standalone scheduler
./wireless import                      # only import snapshots
./wireless import central --session-gap 90
./wireless cleanup                     # preview files over seven days old
./wireless cleanup --apply
```

Live Grafana listens on [127.0.0.1:3000](http://127.0.0.1:3000/). Use admin and the password stored in `.grafana/live/initial-password.txt`. Change it after signing in. Configure WIFI_TEMP_WARN_F and WIFI_TEMP_BAD_F to override the default 85 °F and 95 °F thresholds. To use a self-signed loopback certificate, run `./wireless cert` then `./wireless dashboard --https`. The certificate and private key stay in `.state`. Do not distribute the key.

Keep the project private. Snapshots, reports and history can contain user and device identifiers. The port ships without any original user data. To migrate, stop all writers and readers, back up the original directory and use SQLite backups of the four databases. Copy settings, your CA files and probe lists separately. Retain the original local timezone. Wi-Fi schema 4 is upgraded to 5. Do not run both programs against the same databases.

New files are scanned in time order. The six accepted export directories are data, data/ap_status, data_central, data_central/metrics, data_librenms and data_temps. Each import records a receipt in the same transaction. An invalid JSON file stays unimported. Backfills older than the latest Wi-Fi snapshot require `./wireless rebuild master` or `./wireless rebuild central`. Stop Grafana and the timer first. Rebuild replaces one database from the remaining snapshots, keeping its previous file under `.state/rebuild-*`. Expired history cannot be recovered from snapshots alone.

The timer imports every quarter hour, then expires matching logs and imported snapshots older than 168 hours. It skips linked files, unmatched receipts, recent replacements and unrelated names. SQLite history is retained. Use Ctrl+C for a standalone dashboard or timer.

## Reports and assistant

```sh
./wireless report --demo --pdf
./wireless report temps --days 7 --compare
./wireless report master --start 2026-10-01 --end 2026-10-31 --search Lobby
./wireless ask --demo --question "Which systems need attention?"
```

Reports in `reports/` include printable HTML and an Excel workbook. The HTML caps displayed tables at 100 rows. The workbook includes all query results. Use `--details` or `--search` to include identifiable Wi-Fi sessions. Start and end dates are inclusive local dates. Without dates, reports use the last day. Use `--compare` for the preceding period. For PDF output set WIRELESS_BROWSER to a Chromium executable (default brave).

The ask command previews a filtered question and aggregate numeric summaries locally. Review it for private information. Redaction is heuristic. Only `--send` submits the question and summaries to the configured Microsoft Direct Line service. Supply COPILOT_DIRECT_LINE_SECRET or a token_endpoint in copilot_config.json with the base_url. No assistant requests are made by the scheduler.

## Windows x64

The unsigned installer includes wireless.exe and SQLite 3.55.0. It uses Windows curl, tar, certutil and PowerShell, and fetches Grafana on first launch. Install OpenSSL separately for leaf pinning and certificate generation. The Start menu provides setup, start, stop, demo, poll and password shortcuts. Sign-in startup is optional. A silent install with /S does not start the collectors. Use the installation directory as your working directory when running wireless.exe manually. Stop the application before upgrading or uninstalling.

For a cross-build on Linux, install Clang, LLVM tools, LLD, NSIS 3 and xz, put Blood on PATH, and run `windows/build.sh`. It verifies the LLVM-MinGW and SQLite archives before use. The small assembly file supplies the MSVC stack probe alias and floating-point marker for the MinGW linker.

## Differences from the original

- The Python Streamlit pages, separate login and Copilot chat UI are replaced by Grafana login, kiosk views, command-line reports and one-question Direct Line sessions. The visual layouts, interactive filters, period comparisons and workbook formatting differ. There is no remote Streamlit server.
- Collection runs concurrently across sources. Within each source, requests are serial. The old per-device worker settings, shared OAuth token cache, detailed provider quota headers and some legacy response encodings are not reproduced. Large fleets may require timing adjustments. Central uses a local quota estimate.
- The importer rejects out-of-order Wi-Fi backfill, keeps malformed files for inspection, and uses a single SQLite transaction per file. The old Python dataframe API and build worker flags do not apply.
- Linux testing used mock HTTP and HTTPS services and synthetic snapshots. The Windows installer and imports were exercised under Wine. Production endpoints, native Windows sign-in startup, Windows secret storage and external Copilot service behavior still need site validation.

See [main.blood](main.blood) for command dispatch, [main_tests.blood](main_tests.blood) for regression tests, [sql](sql) for the database queries and [dashboards](dashboards) for Grafana templates. The original schema and dashboard definitions retain the [original MIT license](LICENSE).
