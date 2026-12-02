"""Read AIS data, inspect coverage and export trip geometries."""

import math
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb


@dataclass(frozen=True)
class Gap:
    start: datetime
    end: datetime
    minutes: int


@dataclass(frozen=True)
class Coverage:
    first: datetime
    last: datetime
    gaps: list[Gap]
    invalid_timestamps: int


def parse_mmsis(text: str) -> list[int]:
    if not text.strip():
        return []
    parts = re.split(r"[\s,;]+", text.strip())
    if any(not re.fullmatch(r"[0-9]{9}", part) for part in parts):
        raise ValueError("MMSIs must be nine-digit numbers separated by commas, semicolons, or spaces.")
    return list(dict.fromkeys(int(part) for part in parts))


def validate_thresholds(minutes: float, meters: float) -> None:
    if not all(math.isfinite(value) and value >= 0 for value in (minutes, meters)):
        raise ValueError("Trip thresholds must be finite non-negative numbers.")


def raise_walk_error(error: OSError) -> None:
    raise error


def without_trailing_separators(path: Path) -> Path:
    text = str(path)
    trimmed = text.rstrip("/\\")
    if trimmed == text:
        return path
    anchor = path.anchor
    if not trimmed or trimmed == anchor.rstrip("/\\"):
        return Path(anchor or text[0])
    return Path(trimmed)


