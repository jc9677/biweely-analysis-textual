"""Read AIS data, inspect coverage and export trip geometries."""

import math
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq


_CLIP_BATCH_SIZE = 8_192
_CLIP_GEOMETRY_BUDGET = 16 * 1024 * 1024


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


def _reserve_outputs(paths: list[Path]) -> None:
    created = []
    try:
        for path in paths:
            with path.open("xb"):
                pass
            created.append(path)
    except OSError:
        for path in created:
            path.unlink()
        raise


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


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
        points_output: Path | None = None,
    ) -> int:
        validate_thresholds(minutes, meters)
        if output.suffix.lower() != ".parquet":
            raise ValueError("Output path must end in .parquet.")
        if not output.parent.is_dir():
            raise ValueError("Output directory must already exist.")
        if include_mmsis and not mmsis:
            raise ValueError("Enter at least one MMSI or turn off the MMSI filter.")
        points_output = points_output or output.with_name(f"{output.stem}_points.parquet")
        if points_output.suffix.lower() != ".parquet":
            raise ValueError("Trip points output path must end in .parquet.")
        if output.resolve() == points_output.resolve():
            raise ValueError("Trips and trip points must use different output paths.")
        self.connection.execute("INSTALL spatial; LOAD spatial; SET geometry_always_xy=true")
        self.connection.execute(
            """CREATE OR REPLACE TEMP TABLE trip_points AS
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
                  SELECT mmsi, trip_number, min(timestamp) AS start_time, max(timestamp) AS end_time
                   FROM grouped GROUP BY mmsi, trip_number
               ), named AS (
                   SELECT *, CAST(mmsi AS VARCHAR) || '_' || strftime(start_time, '%Y%m%d_%H%M%S') AS base_id
                   FROM aggregated
               ), identified AS (
                   SELECT *,
                          base_id || CASE
                              WHEN row_number() OVER (PARTITION BY base_id ORDER BY trip_number) = 1
                              THEN '' ELSE '_' || CAST(row_number() OVER (PARTITION BY base_id ORDER BY trip_number) AS VARCHAR)
                          END AS trip_id
                   FROM named
               )
               SELECT identified.trip_id, grouped.mmsi, grouped.timestamp, grouped.latitude, grouped.longitude,
                      grouped.trip_number,
                      row_number() OVER (
                          PARTITION BY grouped.mmsi, grouped.trip_number
                          ORDER BY grouped.timestamp, grouped.latitude, grouped.longitude
                      ) AS point_order
               FROM grouped
               JOIN identified USING (mmsi, trip_number)""",
            [include_ship_types, include_mmsis, mmsis, include_ship_types, include_mmsis, minutes, meters],
        )
        self.connection.execute(
            """CREATE OR REPLACE TEMP TABLE trips AS
               WITH aggregated AS (
                   SELECT trip_id, mmsi, min(timestamp) AS start_time, max(timestamp) AS end_time,
                          count(*) AS point_count,
                          list(ST_Point(longitude, latitude) ORDER BY timestamp, latitude, longitude) AS vertices
                   FROM trip_points
                   GROUP BY trip_id, mmsi
               )
               SELECT trip_id, mmsi, start_time, end_time, point_count,
                      ST_SetCRS(CASE WHEN point_count = 1 THEN vertices[1] ELSE ST_MakeLine(vertices) END, 'OGC:CRS84') AS geometry
               FROM aggregated"""
        )
        count = self.connection.execute("SELECT count(*) FROM trips").fetchone()[0]
        if not count:
            raise ValueError("No valid points matched the selected vessels; no output was written.")

        _reserve_outputs([output, points_output])
        try:
            self.connection.execute("COPY (SELECT * FROM trips ORDER BY mmsi, start_time, trip_id) TO ? (FORMAT PARQUET)", [str(output)])
            self.connection.execute(
                """COPY (
                       SELECT trip_id, point_order, timestamp, longitude, latitude
                       FROM trip_points
                       ORDER BY trip_id, point_order
                   ) TO ? (FORMAT PARQUET)""",
                [str(points_output)],
            )
        except (duckdb.Error, OSError, ValueError):
            output.unlink(missing_ok=True)
            points_output.unlink(missing_ok=True)
            raise
        return count


