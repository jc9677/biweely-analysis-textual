"""Textual interface for the vessel trip workflow."""

import asyncio
from datetime import datetime
from pathlib import Path
import tomllib

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from textual import on
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Footer, Header, Input, Label, Static, TabbedContent, TabPane

from .analysis import Analysis, Coverage, clip_tracks, parse_mmsis, validate_thresholds
from .config import Preferences, config_path, load_preferences, save_preferences


def validate_reporting_dates(start_text: str, end_text: str, first_end_text: str) -> None:
    def parse(value: str, label: str) -> datetime:
        value = value.strip()
        try:
            result = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            if result.strftime("%Y-%m-%d %H:%M:%S") != value:
                raise ValueError
            return result
        except ValueError:
            raise ValueError(f"{label} must be a UTC date and time in YYYY-MM-DD HH:MM:SS format.") from None

    start = parse(start_text, "Season start")
    end = parse(end_text, "Season end")
    first_end = parse(first_end_text, "First reporting period end")
    if end <= start:
        raise ValueError("Season end must be later than season start.")
    if first_end <= start:
        raise ValueError("First reporting period end must be later than season start.")


def describe_coverage(coverage: Coverage) -> str:
    lines = [
        f"First timestamp: {coverage.first}",
        f"Last timestamp:  {coverage.last}",
        f"Invalid or missing timestamps ignored: {coverage.invalid_timestamps}",
        "",
    ]
    if coverage.gaps:
        lines.append(f"Missing minutes: {sum(gap.minutes for gap in coverage.gaps)} in {len(coverage.gaps)} gap(s)")
        lines.extend(f"  {gap.start} through {gap.end} ({gap.minutes} min)" for gap in coverage.gaps)
    else:
        lines.append("No gaps found.")
    lines.append("\nContinue to create vessel trips, or quit.")
    return "\n".join(lines)


def backup_existing_output(output: Path) -> None:
    try:
        modified = output.stat().st_mtime
    except FileNotFoundError:
        return
    if not output.is_file():
        raise ValueError(f"Cannot back up {output}: it is not a file.")

    timestamp = datetime.fromtimestamp(modified).strftime("%Y-%m-%d_%H-%M-%S")
    backup = output.with_name(f"{output.name}.{timestamp}.bak")
    sequence = 1
    while backup.exists():
        backup = output.with_name(f"{output.name}.{timestamp}.{sequence}.bak")
        sequence += 1
    output.rename(backup)


def zones_geometry_type(zones_shp_path: str) -> list[tuple[str]]:
    connection = duckdb.connect()
    try:
        connection.execute("INSTALL spatial")
        connection.execute("LOAD spatial")
        return connection.execute(
            """SELECT column_type
               FROM (
                   DESCRIBE SELECT * FROM ST_Read(?)
               )
               WHERE column_name = 'geom'
               LIMIT 1""",
            [zones_shp_path],
        ).fetchall()
    finally:
        connection.close()


