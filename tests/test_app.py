import csv

from textual.widgets import Button, Input, Static

from vessel_trips.app import VesselTripsApp
from vessel_trips.config import Preferences, load_preferences, save_preferences


def test_preferences_roundtrip_windows_paths(tmp_path):
    path = tmp_path / "settings" / "config.toml"
    prefs = Preferences(r"C:\Users\Name\AIS data", r"D:\results\trips.parquet", 12.5, 8000)
    save_preferences(path, prefs)
    assert load_preferences(path) == prefs
    assert load_preferences(tmp_path / "missing.toml") == Preferences()


async def test_tui_inspect_continue_and_save(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    with (root / "data.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["MMSI", "Type of ship", "Latitude (DD.ddd)", "Longitude (DDD.ddd)", "Date time stamp"])
        writer.writerows([
            ["123456780", "31", 0, 0, "2026-01-01 00:00:00"],
            ["123456780", "31", 0, 0.001, "2026-01-01 00:02:00"],
        ])
    config = tmp_path / "config.toml"
    output = tmp_path / "out.parquet"
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 45)) as pilot:
        app.query_one("#input-root", Input).value = str(root)
        app.query_one("#output-path", Input).value = str(output)
        app.query_one("#minutes", Input).value = "15"
        await pilot.click("#inspect")
        await pilot.pause()
        assert not app.query_one("#continue", Button).disabled
        assert "2026-01-01 00:01:00" in str(app.query_one("#coverage", Static).render())
        assert load_preferences(config).max_minutes == 15
        await pilot.click("#continue")
        await pilot.pause()
        assert output.is_file()
        assert "Wrote 1 trip" in str(app.query_one("#status", Static).render())
        await pilot.click("#reset")
        assert not app.query_one("#inspect", Button).disabled


async def test_tui_shows_invalid_preferences(tmp_path):
    config = tmp_path / "broken.toml"
    config.write_text("invalid = [", encoding="utf-8")
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 45)) as pilot:
        await pilot.pause(0.7)
        assert "Could not load preferences" in str(app.query_one("#status", Static).render())
        assert config.read_text(encoding="utf-8") == "invalid = ["


async def test_quit_after_review_without_export(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    (root / "data.csv").write_text(
        "MMSI,Type of ship,Latitude (DD.ddd),Longitude (DDD.ddd),Date time stamp\n"
        "123456780,31,0,0,2026-01-01 00:00:00\n", encoding="utf-8"
    )
    config = tmp_path / "config.toml"
    output = tmp_path / "out.parquet"
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 45)) as pilot:
        app.query_one("#input-root", Input).value = str(root)
        app.query_one("#output-path", Input).value = str(output)
        await pilot.click("#inspect")
        await pilot.pause()
        assert "No gaps found." in str(app.query_one("#coverage", Static).render())
        await pilot.click("#quit")
    assert not output.exists()


async def test_preferences_save_valid_edits_even_with_an_invalid_threshold(tmp_path):
    config = tmp_path / "config.toml"
    app = VesselTripsApp(config)
    async with app.run_test(size=(120, 45)) as pilot:
        app.query_one("#input-root", Input).value = r"C:\new\data"
        app.query_one("#minutes", Input).value = ""
        app.query_one("#meters", Input).value = "5000"
        await pilot.pause(0.7)
        assert load_preferences(config) == Preferences(r"C:\new\data", "", 60, 5000)
