import csv
import json
from datetime import datetime
from pathlib import Path

import pytest
import duckdb

from vessel_trips.analysis import Analysis, Gap, clip_tracks, parse_mmsis


HEADER = ["MMSI", "Type of ship", "Latitude (DD.ddd)", "Longitude (DDD.ddd)", "Date time stamp"]


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(HEADER)
        writer.writerows(rows)


@pytest.fixture
def analysis():
    instance = Analysis()
    yield instance
    instance.close()


def test_coverage_uses_all_valid_timestamps_across_recursive_files(tmp_path, analysis):
    write_csv(tmp_path / "nested" / "first.CSV", [
        ["123456789", "70", 0, 0, "2026-01-01 12:00:30"],
        ["", "", "", "", "invalid"],
        ["", "", "", "", "2026-01-01 12:03:00"],
    ])
    write_csv(tmp_path / "second.csv", [
        ["", "", "", "", "2026-01-01 12:03:59"],
        ["", "", "", "", "2026-01-01 12:04:00"],
    ])
    result = analysis.inspect(tmp_path)
    assert result.first == datetime(2026, 1, 1, 12, 0, 30)
    assert result.last == datetime(2026, 1, 1, 12, 4)
    assert result.invalid_timestamps == 1
    assert result.gaps == [Gap(datetime(2026, 1, 1, 12, 1), datetime(2026, 1, 1, 12, 2), 2)]


@pytest.mark.parametrize("separator", ["/", "\\"])
def test_inspect_accepts_trailing_directory_separator(tmp_path, analysis, separator):
    write_csv(tmp_path / "data.csv", [["", "", "", "", "2026-01-01 12:00:00"]])
    root = Path(f"{tmp_path}{separator}")
    assert analysis.inspect(root).first == datetime(2026, 1, 1, 12, 0)


def test_no_gap_and_no_valid_timestamps(tmp_path, analysis):
    path = tmp_path / "data.csv"
    write_csv(path, [["", "", "", "", "2026-01-01 12:00:59"], ["", "", "", "", "2026-01-01 12:01:00"]])
    assert analysis.inspect(tmp_path).gaps == []
    write_csv(path, [["", "", "", "", "bad"]])
    with pytest.raises(ValueError, match="No valid timestamps"):
        analysis.inspect(tmp_path)


def test_export_filters_splits_and_produces_geoparquet(tmp_path, analysis):
    write_csv(tmp_path / "input.csv", [
        ["012345678", "[31] Towing", 0, 0, "2026-01-01 00:00:00"],
        ["012345678", "[31] Towing", 0, 0.001, "2026-01-01 01:00:00"],
        ["012345678", "[31] Towing", 0, 0.002, "2026-01-01 02:00:01"],
        ["012345678", "[31] Towing", 0, 1, "2026-01-01 02:00:01"],
        ["123456780", "[32] Towing vessel", 10, 10, "2026-01-01 00:00:00"],
        ["123456781", "[52] Tug", 10, 10, "2026-01-01 00:00:00"],
        ["123456782", "[70] Cargo", 10, 10, "2026-01-01 00:00:00"],
        ["123456787", "[310] Other", 10, 10, "2026-01-01 00:00:00"],
        ["123456788", "[70] Other [31]", 10, 10, "2026-01-01 00:00:00"],
        ["123456789", "[31] Towing", 0, 0, "2026-01-01 00:00:00"],
        ["987654321", "[31] Towing", 0, 0, "2026-01-01 00:00:00"],
        ["111111111", "[31] Towing", 0, 0, "2026-01-01 00:00:00"],
        ["999999999", "[31] Towing", 0, 0, "2026-01-01 00:00:00"],
        ["123456783", "[31] Towing", 91, 0, "2026-01-01 00:00:00"],
        ["123456784", "[31] Towing", 0, 181, "2026-01-01 00:00:00"],
        ["123456785", "[31] Towing", "NaN", 0, "2026-01-01 00:00:00"],
        ["123456786", "[31] Towing", 0, 0, "not a timestamp"],
    ])
    analysis.inspect(tmp_path)
    output = tmp_path / "trips.parquet"
    assert analysis.export(output, [], 60, 20000) == 5
    points = tmp_path / "trips_points.parquet"
    assert points.is_file()
    assert analysis.connection.execute(
        "SELECT trip_id, point_order FROM read_parquet(?) ORDER BY trip_id, point_order",
        [str(points)],
    ).fetchall()[:2] == [
        ("012345678_20260101_000000", 1),
        ("012345678_20260101_000000", 2),
    ]
    rows = analysis.connection.execute(
        "SELECT trip_id, mmsi, point_count, ST_AsText(geometry) FROM read_parquet(?) ORDER BY trip_id",
        [str(output)],
    ).fetchall()
    assert rows == [
        ("012345678_20260101_000000", "012345678", 2, "LINESTRING (0 0, 0.001 0)"),
        ("012345678_20260101_020001", "012345678", 1, "POINT (0.002 0)"),
        ("012345678_20260101_020001_2", "012345678", 1, "POINT (1 0)"),
        ("123456780_20260101_000000", "123456780", 1, "POINT (10 10)"),
        ("123456781_20260101_000000", "123456781", 1, "POINT (10 10)"),
    ]
    metadata = dict(analysis.connection.execute("SELECT key, value FROM parquet_kv_metadata(?)", [str(output)]).fetchall())
    geo = json.loads(metadata[b"geo"])
    assert geo["primary_column"] == "geometry"
    assert geo["columns"]["geometry"]["encoding"] == "WKB"
    with pytest.raises(FileExistsError):
        analysis.export(output, [], 60, 20000)