class ConfirmAllVesselsScreen(ModalScreen[bool]):
    CSS = """
    ConfirmAllVesselsScreen { align: center middle; }
    #confirm-dialog { width: 72; height: auto; padding: 1 2; border: thick $warning; background: $surface; }
    #confirm-message { height: auto; margin-bottom: 1; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-dialog"):
            yield Static(
                "Neither filter is enabled. This will produce tracks for all vessel types "
                "in the entire dataset. Continue?",
                id="confirm-message",
                markup=False,
            )
            with Horizontal():
                yield Button("Export all vessels", id="confirm-all", variant="warning")
                yield Button("Cancel", id="cancel-all")

    @on(Button.Pressed, "#confirm-all")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-all")
    def cancel(self) -> None:
        self.dismiss(False)


class VesselTripsApp(App):
    TITLE = "Vessel trip analysis"
    CSS = """
    Screen { layout: vertical; }
    #content, #track-content { padding: 1 2; }
    Input { margin-bottom: 1; }
    Horizontal { height: auto; margin: 1 0; }
    Button { margin-right: 1; }
    #status, #zones-shp-warning { height: auto; color: $warning; }
    #coverage { height: auto; margin: 1 0; }
    #track-summary { height: auto; }
    #zones-validation-status { height: auto; }
    #clip-status { height: auto; color: $warning; }
    """

    def __init__(self, preferences_path: Path | None = None) -> None:
        super().__init__()
        self.preferences_path = preferences_path or config_path()
        self.config_error = ""
        try:
            self.prefs = load_preferences(self.preferences_path)
        except (OSError, ValueError, TypeError, tomllib.TOMLDecodeError) as error:
            self.prefs = Preferences()
            self.config_error = f"Could not load preferences: {error}"
        self.analysis: Analysis | None = None
        self.save_timer = None
        self.dirty = False
        self.edited_season_fields: set[str] = set()
        year = datetime.now().year
        self.default_season_start = f"{year}-06-01 07:00:00"
        self.default_season_end = f"{year}-11-01 07:00:00"
        self.last_values = {
            "input-root": self.prefs.input_root,
            "output-dir": self.prefs.output_dir,
            "zones-shp-path": self.prefs.zones_shp_path,
            "mmsis": self.prefs.mmsis,
            "minutes": str(self.prefs.max_minutes),
            "meters": str(self.prefs.max_meters),
            "first-period-end": self.prefs.first_period_end,
            "season-start": self.prefs.season_start or self.default_season_start,
            "season-end": self.prefs.season_end or self.default_season_end,
        }

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="create-tracks", id="workflow-tabs"):
            with TabPane("Create tracks", id="create-tracks"):
                with VerticalScroll(id="content"):
                    yield Label("Input data root (CSV files are searched recursively)")
                    yield Input(self.prefs.input_root, placeholder="Directory containing CSV files", id="input-root")
                    yield Label("Output directory")
                    yield Input(
                        self.prefs.output_dir,
                        placeholder="Output directory. Will be created if it doesn't exist. Leave blank for .\\OUTPUT",
                        id="output-dir",
                    )
                    yield Label("Zones shapefile path (.shp)")
                    yield Input(
                        self.prefs.zones_shp_path,
                        placeholder="Path to zones shapefile ending in .shp",
                        id="zones-shp-path",
                    )
                    yield Static(
                        ""
                        if Path(self.prefs.zones_shp_path.strip()).suffix.lower() == ".shp"
                        else "Warning: zones shapefile path should end in .shp.",
                        id="zones-shp-warning",
                        markup=False,
                    )
                    yield Checkbox("Include ship types 31, 32, and 52", value=True, id="include-ship-types")
                    yield Checkbox("Include specified MMSIs", id="include-mmsis")
                    yield Label("MMSIs (comma, semicolon, or space separated)")
                    yield Input(self.prefs.mmsis, placeholder="Required when including specified MMSIs", id="mmsis")
                    yield Label("Season start (UTC, YYYY-MM-DD HH:MM:SS)")
                    yield Input(self.prefs.season_start or self.default_season_start, id="season-start")
                    yield Label("Season end (UTC, YYYY-MM-DD HH:MM:SS)")
                    yield Input(self.prefs.season_end or self.default_season_end, id="season-end")
                    yield Label("First bi-weekly reporting period end (UTC, YYYY-MM-DD HH:MM:SS)")
                    yield Input(self.prefs.first_period_end, placeholder="Required", id="first-period-end")
                    yield Label("Break after more than this many minutes")
                    yield Input(str(self.prefs.max_minutes), id="minutes")
                    yield Label("Break after more than this many meters")
                    yield Input(str(self.prefs.max_meters), id="meters")
                    with Horizontal():
                        yield Button("Inspect data", id="inspect", variant="primary")
                        yield Button("Continue", id="continue", variant="success", disabled=True)
                        yield Button("Start over", id="reset", disabled=True)
                        yield Button("Quit", id="quit")
                    yield Static(self.config_error, id="status", markup=False)
                    yield Static("", id="coverage", markup=False)
            with TabPane("Track processing", id="track-processing"):
                with VerticalScroll(id="track-content"):
                    yield Button("Validate zones shapefile", id="validate-zones", variant="primary")
                    yield Static("", id="zones-validation-status", markup=False)
                    yield Button("Clip tracks", id="clip-tracks", variant="success")
                    yield Static("", id="clip-status", markup=False)
                    yield Static("", id="track-summary", markup=False)
        yield Footer()

    def set_status(self, message: str) -> None:
        self.query_one("#status", Static).update(message)

    def input_value(self, identifier: str) -> str:
        return self.query_one(f"#{identifier}", Input).value

    def output_directory(self) -> Path:
        return Path(self.input_value("output-dir").strip() or "OUTPUT")

    def update_track_summary(self) -> None:
        output = self.output_directory() / "trips.parquet"
        summary = self.query_one("#track-summary", Static)
        try:
            metadata = pq.read_metadata(output)
            file_info = output.stat()
        except FileNotFoundError:
            summary.update("trips.parquet not found in output directory. Use 'Create tracks'.")
        except (OSError, pa.ArrowException) as error:
            summary.update(f"Could not read trips.parquet: {error}")
        else:
            modified = datetime.fromtimestamp(file_info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            columns = ", ".join(metadata.schema.names)
            summary.update(
                f"File: {output}\n"
                f"Trips: {metadata.num_rows:,}\n"
                f"Columns: {columns}\n"
                f"Size: {file_info.st_size:,} bytes\n"
                f"Last modified: {modified}"
            )

    @on(Button.Pressed, "#validate-zones")
    async def validate_zones(self) -> None:
        zones_shp_path = self.input_value("zones-shp-path").strip()
        status = self.query_one("#zones-validation-status", Static)
        if not zones_shp_path:
            status.update("Enter a path to the zones shapefile in 'Create tracks'.")
            return

        button = self.query_one("#validate-zones", Button)
        button.disabled = True
        status.update("Validating zones shapefile...")
        try:
            geometry_type = await asyncio.to_thread(zones_geometry_type, zones_shp_path)
        except (duckdb.Error, OSError, ValueError) as error:
            status.update(f"Could not validate zones shapefile: {error}")
        else:
            expected = [("GEOMETRY('EPSG:3005')",)]
            if geometry_type == expected:
                status.update("Zones shapefile is valid: GEOMETRY('EPSG:3005').")
            else:
                status.update(
                    "Zones shapefile geometry type must be GEOMETRY('EPSG:3005'). "
                    f"Found: {geometry_type!r}."
                )
        finally:
            button.disabled = False

    @on(Button.Pressed, "#clip-tracks")
    async def process_tracks(self) -> None:
        zones_path_text = self.input_value("zones-shp-path").strip()
        output_dir = self.output_directory()
        points_path = output_dir / "trips_points.parquet"
        output_path = output_dir / "trip_zone_summary.parquet"
        geometry_output_path = output_dir / "trip_zone_tracks.parquet"
        status = self.query_one("#clip-status", Static)
        if not zones_path_text:
            status.update("Enter a path to the zones shapefile in 'Create tracks'.")
            return
        if not points_path.is_file():
            status.update("Trip points not found. Use 'Create tracks' first.")
            return
        zones_path = Path(zones_path_text)

        button = self.query_one("#clip-tracks", Button)
        button.disabled = True
        status.update("Clipping tracks to the zones...")
        try:
            backup_existing_output(output_path)
            backup_existing_output(geometry_output_path)
            trip_count = await asyncio.to_thread(
                clip_tracks,
                points_path,
                zones_path,
                output_path,
                geometry_output_path,
            )
        except (duckdb.Error, pa.ArrowException, OSError, ValueError) as error:
            status.update(f"Could not clip tracks: {error}")
        else:
            status.update(
                f"Wrote AOI times and zone distances for {trip_count:,} trip(s) to "
                f"{output_path} and {geometry_output_path}."
            )
        finally:
            button.disabled = False

    def preferences_from_inputs(self, strict: bool = True) -> Preferences:
        def threshold(identifier: str, previous: float) -> float:
            try:
                value = float(self.input_value(identifier))
                validate_thresholds(value, value)
                return value
            except ValueError:
                if strict:
                    raise ValueError("Trip thresholds must be finite non-negative numbers.") from None
                return previous

        minutes = threshold("minutes", self.prefs.max_minutes)
        meters = threshold("meters", self.prefs.max_meters)
        return Preferences(
            self.input_value("input-root"),
            self.input_value("output-dir"),
            minutes,
            meters,
            self.input_value("first-period-end"),
            (
                self.input_value("season-start")
                if "season-start" in self.edited_season_fields
                else self.prefs.season_start
            ),
            (
                self.input_value("season-end")
                if "season-end" in self.edited_season_fields
                else self.prefs.season_end
            ),
            self.input_value("zones-shp-path"),
            self.input_value("mmsis"),
        )

    def persist(self, strict: bool = True) -> None:
        prefs = self.preferences_from_inputs(strict)
        save_preferences(self.preferences_path, prefs)
        self.prefs = prefs
        self.dirty = False

    @on(Input.Changed)
    def input_changed(self, event: Input.Changed) -> None:
        identifier = event.input.id
        if identifier == "zones-shp-path":
            warning = (
                ""
                if Path(event.value.strip()).suffix.lower() == ".shp"
                else "Warning: zones shapefile path should end in .shp."
            )
            self.query_one("#zones-shp-warning", Static).update(warning)
        if identifier not in self.last_values or self.last_values[identifier] == event.value:
            return
        self.last_values[identifier] = event.value
        if identifier in {"season-start", "season-end"}:
            self.edited_season_fields.add(identifier)
        self.dirty = True
        if self.save_timer is not None:
            self.save_timer.stop()
        self.save_timer = self.set_timer(0.5, self.save_edited_preferences)

    def save_edited_preferences(self) -> None:
        try:
            self.persist(strict=False)
        except OSError as error:
            self.set_status(f"Could not save preferences: {error}")

    def set_editable(self, editable: bool) -> None:
        for field in self.query(Input):
            field.disabled = not editable
        for field in self.query(Checkbox):
            field.disabled = not editable
        self.query_one("#inspect", Button).disabled = not editable

    @on(Button.Pressed, "#inspect")
    async def inspect_data(self) -> None:
        try:
            validate_reporting_dates(
                self.input_value("season-start"),
                self.input_value("season-end"),
                self.input_value("first-period-end"),
            )
            self.persist()
            include_mmsis = self.query_one("#include-mmsis", Checkbox).value
            mmsis = parse_mmsis(self.input_value("mmsis")) if include_mmsis else []
            if include_mmsis and not mmsis:
                raise ValueError("Enter at least one MMSI or turn off the MMSI filter.")
            if not self.prefs.input_root.strip():
                raise ValueError("Enter an input data root.")
            output_dir = self.output_directory()
            output_dir.mkdir(parents=True, exist_ok=True)
        except (ValueError, OSError) as error:
            self.set_status(str(error))
            return
        self.set_editable(False)
        self.query_one("#quit", Button).disabled = True
        self.set_status("Inspecting CSV files...")
        self.query_one("#coverage", Static).update("")
        analysis = None
        try:
            analysis = Analysis()
            coverage = await asyncio.to_thread(analysis.inspect, Path(self.prefs.input_root))
        except (duckdb.Error, OSError, ValueError) as error:
            if analysis is not None:
                analysis.close()
            self.set_editable(True)
            self.query_one("#quit", Button).disabled = False
            self.set_status(f"Could not inspect data: {error}")
            return
        self.analysis = analysis
        self.query_one("#coverage", Static).update(describe_coverage(coverage))
        self.set_status("")
        self.query_one("#continue", Button).disabled = False
        self.query_one("#reset", Button).disabled = False
        self.query_one("#quit", Button).disabled = False

    @on(Button.Pressed, "#continue")
    def export_trips(self) -> None:
        if self.analysis is None:
            return
        include_ship_types = self.query_one("#include-ship-types", Checkbox).value
        include_mmsis = self.query_one("#include-mmsis", Checkbox).value
        if not include_ship_types and not include_mmsis:
            self.push_screen(ConfirmAllVesselsScreen(), self.confirm_all_vessels)
            return
        self.run_worker(self.write_trips(include_ship_types, include_mmsis), exclusive=True)

    def confirm_all_vessels(self, confirmed: bool | None) -> None:
        if confirmed:
            self.run_worker(self.write_trips(False, False), exclusive=True)

    async def write_trips(self, include_ship_types: bool, include_mmsis: bool) -> None:
        self.query_one("#continue", Button).disabled = True
        self.query_one("#reset", Button).disabled = True
        self.query_one("#quit", Button).disabled = True
        self.set_status("Creating trips and writing GeoParquet...")
        try:
            output = self.output_directory() / "trips.parquet"
            points_output = output.with_name(f"{output.stem}_points.parquet")
            backup_existing_output(output)
            backup_existing_output(points_output)
            count = await asyncio.to_thread(
                self.analysis.export, output,
                parse_mmsis(self.input_value("mmsis")) if include_mmsis else [],
                self.prefs.max_minutes,
                self.prefs.max_meters,
                include_ship_types,
                include_mmsis,
                points_output,
            )
        except (duckdb.Error, OSError, ValueError) as error:
            self.set_status(f"Could not create trips: {error}")
            self.query_one("#continue", Button).disabled = False
        else:
            self.set_status(f"Wrote {count} trip(s) to {output}")
            self.analysis.close()
            self.analysis = None
            self.update_track_summary()
        self.query_one("#reset", Button).disabled = False
        self.query_one("#quit", Button).disabled = False

    @on(Button.Pressed, "#reset")
    def reset(self) -> None:
        if self.analysis is not None:
            self.analysis.close()
            self.analysis = None
        self.set_editable(True)
        self.query_one("#continue", Button).disabled = True
        self.query_one("#reset", Button).disabled = True
        self.query_one("#coverage", Static).update("")
        self.set_status("")

    @on(TabbedContent.TabActivated, "#workflow-tabs")
    def tab_activated(self) -> None:
        self.update_track_summary()

    @on(Button.Pressed, "#quit")
    def quit_app(self) -> None:
        if self.dirty:
            try:
                self.persist(strict=False)
            except OSError as error:
                self.set_status(f"Could not save preferences: {error}")
                return
        if self.analysis is not None:
            self.analysis.close()
            self.analysis = None
        self.exit()


def main() -> None:
    VesselTripsApp().run()
