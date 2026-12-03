import csv
from datetime import datetime

import pytest
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from textual.widgets import Button, Checkbox, Input, Static, TabbedContent

from vessel_trips.app import VesselTripsApp, validate_reporting_dates
from vessel_trips.config import Preferences, load_preferences, save_preferences


def test_preferences_roundtrip_windows_paths(tmp_path):
    path = tmp_path / "settings" / "config.toml"
    prefs = Preferences(
        r"C:\Users\Name\AIS data",
        r"D:\results",
        12.5,
        8000,
        "2026-06-15 07:00:00",
        "2026-06-01 07:00:00",
        "2026-11-01 07:00:00",
        r"C:\Users\Name\zones.shp",
        "123456780, 123456781",
    )
    save_preferences(path, prefs)
    assert load_preferences(path) == prefs
    assert load_preferences(tmp_path / "missing.toml") == Preferences()


def test_preferences_migrate_legacy_output_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('output_path = "/data/results/trips.parquet"\n', encoding="utf-8")
    assert load_preferences(path).output_dir == "/data/results"


async def test_tui_inspect_continue_and_save(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    with (root / "data.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["MMSI", "Type of ship", "Latitude (DD.ddd)", "Longitude (DDD.ddd)", "Date time stamp"])
        writer.writerows([
            ["123456780", "[31] Towing", 0, 0, "2026-01-01 00:00:00"],
            ["123456780", "[31] Towing", 0, 0.001, "2026-01-01 00:02:00"],
            ["123456781", "[70] Cargo", 10, 10, "2026-01-01 00:00:00"],
        ])
    config = tmp_path / "config.toml"
    output_dir = tmp_path / "out"
    output = output_dir / "trips.parquet"
    output_dir.mkdir()
    output.write_bytes(b"previous trips")
    timestamp = datetime.fromtimestamp(output.stat().st_mtime).strftime("%Y-%m-%d_%H-%M-%S")
    backup = output.with_name(f"{output.name}.{timestamp}.bak")
    backup.write_bytes(b"older backup")
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#input-root", Input).value = str(root)
        app.query_one("#output-dir", Input).value = str(output_dir)
        app.query_one("#zones-shp-path", Input).value = str(tmp_path / "zones.shp")
        app.query_one("#include-mmsis", Checkbox).value = True
        app.query_one("#mmsis", Input).value = "123456781"
        app.query_one("#season-start", Input).value = "2026-01-01 00:00:00"
        app.query_one("#season-end", Input).value = "2026-11-02 07:00:00"
        app.query_one("#first-period-end", Input).value = "2026-01-15 00:00:00"
        app.query_one("#minutes", Input).value = "15"
        await pilot.click("#inspect")
        await pilot.pause()
        assert not app.query_one("#continue", Button).disabled
        assert output_dir.is_dir()
        assert output.read_bytes() == b"previous trips"
        assert "2026-01-01 00:01:00" in str(app.query_one("#coverage", Static).render())
        assert load_preferences(config).max_minutes == 15
        assert load_preferences(config).first_period_end == "2026-01-15 00:00:00"
        assert load_preferences(config).season_start == "2026-01-01 00:00:00"
        assert load_preferences(config).season_end == "2026-11-02 07:00:00"
        assert load_preferences(config).zones_shp_path == str(tmp_path / "zones.shp")
        assert load_preferences(config).mmsis == "123456781"
        await pilot.click("#continue")
        await pilot.pause()
        assert output.is_file()
        assert backup.read_bytes() == b"older backup"
        assert output.with_name(f"{backup.stem}.1.bak").read_bytes() == b"previous trips"
        assert "Wrote 2 trip" in str(app.query_one("#status", Static).render())
        assert app.analysis is None
        await pilot.click("#reset")
        assert not app.query_one("#inspect", Button).disabled


async def test_track_processing_tab_summarizes_trips_parquet(tmp_path):
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    config = tmp_path / "config.toml"
    save_preferences(config, Preferences(output_dir=str(output_dir)))
    app = VesselTripsApp(config)

    async with app.run_test(size=(120, 60)) as pilot:
        tabs = app.query_one("#workflow-tabs", TabbedContent)
        assert tabs.active == "create-tracks"

        tabs.active = "track-processing"
        await pilot.pause()
        summary = str(app.query_one("#track-summary", Static).render())
        assert "trips.parquet not found in output directory" in summary
        assert "Use 'Create tracks'" in summary

        output = output_dir / "trips.parquet"
        pq.write_table(pa.table({"trip_id": ["a", "b"], "mmsi": ["123456789", "987654321"]}), output)
        tabs.active = "create-tracks"
        await pilot.pause()
        tabs.active = "track-processing"
        await pilot.pause()

        summary = str(app.query_one("#track-summary", Static).render())
        assert "Trips: 2" in summary
        assert "Columns: trip_id, mmsi" in summary
        assert f"Size: {output.stat().st_size:,} bytes" in summary
        assert "Last modified:" in summary


async def test_track_processing_validates_zones_geometry_type(tmp_path):
    zones_paths = {
        epsg: tmp_path / f"zones-{epsg}.shp"
        for epsg in ("3005", "4326")
    }
    connection = duckdb.connect()
    try:
        connection.execute("LOAD spatial")
        connection.execute("SET geometry_always_xy=true")
        for epsg, path in zones_paths.items():
            connection.execute(
                f"""COPY (
                       SELECT ST_Transform(ST_Point(0, 0), 'EPSG:4326', 'EPSG:{epsg}') AS geom
                   )
                   TO ? WITH (FORMAT GDAL, DRIVER 'ESRI Shapefile', SRS 'EPSG:{epsg}')""",
                [str(path)],
            )
    finally:
        connection.close()

    config = tmp_path / "config.toml"
    save_preferences(config, Preferences(zones_shp_path=str(zones_paths["3005"])))
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#workflow-tabs", TabbedContent).active = "track-processing"
        await pilot.pause()
        await pilot.click("#validate-zones")
        await pilot.pause()
        status = str(app.query_one("#zones-validation-status", Static).render())
        assert "Zones shapefile is valid" in status
        assert "GEOMETRY('EPSG:3005')" in status

        app.query_one("#zones-shp-path", Input).value = str(zones_paths["4326"])
        await pilot.pause()
        await pilot.click("#validate-zones")
        await pilot.pause()
        status = str(app.query_one("#zones-validation-status", Static).render())
        assert "must be GEOMETRY('EPSG:3005')" in status
        assert "GEOMETRY('EPSG:4326')" in status


async def test_track_processing_clip_button_writes_summary(tmp_path, monkeypatch):
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    points_path = output_dir / "trips_points.parquet"
    points_path.touch()
    zones_path = tmp_path / "zones.shp"
    zones_path.touch()
    config = tmp_path / "config.toml"
    save_preferences(
        config,
        Preferences(output_dir=str(output_dir), zones_shp_path=str(zones_path)),
    )

    def fake_clip_tracks(points, zones, output, tracks_output):
        assert points == points_path
        assert zones == zones_path
        output.write_bytes(b"summary")
        tracks_output.write_bytes(b"tracks")
        return 3

    monkeypatch.setattr("vessel_trips.app.clip_tracks", fake_clip_tracks)
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#workflow-tabs", TabbedContent).active = "track-processing"
        await pilot.pause()
        await pilot.click("#clip-tracks")
        await pilot.pause()
        assert "Wrote AOI times and zone distances for 3 trip(s)" in str(
            app.query_one("#clip-status", Static).render()
        )
    assert (output_dir / "trip_zone_summary.parquet").read_bytes() == b"summary"
    assert (output_dir / "trip_zone_tracks.parquet").read_bytes() == b"tracks"


async def test_track_processing_clip_button_reports_missing_points(tmp_path):
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    zones_path = tmp_path / "zones.shp"
    save_preferences(
        tmp_path / "config.toml",
        Preferences(output_dir=str(output_dir), zones_shp_path=str(zones_path)),
    )
    app = VesselTripsApp(tmp_path / "config.toml")

    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#workflow-tabs", TabbedContent).active = "track-processing"
        await pilot.pause()
        await pilot.click("#clip-tracks")
        status = str(app.query_one("#clip-status", Static).render())
        assert status == "Trip points not found. Use 'Create tracks' first."


async def test_tui_shows_invalid_preferences(tmp_path):
    config = tmp_path / "broken.toml"
    config.write_text("invalid = [", encoding="utf-8")
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        await pilot.pause(0.7)
        assert "Could not load preferences" in str(app.query_one("#status", Static).render())
        assert config.read_text(encoding="utf-8") == "invalid = ["


async def test_quit_after_review_without_export(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "input"
    root.mkdir()
    (root / "data.csv").write_text(
        "MMSI,Type of ship,Latitude (DD.ddd),Longitude (DDD.ddd),Date time stamp\n"
        "123456780,31,0,0,2026-01-01 00:00:00\n", encoding="utf-8"
    )
    config = tmp_path / "config.toml"
    output_dir = tmp_path / "OUTPUT"
    output = output_dir / "trips.parquet"
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#input-root", Input).value = str(root)
        app.query_one("#zones-shp-path", Input).value = str(tmp_path / "zones.shp")
        assert app.query_one("#output-dir", Input).placeholder == (
            "Output directory. Will be created if it doesn't exist. Leave blank for .\\OUTPUT"
        )
        app.query_one("#season-start", Input).value = "2026-01-01 00:00:00"
        app.query_one("#season-end", Input).value = "2026-11-01 07:00:00"
        app.query_one("#first-period-end", Input).value = "2026-01-15 00:00:00"
        await pilot.click("#inspect")
        await pilot.pause()
        assert "No gaps found." in str(app.query_one("#coverage", Static).render())
        assert output_dir.is_dir()
        await pilot.click("#quit")
    assert not output.exists()


async def test_unfiltered_export_requires_confirmation(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    (root / "data.csv").write_text(
        "MMSI,Type of ship,Latitude (DD.ddd),Longitude (DDD.ddd),Date time stamp\n"
        "123456780,70,0,0,2026-01-01 00:00:00\n"
        "123456781,90,10,10,2026-01-01 00:00:00\n",
        encoding="utf-8",
    )
    output_dir = tmp_path / "out"
    app = VesselTripsApp(tmp_path / "config.toml")
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#input-root", Input).value = str(root)
        app.query_one("#output-dir", Input).value = str(output_dir)
        app.query_one("#zones-shp-path", Input).value = str(tmp_path / "zones.shp")
        app.query_one("#include-ship-types", Checkbox).value = False
        app.query_one("#season-start", Input).value = "2026-01-01 00:00:00"
        app.query_one("#season-end", Input).value = "2026-11-01 07:00:00"
        app.query_one("#first-period-end", Input).value = "2026-01-15 00:00:00"
        await pilot.click("#inspect")
        await pilot.pause()

        await pilot.click("#continue")
        assert "all vessel types" in str(app.screen.query_one("#confirm-message", Static).render())
        await pilot.click("#cancel-all")
        assert not (output_dir / "trips.parquet").exists()

        await pilot.click("#continue")
        await pilot.click("#confirm-all")
        await pilot.pause()
        assert "Wrote 2 trip" in str(app.query_one("#status", Static).render())


async def test_tui_warns_when_zones_shapefile_path_does_not_end_in_shp(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    (root / "data.csv").write_text(
        "MMSI,Type of ship,Latitude (DD.ddd),Longitude (DDD.ddd),Date time stamp\n"
        "123456780,31,0,0,2026-01-01 00:00:00\n", encoding="utf-8"
    )
    app = VesselTripsApp(tmp_path / "config.toml")
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#input-root", Input).value = str(root)
        app.query_one("#season-start", Input).value = "2026-01-01 00:00:00"
        app.query_one("#season-end", Input).value = "2026-11-01 07:00:00"
        app.query_one("#first-period-end", Input).value = "2026-01-15 00:00:00"

        warning = app.query_one("#zones-shp-warning", Static)
        assert "should end in .shp" in str(warning.render())

        app.query_one("#zones-shp-path", Input).value = str(tmp_path / "zones.geojson")
        await pilot.pause()
        assert "should end in .shp" in str(warning.render())

        app.query_one("#zones-shp-path", Input).value = str(tmp_path / "zones.SHP")
        await pilot.pause()
        assert str(warning.render()).strip() == ""

        app.query_one("#zones-shp-path", Input).value = str(tmp_path / "zones.geojson")
        await pilot.pause()
        assert "should end in .shp" in str(warning.render())
        await pilot.click("#inspect")
        await pilot.pause()
        assert not app.query_one("#continue", Button).disabled


async def test_preferences_save_valid_edits_even_with_an_invalid_threshold(tmp_path):
    config = tmp_path / "config.toml"
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#output-dir", Input).value = r"C:\new\data"
        app.query_one("#season-start", Input).value = "2026-05-01 07:00:00"
        app.query_one("#season-end", Input).value = "2026-12-01 07:00:00"
        app.query_one("#first-period-end", Input).value = "2026-06-15 07:00:00"
        app.query_one("#minutes", Input).value = ""
        app.query_one("#meters", Input).value = "5000"
        await pilot.pause(0.7)
        assert load_preferences(config) == Preferences(
            "", r"C:\new\data", 60, 5000, "2026-06-15 07:00:00",
            "2026-05-01 07:00:00", "2026-12-01 07:00:00",
        )


async def test_other_preference_edits_do_not_persist_season_defaults(tmp_path):
    config = tmp_path / "config.toml"
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#meters", Input).value = "15000"
        await pilot.pause(0.7)
        prefs = load_preferences(config)
        assert prefs.max_meters == 15000
        assert prefs.season_start == ""
        assert prefs.season_end == ""


async def test_tui_persists_and_restores_mmsis_input(tmp_path):
    config = tmp_path / "config.toml"
    saved_mmsis = "123456780, 123456781"
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)) as pilot:
        app.query_one("#mmsis", Input).value = saved_mmsis
        await pilot.pause(0.7)
        assert load_preferences(config).mmsis == saved_mmsis

    restored_app = VesselTripsApp(config)
    async with restored_app.run_test(size=(120, 60)):
        assert restored_app.query_one("#mmsis", Input).value == saved_mmsis


async def test_tui_restores_saved_first_period_end(tmp_path):
    config = tmp_path / "config.toml"
    save_preferences(config, Preferences(
        first_period_end="2026-06-15 07:00:00",
        season_start="2026-05-01 07:00:00",
        season_end="2026-12-01 07:00:00",
    ))
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 60)):
        assert app.query_one("#first-period-end", Input).value == "2026-06-15 07:00:00"
        assert app.query_one("#season-start", Input).value == "2026-05-01 07:00:00"
        assert app.query_one("#season-end", Input).value == "2026-12-01 07:00:00"


@pytest.mark.parametrize(
    ("start", "end", "first_end", "error"),
    [
        ("2026-06-01 07:00:00", "2026-11-01 07:00:00", "", "First reporting period end"),
        ("bad", "2026-11-01 07:00:00", "2026-06-15 07:00:00", "Season start"),
        ("2026-06-01 07:00:00", "2026-02-30 07:00:00", "2026-06-15 07:00:00", "Season end"),
        ("2026-06-01 07:00:00", "2026-11-01 07:00:00", "2026-06-01 07:00:00", "later than season start"),
        ("2026-06-01 07:00:00", "2026-11-01 07:00:00", "2026-06-01 06:59:59", "later than season start"),
        ("2026-06-01 07:00:00", "2026-06-01 07:00:00", "2026-06-15 07:00:00", "Season end must be later"),
        ("2026-06-01 07:00:00", "2026-11-01 07:00:00", "2026-06-15 07:00:00+02:00", "First reporting period end"),
    ],
)
def test_invalid_reporting_dates(start, end, first_end, error):
    with pytest.raises(ValueError, match=error):
        validate_reporting_dates(start, end, first_end)


def test_valid_reporting_dates_across_years():
    validate_reporting_dates("2026-12-31 23:59:59", "2027-06-01 00:00:00", "2027-01-01 00:00:00")


async def test_tui_reporting_date_defaults_and_validation(tmp_path):
    app = VesselTripsApp(tmp_path / "config.toml")
    async with app.run_test(size=(120, 60)) as pilot:
        year = datetime.now().year
        assert app.query_one("#season-start", Input).value == f"{year}-06-01 07:00:00"
        assert app.query_one("#season-end", Input).value == f"{year}-11-01 07:00:00"
        assert app.query_one("#first-period-end", Input).value == ""
        await pilot.click("#inspect")
        assert "First reporting period end" in str(app.query_one("#status", Static).render())
        assert app.query_one("#continue", Button).disabled
        app.query_one("#first-period-end", Input).value = f"{year}-06-01 07:00:00"
        await pilot.pause(0.3)
        await pilot.click("#inspect")
        assert "later than season start" in str(app.query_one("#status", Static).render())