def test_explicit_mmsi_bypasses_ship_type_and_distance_boundary(tmp_path, analysis):
    write_csv(tmp_path / "input.csv", [
        ["123456782", "[70] Cargo", 0, 0, "2026-01-01 00:00:00"],
        ["123456782", "[70] Cargo", 0, 1, "2026-01-01 00:01:00"],
    ])
    analysis.inspect(tmp_path)
    analysis.connection.execute("LOAD spatial; SET geometry_always_xy=true")
    distance = analysis.connection.execute("SELECT ST_Distance_Spheroid(ST_Point(0,0), ST_Point(1,0))").fetchone()[0]
    assert analysis.export(
        tmp_path / "equal.parquet", [123456782], 60, distance,
        include_ship_types=False, include_mmsis=True,
    ) == 1
    assert analysis.export(
        tmp_path / "less.parquet", [123456782], 60, distance - 0.001,
        include_ship_types=False, include_mmsis=True,
    ) == 2
    with pytest.raises(ValueError, match="No valid points"):
        analysis.export(
            tmp_path / "none.parquet", [123456780], 60, 20000,
                include_ship_types=False, include_mmsis=True,
        )


def test_export_unions_ship_types_and_selected_mmsis(tmp_path, analysis):
    write_csv(tmp_path / "input.csv", [
        ["123456780", "[31] Towing", 0, 0, "2026-01-01 00:00:00"],
        ["123456781", "[70] Cargo", 10, 10, "2026-01-01 00:00:00"],
        ["123456782", "[70] Cargo", 20, 20, "2026-01-01 00:00:00"],
    ])
    analysis.inspect(tmp_path)
    output = tmp_path / "union.parquet"
    assert analysis.export(
        output, [123456781], 60, 20000, include_ship_types=True, include_mmsis=True,
    ) == 2
    assert analysis.connection.execute(
        "SELECT mmsi FROM read_parquet(?) ORDER BY mmsi", [str(output)]
    ).fetchall() == [("123456780",), ("123456781",)]


def test_export_without_filters_includes_all_vessel_types(tmp_path, analysis):
    write_csv(tmp_path / "input.csv", [
        ["123456780", "[70] Cargo", 0, 0, "2026-01-01 00:00:00"],
        ["123456781", "[90] Other", 10, 10, "2026-01-01 00:00:00"],
    ])
    analysis.inspect(tmp_path)
    output = tmp_path / "all.parquet"
    assert analysis.export(
        output, [], 60, 20000, include_ship_types=False, include_mmsis=False,
    ) == 2


def test_validation_and_missing_inputs(tmp_path, analysis):
    assert parse_mmsis("012345678, 123456780;123456780") == [12345678, 123456780]
    assert parse_mmsis("") == []
    with pytest.raises(ValueError, match="nine-digit"):
        parse_mmsis("123")
    with pytest.raises(ValueError, match="No CSV"):
        analysis.inspect(tmp_path)
    (tmp_path / "bad.csv").write_text("MMSI,Date time stamp\n123456780,2026-01-01\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required CSV columns"):
        analysis.inspect(tmp_path)
    with pytest.raises(ValueError, match="thresholds"):
        analysis.export(tmp_path / "out.parquet", [], float("nan"), 1)


