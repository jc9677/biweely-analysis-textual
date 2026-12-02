"""Persistent, per-user application preferences."""

import json
import math
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
import tomllib


@dataclass
class Preferences:
    input_root: str = ""
    output_dir: str = ""
    max_minutes: float = 60.0
    max_meters: float = 20000.0
    first_period_end: str = ""
    season_start: str = ""
    season_end: str = ""
    zones_shp_path: str = ""
    mmsis: str = ""


def config_path() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "vessel-trip-analysis" / "config.toml"


def load_preferences(path: Path) -> Preferences:
    if not path.exists():
        return Preferences()
    with path.open("rb") as file:
        data = tomllib.load(file)
    if "output_path" in data:
        if "output_dir" in data:
            raise ValueError("Saved preferences cannot contain both output_path and output_dir.")
        legacy_output = data.pop("output_path")
        if isinstance(legacy_output, str) and Path(legacy_output).suffix.lower() == ".parquet":
            legacy_output = str(Path(legacy_output).parent)
        data["output_dir"] = legacy_output
    prefs = Preferences(**data)
    if (
        not isinstance(prefs.input_root, str)
        or not isinstance(prefs.output_dir, str)
        or not isinstance(prefs.first_period_end, str)
        or not isinstance(prefs.season_start, str)
        or not isinstance(prefs.season_end, str)
        or not isinstance(prefs.zones_shp_path, str)
        or not isinstance(prefs.mmsis, str)
    ):
        raise ValueError("Saved paths, MMSIs, and reporting dates must be strings.")
    for value in (prefs.max_minutes, prefs.max_meters):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError("Saved thresholds must be finite non-negative numbers.")
    return prefs


def save_preferences(path: Path, prefs: Preferences) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        f"input_root = {json.dumps(prefs.input_root, ensure_ascii=False)}\n"
        f"output_dir = {json.dumps(prefs.output_dir, ensure_ascii=False)}\n"
        f"max_minutes = {prefs.max_minutes}\n"
        f"max_meters = {prefs.max_meters}\n"
        f"first_period_end = {json.dumps(prefs.first_period_end, ensure_ascii=False)}\n"
        f"season_start = {json.dumps(prefs.season_start, ensure_ascii=False)}\n"
        f"season_end = {json.dumps(prefs.season_end, ensure_ascii=False)}\n"
        f"zones_shp_path = {json.dumps(prefs.zones_shp_path, ensure_ascii=False)}\n"
        f"mmsis = {json.dumps(prefs.mmsis, ensure_ascii=False)}\n"
    )
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary_path = Path(file.name)
            file.write(content)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