def clip_tracks(
    points_path: Path,
    zones_path: Path,
    output_path: Path,
    geometry_output_path: Path | None = None,
) -> int:
    if not points_path.is_file():
        raise ValueError(f"Trip points file not found: {points_path}. Use 'Create tracks' first.")
    if not zones_path.is_file():
        raise ValueError(f"Zones shapefile not found: {zones_path}")
    if output_path.suffix.lower() != ".parquet":
        raise ValueError("Clipped tracks output path must end in .parquet.")
    if not output_path.parent.is_dir():
        raise ValueError("Output directory must already exist.")
    geometry_output_path = (
        geometry_output_path or output_path.with_name("trip_zone_tracks.parquet")
    )
    if geometry_output_path.suffix.lower() != ".parquet":
        raise ValueError("Clipped track geometry output path must end in .parquet.")
    if geometry_output_path.resolve() == output_path.resolve():
        raise ValueError("Summary and clipped track geometry must use different output paths.")

    connection = duckdb.connect()
    try:
        connection.execute("INSTALL spatial; LOAD spatial; SET geometry_always_xy=true; SET threads=1")
        zones_description = connection.execute(
            "DESCRIBE SELECT * FROM ST_Read(?)", [str(zones_path)]
        ).fetchall()
        zone_columns = {row[0] for row in zones_description}
        if "geom" not in zone_columns or "DESC_" not in zone_columns:
            raise ValueError("Zones shapefile must contain 'geom' and 'DESC_' columns.")
        geom_type = next(row[1] for row in zones_description if row[0] == "geom")
        if geom_type != "GEOMETRY('EPSG:3005')":
            raise ValueError(
                "Zones shapefile geometry must be GEOMETRY('EPSG:3005'); "
                f"found {geom_type!r}."
            )

        point_columns = {
            row[0]
            for row in connection.execute(
                "DESCRIBE SELECT * FROM read_parquet(?)", [str(points_path)]
            ).fetchall()
        }
        required_point_columns = {"trip_id", "point_order", "timestamp", "longitude", "latitude"}
        missing_point_columns = sorted(required_point_columns - point_columns)
        if missing_point_columns:
            raise ValueError(
                "Trip points file is missing required columns: " + ", ".join(missing_point_columns)
            )

        connection.execute(
            """CREATE TEMP TABLE source_zones AS
               SELECT trim(CAST("DESC_" AS VARCHAR)) AS zone_name, geom
               FROM ST_Read(?)""",
            [str(zones_path)],
        )
        invalid_zones = connection.execute(
            """SELECT count(*)
               FROM source_zones
               WHERE zone_name IS NULL OR zone_name = '' OR geom IS NULL
                  OR ST_IsEmpty(geom) OR NOT ST_IsValid(geom)
                  OR ST_GeometryType(geom) NOT IN ('POLYGON', 'MULTIPOLYGON')"""
        ).fetchone()[0]
        if invalid_zones:
            raise ValueError(
                f"Zones shapefile contains {invalid_zones} feature(s) with missing names or invalid polygon geometry."
            )
        zone_names = [
            row[0] for row in connection.execute(
                "SELECT DISTINCT zone_name FROM source_zones ORDER BY zone_name"
            ).fetchall()
        ]
        if not zone_names:
            raise ValueError("Zones shapefile contains no zone polygons.")
        if len({name.casefold() for name in zone_names}) != len(zone_names):
            raise ValueError("Zone names in 'DESC_' must be unique regardless of letter case.")

        connection.execute(
            """CREATE TEMP TABLE clip_zones AS
               SELECT zone_name, ST_Union_Agg(geom) AS geom
               FROM source_zones
               GROUP BY zone_name"""
        )
        zone_bytes = connection.execute(
            "SELECT sum(octet_length(ST_AsWKB(geom))) FROM clip_zones"
        ).fetchone()[0]
        batch_size = min(_CLIP_BATCH_SIZE, max(1, _CLIP_GEOMETRY_BUDGET // zone_bytes))
        connection.execute("DROP TABLE source_zones")
        connection.execute(
            """CREATE TEMP TABLE batch_times (
                   trip_id VARCHAR, aoi_start_time TIMESTAMP, aoi_end_time TIMESTAMP
               )"""
        )
        connection.execute(
            """CREATE TEMP TABLE batch_zone_km (
                   trip_id VARCHAR, zone_name VARCHAR, distance_km DOUBLE,
                   aoi_start_time TIMESTAMP, aoi_end_time TIMESTAMP, geometry GEOMETRY
               )"""
        )
        previous_point = None
        parquet = pq.ParquetFile(points_path)
        for batch in parquet.iter_batches(
            batch_size=batch_size,
            columns=["trip_id", "point_order", "timestamp", "longitude", "latitude"],
            use_threads=False,
        ):
            batches = [batch] if previous_point is None else [previous_point, batch]
            connection.register("clip_input", pa.Table.from_batches(batches))
            try:
                out_of_order = connection.execute(
                    """SELECT count(*) FROM (
                           SELECT trip_id, point_order,
                                  lag(trip_id) OVER () AS previous_trip,
                                  lag(point_order) OVER () AS previous_order
                           FROM clip_input
                       )
                       WHERE trip_id IS NULL OR point_order IS NULL
                          OR previous_trip > trip_id
                          OR (previous_trip = trip_id AND previous_order >= point_order)"""
                ).fetchall()[0][0]
                if out_of_order:
                    raise ValueError(
                        "Trip points must be ordered by trip_id and point_order. Use 'Create tracks' again."
                    )

                connection.execute(
                    """CREATE OR REPLACE TEMP TABLE projected_points AS
                       SELECT trip_id, point_order, "timestamp" AS point_time,
                              ST_Transform(ST_Point(longitude, latitude), 'EPSG:4326', 'EPSG:3005') AS geom
                       FROM clip_input"""
                )
                connection.execute(
                    """CREATE OR REPLACE TEMP TABLE clip_segments AS
                       WITH previous_points AS (
                           SELECT *,
                                  lag(point_time) OVER trip_order AS start_time,
                                  lag(geom) OVER trip_order AS start_geom
                           FROM projected_points
                           WINDOW trip_order AS (PARTITION BY trip_id ORDER BY point_order)
                       )
                       SELECT trip_id, start_time, point_time AS end_time, start_geom,
                              ST_MakeLine(start_geom, geom) AS geom,
                              ST_Distance(start_geom, geom) AS segment_length
                       FROM previous_points
                       WHERE start_geom IS NOT NULL AND ST_Distance(start_geom, geom) > 0"""
                )
                connection.execute(
                    """INSERT INTO batch_times
                       SELECT DISTINCT trip_id, NULL, NULL FROM projected_points
                       UNION ALL
                       SELECT point.trip_id, min(point.point_time), max(point.point_time)
                       FROM projected_points AS point
                       JOIN clip_zones AS zone ON ST_Intersects(point.geom, zone.geom)
                       GROUP BY point.trip_id"""
                )
                # Projection UNNEST avoids DuckDB's geometry-heavy lateral/delimiter hash join.
                connection.execute(
                    """INSERT INTO batch_zone_km
                       SELECT trip_id, zone_name, sum(ST_Length(part.geom)) / 1000.0,
                              min(start_time + (end_time - start_time) *
                                  least(
                                      ST_Distance(start_geom, ST_StartPoint(part.geom)),
                                      ST_Distance(start_geom, ST_EndPoint(part.geom))
                                  ) / segment_length),
                              max(start_time + (end_time - start_time) *
                                  greatest(
                                      ST_Distance(start_geom, ST_StartPoint(part.geom)),
                                      ST_Distance(start_geom, ST_EndPoint(part.geom))
                                  ) / segment_length),
                              ST_LineMerge(
                                  ST_Collect(list(part.geom ORDER BY start_time)),
                                  true
                              )
                       FROM (
                           SELECT segment.trip_id, zone.zone_name, segment.start_time, segment.end_time,
                                  segment.start_geom, segment.segment_length,
                                  UNNEST(ST_Dump(ST_Intersection(segment.geom, zone.geom))) AS part
                           FROM clip_segments AS segment
                           JOIN clip_zones AS zone ON ST_Intersects(segment.geom, zone.geom)
                       )
                       WHERE ST_GeometryType(part.geom) = 'LINESTRING' AND ST_Length(part.geom) > 0
                       GROUP BY trip_id, zone_name"""
                )
            finally:
                connection.unregister("clip_input")
            # Retain the last point so a segment spanning batches is clipped once.
            previous_point = batch.slice(batch.num_rows - 1, 1)

        connection.execute(
            """CREATE TEMP TABLE aoi_times AS
               SELECT trip_id, min(aoi_start_time) AS aoi_start_time, max(aoi_end_time) AS aoi_end_time
               FROM (
                   SELECT trip_id, aoi_start_time, aoi_end_time FROM batch_times
                   UNION ALL
                   SELECT trip_id, aoi_start_time, aoi_end_time FROM batch_zone_km
               )
               GROUP BY trip_id"""
        )
        connection.execute(
            """CREATE TEMP TABLE zone_km AS
               SELECT trip_id, zone_name, sum(distance_km) AS distance_km,
                      ST_LineMerge(
                          ST_Collect(list(geometry ORDER BY aoi_start_time)),
                          true
                      ) AS geometry
               FROM batch_zone_km
               GROUP BY trip_id, zone_name"""
        )

        zone_columns_sql = ", ".join(
            f"coalesce(sum(zone.distance_km) FILTER (WHERE zone.zone_name = ?), 0.0) "
            f"AS {_quote_identifier(name + '_km')}"
            for name in zone_names
        )
        summary_query = f"""SELECT trips.trip_id, aoi.aoi_start_time, aoi.aoi_end_time,
                                   {zone_columns_sql}
                            FROM (SELECT trip_id FROM aoi_times) AS trips
                            LEFT JOIN aoi_times AS aoi USING (trip_id)
                            LEFT JOIN zone_km AS zone USING (trip_id)
                            GROUP BY trips.trip_id, aoi.aoi_start_time, aoi.aoi_end_time
                            ORDER BY trips.trip_id"""
        trip_count = connection.execute("SELECT count(*) FROM aoi_times").fetchone()[0]
        processed_tracks_query = """SELECT zone.trip_id, zone.zone_name AS zone,
                                           zone.distance_km AS len_km,
                                           aoi.aoi_start_time, aoi.aoi_end_time,
                                           ST_SetCRS(zone.geometry, 'EPSG:3005') AS geometry
                                    FROM zone_km AS zone
                                    JOIN aoi_times AS aoi USING (trip_id)
                                    ORDER BY zone.trip_id, zone.zone_name"""
        _reserve_outputs([output_path, geometry_output_path])
        try:
            connection.execute(
                f"COPY ({summary_query}) TO ? (FORMAT PARQUET)",
                [*zone_names, str(output_path)],
            )
            connection.execute(
                f"COPY ({processed_tracks_query}) TO ? (FORMAT PARQUET)",
                [str(geometry_output_path)],
            )
        except (duckdb.Error, OSError, ValueError):
            output_path.unlink(missing_ok=True)
            geometry_output_path.unlink(missing_ok=True)
            raise
        return trip_count
    finally:
        connection.close()