@pytest.mark.parametrize("batch_size", [1, 8192])
def test_clip_tracks_interpolates_aoi_times_and_sums_zone_distance(tmp_path, analysis, monkeypatch, batch_size):
    monkeypatch.setattr("vessel_trips.analysis._CLIP_BATCH_SIZE", batch_size)
    spatial = duckdb.connect()
    try:
        spatial.execute("LOAD spatial; SET geometry_always_xy=true")
        x0, y0 = spatial.execute(
            """SELECT ST_X(projected), ST_Y(projected)
               FROM (SELECT ST_Transform(ST_Point(-123, 49), 'EPSG:4326', 'EPSG:3005') AS projected)"""
        ).fetchone()
        zones_path = tmp_path / "zones.shp"
        spatial.execute(
            """COPY (
                   SELECT 'Zone A' AS "DESC_",
                          ST_SetCRS(ST_MakeEnvelope(?, ?, ?, ?), 'EPSG:3005') AS geom
                   UNION ALL
                   SELECT 'Zone B' AS "DESC_",
                          ST_SetCRS(ST_MakeEnvelope(?, ?, ?, ?), 'EPSG:3005') AS geom
               )
               TO ? WITH (FORMAT GDAL, DRIVER 'ESRI Shapefile', SRS 'EPSG:3005')""",
            [
                x0, y0 - 500, x0 + 2000, y0 + 500,
                x0 + 2000, y0 - 500, x0 + 4000, y0 + 500,
                str(zones_path),
            ],
        )
        track_coordinates = [
            spatial.execute(
                """SELECT ST_X(geographic), ST_Y(geographic)
                   FROM (
                       SELECT ST_Transform(
                           ST_SetCRS(ST_Point(?, ?), 'EPSG:3005'),
                           'EPSG:4326'
                       ) AS geographic
                   )""",
                [x0 + offset, y0],
            ).fetchone()
            for offset in (-1000, 1000, 3000, 5000, 1000, -1000)
        ]
        simple_track = [
            spatial.execute(
                """SELECT ST_X(geographic), ST_Y(geographic)
                   FROM (
                       SELECT ST_Transform(
                           ST_SetCRS(ST_Point(?, ?), 'EPSG:3005'),
                           'EPSG:4326'
                       ) AS geographic
                   )""",
                [x0 + offset, y0],
            ).fetchone()
            for offset in (200, 600, 1000, 1400)
        ]
    finally:
        spatial.close()

    inside_lon, inside_lat = track_coordinates[1]
    write_csv(tmp_path / "input.csv", [
        ["123456780", "[31] Towing", lat, lon, f"2026-01-01 00:{index * 10:02d}:00"]
        for index, (lon, lat) in enumerate(track_coordinates)
    ] + [
        ["123456781", "[31] Towing", 49, -120, "2026-01-01 00:00:00"],
        ["123456782", "[31] Towing", inside_lat, inside_lon, "2026-01-01 00:00:00"],
        ["123456782", "[31] Towing", inside_lat, inside_lon, "2026-01-01 00:10:00"],
        *[
            ["123456783", "[31] Towing", lat, lon, f"2026-01-01 00:{index * 10:02d}:00"]
            for index, (lon, lat) in enumerate(simple_track)
        ],
    ])
    analysis.inspect(tmp_path)
    trips_path = tmp_path / "trips.parquet"
    assert analysis.export(trips_path, [], 60, 20000) == 4

    summary_path = tmp_path / "trip_zone_summary.parquet"
    assert clip_tracks(tmp_path / "trips_points.parquet", zones_path, summary_path) == 4
    rows = analysis.connection.execute(
        "SELECT * FROM read_parquet(?) ORDER BY trip_id", [str(summary_path)]
    ).fetchall()
    row = rows[0]
    assert row[0] == "123456780_20260101_000000"
    assert row[1] == datetime(2026, 1, 1, 0, 5)
    assert row[2] == datetime(2026, 1, 1, 0, 45)
    assert row[3] == pytest.approx(4, abs=0.01)
    assert row[4] == pytest.approx(4, abs=0.01)
    assert rows[1] == (
        "123456781_20260101_000000",
        None,
        None,
        0.0,
        0.0,
    )
    assert rows[2] == (
        "123456782_20260101_000000",
        datetime(2026, 1, 1, 0, 0),
        datetime(2026, 1, 1, 0, 10),
        0.0,
        0.0,
    )
    processed_rows = analysis.connection.execute(
        """SELECT trip_id, zone, len_km, aoi_start_time, aoi_end_time, ST_AsText(geometry)
           FROM read_parquet(?)
           ORDER BY trip_id, zone""",
        [str(tmp_path / "trip_zone_tracks.parquet")],
    ).fetchall()
    assert len(processed_rows) == 3
    assert processed_rows[0][:5] == (
        "123456780_20260101_000000",
        "Zone A",
        pytest.approx(4, abs=0.01),
        datetime(2026, 1, 1, 0, 5),
        datetime(2026, 1, 1, 0, 45),
    )
    assert processed_rows[0][5].startswith(("LINESTRING", "MULTILINESTRING"))
    assert processed_rows[1][:5] == (
        "123456780_20260101_000000",
        "Zone B",
        pytest.approx(4, abs=0.01),
        datetime(2026, 1, 1, 0, 5),
        datetime(2026, 1, 1, 0, 45),
    )
    assert processed_rows[1][5].startswith(("LINESTRING", "MULTILINESTRING"))
    line_rows = analysis.connection.execute(
        """SELECT ST_GeometryType(geometry), ST_NumPoints(geometry)
           FROM read_parquet(?)
           WHERE trip_id = '123456780_20260101_000000'
           ORDER BY zone""",
        [str(tmp_path / "trip_zone_tracks.parquet")],
    ).fetchall()
    assert all(num_points > 2 for _, num_points in line_rows)
    assert analysis.connection.execute(
        """SELECT ST_GeometryType(geometry), ST_NumPoints(geometry)
           FROM read_parquet(?)
           WHERE trip_id = '123456783_20260101_000000'""",
        [str(tmp_path / "trip_zone_tracks.parquet")],
    ).fetchone() == ("LINESTRING", 4)
    unordered = tmp_path / "unordered.parquet"
    analysis.connection.execute(
        "COPY (SELECT * FROM read_parquet(?) ORDER BY trip_id DESC, point_order DESC) TO ? (FORMAT PARQUET)",
        [str(tmp_path / "trips_points.parquet"), str(unordered)],
    )
    invalid_tracks = tmp_path / "invalid_tracks.parquet"
    with pytest.raises(ValueError, match="ordered by trip_id and point_order"):
        clip_tracks(
            unordered,
            zones_path,
            tmp_path / "invalid_summary.parquet",
            invalid_tracks,
        )
    assert not (tmp_path / "invalid_summary.parquet").exists()
    assert not invalid_tracks.exists()