class Analysis:
    def __init__(self) -> None:
        self.connection = duckdb.connect()

    def close(self) -> None:
        self.connection.close()

    def inspect(self, root: Path) -> Coverage:
        root = without_trailing_separators(root)
        if not root.is_dir():
            raise ValueError("Input data root must be an existing directory.")
        files = sorted(
            str(Path(directory) / name)
            for directory, _, names in os.walk(root, onerror=raise_walk_error)
            for name in names if Path(name).suffix.lower() == ".csv"
        )
        if not files:
            raise ValueError("No CSV files found under the input data root.")

        # self.connection.execute(
        #     """CREATE OR REPLACE TEMP TABLE raw_data AS
        #        --SELECT * FROM read_csv(?, all_varchar=true, union_by_name=true, hive_partitioning=false, sample_size=1000, strict_mode=false, null_padding=true,
        #        SELECT MMSI, 
        #             "Type of ship", 
        #             "Latitude (DD.ddd)", 
        #             "Longitude (DDD.ddd)", 
        #             "Date time stamp" 
        #        FROM read_csv(?, 
        #             sample_size=-1, 
        #             strict_mode=false, 
        #             null_padding=true, 
        #             files_to_sniff=2, 
        #             nullstr = ['Not available','','Not defined','N/A'],
        #             escape='"',
        #             all_varchar=true,
        #             types={
        #                 'MMSI':'BIGINT', 
        #                 'Date time stamp':'TIMESTAMP', 
        #                 'Longitude (DDD.ddd)':'DOUBLE', 
        #                 'Electronic fixing device':'VARCHAR', 
        #                 'SOG (knts)':'VARCHAR', 
        #                 'DimensionA':'VARCHAR', 
        #                 'DimensionB':'VARCHAR', 
        #                 'DimensionC':'VARCHAR', 
        #                 'DimensionD':'VARCHAR', 
        #                 'Msg type':'VARCHAR', 
        #                 'ROT (deg/min)':'VARCHAR', 
        #                 'True heading':'VARCHAR'})

        #        """,
        #     [files],
        # )
        self.connection.execute("""
            CREATE OR REPLACE TEMP TABLE raw_data AS
            SELECT
                MMSI,
                "Type of ship",
                "Latitude (DD.ddd)",
                "Longitude (DDD.ddd)",
                "Date time stamp"
            FROM read_csv(
                ?,
                all_varchar = true,
                sample_size = -1,
                strict_mode = false,
                null_padding = true,
                files_to_sniff = 2,
                nullstr = ['Not available', '', 'Not defined', 'N/A'],
                escape = '"'
            )
        """, [files])
        
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info('raw_data')").fetchall()}
        required = {"MMSI", "Type of ship", "Latitude (DD.ddd)", "Longitude (DDD.ddd)", "Date time stamp"}
        missing = sorted(required - columns)
        if missing:
            raise ValueError("Missing required CSV columns: " + ", ".join(missing))

        self.connection.execute(
            """CREATE OR REPLACE TEMP TABLE points AS
               SELECT trim("MMSI") AS mmsi_text,
                      trim("Type of ship") AS ship_type,
                      TRY_CAST("Latitude (DD.ddd)" AS DOUBLE) AS latitude,
                      TRY_CAST("Longitude (DDD.ddd)" AS DOUBLE) AS longitude,
                      TRY_CAST("Date time stamp" AS TIMESTAMP) AS timestamp
               FROM raw_data"""
        )
        first, last, invalid = self.connection.execute(
            """SELECT min(timestamp) FILTER (WHERE isfinite(timestamp)),
                      max(timestamp) FILTER (WHERE isfinite(timestamp)),
                      count(*) FILTER (WHERE timestamp IS NULL OR NOT isfinite(timestamp))
               FROM points"""
        ).fetchone()
        if first is None:
            raise ValueError("No valid timestamps found in the CSV files.")

        rows = self.connection.execute(
            """WITH minutes AS (
                   SELECT DISTINCT date_trunc('minute', timestamp) AS minute
                   FROM points WHERE timestamp IS NOT NULL AND isfinite(timestamp)
               ), ordered AS (
                   SELECT minute, lag(minute) OVER (ORDER BY minute) AS previous
                   FROM minutes
               )
               SELECT previous + INTERVAL 1 MINUTE, minute - INTERVAL 1 MINUTE,
                      date_diff('minute', previous, minute) - 1
               FROM ordered WHERE date_diff('minute', previous, minute) > 1
               ORDER BY minute"""
        ).fetchall()
        return Coverage(first, last, [Gap(*row) for row in rows], invalid)

    def export(
        self,
        output: Path,
        mmsis: list[int],
        minutes: float,
        meters: float,
        include_ship_types: bool = True,
        include_mmsis: bool = False,
    ) -> int:
        validate_thresholds(minutes, meters)
        if output.suffix.lower() != ".parquet":
            raise ValueError("Output path must end in .parquet.")
        if not output.parent.is_dir():
            raise ValueError("Output directory must already exist.")
        if include_mmsis and not mmsis:
            raise ValueError("Enter at least one MMSI or turn off the MMSI filter.")
        self.connection.execute("INSTALL spatial; LOAD spatial; SET geometry_always_xy=true")
        self.connection.execute(
            """CREATE OR REPLACE TEMP TABLE trips AS
               WITH valid AS (
                   SELECT mmsi_text AS mmsi, timestamp, latitude, longitude
                   FROM points
                   WHERE regexp_full_match(mmsi_text, '[0-9]{9}')
                     AND length(replace(mmsi_text, substr(mmsi_text, 1, 1), '')) > 0
                     AND mmsi_text NOT IN ('123456789', '987654321')
                     AND timestamp IS NOT NULL AND isfinite(timestamp)
                     AND latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180
                     AND isfinite(latitude) AND isfinite(longitude)
                     AND (
                         (? AND (ship_type LIKE '[31]%' OR ship_type LIKE '[32]%' OR ship_type LIKE '[52]%'))
                         OR (? AND TRY_CAST(mmsi_text AS BIGINT) IN (SELECT unnest(?::BIGINT[])))
                         OR (NOT ? AND NOT ?)
                     )
               ), previous AS (
                   SELECT *,
                       lag(timestamp) OVER vessel_order AS prev_time,
                       lag(latitude) OVER vessel_order AS prev_lat,
                       lag(longitude) OVER vessel_order AS prev_lon
                   FROM valid
                   WINDOW vessel_order AS (PARTITION BY mmsi ORDER BY timestamp, latitude, longitude)
               ), breaks AS (
                   SELECT *, CASE
                       WHEN prev_time IS NULL
                         OR epoch(timestamp - prev_time) > ? * 60
                         OR ST_Distance_Spheroid(ST_Point(prev_lon, prev_lat), ST_Point(longitude, latitude)) > ?
                       THEN 1 ELSE 0 END AS starts_trip
                   FROM previous
               ), grouped AS (
                   SELECT *, sum(starts_trip) OVER (
                       PARTITION BY mmsi ORDER BY timestamp, latitude, longitude
                       ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                   ) AS trip_number
                   FROM breaks
               ), aggregated AS (
                   SELECT mmsi, trip_number, min(timestamp) AS start_time, max(timestamp) AS end_time,
                          count(*) AS point_count,
                          list(ST_Point(longitude, latitude) ORDER BY timestamp, latitude, longitude) AS vertices
                   FROM grouped GROUP BY mmsi, trip_number
               ), named AS (
                   SELECT *, CAST(mmsi AS VARCHAR) || '_' || strftime(start_time, '%Y%m%d_%H%M%S') AS base_id
                   FROM aggregated
               )
               SELECT base_id || CASE WHEN row_number() OVER (PARTITION BY base_id ORDER BY trip_number) = 1
                                      THEN '' ELSE '_' || CAST(row_number() OVER (PARTITION BY base_id ORDER BY trip_number) AS VARCHAR) END AS trip_id,
                      mmsi, start_time, end_time, point_count,
                      ST_SetCRS(CASE WHEN point_count = 1 THEN vertices[1] ELSE ST_MakeLine(vertices) END, 'OGC:CRS84') AS geometry
               FROM named""",
            [include_ship_types, include_mmsis, mmsis, include_ship_types, include_mmsis, minutes, meters],
        )
        count = self.connection.execute("SELECT count(*) FROM trips").fetchone()[0]
        if not count:
            raise ValueError("No valid points matched the selected vessels; no output was written.")

        # Claim the destination exclusively so existing user data is never overwritten.
        with output.open("xb"):
            pass
        completed = False
        try:
            self.connection.execute("COPY (SELECT * FROM trips ORDER BY mmsi, start_time, trip_id) TO ? (FORMAT PARQUET)", [str(output)])
            completed = True
        finally:
            if not completed:
                os.unlink(output)
        return count
