# Changelog

## [1.0.0](https://github.com/AboutPNG/Local_API_Collector/releases/tag/v1.0.0) — 2026-12-22

- Grafana is now the default web dashboard. The overview links to Aruba Master, Aruba Central, UPS and temperature dashboards.
- The portable launcher installs Grafana OSS 13.4.1 and the SQLite plugin 4.1.3 on x64 Windows and Linux. It verifies both downloads and sets up four read-only data sources.
- Demo mode generates synthetic data in a separate local instance. The live dashboard requires a login and displays the age of each source's latest poll.
- The existing SQLite databases, collector settings and 15-minute collection schedule remain compatible. Use `Start_Streamlit.bat` for the original Streamlit dashboard and reports.
- Added a collector-only dependency list and regression tests for dashboard queries, ingestion, empty sources and stale readings.
