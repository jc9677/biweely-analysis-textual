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

The application separates trip creation and later track processing into the **Create tracks** and **Track processing** tabs. Track processing can validate the zones shapefile and clip the created trips to the AOI.

1. Enter the input directory, output directory, and optionally a list of nine-digit MMSIs separated by commas, semicolons, or whitespace. Windows paths such as `C:\AIS\data` can be entered directly. The output directory is created if it does not exist; leaving it blank uses `.\OUTPUT` in the current working directory. Trip data is written to `trips.parquet` inside it. Before a new export, any existing `trips.parquet` is moved to a `.bak` file named with its last-modified timestamp.
2. Enter the season start and end and the first bi-weekly reporting period end as UTC dates and times in `YYYY-MM-DD HH:MM:SS` format. Season defaults are June 1 at 07:00:00 and November 1 at 07:00:00 of the system's current year. The reporting period end has no default and must be later than the season start; the season end must also be later than the start. These fields are collected and validated but do not yet filter the data or generate reporting periods. Changes to these dates are saved between runs and override the season defaults.
3. Set the trip-break thresholds in minutes and meters. Defaults are 60 minutes and 20,000 meters. Paths, the MMSI list, and valid thresholds are saved as user preferences as they are edited. Preferences are stored in `%APPDATA%\vessel-trip-analysis\config.toml` on Windows and `$XDG_CONFIG_HOME/vessel-trip-analysis/config.toml` (or `~/.config/vessel-trip-analysis/config.toml`) elsewhere.
4. Select **Inspect data**. All `.csv` files under the input directory, including subdirectories, are read. Timestamps must be parseable by DuckDB as `TIMESTAMP` (for example, `2026-01-31 14:30:00`) and should use a consistent timezone. The report shows the first and last valid timestamps and all ranges of empty minutes across the entire input, before vessel or coordinate filtering. Invalid timestamps are counted and ignored. Review the report and choose **Continue** or **Quit**.
5. Continue to write GeoParquet to `trips.parquet` in the output directory. Select ship types 31, 32, and 52, specified MMSIs, or both; when both are selected, the output includes the union of both groups. If neither filter is selected, the app asks for confirmation before exporting tracks for all vessel types. MMSIs must contain nine digits; repeated-digit values and the placeholder sequences `123456789` and `987654321` are excluded. Invalid or missing timestamps and invalid coordinates are also excluded. If no points remain, no output is written. The same ordered, filtered source points are saved as `trips_points.parquet` so later processing uses the exact points and trip IDs that created the tracks.
6. On **Track processing**, validate the zones shapefile and select **Clip tracks**. Clipping writes `trip_zone_summary.parquet`, with one row per trip, interpolated `aoi_start_time` and `aoi_end_time`, and one `<DESC_>_km` column per zone. It also writes GeoParquet to `trip_zone_tracks.parquet`, with one row per intersecting trip and zone: `trip_id`, `zone`, `len_km`, `aoi_start_time`, `aoi_end_time`, and clipped `geometry` in EPSG:3005. The AOI times in that normalized output are the same trip-level reference values for every zone. The AOI is the union of the zones. Segment distances are measured in EPSG:3005; boundary-crossing times are interpolated between adjacent source-point timestamps in proportion to the segment distance. Trips that do not intersect the AOI have null AOI times and zero distance in the wide summary; they have no row in the clipped-geometry output. Distances are calculated independently for each named zone, so overlapping zones can count the same track distance in more than one zone.

Consecutive clipped two-point source segments are line-merged in source-time order, so a continuous zone transit is exported as one `LINESTRING`. It remains a `MULTILINESTRING` when the trip/zone geometry is genuinely disconnected, such as separate re-entries or disconnected polygons with the same `DESC_`.

The configured time and distance thresholds are intended to split separate trips/transits. Accordingly, if one trip enters and leaves the AOI multiple times, the summary records its first AOI entry and last AOI exit as that trip's transit interval.

Clipping processes the ordered `trips_points.parquet` in batches sized to limit geometry intermediates; the last point of each batch is carried forward so boundary-spanning segments are preserved. DuckDB may still use temporary disk space for the final per-trip summary.

Points are ordered by timestamp for each MMSI, with latitude and longitude used to break ties. A new trip starts when the elapsed time **exceeds** the minute threshold or the WGS84 spheroidal distance **exceeds** the meter threshold. The output contains `trip_id`, `mmsi` (text, preserving leading zeros), `start_time`, `end_time`, `point_count`, and `geometry` in longitude/latitude (OGC:CRS84). Multi-point trips are LineStrings; a one-point trip is a Point. IDs normally take the form `MMSI_yyyymmdd_hhmmss`; when multiple trips start in the same second for an MMSI, `_2`, `_3`, etc. are appended to keep IDs unique.

## Tests

```shell
uv sync --extra test
uv run --extra test pytest
```

Spatial tests require DuckDB's spatial extension to be installed or downloadable.