def test_clip_tracks_with_complex_zone_under_memory_limit(tmp_path, monkeypatch):
    connection = duckdb.connect()
    try:
        connection.execute("LOAD spatial; SET geometry_always_xy=true")
        connection.execute(
            """COPY (
                   SELECT 'Zone A' AS "DESC_",
                          ST_SetCRS(
                              ST_Buffer(ST_Transform(ST_Point(-123, 49), 'EPSG:4326', 'EPSG:3005'),
                                        50000, 512),
                              'EPSG:3005'
                          ) AS geom
               ) TO ? (FORMAT GDAL, DRIVER 'ESRI Shapefile', SRS 'EPSG:3005')""",
            [str(tmp_path / "zones.shp")],
        )
        connection.execute(
            """COPY (
                   SELECT 'trip_' || (i // 100)::VARCHAR AS trip_id,
                          (i % 100)::BIGINT AS point_order,
                          TIMESTAMP '2026-01-01' + i * INTERVAL 1 SECOND AS timestamp,
                          -123 + (i % 100) * 0.0001 AS longitude, 49.0 AS latitude
                   FROM range(10000) AS points(i)
                   ORDER BY trip_id, point_order
               ) TO ? (FORMAT PARQUET)""",
            [str(tmp_path / "points.parquet")],
        )
    finally:
        connection.close()

    connect = duckdb.connect

    def limited_connect():
        result = connect()
        result.execute("SET memory_limit='64MB'; SET max_temp_directory_size='96MB'")
        return result

    monkeypatch.setattr("vessel_trips.analysis.duckdb.connect", limited_connect)
    output = tmp_path / "summary.parquet"
    tracks_output = tmp_path / "tracks.parquet"
    assert clip_tracks(
        tmp_path / "points.parquet",
        tmp_path / "zones.shp",
        output,
        tracks_output,
    ) == 100
    with connect() as verify:
        assert verify.execute("SELECT count(*) FROM read_parquet(?)", [str(output)]).fetchone()[0] == 100
        assert verify.execute("SELECT count(*) FROM read_parquet(?)", [str(tracks_output)]).fetchone()[0] == 100


def test_directory_read_errors_are_reported(tmp_path, analysis, monkeypatch):
    def failing_walk(root, onerror):
        onerror(PermissionError("Cannot read input directory"))
        return iter(())

    monkeypatch.setattr("vessel_trips.analysis.os.walk", failing_walk)
    with pytest.raises(PermissionError, match="Cannot read input directory"):
        analysis.inspect(tmp_path)
