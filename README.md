# Vessel trip analysis

A Textual application for reviewing AIS timestamp coverage and creating vessel trips with DuckDB.

## Setup

Requires Python 3.15.2 or newer and DuckDB 2.0.0 or newer. With [uv](https://docs.astral.sh/uv/):

```shell
uv sync
uv run vessel-trips
```

The first trip export installs DuckDB's spatial extension using DuckDB's normal extension repository; this requires network access. Subsequent runs can use the installed extension.

## Workflow

The application separates trip creation and later track processing into the **Create tracks** and **Track processing** tabs. Track processing currently summarizes `trips.parquet` from the configured output directory.

1. Enter the input directory, output directory, and optionally a list of nine-digit MMSIs separated by commas, semicolons, or whitespace. Windows paths such as `C:\AIS\data` can be entered directly. The output directory is created if it does not exist; leaving it blank uses `.\OUTPUT` in the current working directory. Trip data is written to `trips.parquet` inside it. Before a new export, any existing `trips.parquet` is moved to a `.bak` file named with its last-modified timestamp.
2. Enter the season start and end and the first bi-weekly reporting period end as UTC dates and times in `YYYY-MM-DD HH:MM:SS` format. Season defaults are June 1 at 07:00:00 and November 1 at 07:00:00 of the system's current year. The reporting period end has no default and must be later than the season start; the season end must also be later than the start. These fields are collected and validated but do not yet filter the data or generate reporting periods. Changes to these dates are saved between runs and override the season defaults.
3. Set the trip-break thresholds in minutes and meters. Defaults are 60 minutes and 20,000 meters. Paths, the MMSI list, and valid thresholds are saved as user preferences as they are edited. Preferences are stored in `%APPDATA%\vessel-trip-analysis\config.toml` on Windows and `$XDG_CONFIG_HOME/vessel-trip-analysis/config.toml` (or `~/.config/vessel-trip-analysis/config.toml`) elsewhere.
4. Select **Inspect data**. All `.csv` files under the input directory, including subdirectories, are read. Timestamps must be parseable by DuckDB as `TIMESTAMP` (for example, `2026-01-31 14:30:00`) and should use a consistent timezone. The report shows the first and last valid timestamps and all ranges of empty minutes across the entire input, before vessel or coordinate filtering. Invalid timestamps are counted and ignored. Review the report and choose **Continue** or **Quit**.
5. Continue to write GeoParquet to `trips.parquet` in the output directory. Select ship types 31, 32, and 52, specified MMSIs, or both; when both are selected, the output includes the union of both groups. If neither filter is selected, the app asks for confirmation before exporting tracks for all vessel types. MMSIs must contain nine digits; repeated-digit values and the placeholder sequences `123456789` and `987654321` are excluded. Invalid or missing timestamps and invalid coordinates are also excluded. If no points remain, no output is written.

Points are ordered by timestamp for each MMSI, with latitude and longitude used to break ties. A new trip starts when the elapsed time **exceeds** the minute threshold or the WGS84 spheroidal distance **exceeds** the meter threshold. The output contains `trip_id`, `mmsi` (text, preserving leading zeros), `start_time`, `end_time`, `point_count`, and `geometry` in longitude/latitude (OGC:CRS84). Multi-point trips are LineStrings; a one-point trip is a Point. IDs normally take the form `MMSI_yyyymmdd_hhmmss`; when multiple trips start in the same second for an MMSI, `_2`, `_3`, etc. are appended to keep IDs unique.

## Tests

```shell
uv sync --extra test
uv run --extra test pytest
```

Spatial tests require DuckDB's spatial extension to be installed or downloadable.