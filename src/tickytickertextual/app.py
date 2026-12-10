"""Read-only, ranger-style filesystem navigation with Textual."""

from __future__ import annotations

import argparse
import csv
import fnmatch
import html
import io
import multiprocessing.resource_tracker
import os
import re
import stat
import sqlite3
import tempfile
import time
import traceback
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
from rich.cells import cell_len, set_cell_size
from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from tickyticker import charge_regions
from .instance_lock import BoundedInstanceLock, DEFAULT_MAX_INSTANCES, InstanceAlreadyRunning
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Header,
    Input,
    Label,
    OptionList,
    Static,
    TabbedContent,
    TabPane,
)


class NavigationError(Exception):
    """Raised when a path cannot be safely listed."""


@dataclass(frozen=True, slots=True)
class FileEntry:
    """The bounded metadata needed to draw one directory entry."""

    name: str
    path: Path
    is_dir: bool
    is_symlink: bool
    size: int | None
    modified: float | None
    mode: int | None


@dataclass(frozen=True, slots=True)
class DirectoryListing:
    """One on-demand directory read."""

    path: Path
    entries: tuple[FileEntry, ...]
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class DatasetMetadata:
    """Cached read-only metadata for one Bruker .d dataset."""

    description: str | None
    description_error: str | None
    gradient_length_seconds: float | None
    gradient_length_error: str | None
    analysis_tdf_size: int | None
    analysis_tdf_bin_size: int | None
    volume: str | None = None
    volume_unit: str | None = None


SETTING_DEFINITIONS = (
    ("mz_min", "Comparison m/z: minimum", float),
    ("mz_max", "Comparison m/z: maximum", float),
    ("rt_min", "Retention time: minimum (e.g. 5m)", float),
    ("rt_max", "Retention time: maximum (e.g. 1h or inf)", float),
    ("min_intensity", "Minimum raw-event intensity", float),
    ("frame_stride", "MS1 frame stride", int),
    ("isotope_count", "Isotope count", int),
    ("mobility_bins", "Mobility bins", int),
    ("mz_bin_width", "Final m/z bin width", float),
    ("threads", "Numba threads", int),
    ("scans_per_mobility_bin", "Scans per mobility bin (0 = all)", int),
)


class ConfigurationError(ValueError):
    """Raised when the algorithm settings TOML is invalid."""


@dataclass(frozen=True, slots=True)
class AlgorithmSettings:
    """The configurable charge-regions command-line parameters."""

    mz_min: float = 350.0
    mz_max: float = 1200.0
    rt_min: float = 0.0
    rt_max: float = np.inf
    min_intensity: float = 30.0
    frame_stride: int = 1
    isotope_count: int = 3
    mobility_bins: int = 100
    mz_bin_width: float = 10.0
    border_mz_left: float = 350.0
    border_mz_right: float = 1200.0
    threads: int = 3
    scans_per_mobility_bin: int = 0
    target_amount_ng: float = 200.0
    pm_qc_amount_ng: float = 100.0

    def __post_init__(self) -> None:
        # Compatibility attributes for core callers; there is one effective range.
        object.__setattr__(self, "border_mz_left", self.mz_min)
        object.__setattr__(self, "border_mz_right", self.mz_max)

    def validate(self) -> None:
        if not np.isfinite(self.pm_qc_amount_ng) or self.pm_qc_amount_ng <= 0:
            raise ConfigurationError("PM QC amount must be finite and greater than zero")
        if not np.isfinite(self.target_amount_ng) or self.target_amount_ng <= 0:
            raise ConfigurationError("MM target amount must be finite and greater than zero")
        if not np.isfinite(self.mz_min) or not np.isfinite(self.mz_max):
            raise ConfigurationError("Comparison m/z limits must be finite")
        if self.mz_min >= self.mz_max:
            raise ConfigurationError("Comparison m/z limits must be ordered")
        if not np.isfinite(self.rt_min) or self.rt_min < 0:
            raise ConfigurationError(
                "Minimum retention time must be finite and nonnegative"
            )
        if not (np.isfinite(self.rt_max) or np.isposinf(self.rt_max)):
            raise ConfigurationError(
                "Maximum retention time must be finite or positive infinity"
            )
        if self.rt_max <= self.rt_min:
            raise ConfigurationError("Retention-time limits must be ordered")
        if self.isotope_count < 1 or self.mobility_bins < 1:
            raise ConfigurationError(
                "Isotope count and mobility bins must be at least 1"
            )
        if self.mz_bin_width <= 0:
            raise ConfigurationError("Final m/z bin width must be positive")
        fine_bin_count = round(self.mz_bin_width * 12.0)
        if not np.isclose(fine_bin_count / 12.0, self.mz_bin_width):
            raise ConfigurationError(
                "Final m/z bin width must be an integer multiple of 1/12 Da"
            )
        if not np.isfinite(self.min_intensity) or self.min_intensity < 0:
            raise ConfigurationError(
                "Minimum intensity must be finite and nonnegative"
            )
        if self.frame_stride < 1 or self.threads < 1:
            raise ConfigurationError("Frame stride and threads must be at least 1")
        if self.scans_per_mobility_bin < 0:
            raise ConfigurationError("Scans per mobility bin cannot be negative")
        if not (
            self.mz_min
            <= self.border_mz_left
            < self.border_mz_right
            <= self.mz_max
        ):
            raise ConfigurationError(
                "Border m/z limits must be ordered inside the comparison range"
            )

    def analysis_arguments(self) -> dict[str, int | float]:
        """Return keyword arguments accepted by tickyticker.analyse()."""
        return {
            "border_mz_left": self.mz_min,
            "border_mz_right": self.mz_max,
            **{name: getattr(self, name) for name, _, _ in SETTING_DEFINITIONS},
        }


_DURATION_PATTERN = re.compile(
    r"^(?:(?P<hours>\d+(?:\.\d+)?)h)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)m)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)s)?$",
    re.IGNORECASE,
)


def parse_duration(value: str) -> float:
    """Parse seconds or an ordered ``xhymzs`` duration; allow ``inf``."""
    normalized = value.strip().casefold()
    if normalized in {"inf", "+inf", "infinity", "∞"}:
        return float("inf")
    try:
        seconds = float(normalized)
    except ValueError:
        match = _DURATION_PATTERN.fullmatch(normalized)
        if match is None or not any(match.groupdict().values()):
            raise ConfigurationError(
                f"Invalid duration {value!r}; use e.g. 1h20m30s or inf"
            ) from None
        seconds = sum(
            float(match.group(name) or 0.0) * multiplier
            for name, multiplier in (
                ("hours", 3600.0),
                ("minutes", 60.0),
                ("seconds", 1.0),
            )
        )
    if seconds < 0 or np.isnan(seconds):
        raise ConfigurationError("Retention time must be nonnegative")
    return seconds


def format_duration_setting(seconds: float) -> str:
    """Format a retention-time setting for editable UI fields."""
    if np.isposinf(seconds):
        return "inf"
    return format_duration(seconds)


def settings_to_toml(settings: AlgorithmSettings) -> str:
    """Serialize the small numeric configuration without a writer dependency."""
    lines = ["[charge_regions]"]
    for name, _, value_type in SETTING_DEFINITIONS:
        value = getattr(settings, name)
        rendered = str(value) if value_type is int else repr(float(value))
        lines.append(f"{name} = {rendered}")
    lines.extend(["", "[injection]", f"target_amount_ng = {float(settings.target_amount_ng)!r}",
                  f"pm_qc_amount_ng = {float(settings.pm_qc_amount_ng)!r}"])
    return chr(10).join(lines) + chr(10)


def load_algorithm_settings(path: Path) -> AlgorithmSettings:
    """Read default settings without creating, migrating or modifying files."""
    path = path.expanduser()
    if not path.exists():
        return AlgorithmSettings()
    try:
        with path.open("rb") as handle:
            document = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ConfigurationError(f"Cannot read settings {path}: {error}") from error
    section = document.get("charge_regions")
    if not isinstance(section, dict):
        raise ConfigurationError(f"Missing [charge_regions] table in {path}")

    defaults = AlgorithmSettings()
    legacy = "border_mz_left" in section or "border_mz_right" in section
    if legacy:
        section["mz_min"] = section.get("border_mz_left", defaults.mz_min)
        section["mz_max"] = section.get("border_mz_right", defaults.mz_max)
    values: dict[str, int | float] = {}
    for name, _, value_type in SETTING_DEFINITIONS:
        raw_value = section.get(name, getattr(defaults, name))
        if isinstance(raw_value, bool):
            raise ConfigurationError(f"{name} must be numeric")
        if value_type is int:
            if not isinstance(raw_value, int):
                raise ConfigurationError(f"{name} must be an integer")
            values[name] = raw_value
        else:
            if not isinstance(raw_value, (int, float)):
                raise ConfigurationError(f"{name} must be numeric")
            values[name] = float(raw_value)
    injection = document.get("injection", {})
    if not isinstance(injection, dict):
        raise ConfigurationError(f"Invalid [injection] table in {path}")
    target = injection.get("target_amount_ng", defaults.target_amount_ng)
    if isinstance(target, bool) or not isinstance(target, (int, float)):
        raise ConfigurationError("MM target amount must be numeric")
    pm_amount = injection.get("pm_qc_amount_ng", defaults.pm_qc_amount_ng)
    if isinstance(pm_amount, bool) or not isinstance(pm_amount, (int, float)):
        raise ConfigurationError("PM QC amount must be numeric")
    settings = AlgorithmSettings(**values, target_amount_ng=float(target), pm_qc_amount_ng=float(pm_amount))
    settings.validate()
    return settings


@dataclass(frozen=True, slots=True)
class ChargeScanResult:
    """Numerical analysis data adapted for terminal-native rendering."""

    settings: AlgorithmSettings
    intensities: np.ndarray
    histogram: np.ndarray
    charges: np.ndarray
    mz_edges: np.ndarray
    mobility_edges: np.ndarray
    line_data: dict[str, object]
    sampled_scans_per_mobility_bin: np.ndarray
    visited_ms1_frames: int
    runtime_seconds: float
    effective_threads: int


@dataclass(frozen=True, slots=True)
class DatasetTicState:
    """Current below/above-line TIC state for one selected dataset."""

    status: str
    tic_below_line: int | None = None
    tic_above_line: int | None = None
    result: charge_regions.LineTicResult | None = None
    error: str | None = None


def adapt_charge_scan_result(
    analysis: charge_regions.ChargeRegionResult,
    settings: AlgorithmSettings,
) -> ChargeScanResult:
    """Validate and adapt tickyticker's in-memory result for this UI."""
    if analysis.intensities.ndim != 3 or analysis.intensities.shape[0] != 3:
        raise RuntimeError("Expected intensities with three charge planes")
    if analysis.raw_event_intensity_histogram.shape != (128,):
        raise RuntimeError("Expected a 128-bin raw-event histogram")
    return ChargeScanResult(
        settings,
        analysis.intensities,
        analysis.raw_event_intensity_histogram,
        analysis.charges,
        analysis.mz_edges,
        analysis.mobility_edges,
        analysis.line_data,
        analysis.sampled_scans_per_mobility_bin,
        analysis.visited_ms1_frames,
        analysis.runtime_seconds,
        analysis.effective_threads,
    )


def analysis_error_advice(error: Exception) -> str:
    """Give the user a concrete recovery action for an analysis failure."""
    message = str(error).casefold()
    if (
        "uncensored dominant" in message
        or "both dominant 1+ and 2+ cells" in message
    ):
        return (
            "Choose another .d dataset with stronger charge-1/2 evidence. "
            "Alternatively, click OK, press s, use a smaller MS1 frame stride "
            "and set scans per mobility bin to 0, then retry."
        )
    if "no ms1 frames" in message:
        return (
            "Choose another .d dataset that contains MS1 survey frames; this "
            "analysis cannot run on a dataset without them."
        )
    if "effectively parallel" in message or "separator is vertical" in message:
        return (
            "The charge axes do not define a stable separator. Choose another "
            ".d dataset, or click OK and adjust the border m/z range in settings."
        )
    if isinstance(error, FileNotFoundError):
        return (
            "The dataset disappeared or is incomplete. Refresh the browser pane "
            "and choose an existing .d dataset."
        )
    if isinstance(error, PermissionError):
        return (
            "The server cannot read this dataset. Ask the server administrator "
            "to grant read access, then retry."
        )
    if isinstance(error, MemoryError):
        return (
            "Reduce the mobility-bin count, or choose a dataset acquired over a "
            "narrower m/z range, then retry the analysis."
        )
    if isinstance(error, ValueError):
        return (
            "Click OK, press s, review the algorithm settings highlighted by "
            "the error, and retry."
        )
    return (
        "Click OK and try another .d dataset. If the failure repeats, keep this "
        "traceback and report it to the server administrator."
    )


def _block_sum(values: np.ndarray, rows: int, columns: int) -> np.ndarray:
    """Resize a 2-D intensity array, summing down and repeating up."""

    def resize_axis(array: np.ndarray, target: int, axis: int) -> np.ndarray:
        source = array.shape[axis]
        target = max(1, target)
        if target == source:
            return array
        if target > source:
            indices = np.floor(
                (np.arange(target, dtype=np.float64) + 0.5)
                * source
                / target
            ).astype(int)
            return np.take(array, np.clip(indices, 0, source - 1), axis=axis)
        edges = np.linspace(0, source, target + 1, dtype=int)
        pieces = [
            np.take(array, range(edges[index], edges[index + 1]), axis=axis)
            .sum(axis=axis, dtype=np.float64)
            for index in range(target)
        ]
        return np.stack(pieces, axis=axis)

    resized = resize_axis(values, rows, 0)
    return resize_axis(resized, columns, 1)


ASCII_LEVELS = " .:-=+*#%@"
HISTOGRAM_BAR_STYLE = "bold #4c78a8"
HISTOGRAM_THRESHOLD_STYLE = "bold #f2cc60"

CHARGE_STYLES = {
    0: "dim #484f58",
    1: "bold #4c78a8",
    2: "bold #f58518",
    3: "bold #54a24b",
    "X": "bold #ffffff on #6e7681",
}


def dominant_charge_text(
    result: ChargeScanResult, width: int, height: int
) -> Text:
    """Render dominant charge cells with the notebook separator overlaid."""
    plot_columns = max(8, width - 8)
    plot_rows = max(2, height - 3)
    charge_planes = np.stack(
        [
            _block_sum(result.intensities[index], plot_rows, plot_columns)
            for index in range(3)
        ]
    )
    maxima = charge_planes.max(axis=0)
    dominant = 3 - np.argmax(charge_planes[::-1], axis=0)
    dominant = np.where(maxima == 0, 0, dominant).astype(np.uint8)
    logged = np.log1p(maxima)
    positive = logged[logged > 0]
    scale = float(np.quantile(positive, 0.99)) if positive.size else 1.0
    levels = np.floor(
        np.clip(logged / max(scale, 1.0), 0.0, 1.0)
        * (len(ASCII_LEVELS) - 1)
    ).astype(np.uint8)
    levels[(maxima > 0) & (levels == 0)] = 1
    canvas: list[list[tuple[str, int | str]]] = [
        [
            (ASCII_LEVELS[int(level)], int(charge))
            for level, charge in zip(level_row, charge_row, strict=True)
        ]
        for level_row, charge_row in zip(
            levels[::-1], dominant[::-1], strict=True
        )
    ]

    line = result.line_data.get("line")
    if isinstance(line, dict):
        try:
            intercept = float(line["intercept"])
            slope = float(line["slope"])
        except (KeyError, TypeError, ValueError):
            pass
        else:
            mobility_min = float(result.mobility_edges[0])
            mobility_max = float(result.mobility_edges[-1])
            mz_min = float(result.mz_edges[0])
            mz_max = float(result.mz_edges[-1])
            if np.isfinite(intercept) and np.isfinite(slope):
                for column in range(plot_columns):
                    mz = mz_min + (column + 0.5) / plot_columns * (mz_max - mz_min)
                    mobility = intercept + slope * mz
                    fraction = (mobility_max - mobility) / (mobility_max - mobility_min)
                    row = round(fraction * (plot_rows - 1))
                    if 0 <= row < plot_rows:
                        canvas[row][column] = ("X", "X")

    output = Text(no_wrap=True)
    output.append(
        "iim ↑  dominant charge: blue=1 orange=2 green=3 .:-=+*#%@=log intensity X=border",
        style="bold",
    )
    output.append(chr(10))
    tick_rows = {0, plot_rows // 2, plot_rows - 1}
    mobility_ticks = np.linspace(
        result.mobility_edges[-1], result.mobility_edges[0], plot_rows
    )
    for row, values in enumerate(canvas):
        if row in tick_rows:
            output.append(f"{mobility_ticks[row]:6.3f} ", style="dim")
        else:
            output.append("       ")
        for character, charge in values:
            output.append(character, style=CHARGE_STYLES[charge])
        output.append(chr(10))
    left = f"{result.mz_edges[0]:g}"
    right = f"{result.mz_edges[-1]:g}"
    middle = "m/z"
    gap = max(1, plot_columns - len(left) - len(middle) - len(right))
    left_gap = gap // 2
    right_gap = gap - left_gap
    output.append(
        "       " + left + " " * left_gap + middle + " " * right_gap + right,
        style="dim",
    )
    return output


def dominant_charge_svg(result: ChargeScanResult) -> str:
    """Build a scalable, full-grid dominant-charge view with its separator."""
    charge_planes = result.intensities
    maxima = charge_planes.max(axis=0)
    dominant = 3 - np.argmax(charge_planes[::-1], axis=0)
    dominant = np.where(maxima == 0, 0, dominant).astype(np.uint8)
    logged = np.log1p(maxima)
    positive = logged[logged > 0]
    scale = float(np.quantile(positive, 0.99)) if positive.size else 1.0

    width, height = 1600, 1000
    left, top, plot_width, plot_height = 100, 70, 1260, 820
    rows, columns = maxima.shape
    cell_width = plot_width / columns
    cell_height = plot_height / rows
    colours = {1: "#4c78a8", 2: "#f58518", 3: "#54a24b"}
    elements = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
            f'height="{height}" viewBox="0 0 {width} {height}">'
        ),
        '<rect width="100%" height="100%" fill="#0d1117"/>',
        '<defs><clipPath id="plot"><rect x="100" y="70" '
        'width="1260" height="820"/></clipPath></defs>',
        '<g clip-path="url(#plot)">',
        (
            f'<rect x="{left}" y="{top}" width="{plot_width}" '
            f'height="{plot_height}" fill="#161b22"/>'
        ),
    ]
    for row in range(rows):
        svg_y = top + (rows - row - 1) * cell_height
        for column in range(columns):
            charge = int(dominant[row, column])
            if charge == 0:
                continue
            opacity = 0.18 + 0.82 * min(
                1.0, float(logged[row, column]) / max(scale, 1.0)
            )
            elements.append(
                f'<rect x="{left + column * cell_width:.3f}" '
                f'y="{svg_y:.3f}" width="{cell_width + 0.04:.3f}" '
                f'height="{cell_height + 0.04:.3f}" '
                f'fill="{colours[charge]}" opacity="{opacity:.3f}"/>'
            )

    line = result.line_data.get("line")
    if isinstance(line, dict):
        try:
            intercept = float(line["intercept"])
            slope = float(line["slope"])
        except (KeyError, TypeError, ValueError):
            pass
        else:
            mobility_min = float(result.mobility_edges[0])
            mobility_max = float(result.mobility_edges[-1])
            mz_min = float(result.mz_edges[0])
            mz_max = float(result.mz_edges[-1])

            def svg_y(mz: float) -> float:
                mobility = intercept + slope * mz
                return top + (
                    (mobility_max - mobility)
                    / (mobility_max - mobility_min)
                    * plot_height
                )

            elements.append(
                f'<line x1="{left}" y1="{svg_y(mz_min):.3f}" '
                f'x2="{left + plot_width}" y2="{svg_y(mz_max):.3f}" '
                'stroke="#ffffff" stroke-width="4"/>'
            )
    elements.extend(
        [
            "</g>",
            (
                f'<rect x="{left}" y="{top}" width="{plot_width}" '
                f'height="{plot_height}" fill="none" stroke="#8b949e" '
                'stroke-width="2"/>'
            ),
            '<text x="800" y="38" fill="#f0f6fc" font-size="28" '
            'text-anchor="middle" font-family="monospace">'
            "Dominant charge and fitted 1+/multicharge separator</text>",
            (
                f'<text x="{left}" y="930" fill="#c9d1d9" font-size="22" '
                f'font-family="monospace">{result.mz_edges[0]:g}</text>'
            ),
            (
                f'<text x="{left + plot_width}" y="930" fill="#c9d1d9" '
                f'font-size="22" text-anchor="end" font-family="monospace">'
                f'{result.mz_edges[-1]:g}</text>'
            ),
            '<text x="730" y="965" fill="#c9d1d9" font-size="24" '
            'text-anchor="middle" font-family="monospace">m/z</text>',
            (
                f'<text x="82" y="{top + plot_height}" fill="#c9d1d9" '
                f'font-size="20" text-anchor="end" font-family="monospace">'
                f'{result.mobility_edges[0]:.3f}</text>'
            ),
            (
                f'<text x="82" y="{top + 18}" fill="#c9d1d9" '
                f'font-size="20" text-anchor="end" font-family="monospace">'
                f'{result.mobility_edges[-1]:.3f}</text>'
            ),
            '<text x="32" y="480" fill="#c9d1d9" font-size="24" '
            'text-anchor="middle" font-family="monospace" '
            'transform="rotate(-90 32 480)">iim</text>',
            '<rect x="1400" y="160" width="28" height="28" fill="#4c78a8"/>',
            '<text x="1440" y="183" fill="#f0f6fc" font-size="22" '
            'font-family="monospace">charge 1</text>',
            '<rect x="1400" y="210" width="28" height="28" fill="#f58518"/>',
            '<text x="1440" y="233" fill="#f0f6fc" font-size="22" '
            'font-family="monospace">charge 2</text>',
            '<rect x="1400" y="260" width="28" height="28" fill="#54a24b"/>',
            '<text x="1440" y="283" fill="#f0f6fc" font-size="22" '
            'font-family="monospace">charge 3</text>',
            '<line x1="1400" y1="330" x2="1428" y2="330" '
            'stroke="#ffffff" stroke-width="4"/>',
            '<text x="1440" y="338" fill="#f0f6fc" font-size="22" '
            'font-family="monospace">separator</text>',
            "</svg>",
        ]
    )
    return "\n".join(elements) + "\n"


def write_dominant_charge_svg(
    result: ChargeScanResult, directory: Path
) -> Path:
    """Atomically create a uniquely named SVG for browser viewing."""
    directory.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix="dominant-charge-", suffix=".svg", dir=directory, text=True
    )
    with os.fdopen(descriptor, "w") as handle:
        handle.write(dominant_charge_svg(result))
        handle.flush()
        os.fsync(handle.fileno())
    return Path(name)


def tic_trace_svg(
    result: charge_regions.LineTicResult, dataset: Path
) -> str:
    """Build a scalable below/above and raw TIC chromatogram."""
    times = np.asarray(result.retention_times_seconds, dtype=np.float64)
    below = np.asarray(result.tic_below_line_per_frame, dtype=np.float64)
    above = np.asarray(result.tic_above_line_per_frame, dtype=np.float64)
    raw = np.asarray(result.raw_tic_per_frame, dtype=np.float64)
    if not times.size or not (
        times.shape == below.shape == above.shape == raw.shape
    ):
        raise RuntimeError("Per-frame TIC arrays are missing or inconsistent")
    if times.size > 4000:
        indices = np.linspace(0, times.size - 1, 4000, dtype=int)
        times, below, above, raw = (
            values[indices] for values in (times, below, above, raw)
        )

    width, height = 1600, 1050
    left, right = 125.0, 1540.0
    panel_height = 360.0
    panel_tops = (105.0, 575.0)
    time_min = float(times[0])
    time_max = float(times[-1])
    if time_max <= time_min:
        time_max = time_min + 1.0

    def x_coordinate(value: float) -> float:
        return left + (value - time_min) / (time_max - time_min) * (right - left)

    def points(values: np.ndarray, panel_top: float, maximum: float) -> str:
        scale = maximum if maximum > 0 else 1.0
        return " ".join(
            f"{x_coordinate(float(time)):.2f},"
            f"{panel_top + panel_height - float(value) / scale * panel_height:.2f}"
            for time, value in zip(times, values, strict=True)
        )

    comparison_max = float(max(below.max(initial=0), above.max(initial=0)))
    raw_max = float(raw.max(initial=0))
    title = html.escape(dataset.name)
    elements = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
        f'height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#0d1117"/>',
        f'<text x="800" y="45" fill="#f0f6fc" font-size="27" '
        f'text-anchor="middle" font-family="monospace">{title}</text>',
        '<text x="800" y="76" fill="#8b949e" font-size="18" '
        'text-anchor="middle" font-family="monospace">per-frame MS1 TIC</text>',
    ]
    for panel_top, label, maximum in (
        (panel_tops[0], "thresholded line-side intensity", comparison_max),
        (panel_tops[1], "raw intensity", raw_max),
    ):
        panel_bottom = panel_top + panel_height
        elements.extend(
            [
                f'<rect x="{left}" y="{panel_top}" width="{right-left}" '
                f'height="{panel_height}" fill="#161b22" stroke="#8b949e"/>',
                f'<text x="30" y="{panel_top + panel_height / 2}" '
                'fill="#c9d1d9" font-size="19" text-anchor="middle" '
                f'font-family="monospace" transform="rotate(-90 30 '
                f'{panel_top + panel_height / 2})">{label}</text>',
                f'<text x="{left - 12}" y="{panel_top + 7}" fill="#8b949e" '
                f'font-size="16" text-anchor="end" font-family="monospace">'
                f'{maximum:.4g}</text>',
                f'<text x="{left - 12}" y="{panel_bottom}" fill="#8b949e" '
                'font-size="16" text-anchor="end" font-family="monospace">0</text>',
            ]
        )
    elements.extend(
        [
            f'<polyline points="{points(below, panel_tops[0], comparison_max)}" '
            'fill="none" stroke="#4c78a8" stroke-width="2"/>',
            f'<polyline points="{points(above, panel_tops[0], comparison_max)}" '
            'fill="none" stroke="#f58518" stroke-width="2"/>',
            f'<polyline points="{points(raw, panel_tops[1], raw_max)}" '
            'fill="none" stroke="#54a24b" stroke-width="2"/>',
            '<line x1="1110" y1="62" x2="1150" y2="62" stroke="#4c78a8" '
            'stroke-width="4"/><text x="1160" y="68" fill="#c9d1d9" '
            'font-size="17" font-family="monospace">multicharge</text>',
            '<line x1="1310" y1="62" x2="1350" y2="62" stroke="#f58518" '
            'stroke-width="4"/><text x="1360" y="68" fill="#c9d1d9" '
            'font-size="17" font-family="monospace">singly charge</text>',
        ]
    )
    for tick_time in np.linspace(time_min, time_max, 6):
        x_value = x_coordinate(float(tick_time))
        elements.append(
            f'<line x1="{x_value:.2f}" y1="935" x2="{x_value:.2f}" y2="944" '
            'stroke="#8b949e"/>'
        )
        elements.append(
            f'<text x="{x_value:.2f}" y="968" fill="#c9d1d9" font-size="17" '
            f'text-anchor="middle" font-family="monospace">'
            f'{html.escape(format_duration(float(tick_time)))}</text>'
        )
    elements.extend(
        [
            '<text x="830" y="1010" fill="#c9d1d9" font-size="21" '
            'text-anchor="middle" font-family="monospace">retention time</text>',
            '</svg>',
        ]
    )
    return "\n".join(elements) + "\n"


def write_tic_trace_svg(
    result: charge_regions.LineTicResult,
    dataset: Path,
    directory: Path,
) -> Path:
    """Atomically create a uniquely named per-frame TIC SVG."""
    directory.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix="retention-time-tic-", suffix=".svg", dir=directory, text=True
    )
    with os.fdopen(descriptor, "w") as handle:
        handle.write(tic_trace_svg(result, dataset))
        handle.flush()
        os.fsync(handle.fileno())
    return Path(name)


def event_histogram_text(
    result: ChargeScanResult, width: int, height: int
) -> Text:
    """Render a compact vertical log histogram, retaining one or two bins."""
    available_columns = max(8, width - 14)
    if available_columns >= 128:
        group_size = 1
    elif available_columns >= 64:
        group_size = 2
    else:
        group_size = int(np.ceil(128 / available_columns))
    grouped = np.array(
        [
            result.histogram[start : min(start + group_size, 128)].sum(
                dtype=np.uint64
            )
            for start in range(0, 128, group_size)
        ],
        dtype=np.uint64,
    )
    logarithms = np.log1p(grouped.astype(np.float64))
    maximum = float(logarithms.max()) if logarithms.size else 0.0
    maximum_count = int(grouped.max()) if grouped.size else 0
    y_width = max(5, len(f"{maximum_count:,}"))
    plot_rows = max(3, height - 7)
    heights = (
        np.zeros(grouped.size, dtype=int)
        if maximum == 0
        else np.rint(logarithms / maximum * plot_rows).astype(int)
    )
    threshold_bin = min(
        127, max(0, int(np.ceil(result.settings.min_intensity)) - 1)
    )
    threshold_column = threshold_bin // group_size
    output = Text(no_wrap=True)
    output.append("event count (log scale) ↑", style="bold #8be9fd")
    output.append(chr(10))
    output.append("raw intensity · ", style="bold")
    output.append(
        f"{group_size} bin{'s' if group_size > 1 else ''}/column · ",
        style="bold",
    )
    output.append(
        f"minimum={result.settings.min_intensity:g} (*)",
        style=HISTOGRAM_THRESHOLD_STYLE,
    )
    output.append(chr(10))
    tick_rows = {plot_rows, max(1, plot_rows // 2), 1}
    for row in range(plot_rows, 0, -1):
        if row in tick_rows and maximum > 0:
            tick_count = int(round(np.expm1(maximum * row / plot_rows)))
            tick_label = f"{tick_count:,}"
        else:
            tick_label = ""
        output.append(f"{tick_label:>{y_width}} |", style="dim")
        for column, bar_height in enumerate(heights):
            character = "#" if bar_height >= row else " "
            style = (
                HISTOGRAM_THRESHOLD_STYLE
                if column == threshold_column
                else HISTOGRAM_BAR_STYLE
            )
            output.append(character, style=style)
        output.append(chr(10))
    output.append(f"{0:>{y_width}} +", style="dim")
    for column in range(grouped.size):
        output.append(
            "-",
            style=(
                HISTOGRAM_THRESHOLD_STYLE
                if column == threshold_column
                else "dim"
            ),
        )
    output.append(chr(10))
    output.append(" " * (y_width + 2))
    for column in range(grouped.size):
        output.append(
            "*" if column == threshold_column else " ",
            style=HISTOGRAM_THRESHOLD_STYLE,
        )
    output.append(chr(10))
    left_label = "1"
    right_label = "≥128"
    gap = max(1, grouped.size - len(left_label) - len(right_label))
    output.append(" " * (y_width + 2), style="dim")
    output.append(
        left_label + " " * gap + right_label,
        style="dim",
    )
    return output


class FileSystemNavigator:
    """Read directories on demand while remaining inside a fixed root."""

    def __init__(self, root: str | os.PathLike[str], *, show_hidden: bool = False):
        try:
            resolved_root = Path(root).expanduser().resolve(strict=True)
        except OSError as error:
            raise NavigationError(f"Cannot open root {root!s}: {error}") from error
        if not resolved_root.is_dir():
            raise NavigationError(f"Root is not a directory: {resolved_root}")

        self.root = resolved_root
        self.current = resolved_root
        self.show_hidden = show_hidden

    def scan(
        self,
        path: str | os.PathLike[str],
        *,
        limit: int | None = None,
        directories_only: bool = False,
    ) -> DirectoryListing:
        """Read one directory without recursion or persistent caching."""
        directory = self._checked_directory(path)
        entries: list[FileEntry] = []
        truncated = False

        try:
            with os.scandir(directory) as iterator:
                for raw_entry in iterator:
                    if not self.show_hidden and raw_entry.name.startswith("."):
                        continue
                    entry = self._make_entry(raw_entry)
                    if directories_only and not entry.is_dir:
                        continue
                    if limit is not None and len(entries) >= limit:
                        truncated = True
                        break
                    entries.append(entry)
        except OSError as error:
            raise NavigationError(f"Cannot read {directory}: {error}") from error

        entries.sort(
            key=lambda entry: (
                (
                    0
                    if entry.is_dir and not entry.name.casefold().endswith(".d")
                    else 1
                    if entry.is_dir
                    else 2
                ),
                entry.name.casefold(),
                entry.name,
            )
        )
        return DirectoryListing(directory, tuple(entries), truncated)

    def change_directory(
        self,
        path: str | os.PathLike[str],
        *,
        directories_only: bool = False,
    ) -> DirectoryListing:
        """Validate and enter a directory, returning its fresh listing."""
        listing = self.scan(path, directories_only=directories_only)
        self.current = listing.path
        return listing

    def parent(self) -> Path:
        """Return the parent bounded by the configured root."""
        if self.current == self.root:
            return self.root
        return self.current.parent

    def _checked_directory(self, path: str | os.PathLike[str]) -> Path:
        candidate = Path(path)
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as error:
            raise NavigationError(f"Cannot resolve {candidate}: {error}") from error

        if not resolved.is_relative_to(self.root):
            raise NavigationError(f"Path is outside configured root: {resolved}")
        if not resolved.is_dir():
            raise NavigationError(f"Path is not a directory: {resolved}")
        return resolved

    @staticmethod
    def _make_entry(raw_entry: os.DirEntry[str]) -> FileEntry:
        try:
            metadata = raw_entry.stat(follow_symlinks=False)
        except OSError:
            size: int | None = None
            modified: float | None = None
            mode: int | None = None
        else:
            size = metadata.st_size
            modified = metadata.st_mtime
            mode = metadata.st_mode

        return FileEntry(
            name=raw_entry.name,
            path=Path(raw_entry.path),
            is_dir=raw_entry.is_dir(follow_symlinks=False),
            is_symlink=raw_entry.is_symlink(),
            size=size,
            modified=modified,
            mode=mode,
        )


def format_size(size: int | None) -> str:
    """Format a byte count for the metadata pane."""
    if size is None:
        return "unknown"
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} PiB"


def _read_dataset_metadata(dataset_path: Path) -> DatasetMetadata:
    """Read XML Description and retention span through read-only SQLite."""
    database = dataset_path / "analysis.tdf"
    analysis_tdf_size = _file_size(database)
    analysis_tdf_bin_size = _file_size(dataset_path / "analysis.tdf_bin")
    description, description_error = _read_sample_description(dataset_path)
    volume, volume_unit = _read_sample_volume(dataset_path)

    def unavailable(error: str) -> DatasetMetadata:
        return DatasetMetadata(
            description=description,
            description_error=description_error,
            gradient_length_seconds=None,
            gradient_length_error=error,
            analysis_tdf_size=analysis_tdf_size,
            analysis_tdf_bin_size=analysis_tdf_bin_size,
            volume=volume, volume_unit=volume_unit,
        )

    if not database.is_file():
        return unavailable("analysis.tdf not found")
    try:
        uri = f"{database.resolve(strict=True).as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=1.0) as connection:
            try:
                gradient_row = connection.execute(
                    'SELECT MAX("Time") - MIN("Time") FROM "Frames"'
                ).fetchone()
            except sqlite3.Error as error:
                raw_gradient_length = None
                gradient_error = f"Frames.Time SQLite error: {error}"
            else:
                raw_gradient_length = (
                    gradient_row[0] if gradient_row is not None else None
                )
                gradient_error = None
    except OSError as error:
        return unavailable(f"filesystem error: {error}")
    except sqlite3.Error as error:
        return unavailable(f"SQLite error: {error}")

    try:
        gradient_length = float(raw_gradient_length)
    except (TypeError, ValueError):
        gradient_length = None
        if gradient_error is None:
            gradient_error = "Frames.Time retention span not found"
    else:
        if not np.isfinite(gradient_length) or gradient_length < 0:
            gradient_length = None
            gradient_error = "Frames.Time retention span is invalid"

    return DatasetMetadata(
        description=description,
        description_error=description_error,
        gradient_length_seconds=gradient_length,
        gradient_length_error=gradient_error,
        analysis_tdf_size=analysis_tdf_size,
        analysis_tdf_bin_size=analysis_tdf_bin_size,
        volume=volume, volume_unit=volume_unit,
    )


def read_dataset_description(dataset_path: Path) -> str | None:
    """Read a dataset Description from UTF-16 SampleInfo.xml."""
    return _read_sample_description(dataset_path)[0]


def _read_sample_description(
    dataset_path: Path,
) -> tuple[str | None, str | None]:
    """Read the Sample Description attribute using only the standard library."""
    sample_info = dataset_path / "SampleInfo.xml"
    if not sample_info.is_file():
        return None, "SampleInfo.xml not found"
    try:
        root = ET.parse(sample_info).getroot()
    except OSError as error:
        return None, f"SampleInfo.xml filesystem error: {error}"
    except ET.ParseError as error:
        return None, f"SampleInfo.xml parse error: {error}"
    sample = next(
        (
            element
            for element in root.iter()
            if element.tag.rsplit("}", 1)[-1] == "Sample"
        ),
        None,
    )
    if sample is None:
        return None, "SampleInfo.xml Sample element not found"
    description = (sample.get("Description") or "").strip()
    if not description:
        return None, "SampleInfo.xml Sample.Description is empty"
    return description, None


def _read_sample_volume(dataset_path: Path) -> tuple[str | None, str | None]:
    try:
        root = ET.parse(dataset_path / "SampleInfo.xml").getroot()
        sample = next((e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "Sample"), None)
        value = sample.get("Volume") if sample is not None else None
        if value is not None:
            try:
                valid = np.isfinite(float(value)) and float(value) >= 0
            except ValueError:
                valid = False
            if not valid:
                value = None
        unit = next((e.get("Value") for e in root.iter() if e.get("Name") == "AutoSamplerVolumeUnit"), None)
        return value, unit
    except (OSError, ET.ParseError):
        return None, None


def volume_text(metadata: DatasetMetadata | None) -> str:
    if metadata is None:
        return "..."
    if metadata.volume is None:
        return "NA"
    return f"{metadata.volume} {metadata.volume_unit or ''}".strip()


def _dataset_has_analysis_pair(dataset_path: Path) -> bool:
    """Return whether a .d directory has both standard analysis files."""
    return all(
        (dataset_path / filename).is_file()
        for filename in ("analysis.tdf", "analysis.tdf_bin")
    )


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _dataset_metadata_text(
    dataset_path: Path, metadata: DatasetMetadata
) -> Text:
    """Render a compact .d summary instead of listing its internal files."""
    output = Text()
    output.append(dataset_path.name, style="bold cyan")
    output.append("/\n\n", style="cyan")
    output.append("Description       ", style="dim")
    if metadata.description is not None:
        output.append(metadata.description, style="#f0f6fc")
    else:
        output.append(
            f"unavailable ({metadata.description_error or 'unknown error'})",
            style="italic #ff7b72",
        )
    output.append("\nGradient length   ", style="dim")
    if _gradient_length_text(metadata) != "NA":
        output.append(_gradient_length_text(metadata), style="#54a24b")
    else:
        output.append(
            "NA",
            style="italic #ff7b72",
        )
    output.append("\nVolume            ", style="dim")
    output.append(volume_text(metadata), style="#ff7b72" if volume_text(metadata) == "NA" else "#54a24b")
    output.append("\nFull path         ", style="dim")
    output.append(str(dataset_path))
    output.append("\nanalysis.tdf      ", style="dim")
    output.append(format_size(metadata.analysis_tdf_size), style="#8be9fd")
    output.append("\nanalysis.tdf_bin  ", style="dim")
    output.append(format_size(metadata.analysis_tdf_bin_size), style="#8be9fd")
    return output


def _gradient_length_text(metadata: DatasetMetadata) -> str:
    """Format the cached Frames.Time span as hours, minutes, and seconds."""
    if metadata.gradient_length_seconds is None or metadata.gradient_length_error is not None:
        return "NA"
    return format_duration(metadata.gradient_length_seconds)


def format_duration(seconds_value: float | None) -> str:
    """Format seconds without zero-valued leading hour or minute units."""
    if seconds_value is None:
        return "unavailable"
    total_seconds = max(0, int(round(seconds_value)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{seconds:02d}s"
    if minutes:
        return f"{minutes}m{seconds:02d}s"
    return f"{seconds}s"


def _column_cell(value: str, width: int, *, right: bool = False) -> str:
    """Pad or ellipsize a string to an exact terminal-cell column width."""
    value_width = cell_len(value)
    if value_width > width:
        return set_cell_size(value, max(0, width - 1)) + "…"
    padding = " " * (width - value_width)
    return padding + value if right else value + padding


def _column_width(
    values: Iterable[str], *, minimum: int, maximum: int | None = None
) -> int:
    """Choose one stable width for a collection of row values."""
    width = max((cell_len(value) for value in values), default=minimum)
    width = max(minimum, width)
    return min(width, maximum) if maximum is not None else width


def _gradient_cell_text(
    entry: FileEntry, metadata: DatasetMetadata | None
) -> str:
    """Return the on-demand gradient value for a current-pane row."""
    if not entry.is_dir or not entry.name.casefold().endswith(".d"):
        return ""
    if metadata is None:
        return "..."
    if metadata.gradient_length_error is not None:
        return "NA"
    return _gradient_length_text(metadata)


def _matches_name_filter(name: str, pattern: str | None) -> bool:
    """Match a name against a case-insensitive shell-style glob."""
    if not pattern:
        return True
    return fnmatch.fnmatchcase(name.casefold(), pattern.casefold())


def _entry_label(
    entry: FileEntry,
    *,
    marked: bool = False,
    metadata: DatasetMetadata | None = None,
    name_width: int | None = None,
    gradient_width: int | None = None,
    volume_width: int | None = None,
) -> Text:
    label = Text(no_wrap=True, overflow="ellipsis")
    if entry.is_dir:
        label.append(
            "✓ " if marked else "▸ ",
            style="bold green" if marked else "bold cyan",
        )
        directory_name = f"{entry.name}/"
        label.append(
            _column_cell(directory_name, name_width)
            if name_width is not None
            else directory_name,
            style="bold cyan",
        )
    elif entry.is_symlink:
        label.append("↗ ", style="magenta")
        symlink_name = f"{entry.name}@"
        label.append(
            _column_cell(symlink_name, name_width)
            if name_width is not None
            else symlink_name,
            style="magenta",
        )
    else:
        label.append("  ")
        label.append(
            _column_cell(entry.name, name_width)
            if name_width is not None
            else entry.name
        )
    if name_width is not None:
        label.append(" │ ", style="dim")
        gradient = _gradient_cell_text(entry, metadata)
        if gradient == "NA":
            gradient_style = "italic #ff7b72"
        elif gradient in {"", "..."}:
            gradient_style = "dim"
        else:
            gradient_style = "bold #54a24b"
        label.append(
            _column_cell(
                gradient,
                gradient_width or len(gradient),
                right=True,
            ),
            style=gradient_style,
        )
        if volume_width is not None:
            label.append(" │ ", style="dim")
            value = volume_text(metadata) if entry.name.lower().endswith(".d") else ""
            label.append(_column_cell(value, volume_width, right=True), style="#ff7b72" if value == "NA" else "dim" if value == "..." else "#54a24b")
        label.append(" ")
    return label


def _listing_text(
    entries: Iterable[FileEntry],
    *,
    selected_name: str | None = None,
    truncated: bool = False,
) -> Text:
    output = Text()
    for entry in entries:
        line = _entry_label(entry)
        if entry.name == selected_name:
            line.stylize("reverse bold")
        output.append_text(line)
        output.append("\n")
    if truncated:
        output.append("… more entries not read", style="dim italic")
    return output


class TableResizeRequested(Message):
    """Ask the app to recompute terminal table columns after layout."""

    def __init__(self, table_id: str | None) -> None:
        super().__init__()
        self.table_id = table_id


class CurrentOptionList(OptionList):
    """Filesystem list with bindings advertised only while it has focus."""

    BINDINGS = [
        Binding("j,down", "app.cursor_down", "Down", key_display="j/↓"),
        Binding("k,up", "app.cursor_up", "Up", key_display="k/↑"),
        Binding("space", "app.select_dataset", "Select .d"),
        Binding("l,right,enter", "app.open_selected", "Open", key_display="l/→/Enter"),
        Binding("h,left,backspace", "app.go_parent", "Parent", key_display="h/←/⌫"),
        Binding("g", "app.first", "First"),
        Binding("G,shift+g", "app.last", "Last", key_display="G"),
        Binding(
            "ctrl+down",
            "app.focus_selected_pane",
            "Lower pane",
            key_display="Ctrl+↓",
        ),
        Binding(".", "app.toggle_hidden", "Hidden"),
        Binding(
            "ctrl+full_stop,ctrl+.",
            "app.toggle_folders_only",
            "Folders only",
            key_display="Ctrl+.",
        ),
        Binding("/", "app.show_filter", "Filter"),
        Binding("r", "app.reload", "Refresh folders"),
        Binding("H,shift+h", "app.show_help", "Help", key_display="Shift+H"),
    ]

    def on_resize(self, event: events.Resize) -> None:
        self._clear_caches()
        self.refresh(layout=True)
        self.post_message(TableResizeRequested(self.id))

    def _on_click(self, event: events.Click) -> None:
        # Textual's OptionList._on_click (an internal "_on_"-prefixed hook)
        # always runs in addition to this one - overriding it doesn't replace
        # it, it just adds another handler - and it posts OptionSelected (and
        # so opens the entry) on every single click. action_select() is the
        # one place that message actually gets posted, so gate *that*
        # instead, using the chain recorded here: a single click should only
        # move the highlight (which the base handler still does); opening a
        # folder/dataset needs a double-click or Enter.
        self._suppress_single_click_select = event.chain < 2

    def action_select(self) -> None:
        if getattr(self, "_suppress_single_click_select", False):
            self._suppress_single_click_select = False
            return
        super().action_select()


class SelectedOptionList(OptionList):
    """Option list with a clickable remove control on each row."""

    BINDINGS = [
        Binding("j,down", "app.cursor_down", "Down", key_display="j/↓"),
        Binding("k,up", "app.cursor_up", "Up", key_display="k/↑"),
        Binding("space", "app.select_dataset", "Toggle HeLa"),
        Binding("x", "app.remove_selected", "Remove"),
        Binding("g", "app.first", "First"),
        Binding("G,shift+g", "app.last", "Last", key_display="G"),
        Binding(
            "h,ctrl+up",
            "app.focus_current_pane",
            "Upper pane",
            key_display="h/Ctrl+↑",
        ),
        Binding(
            "ctrl+full_stop,ctrl+.",
            "app.toggle_folders_only",
            "Folders only",
            key_display="Ctrl+.",
        ),
        Binding("enter", "app.choose_reference", "Fit HeLa"),
        Binding("H,shift+h", "app.show_help", "Help", key_display="Shift+H"),
    ]

    class RemoveRequested(Message):
        def __init__(self, index: int) -> None:
            super().__init__()
            self.index = index

    def on_resize(self, event: events.Resize) -> None:
        self._clear_caches()
        self.refresh(layout=True)
        self.post_message(TableResizeRequested(self.id))

    async def _on_click(self, event: events.Click) -> None:
        remove_index = event.style.meta.get("remove-selected")
        if isinstance(remove_index, int):
            self.highlighted = remove_index
            event.stop()
            self.post_message(self.RemoveRequested(remove_index))
            return
        await super()._on_click(event)


def _selected_description(
    description: str | None, description_error: str | None
) -> str:
    """Return the display text for a cached dataset Description."""
    return description or f"unavailable ({description_error or 'unknown error'})"


def _relative_tic(value: int, reference: int | None, *, chosen: bool) -> str:
    """Format a TIC value relative to the chosen HeLa reference."""
    if chosen and reference is not None:
        return "100.0%"
    if reference is None or reference == 0:
        return "n/a"
    return f"{100.0 * value / reference:.1f}%"


def _selected_tic_cells(
    tic_state: DatasetTicState | None,
    hela_tic_state: DatasetTicState | None,
    *,
    chosen: bool,
) -> tuple[str, str]:
    """Return stable below/above column values for one selected dataset."""
    if tic_state is None:
        return "—", "—"
    if tic_state.status in {"queued", "running"}:
        value = f"{tic_state.status}…"
        return value, value
    if tic_state.status == "error":
        return "ERROR", "ERROR"
    if (
        tic_state.tic_below_line is None
        or tic_state.tic_above_line is None
    ):
        return "—", "—"
    below_reference = (
        hela_tic_state.tic_below_line
        if hela_tic_state is not None
        else None
    )
    above_reference = (
        hela_tic_state.tic_above_line
        if hela_tic_state is not None
        else None
    )
    below_relative = _relative_tic(
        tic_state.tic_below_line, below_reference, chosen=chosen
    )
    above_relative = _relative_tic(
        tic_state.tic_above_line, above_reference, chosen=chosen
    )
    return (
        f"{tic_state.tic_below_line:,} ({below_relative})",
        f"{tic_state.tic_above_line:,} ({above_relative})",
    )


def _fit_cell_text(fitted_line: tuple[float, float] | None) -> str:
    """Format compact separator parameters for the selected table."""
    if fitted_line is None:
        return ""
    intercept, slope = fitted_line
    return f"a={intercept:.6g}  b={slope:+.6g}"


def _selected_path_label(
    path: Path,
    root: Path,
    index: int,
    *,
    chosen: bool,
    description: str | None,
    description_error: str | None,
    fit_text: str,
    tic_state: DatasetTicState | None,
    hela_tic_state: DatasetTicState | None,
    path_width: int,
    description_width: int,
    below_width: int,
    above_width: int,
    fit_width: int,
) -> Text:
    relative_path = str(path.relative_to(root))
    description_text = _selected_description(description, description_error)
    below_text, above_text = _selected_tic_cells(
        tic_state, hela_tic_state, chosen=chosen
    )
    label = Text(no_wrap=True, overflow="ellipsis")
    label.append(
        " × ",
        style=Style(
            color="#ff7b72",
            bold=True,
            meta={"remove-selected": index},
        ),
    )
    label.append("★ " if chosen else "  ", style="bold yellow" if chosen else "dim")
    label.append(
        _column_cell(relative_path, path_width),
        style="bold yellow" if chosen else "#c9d1d9",
    )
    label.append(" │ ", style="dim")
    label.append(
        _column_cell(description_text, description_width),
        style="bold yellow" if chosen else "italic #8b949e",
    )
    label.append(" │ ", style="dim")
    tic_style = "bold #ff7b72" if below_text == "ERROR" else "bold #8be9fd"
    label.append(
        _column_cell(below_text, below_width, right=True), style=tic_style
    )
    label.append(" │ ", style="dim")
    tic_style = "bold #ff7b72" if above_text == "ERROR" else "bold #8be9fd"
    label.append(
        _column_cell(above_text, above_width, right=True), style=tic_style
    )
    label.append(" │ ", style="dim")
    label.append(
        _column_cell(fit_text, fit_width),
        style="bold #f2cc60" if fit_text else "dim",
    )
    if chosen:
        label.stylize("on #3d3200")
    return label


class AnalysisPlot(Static):
    """A resize-aware terminal-native analysis plot."""

    def __init__(self, mode: str, *, id: str) -> None:
        super().__init__("", id=id, markup=False)
        self.mode = mode
        self.result: ChargeScanResult | None = None
        self._last_render_key: tuple[int, int, int] | None = None

    def show_result(self, result: ChargeScanResult) -> None:
        self.result = result
        self._last_render_key = None
        self.redraw()
        self.call_after_refresh(self.redraw)

    def on_resize(self, event: events.Resize) -> None:
        self._redraw(event.size.width, event.size.height)

    def redraw(self) -> None:
        """Force a redraw after visibility or tab-layout changes."""
        self._redraw(force=True)

    def _redraw(
        self,
        width: int | None = None,
        height: int | None = None,
        *,
        force: bool = False,
    ) -> None:
        if self.result is None:
            self.update(Text("waiting for analysis data", style="dim italic"))
            return
        plot_width = width if width is not None else self.size.width
        plot_height = height if height is not None else self.size.height
        if plot_width <= 0 or plot_height <= 0:
            return
        render_key = (id(self.result), plot_width, plot_height)
        if not force and render_key == self._last_render_key:
            return
        if self.mode == "dominant":
            rendered = dominant_charge_text(
                self.result, plot_width, plot_height
            )
        else:
            rendered = event_histogram_text(
                self.result, plot_width, plot_height
            )
        self.update(rendered)
        self._last_render_key = render_key


def fit_parameters_text(result: ChargeScanResult) -> Text:
    """Render only the accepted separator equation and its fitted parameters."""
    line = result.line_data.get("line")
    output = Text()
    if not isinstance(line, dict):
        return Text("Fitted line parameters are unavailable.", style="bold red")
    try:
        intercept = float(line["intercept"])
        slope = float(line["slope"])
    except (KeyError, TypeError, ValueError):
        return Text("Fitted line parameters are invalid.", style="bold red")
    output.append("Fitted 1+/multicharge separator\n\n", style="bold #8be9fd")
    output.append("1/K0 = intercept + slope × m/z\n\n", style="bold #f0f6fc")
    output.append("intercept  ", style="dim")
    output.append(f"{intercept:.12g}\n", style="bold #f2cc60")
    output.append("slope      ", style="dim")
    output.append(f"{slope:.12g}", style="bold #f2cc60")
    return output


_WORKER_PROGRESS_PATTERN = re.compile(r"^Processed (\d+)/(\d+) MS1 frames$")
_WORKER_STARTING_PATTERN = re.compile(r"^Processing (\d+) MS1 frames across \d+ workers$")


def format_worker_progress_bar(message: str, *, width: int = 6) -> str | None:
    """Render a charge_regions worker-pool progress message as a short bar.

    Matches "Processing N MS1 frames across P workers" (treated as 0/N) and
    "Processed {done}/{total} MS1 frames" (one per completed worker chunk,
    so ~12 steps by default); returns None for anything else so callers can
    fall back to showing the raw message.
    """
    if (match := _WORKER_STARTING_PATTERN.match(message)) is not None:
        done, total = 0, int(match.group(1))
    elif (match := _WORKER_PROGRESS_PATTERN.match(message)) is not None:
        done, total = int(match.group(1)), int(match.group(2))
    else:
        return None
    fraction = done / total if total else 1.0
    filled = round(fraction * width)
    bar = "▓" * filled + "░" * (width - filled)
    return f"{bar} {round(fraction * 100)}%"


class ChargeScanScreen(ModalScreen[ChargeScanResult | None]):
    """Confirm, run, and review one charge-region fit in a large modal."""

    class ScanRequested(Message):
        def __init__(self, screen: ChargeScanScreen) -> None:
            super().__init__()
            self.screen = screen

    class RedoRequested(Message):
        def __init__(self, screen: ChargeScanScreen) -> None:
            super().__init__()
            self.screen = screen

    CSS = """
    ChargeScanScreen {
        align: center middle;
        background: #000000 78%;
    }

    #scan-dialog {
        width: 98%;
        height: 96%;
        padding: 1;
        border: round #f2cc60;
        background: #161b22;
    }

    #scan-title {
        height: 2;
        text-align: center;
        text-style: bold;
        color: #f2cc60;
    }

    #scan-question {
        height: 1fr;
        padding: 1 3;
    }

    #scan-loading {
        display: none;
        height: 1fr;
        content-align: center middle;
        color: #f2cc60;
        text-style: bold;
    }

    #scan-tabs {
        display: none;
        height: 1fr;
    }

    #scan-tabs TabPane {
        height: 1fr;
        padding: 0 1;
        overflow: hidden;
    }

    #scan-fit-parameters {
        height: 1fr;
        padding: 2 4;
        content-align: center middle;
    }

    #scan-histogram-plot {
        height: 1fr;
        content-align: center middle;
    }

    #scan-dominant-plot {
        height: 1fr;
        content-align: center middle;
    }

    #scan-download-status {
        height: 1;
        color: #8be9fd;
    }

    #scan-buttons {
        height: 3;
        align-horizontal: right;
    }

    #scan-buttons Button {
        width: 18;
        margin-left: 1;
    }

    #scan-svg, #scan-download, #scan-redo {
        display: none;
    }
    """

    BINDINGS = [
        Binding("left", "previous_panel", "Previous panel", priority=True),
        Binding("right", "next_panel", "Next panel", priority=True),
        Binding("escape,n", "decline", "No", show=False),
        Binding("y", "confirm", "Yes", show=False),
    ]

    def __init__(
        self,
        dataset: Path,
        *,
        settings: AlgorithmSettings,
        metadata: DatasetMetadata,
        auto_start: bool = False,
    ) -> None:
        super().__init__()
        self.dataset = dataset
        self.settings = settings
        self.metadata = metadata
        self.auto_start = auto_start
        self.state = "confirm"
        self.result: ChargeScanResult | None = None
        self.svg_url: str | None = None
        self._loading_step = 0
        self._download_ready_at = 0.0
        self._download_busy = False

    def compose(self) -> ComposeResult:
        question = (
            f"HeLa: {self.dataset}\n\n"
            "The scan can take a while and will run in a worker thread.\n"
            "Results stay in memory; no analysis artifacts will be written.\n\n"
            f"comparison m/z={self.settings.mz_min:g}–{self.settings.mz_max:g}, "
            f"retention time={format_duration_setting(self.settings.rt_min)}–"
            f"{format_duration_setting(self.settings.rt_max)}, "
            f"isotopes={self.settings.isotope_count}, "
            f"bin={self.settings.mz_bin_width:g}, "
            f"minimum={self.settings.min_intensity:g}, "
            f"stride={self.settings.frame_stride}"
        )
        with Container(id="scan-dialog"):
            yield Static("Scan this folder for charge areas?", id="scan-title")
            yield Static(question, id="scan-question", markup=False)
            yield Static(id="scan-loading", markup=False)
            with TabbedContent(initial="scan-dominant", id="scan-tabs"):
                with TabPane("Dominant + border", id="scan-dominant"):
                    yield AnalysisPlot("dominant", id="scan-dominant-plot")
                with TabPane("Event histogram", id="scan-histogram"):
                    yield AnalysisPlot("histogram", id="scan-histogram-plot")
                with TabPane("Fit parameters", id="scan-fit"):
                    yield Static(id="scan-fit-parameters", markup=False)
            yield Static(id="scan-download-status", markup=False)
            with Horizontal(id="scan-buttons"):
                yield Button("Download hi-res SVG", id="scan-download")
                yield Button("Edit parameters", id="scan-redo")
                yield Button("Reject", id="scan-no", variant="error")
                yield Button("Calculate", id="scan-yes", variant="primary")

    def action_previous_panel(self) -> None:
        self._move_panel(-1)

    def action_next_panel(self) -> None:
        self._move_panel(1)

    def _move_panel(self, direction: int) -> None:
        if self.state != "review":
            return
        tabs = self.query_one("#scan-tabs", TabbedContent)
        panels = ("scan-dominant", "scan-histogram", "scan-fit")
        tabs.active = panels[(panels.index(tabs.active) + direction) % len(panels)]

    def on_mount(self) -> None:
        self.query_one("#scan-no", Button).focus()
        self._loading_timer = self.set_interval(
            0.4, self._animate_loading, pause=True
        )
        if self.auto_start:
            self.show_loading()
            self.post_message(self.ScanRequested(self))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "scan-download":
            event.stop()
            if self.state != "review" or self._download_busy or time.monotonic() < self._download_ready_at:
                return
            self._download_ready_at = time.monotonic() + 1.0
            self._update_download_button()
            self.set_timer(1.0, self._update_download_button)
            self.app.open_review_plot(self, download=True)
            return
        if event.button.id == "scan-redo":
            if self.state == "review":
                self.post_message(self.RedoRequested(self))
            return
        if event.button.id == "scan-no":
            self.action_decline()
        elif event.button.id == "scan-yes":
            self.action_confirm()

    def on_tabbed_content_tab_activated(
        self, event: TabbedContent.TabActivated
    ) -> None:
        if event.tabbed_content.id != "scan-tabs":
            return
        self._update_download_button()
        for plot in event.pane.query(AnalysisPlot):
            plot.call_after_refresh(plot.redraw)

    def set_download_status(self, busy: bool, message: str) -> None:
        self._download_busy = busy
        self.query_one("#scan-download-status", Static).update(message)
        self.query_one("#scan-download", Button).label = "Preparing…" if busy else "Download hi-res SVG"
        self._update_download_button()

    def _update_download_button(self) -> None:
        self.query_one("#scan-download", Button).disabled = (
            self.state != "review" or self._download_busy or time.monotonic() < self._download_ready_at
            or self.query_one("#scan-tabs", TabbedContent).active == "scan-fit"
        )

    def action_decline(self) -> None:
        if self.state in {"confirm", "review"}:
            self.dismiss(None)

    def action_confirm(self) -> None:
        if self.state == "confirm":
            self.show_loading()
            self.post_message(self.ScanRequested(self))
        elif self.state == "review" and self.result is not None:
            self.state = "accepted"
            self.query_one("#scan-yes", Button).label = "Accepted…"
            for button in self.query("#scan-buttons Button"):
                button.disabled = True
            # Acknowledge the click before dismissing and starting the TIC pass.
            self.call_after_refresh(self._dismiss_accepted)

    def _dismiss_accepted(self) -> None:
        # Do not return dismiss's awaitable to the screen's refresh callback.
        self.dismiss(self.result)

    def show_loading(self) -> None:
        self.state = "loading"
        self.query_one("#scan-question", Static).styles.display = "none"
        self.query_one("#scan-tabs", TabbedContent).styles.display = "none"
        self.query_one("#scan-loading", Static).styles.display = "block"
        self.query_one("#scan-download", Button).styles.display = "none"
        self.query_one("#scan-redo", Button).styles.display = "none"
        self.query_one("#scan-yes", Button).disabled = True
        self.query_one("#scan-no", Button).disabled = True
        self._loading_timer.resume()
        self.set_progress("calling tickyticker.analyse() directly")

    def _animate_loading(self) -> None:
        if self.state != "loading":
            return
        self._loading_step = (self._loading_step + 1) % 4
        current = str(self.query_one("#scan-loading", Static).render()).split(
            "\n", 1
        )[-1]
        self.query_one("#scan-loading", Static).update(
            f"loading charge areas{'.' * self._loading_step}\n{current}"
        )

    def set_progress(self, progress: str) -> None:
        display = format_worker_progress_bar(progress, width=20) or progress
        self.query_one("#scan-loading", Static).update(
            f"loading charge areas{'.' * self._loading_step}\n{display}"
        )

    def show_result(
        self, result: ChargeScanResult, svg_url: str | None
    ) -> None:
        self.state = "review"
        self.result = result
        self.svg_url = svg_url
        self.query_one("#scan-question", Static).display = False
        self._loading_timer.pause()
        self.query_one("#scan-loading", Static).styles.display = "none"
        tabs = self.query_one("#scan-tabs", TabbedContent)
        tabs.styles.display = "block"
        tabs.active = "scan-dominant"
        self.query_one("#scan-dominant-plot", AnalysisPlot).show_result(result)
        self.query_one("#scan-histogram-plot", AnalysisPlot).show_result(result)
        self.query_one("#scan-fit-parameters", Static).update(
            fit_parameters_text(result)
        )
        self.query_one("#scan-title", Static).update(
            "Review the fitted 1+/multicharge separator"
        )
        self.query_one("#scan-download", Button).styles.display = "block"
        self.query_one("#scan-redo", Button).styles.display = "block"
        reject = self.query_one("#scan-no", Button)
        accept = self.query_one("#scan-yes", Button)
        reject.disabled = False
        accept.disabled = False
        reject.label = "Reject"
        accept.label = "Accept fit"
        accept.variant = "success"
        accept.focus()
        self._update_download_button()

    def reject_after_error(self) -> None:
        self._loading_timer.pause()
        self.dismiss(None)


class AnalysisErrorScreen(ModalScreen[None]):
    """Require acknowledgement of an analysis error and explain recovery."""

    CSS = """
    AnalysisErrorScreen {
        align: center middle;
        background: #000000 78%;
    }

    #analysis-error-dialog {
        width: 104;
        max-width: 96%;
        height: 42;
        max-height: 94%;
        padding: 1 2;
        border: round #ff4d4f;
        background: #161b22;
    }

    #analysis-error-title {
        height: 2;
        text-align: center;
        text-style: bold;
        color: #ff7b72;
    }

    #analysis-error-summary {
        height: auto;
        max-height: 6;
        color: #ffb3ad;
    }

    #analysis-error-action-title {
        height: 1;
        margin-top: 1;
        text-style: bold;
        color: #f2cc60;
    }

    #analysis-error-advice {
        height: auto;
        max-height: 5;
        color: #f2cc60;
    }

    #analysis-error-trace-title {
        height: 1;
        margin-top: 1;
        text-style: bold;
        color: #8be9fd;
    }

    #analysis-error-scroll {
        height: 1fr;
        margin-top: 1;
        border: solid #30363d;
        background: #0d1117;
    }

    #analysis-error-traceback {
        height: auto;
        width: 1fr;
        padding: 0 1;
    }

    #analysis-error-buttons {
        height: 3;
        align-horizontal: right;
        margin-top: 1;
    }

    #analysis-error-ok {
        width: 14;
    }
    """

    def __init__(
        self,
        dataset: Path,
        error: str,
        traceback_text: str,
        advice: str,
        *,
        title: str = "CHARGE-AREA ANALYSIS FAILED",
    ) -> None:
        super().__init__()
        self.dataset = dataset
        self.error = error
        self.traceback_text = traceback_text
        self.advice = advice
        self.error_title = title

    def compose(self) -> ComposeResult:
        with Container(id="analysis-error-dialog"):
            yield Static(self.error_title, id="analysis-error-title")
            yield Static(
                f"Dataset: {self.dataset}\n{self.error}",
                id="analysis-error-summary",
                markup=False,
            )
            yield Static("What to do next", id="analysis-error-action-title")
            yield Static(self.advice, id="analysis-error-advice", markup=False)
            yield Static("Technical traceback", id="analysis-error-trace-title")
            with VerticalScroll(id="analysis-error-scroll"):
                yield Static(
                    Syntax(
                        self.traceback_text,
                        "pytb",
                        theme="monokai",
                        word_wrap=True,
                        background_color="default",
                    ),
                    id="analysis-error-traceback",
                )
            with Horizontal(id="analysis-error-buttons"):
                yield Button("OK", id="analysis-error-ok", variant="error")

    def on_mount(self) -> None:
        self.query_one("#analysis-error-ok", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "analysis-error-ok":
            self.dismiss(None)


class SettingsScreen(ModalScreen[AlgorithmSettings | None]):
    """Edit the session charge-regions algorithm configuration."""

    CSS = """
    SettingsScreen {
        align: center middle;
        background: #000000 70%;
    }

    #settings-dialog {
        width: 86;
        max-width: 96%;
        height: 40;
        max-height: 96%;
        padding: 1 2;
        border: round #58a6ff;
        background: #161b22;
    }

    #settings-title {
        height: 2;
        text-align: center;
        text-style: bold;
        color: #8be9fd;
    }

    #settings-path {
        height: 2;
        color: #8b949e;
    }

    #settings-fields {
        height: 1fr;
    }

    .setting-row {
        height: 3;
    }

    .setting-label {
        width: 36;
        padding: 1 1 0 0;
        text-align: right;
    }

    .setting-input {
        width: 1fr;
    }

    #settings-error {
        height: 2;
        color: #ff7b72;
    }

    #settings-buttons {
        height: 3;
        align-horizontal: right;
    }

    #settings-buttons Button {
        width: 14;
        margin-left: 1;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(
        self, settings: AlgorithmSettings, settings_path: Path | None, *, run_analysis: bool = False
    ) -> None:
        super().__init__()
        self.settings = settings
        self.settings_path = settings_path
        self.run_analysis = run_analysis

    def compose(self) -> ComposeResult:
        with Container(id="settings-dialog"):
            yield Static("Configure and run charge separation" if self.run_analysis else "charge-regions settings", id="settings-title")
            yield Static(
                "Changes apply to this session only; Restart app reloads defaults.\n"
                "Comparison m/z bounds apply to every fit and TIC pass; "
                "dataset acquisition bounds are shown separately.",
                id="settings-path",
                markup=False,
            )
            with VerticalScroll(id="settings-fields"):
                for name, label, value_type in SETTING_DEFINITIONS:
                    value = getattr(self.settings, name)
                    rendered_value = (
                        format_duration_setting(value)
                        if name in {"rt_min", "rt_max"}
                        else str(value)
                    )
                    with Horizontal(classes="setting-row"):
                        yield Label(label, classes="setting-label")
                        yield Input(
                            value=rendered_value,
                            type=(
                                "text"
                                if name in {"rt_min", "rt_max"}
                                else "integer" if value_type is int else "number"
                            ),
                            id=f"setting-{name}",
                            classes="setting-input",
                        )
            yield Static(id="settings-error", markup=False)
            with Horizontal(id="settings-buttons"):
                yield Button("Defaults", id="settings-defaults")
                yield Button("Reject" if self.run_analysis else "Cancel", id="settings-cancel")
                yield Button("Calculate" if self.run_analysis else "Apply", id="settings-save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#setting-mz_min", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "settings-save":
            self._save()
        elif event.button.id == "settings-defaults":
            defaults = self.app.default_algorithm_settings
            for name, _, _ in SETTING_DEFINITIONS:
                value = getattr(defaults, name)
                self.query_one(f"#setting-{name}", Input).value = str(
                    format_duration_setting(value)
                    if name in {"rt_min", "rt_max"}
                    else value
                )
            self.query_one("#settings-error", Static).update("")
        elif event.button.id == "settings-cancel":
            self.dismiss(None)

    def _save(self) -> None:
        values: dict[str, int | float] = {}
        try:
            for name, _, value_type in SETTING_DEFINITIONS:
                raw_value = self.query_one(f"#setting-{name}", Input).value
                if not raw_value.strip():
                    raise ConfigurationError(f"{name} cannot be empty")
                values[name] = (
                    parse_duration(raw_value)
                    if name in {"rt_min", "rt_max"}
                    else value_type(raw_value)
                )
            settings = AlgorithmSettings(**values, target_amount_ng=self.settings.target_amount_ng,
                                         pm_qc_amount_ng=self.settings.pm_qc_amount_ng)
            settings.validate()
        except (ValueError, ConfigurationError) as error:
            self.query_one("#settings-error", Static).update(str(error))
            return
        self.dismiss(settings)

    def action_cancel(self) -> None:
        self.dismiss(None)


class RetentionTimeScreen(ModalScreen[AlgorithmSettings | None]):
    """Edit only the RT interval before rerunning an analysis."""

    CSS = """
    RetentionTimeScreen {
        align: center middle;
        background: #000000 70%;
    }

    #rt-dialog {
        width: 76;
        max-width: 95%;
        height: 19;
        padding: 1 2;
        border: round #f2cc60;
        background: #161b22;
    }

    #rt-title {
        height: 2;
        text-align: center;
        text-style: bold;
        color: #f2cc60;
    }

    .rt-row {
        height: 3;
    }

    .rt-label {
        width: 30;
        padding: 1 1 0 0;
        text-align: right;
    }

    .rt-input {
        width: 1fr;
    }

    #rt-hint, #rt-error {
        height: 2;
    }

    #rt-hint { color: #8b949e; }
    #rt-error { color: #ff7b72; }

    #rt-buttons {
        height: 3;
        align-horizontal: right;
    }

    #rt-buttons Button {
        width: 16;
        margin-left: 1;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel", show=False)]

    def __init__(self, settings: AlgorithmSettings) -> None:
        super().__init__()
        self.settings = settings

    def compose(self) -> ComposeResult:
        with Container(id="rt-dialog"):
            yield Static("Redo with a different retention-time range", id="rt-title")
            with Horizontal(classes="rt-row"):
                yield Label("Minimum RT", classes="rt-label")
                yield Input(
                    value=format_duration_setting(self.settings.rt_min),
                    id="rt-min",
                    classes="rt-input",
                )
            with Horizontal(classes="rt-row"):
                yield Label("Maximum RT", classes="rt-label")
                yield Input(
                    value=format_duration_setting(self.settings.rt_max),
                    id="rt-max",
                    classes="rt-input",
                )
            yield Static("Use e.g. 5m30s, 1h, seconds, or inf.", id="rt-hint")
            yield Static(id="rt-error", markup=False)
            with Horizontal(id="rt-buttons"):
                yield Button("Cancel", id="rt-cancel")
                yield Button("Redo analysis", id="rt-run", variant="warning")

    def on_mount(self) -> None:
        self.query_one("#rt-min", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "rt-cancel":
            self.dismiss(None)
        elif event.button.id == "rt-run":
            self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def _submit(self) -> None:
        try:
            settings = replace(
                self.settings,
                rt_min=parse_duration(self.query_one("#rt-min", Input).value),
                rt_max=parse_duration(self.query_one("#rt-max", Input).value),
            )
            settings.validate()
        except ConfigurationError as error:
            self.query_one("#rt-error", Static).update(str(error))
            return
        self.dismiss(settings)

    def action_cancel(self) -> None:
        self.dismiss(None)


class FilterScreen(ModalScreen[str | None]):
    """Prompt for a non-recursive current-directory glob filter."""

    CSS = """
    FilterScreen {
        align: center middle;
        background: #000000 70%;
    }

    #filter-dialog {
        width: 72;
        max-width: 95%;
        height: 12;
        padding: 1 2;
        border: round #58a6ff;
        background: #161b22;
    }

    #filter-title {
        height: 2;
        text-align: center;
        text-style: bold;
        color: #8be9fd;
    }

    #filter-input {
        margin: 1 0;
    }

    #filter-hint {
        height: 1;
        color: #8b949e;
    }

    #filter-buttons {
        height: 3;
        align-horizontal: right;
    }

    #filter-buttons Button {
        width: 12;
        margin-left: 1;
    }
    """

    BINDINGS = [Binding("escape", "cancel_filter", "Cancel", show=False)]

    def __init__(self, pattern: str | None) -> None:
        super().__init__()
        self.pattern = pattern or ""

    def compose(self) -> ComposeResult:
        with Container(id="filter-dialog"):
            yield Static("Filter current directory", id="filter-title")
            yield Input(
                value=self.pattern,
                placeholder="e.g. *_13214.d",
                id="filter-input",
            )
            yield Static("Shell glob; empty input clears the filter", id="filter-hint")
            with Horizontal(id="filter-buttons"):
                yield Button("Clear", id="filter-clear")
                yield Button("Cancel", id="filter-cancel")
                yield Button("Apply", id="filter-apply", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#filter-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "filter-apply":
            self.dismiss(self.query_one("#filter-input", Input).value.strip())
        elif event.button.id == "filter-clear":
            self.dismiss("")
        elif event.button.id == "filter-cancel":
            self.dismiss(None)

    def action_cancel_filter(self) -> None:
        self.dismiss(None)


class HelpScreen(ModalScreen[None]):
    """Basic keyboard and mouse usage."""

    CSS = """
    HelpScreen {
        align: center middle;
        background: #000000 70%;
    }

    #help-dialog {
        width: 76;
        max-width: 95%;
        height: 32;
        max-height: 95%;
        padding: 1 2;
        border: round #58a6ff;
        background: #161b22;
    }

    #help-title {
        height: 2;
        text-align: center;
        text-style: bold;
        color: #8be9fd;
    }

    #help-content {
        height: 1fr;
        overflow-y: auto;
    }

    #help-close {
        width: 16;
        height: 3;
        dock: bottom;
    }
    """

    BINDINGS = [
        Binding("escape", "close_help", "Close", show=False),
        Binding("H,shift+h", "close_help", "Close", show=False),
    ]

    HELP_TEXT = """[b]Filesystem[/b]
  j/k or arrows     move in the middle pane
  l/right/Enter     enter an ordinary directory
  h/left/Backspace  return to the parent
  g/G               jump to first/last entry
  .                 toggle hidden entries
  Ctrl+.            toggle folders-only mode (on initially)
  /                 filter current names with a shell glob
                    (empty input clears the filter)
  r                 refresh folder listing

[b].d datasets[/b]
  Current row       show cached Gradient and Volume; one line per folder
  Preview           Description, Gradient, Volume, full path and file sizes
  Space             add highlighted .d folder to :selected:, read its
                    cached Description, then move down
  Ctrl+Down         move focus to :selected:
  Ctrl+Up           return focus to the filesystem pane
  Click             focus a row in :selected:
  Selected row      folder | Description | Gradient | Volume | QQ | QQ/HeLa
                    | Q | Q/HeLa | Injection amount (scroll horizontally)
  j/k or arrows     move through selected paths
  g/G               jump to first/last selected path
  Blue rows         HeLa normalization group (auto-detected from Description)
  Space             toggle HeLa membership without starting analysis
  Estimate charge split / Enter
                    choose highlighted blue HeLa as fitting reference; edit settings
  Calculate         fit in the popup, then review dominant-charge map,
                    scalable histogram, curve parameters, and hi-res SVG
  Left/Right        switch review panels
  y                 accept the reviewed fit
  n/Escape          reject the review when not calculating
  Download SVG saves the active plot; no server plot files are created
  Accept fit        run thresholded below/above TIC for every selected path
                    then normalize by the mean of enabled successful HeLas
  Rerun             edit parameters and repeat fitting and every TIC calculation
  Separator fields  enter finite intercept and slope, or accept an estimated fit
                    (start at NA; changing the line clears prior TIC results)
  TIC new folders   calculate pending folders with the displayed separator
  See Chromatograms open all completed datasets in one stacked plot
  Reject/Cancel     preserve the previous completed analysis and selected paths
  x or click ×      remove the current path (disabled/grey during TIC processing)
  Restart app       clear the session and reload defaults (button only)
  Help              open this guide and the full keyboard reference
  Browser buttons   Copy table, Save table and Raw TIC CSV below the selection;
                    enabled/red once results are ready. Full precision exports.
  h                 return focus to the middle pane

[b]Analysis settings[/b]
  m/z min/max       one range for fitting and TIC (defaults 350–1200)
  RT min/max        same retention interval for every fit and TIC
  Frame stride      every k-th MS1 frame for both fitting and TIC (no rescaling)
  PM QC amount      editable calibration amount (default 100 ng)
  MM target amount  editable target (default 200 ng); amounts update immediately
  --production      suppress notification popups; errors remain in their panels

Shift+H opens this help. Escape or Close dismisses it. q quits."""

    def compose(self) -> ComposeResult:
        with Container(id="help-dialog"):
            yield Static("tickytickertextual help", id="help-title")
            text = self.HELP_TEXT
            if self.app.bridge_url:
                # bridge_url is the loopback address this process uses for its own
                # outbound calls to the bridge (see _effective_public_url in web.py),
                # not necessarily what a browser used to reach it - so point at the
                # Manual button in the browser toolbar instead of guessing a URL.
                text = "[b]Manual[/b]  see the \"Manual\" button in the browser toolbar below\n\n" + text
            yield Static(text, id="help-content")
            yield Button("Close", id="help-close", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#help-close", Button).focus()
        self.app._publish_exports()

    def on_unmount(self) -> None:
        self.app.call_after_refresh(self.app._publish_exports)

    def action_close_help(self) -> None:
        self.dismiss()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "help-close":
            self.dismiss()


IDLE_WARNING_SECONDS = 25 * 60
IDLE_TIMEOUT_SECONDS = 30 * 60


class IdleWarningScreen(ModalScreen[None]):
    """A dismissable heads-up that the session is about to close from inactivity."""

    CSS = """
    IdleWarningScreen {
        align: center middle;
        background: #000000 70%;
    }

    #idle-warning-dialog {
        width: 60;
        max-width: 95%;
        padding: 1 2;
        border: round #ffb86c;
        background: #161b22;
        color: #c9d1d9;
    }

    #idle-warning-title {
        text-style: bold;
        color: #ffb86c;
        margin-bottom: 1;
    }
    """

    def __init__(self, minutes_remaining: int) -> None:
        super().__init__()
        self._minutes_remaining = minutes_remaining

    def compose(self) -> ComposeResult:
        with Container(id="idle-warning-dialog"):
            yield Static("Still there?", id="idle-warning-title")
            yield Static(
                f"No activity for a while - this session will close in about "
                f"{self._minutes_remaining} minute(s) to free up a slot for others.\n"
                "Press any key, or click, to stay connected."
            )


class SessionTimedOutScreen(ModalScreen[None]):
    """The last thing shown before an idle session exits."""

    CSS = """
    SessionTimedOutScreen {
        align: center middle;
        background: #000000 85%;
    }

    #timeout-dialog {
        width: auto;
        max-width: 95%;
        padding: 1 2;
        border: round #ff7b72;
        background: #161b22;
        color: #c9d1d9;
    }

    #timeout-title {
        text-style: bold;
        color: #ff7b72;
        margin-bottom: 1;
    }

    #timeout-body {
        color: #8b949e;
    }
    """

    def __init__(self, results_text: str | None) -> None:
        super().__init__()
        self._results_text = results_text

    def compose(self) -> ComposeResult:
        with Container(id="timeout-dialog"):
            yield Static("Session closed due to inactivity", id="timeout-title")
            if self._results_text:
                yield Static("Your last completed results, for reference:")
                yield Static(self._results_text, id="timeout-body")
            else:
                yield Static("Reconnect and start again when you're ready.", id="timeout-body")


class FileViewerShell(App[None]):
    """Three-pane read-only filesystem navigator."""

    TITLE = "tickytickertextual"
    SUB_TITLE = "read-only · on-demand"

    CSS = """
    Screen {
        background: #0d1117;
        color: #c9d1d9;
    }

    Header {
        height: 1;
        background: #161b22;
        color: #d8dee9;
    }

    #path-bar {
        height: 1;
        padding: 0 1;
        background: #1f2933;
        color: #8be9fd;
        text-style: bold;
    }

    #panes {
        height: 1fr;
        min-height: 5;
    }

    .pane {
        height: 100%;
        border: tall #30363d;
        background: #0d1117;
        padding: 0 1;
    }

    .pane:focus {
        border: tall #58a6ff;
    }

    #current-region:focus-within, #selected-region:focus-within {
        border: tall #58a6ff;
    }

    .table-header {
        height: 1;
        padding: 0;
        background: #161b22;
        color: #8be9fd;
        text-style: bold;
    }

    #parent-pane {
        width: 1fr;
    }

    #current-region {
        width: 2fr;
        padding: 0;
    }

    #current-pane {
        width: 1fr;
        height: 1fr;
        padding: 0;
        border: none;
    }

    #preview-pane {
        width: 2fr;
    }

    OptionList > .option-list--option-highlighted {
        background: #1f6feb;
        color: #ffffff;
        text-style: bold;
    }

    #selected-region {
        height: 1fr;
        min-height: 5;
        padding: 0;
    }

    #selected-pane {
        width: 1fr;
        height: 1fr;
        padding: 0;
        border: none;
    }

    #analysis-actions {
        height: 3;
        align-horizontal: right;
        background: #0d1117;
    }

    #analysis-actions Button {
        width: 1fr;
        min-width: 0;
        margin-left: 0;
    }

    #injection-settings {
        height: 3;
        align-vertical: middle;
    }
    #injection-settings Label {
        width: auto;
        margin: 1 1 0 1;
    }
    #target-amount-ng, #pm-qc-amount-ng {
        width: 14;
    }
    #separator-intercept, #separator-slope {
        width: 16;
    }
    #injection-settings {
        overflow-x: auto;
        overflow-y: hidden;
    }
    #target-error {
        width: 1fr;
        margin: 1 1 0 1;
        color: #ff7b72;
    }

    #status-bar {
        height: 1;
        padding: 0 1;
        background: #161b22;
        color: #8b949e;
    }

    Footer {
        height: 1;
        background: #21262d;
    }
    """

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("space", "select_dataset", "Select .d", show=False),
        Binding("x", "remove_selected", "Remove", show=False),
        Binding("H,shift+h", "show_help", "Help", show=False),
        Binding("ctrl+down", "focus_selected_pane", "Pane down", show=False),
        Binding("ctrl+up", "focus_current_pane", "Pane up", show=False),
        Binding("l", "open_selected", "Open", show=False),
        Binding("right", "open_selected", "Open", show=False),
        Binding("h", "go_parent", "Parent", show=False),
        Binding("left", "go_parent", "Parent", show=False),
        Binding("backspace", "go_parent", "Parent", show=False),
        Binding("g", "first", "First", show=False),
        Binding("G,shift+g", "last", "Last", show=False),
        Binding(".", "toggle_hidden", "Hidden", show=False),
        Binding(
            "ctrl+full_stop,ctrl+.",
            "toggle_folders_only",
            "Folders only",
            show=False,
        ),
        Binding("/", "show_filter", "Filter", show=False),
        Binding("r", "reload", "Refresh folders", show=False),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        show_hidden: bool = False,
        settings_path: str | os.PathLike[str] | None = None,
        plot_directory: str | os.PathLike[str] = "/tmp/tickyticker/plots",
        plot_base_url: str | None = None,
        export_directory: str | os.PathLike[str] | None = None,
        instance_lock: BoundedInstanceLock | None = None,
    ):
        super().__init__()
        self.instance_lock = instance_lock
        self.navigator = FileSystemNavigator(root, show_hidden=show_hidden)
        self.entries: tuple[FileEntry, ...] = ()
        self.folders_only = True
        self.name_filter: str | None = None
        self.selected_paths: list[Path] = []
        self.dataset_metadata_cache: dict[Path, DatasetMetadata] = {}
        self.selected_descriptions: dict[Path, str | None] = {}
        self.selected_description_errors: dict[Path, str | None] = {}
        self.chosen_path: Path | None = None
        self.accepted_fit: ChargeScanResult | None = None
        self.tic_states: dict[Path, DatasetTicState] = {}
        self._tic_running = False
        self.plot_directory = Path(plot_directory).expanduser()
        self.plot_base_url = plot_base_url.rstrip("/") if plot_base_url else None
        self.export_directory = (
            Path(export_directory).expanduser()
            if export_directory is not None
            else None
        )
        self.settings_path = (
            Path(settings_path).expanduser()
            if settings_path is not None
            else None
        )
        self.algorithm_settings = (
            load_algorithm_settings(self.settings_path)
            if self.settings_path is not None
            else AlgorithmSettings()
        )
        self.default_algorithm_settings = self.algorithm_settings
        self._analysis_running = False
        self._last_activity = time.monotonic()
        self._idle_warning_shown = False

    # Deliberately excludes bare MouseMove: a browser terminal reports cursor
    # position continuously while it merely rests over the window (trackpad
    # jitter, OS mouse smoothing), which would otherwise reset the idle clock
    # with nobody actually doing anything.
    _ACTIVITY_EVENTS = (
        events.Key, events.MouseDown, events.MouseUp, events.Click,
        events.MouseScrollDown, events.MouseScrollUp,
        events.MouseScrollLeft, events.MouseScrollRight, events.Paste,
    )

    async def on_event(self, event: events.Event) -> None:
        if isinstance(event, self._ACTIVITY_EVENTS):
            self._last_activity = time.monotonic()
            if self._idle_warning_shown and isinstance(self.screen, IdleWarningScreen):
                self._idle_warning_shown = False
                self.screen.dismiss()
        await super().on_event(event)

    def _final_results_text(self) -> str | None:
        """Hook for subclasses: a results summary to show before closing an idle session."""
        return None

    def _check_idle_timeout(self) -> None:
        if self._analysis_running or self._tic_running:
            # Don't close a session out from under work it kicked off itself.
            self._last_activity = time.monotonic()
            return
        idle_for = time.monotonic() - self._last_activity
        if idle_for >= IDLE_TIMEOUT_SECONDS:
            self._close_for_inactivity()
        elif idle_for >= IDLE_WARNING_SECONDS and not self._idle_warning_shown:
            self._idle_warning_shown = True
            remaining = max(1, round((IDLE_TIMEOUT_SECONDS - idle_for) / 60))
            self.push_screen(IdleWarningScreen(remaining))

    def _close_for_inactivity(self) -> None:
        while len(self.screen_stack) > 1:
            self.pop_screen()
        self.push_screen(SessionTimedOutScreen(self._final_results_text()))
        self.set_timer(10.0, self.exit)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(id="path-bar")
        with Horizontal(id="panes"):
            yield Static(id="parent-pane", classes="pane")
            with Vertical(id="current-region", classes="pane"):
                yield Static(id="current-header", classes="table-header")
                yield CurrentOptionList(
                    id="current-pane", markup=False, compact=True
                )
            yield Static(id="preview-pane", classes="pane")
        with Vertical(id="selected-region", classes="pane"):
            yield Static(id="selected-header", classes="table-header")
            yield SelectedOptionList(
                id="selected-pane", markup=False, compact=True
            )
        with Horizontal(id="analysis-actions"):
            yield Button("Open RT/TIC plot", id="open-tic-plot", disabled=True)
            yield Button("Redo with different RT", id="redo-analysis", disabled=True)
        yield Static(id="status-bar")

    def on_mount(self) -> None:
        self.query_one("#parent-pane").border_title = "parent"
        self.query_one("#current-region").border_title = "current"
        self.query_one("#preview-pane").border_title = "selection"
        self.query_one("#selected-region").border_title = ":selected:"
        self._open_directory(self.navigator.root)
        self._refresh_selected_pane()
        current = self.query_one("#current-pane", CurrentOptionList)
        current.focus()
        self.call_after_refresh(current.focus)
        self._refresh_header_status()
        self.set_interval(5.0, self._refresh_header_status)
        self.set_interval(30.0, self._check_idle_timeout)

    def _refresh_header_status(self) -> None:
        parts = [self.SUB_TITLE]
        lock = self.instance_lock
        if lock is not None:
            parts.append(f"{lock.active_count()}/{lock.max_instances} sessions")
        if self._analysis_running or self._tic_running:
            parts.append("busy · idle timer paused")
        else:
            remaining = max(0.0, IDLE_TIMEOUT_SECONDS - (time.monotonic() - self._last_activity))
            minutes, seconds = divmod(int(remaining), 60)
            parts.append(f"idle timeout in {minutes:02d}:{seconds:02d}")
        self.sub_title = " · ".join(parts)

    def on_option_list_option_highlighted(
        self, event: OptionList.OptionHighlighted
    ) -> None:
        if event.option_list.id == "current-pane":
            self._update_selection(event.option_index)
        elif event.option_list.id == "selected-pane":
            self._update_selected_status(event.option_index)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "current-pane":
            self.action_open_selected()

    def on_selected_option_list_remove_requested(
        self, event: SelectedOptionList.RemoveRequested
    ) -> None:
        self._remove_selected_at(event.index)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "open-tic-plot":
            self._open_selected_tic_plot()
        elif event.button.id == "redo-analysis":
            self._request_main_redo()

    def on_table_resize_requested(
        self, event: TableResizeRequested
    ) -> None:
        if event.table_id == "current-pane":
            self._refresh_current_marks()
        elif event.table_id == "selected-pane":
            self._refresh_selected_pane()

    def _focused_option_list(self) -> OptionList:
        selected = self.query_one("#selected-pane", SelectedOptionList)
        if selected.has_focus:
            return selected
        return self.query_one("#current-pane", OptionList)

    def action_cursor_down(self) -> None:
        self._focused_option_list().action_cursor_down()

    def action_cursor_up(self) -> None:
        self._focused_option_list().action_cursor_up()

    def action_first(self) -> None:
        self._focused_option_list().action_first()

    def action_last(self) -> None:
        self._focused_option_list().action_last()

    def action_open_selected(self) -> None:
        if self.query_one("#selected-pane", SelectedOptionList).has_focus:
            return
        entry = self._selected_entry()
        if entry is None:
            return
        if entry.is_symlink:
            self.notify("Symlinks are displayed but not followed", severity="warning")
            return
        if not entry.is_dir:
            self.notify("Read-only navigator: files are not opened")
            return
        self._open_directory(entry.path)

    def action_go_parent(self) -> None:
        selected = self.query_one("#selected-pane", SelectedOptionList)
        if selected.has_focus:
            self.query_one("#current-pane", OptionList).focus()
            self._update_selection(
                self.query_one("#current-pane", OptionList).highlighted
            )
            return
        if self.navigator.current == self.navigator.root:
            self.notify("Already at the configured root")
            return
        previous_name = self.navigator.current.name
        self._open_directory(self.navigator.parent(), highlight_name=previous_name)

    def action_select_dataset(self) -> None:
        if self._tic_running:
            self.notify(
                "Wait for the selected-dataset TIC pass to finish",
                severity="warning",
            )
            return
        selected = self.query_one("#selected-pane", SelectedOptionList)
        if selected.has_focus:
            self._toggle_chosen_path()
            return

        entry = self._selected_entry()
        if entry is None or not self._is_dataset(entry):
            self.notify("Space selects .d directories only", severity="warning")
            return
        path = entry.path
        if path not in self.selected_paths:
            metadata = self._dataset_metadata(path)
            self.selected_descriptions[path] = metadata.description
            self.selected_description_errors[path] = metadata.description_error
            self.selected_paths.append(path)
            self._refresh_selected_pane(highlighted=len(self.selected_paths) - 1)
            self.notify(f"Selected {path}")
            if metadata.description_error:
                self.notify(
                    f"Description unavailable: {metadata.description_error}",
                    severity="warning",
                )
        else:
            self.notify(f"Already selected {path}")
        self._refresh_current_marks()
        current = self.query_one("#current-pane", CurrentOptionList)
        if (
            current.highlighted is not None
            and current.highlighted < current.option_count - 1
        ):
            current.action_cursor_down()

    def action_remove_selected(self) -> None:
        selected = self.query_one("#selected-pane", SelectedOptionList)
        if not selected.has_focus or selected.highlighted is None:
            return
        self._remove_selected_at(selected.highlighted)

    def action_show_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_show_settings(self) -> None:
        if self._analysis_running or self._tic_running:
            self.notify("Wait for the current calculation to finish", severity="warning")
            return
        self.push_screen(
            SettingsScreen(self.algorithm_settings, self.settings_path),
            self._apply_algorithm_settings,
        )

    def _apply_algorithm_settings(
        self, settings: AlgorithmSettings | None
    ) -> None:
        if settings is None:
            return
        settings.validate()
        self.algorithm_settings = settings
        self.notify("Algorithm settings applied to this session")

    def action_focus_selected_pane(self) -> None:
        self._focus_selected()

    def action_focus_current_pane(self) -> None:
        current = self.query_one("#current-pane", CurrentOptionList)
        current.focus()
        self._update_selection(current.highlighted)

    def action_reload(self) -> None:
        selected = self._selected_entry()
        self._open_directory(
            self.navigator.current,
            highlight_name=selected.name if selected is not None else None,
        )

    def action_toggle_hidden(self) -> None:
        selected = self._selected_entry()
        self.navigator.show_hidden = not self.navigator.show_hidden
        self._open_directory(
            self.navigator.current,
            highlight_name=selected.name if selected is not None else None,
        )
        state = "shown" if self.navigator.show_hidden else "hidden"
        self.notify(f"Hidden entries are {state}")

    def action_toggle_folders_only(self) -> None:
        current_entry = self._selected_entry()
        selected_pane = self.query_one("#selected-pane", SelectedOptionList)
        selected_focused = selected_pane.has_focus
        self.folders_only = not self.folders_only
        self._open_directory(
            self.navigator.current,
            highlight_name=(
                current_entry.name if current_entry is not None else None
            ),
        )
        if selected_focused:
            selected_pane.focus()
            self._update_selected_status(selected_pane.highlighted)
        state = "on" if self.folders_only else "off"
        self.notify(f"Folders-only mode is {state}")

    def action_show_filter(self) -> None:
        self.push_screen(FilterScreen(self.name_filter), self._apply_name_filter)

    def _apply_name_filter(self, pattern: str | None) -> None:
        if pattern is None:
            return
        self.name_filter = pattern or None
        self.action_reload()
        if self.name_filter:
            self.notify(f"Name filter: {self.name_filter}")
        else:
            self.notify("Name filter cleared")

    def _refresh_selected_pane(self, *, highlighted: int | None = None) -> None:
        selected = self.query_one("#selected-pane", SelectedOptionList)
        if highlighted is None:
            highlighted = selected.highlighted
        fitted_line = self._accepted_line()
        hela_tic_state = (
            self.tic_states.get(self.chosen_path)
            if self.chosen_path is not None
            else None
        )
        relative_paths = [
            str(path.relative_to(self.navigator.root))
            for path in self.selected_paths
        ]
        descriptions = [
            _selected_description(
                self.selected_descriptions.get(path),
                self.selected_description_errors.get(path),
            )
            for path in self.selected_paths
        ]
        tic_cells = [
            _selected_tic_cells(
                self.tic_states.get(path),
                hela_tic_state,
                chosen=path == self.chosen_path,
            )
            for path in self.selected_paths
        ]
        fit_texts = [
            _fit_cell_text(
                fitted_line if path == self.chosen_path else None
            )
            for path in self.selected_paths
        ]
        below_width = _column_width(
            ["Below", *(below for below, _ in tic_cells)], minimum=5
        )
        above_width = _column_width(
            ["Above", *(above for _, above in tic_cells)], minimum=5
        )
        fit_width = _column_width(
            ["Fit Parameters", *fit_texts], minimum=14
        )
        desired_path_width = _column_width(
            ["Path", *relative_paths], minimum=12, maximum=44
        )
        desired_description_width = _column_width(
            ["Description", *descriptions], minimum=16, maximum=40
        )
        fixed_width = 5 + 12 + below_width + above_width + fit_width
        available_width = selected.scrollable_content_region.width
        if available_width <= 0:
            available_width = selected.size.width
        if available_width <= 0:
            available_width = (
                fixed_width
                + desired_path_width
                + desired_description_width
            )
        flexible_width = max(16, available_width - fixed_width)
        if flexible_width >= (
            desired_path_width + desired_description_width
        ):
            path_width = desired_path_width
            description_width = desired_description_width
        else:
            path_width = min(
                desired_path_width, max(8, flexible_width // 2)
            )
            description_width = min(
                desired_description_width,
                max(8, flexible_width - path_width),
            )
            overflow = path_width + description_width - flexible_width
            if overflow > 0:
                if description_width >= path_width:
                    description_width -= overflow
                else:
                    path_width -= overflow

        selected_header = Text(no_wrap=True)
        selected_header.append(" " * 5)
        selected_header.append(_column_cell("Path", path_width))
        selected_header.append(" │ ", style="dim")
        selected_header.append(
            _column_cell("Description", description_width)
        )
        selected_header.append(" │ ", style="dim")
        selected_header.append(
            _column_cell("Below", below_width, right=True)
        )
        selected_header.append(" │ ", style="dim")
        selected_header.append(
            _column_cell("Above", above_width, right=True)
        )
        selected_header.append(" │ ", style="dim")
        selected_header.append(_column_cell("Fit Parameters", fit_width))
        self.query_one("#selected-header", Static).update(selected_header)

        selected.set_options(
            [
                _selected_path_label(
                    path,
                    self.navigator.root,
                    index,
                    chosen=path == self.chosen_path,
                    description=self.selected_descriptions.get(path),
                    description_error=self.selected_description_errors.get(path),
                    fit_text=fit_texts[index],
                    tic_state=self.tic_states.get(path),
                    hela_tic_state=hela_tic_state,
                    path_width=path_width,
                    description_width=description_width,
                    below_width=below_width,
                    above_width=above_width,
                    fit_width=fit_width,
                )
                for index, path in enumerate(self.selected_paths)
            ]
        )
        if not self.selected_paths:
            selected.highlighted = None
            self._update_selected_status(None)
            self._update_analysis_actions()
            self._publish_exports()
            return
        selected.highlighted = min(highlighted or 0, len(self.selected_paths) - 1)
        selected.scroll_to_highlight()
        self._update_analysis_actions()
        self._publish_exports()

    def _refresh_current_marks(self) -> None:
        current = self.query_one("#current-pane", CurrentOptionList)
        name_width, gradient_width = self._current_table_widths()
        current_header = Text(no_wrap=True)
        current_header.append("  ")
        current_header.append(_column_cell("Path", name_width))
        current_header.append(" │ ", style="dim")
        current_header.append(
            _column_cell("Gradient", gradient_width, right=True)
        )
        current_header.append(" ")
        self.query_one("#current-header", Static).update(current_header)
        for index, entry in enumerate(self.entries):
            current.replace_option_prompt_at_index(
                index,
                _entry_label(
                    entry,
                    marked=entry.path in self.selected_paths,
                    metadata=self.dataset_metadata_cache.get(entry.path),
                    name_width=name_width,
                    gradient_width=gradient_width,
                ),
            )

    def _focus_selected(self, path: Path | None = None) -> None:
        if not self.selected_paths:
            self.notify("No .d folders selected", severity="warning")
            return
        selected = self.query_one("#selected-pane", SelectedOptionList)
        selected.focus()
        if path in self.selected_paths:
            selected.highlighted = self.selected_paths.index(path)
        elif selected.highlighted is None:
            selected.highlighted = 0
        selected.scroll_to_highlight()
        self._update_selected_status(selected.highlighted)

    def _remove_selected_at(self, index: int) -> None:
        if self._tic_running:
            self.notify(
                "Wait for the selected-dataset TIC pass to finish",
                severity="warning",
            )
            return
        if not 0 <= index < len(self.selected_paths):
            return
        removed = self.selected_paths.pop(index)
        self.selected_descriptions.pop(removed, None)
        self.selected_description_errors.pop(removed, None)
        self.tic_states.pop(removed, None)
        if self.chosen_path == removed:
            self.chosen_path = None
            self.accepted_fit = None
            self.tic_states.clear()
        next_index = min(index, len(self.selected_paths) - 1) if self.selected_paths else None
        self._refresh_selected_pane(highlighted=next_index)
        self._refresh_current_marks()
        self.query_one("#selected-pane", SelectedOptionList).focus()
        self.notify(f"Removed {removed}")

    def _toggle_chosen_path(self) -> None:
        selected = self.query_one("#selected-pane", SelectedOptionList)
        index = selected.highlighted
        if index is None or not 0 <= index < len(self.selected_paths):
            return
        path = self.selected_paths[index]
        choosing = self.chosen_path != path
        if choosing:
            self.chosen_path = path
            self.accepted_fit = None
            self.tic_states.clear()
            message = ":HELA CHOSEN:"
        else:
            self.chosen_path = None
            self.accepted_fit = None
            self.tic_states.clear()
            message = ":HELA UNSELECTED:"
        self._refresh_selected_pane(highlighted=index)
        selected.focus()
        self.notify(message)
        if choosing:
            settings = self.algorithm_settings
            metadata = self._dataset_metadata(path)
            self.push_screen(
                ChargeScanScreen(path, settings=settings, metadata=metadata),
                lambda result: self._handle_scan_review(path, result),
            )

    def _handle_scan_review(
        self,
        dataset: Path,
        result: ChargeScanResult | None,
    ) -> None:
        self.query_one("#selected-pane", SelectedOptionList).focus()
        if result is None:
            if self.chosen_path == dataset:
                self.chosen_path = None
            self.accepted_fit = None
            self.tic_states.clear()
            self._refresh_selected_pane()
            self.notify("Fit rejected; selected datasets were preserved")
            return
        self.accepted_fit = result
        self._refresh_selected_pane()
        self.notify("Fit accepted; calculating TIC for selected datasets")
        self._begin_tic_batch(result)

    def on_charge_scan_screen_scan_requested(
        self, event: ChargeScanScreen.ScanRequested
    ) -> None:
        self._begin_charge_scan(event.screen)

    def on_charge_scan_screen_redo_requested(
        self, event: ChargeScanScreen.RedoRequested
    ) -> None:
        self.push_screen(
            RetentionTimeScreen(event.screen.settings),
            lambda settings: self._redo_open_screen(event.screen, settings),
        )

    def _redo_open_screen(
        self,
        screen: ChargeScanScreen,
        settings: AlgorithmSettings | None,
    ) -> None:
        if settings is None:
            return
        self._apply_algorithm_settings(settings)
        if self.algorithm_settings != settings:
            return
        screen.settings = settings
        screen.show_loading()
        self._begin_charge_scan(screen)

    def _request_main_redo(self) -> None:
        if self.chosen_path is None or self._analysis_running or self._tic_running:
            self.notify("Choose a completed HeLa analysis first", severity="warning")
            return
        self.push_screen(
            RetentionTimeScreen(self.algorithm_settings),
            self._redo_from_main,
        )

    def _redo_from_main(self, settings: AlgorithmSettings | None) -> None:
        if settings is None or self.chosen_path is None:
            return
        self._apply_algorithm_settings(settings)
        if self.algorithm_settings != settings:
            return
        self.accepted_fit = None
        self.tic_states.clear()
        self._refresh_selected_pane()
        dataset = self.chosen_path
        self.push_screen(
            ChargeScanScreen(
                dataset,
                settings=settings,
                metadata=self._dataset_metadata(dataset),
            ),
            lambda result: self._handle_scan_review(dataset, result),
        )

    def _open_selected_tic_plot(self) -> None:
        selected = self.query_one("#selected-pane", SelectedOptionList)
        index = selected.highlighted
        if index is None or not 0 <= index < len(self.selected_paths):
            self.notify("Highlight a completed selected dataset", severity="warning")
            return
        path = self.selected_paths[index]
        state = self.tic_states.get(path)
        if state is None or state.result is None:
            self.notify("RT/TIC data are not available for this row", severity="warning")
            return
        try:
            svg_path = write_tic_trace_svg(
                state.result, path, self.plot_directory
            )
        except Exception as error:
            self.notify(f"Cannot create RT/TIC SVG: {error}", severity="error")
            return
        url = (
            f"{self.plot_base_url}/{svg_path.name}"
            if self.plot_base_url is not None
            else svg_path.resolve().as_uri()
        )
        self.open_url(url, new_tab=True)

    def _update_analysis_actions(self) -> None:
        """Enable result actions for the currently highlighted selected row."""
        selected = self.query_one("#selected-pane", SelectedOptionList)
        index = selected.highlighted
        result_available = False
        if index is not None and 0 <= index < len(self.selected_paths):
            state = self.tic_states.get(self.selected_paths[index])
            result_available = state is not None and state.result is not None
        self.query_one("#open-tic-plot", Button).disabled = not result_available
        self.query_one("#redo-analysis", Button).disabled = not (
            self.chosen_path is not None
            and self.accepted_fit is not None
            and not self._analysis_running
            and not self._tic_running
        )

    def _selected_export_rows(self) -> list[tuple[str, str, str, str, str]]:
        """Return the visible selected table as structured cells."""
        fitted_line = self._accepted_line()
        hela_state = (
            self.tic_states.get(self.chosen_path)
            if self.chosen_path is not None
            else None
        )
        rows: list[tuple[str, str, str, str, str]] = []
        for path in self.selected_paths:
            below, above = _selected_tic_cells(
                self.tic_states.get(path),
                hela_state,
                chosen=path == self.chosen_path,
            )
            rows.append(
                (
                    str(path.relative_to(self.navigator.root)),
                    _selected_description(
                        self.selected_descriptions.get(path),
                        self.selected_description_errors.get(path),
                    ),
                    below,
                    above,
                    _fit_cell_text(
                        fitted_line if path == self.chosen_path else None
                    ),
                )
            )
        return rows

    @staticmethod
    def _delimited_text(
        header: tuple[str, ...],
        rows: Iterable[tuple[object, ...]],
        *,
        delimiter: str,
    ) -> str:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter=delimiter, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
        return buffer.getvalue()

    def _raw_tic_export_rows(self) -> Iterable[tuple[object, ...]]:
        for path in self.selected_paths:
            state = self.tic_states.get(path)
            if state is None or state.result is None:
                continue
            result = state.result
            description = _selected_description(
                self.selected_descriptions.get(path),
                self.selected_description_errors.get(path),
            )
            for frame, retention_time, raw, below, above in zip(
                result.frame_ids,
                result.retention_times_seconds,
                result.raw_tic_per_frame,
                result.tic_below_line_per_frame,
                result.tic_above_line_per_frame,
                strict=True,
            ):
                yield (
                    str(path.relative_to(self.navigator.root)),
                    description,
                    int(frame),
                    float(retention_time),
                    format_duration(float(retention_time)),
                    int(raw),
                    int(below),
                    int(above),
                )

    def _publish_exports(self) -> None:
        """Atomically publish browser-copy and browser-download tables."""
        if self.export_directory is None:
            return
        try:
            self.export_directory.mkdir(parents=True, exist_ok=True)
            table_header = (
                "Path",
                "Description",
                "Below",
                "Above",
                "Fit Parameters",
            )
            table_rows = self._selected_export_rows()
            exports = {
                "selected.tsv": self._delimited_text(
                    table_header, table_rows, delimiter="\t"
                ),
                "selected.csv": self._delimited_text(
                    table_header, table_rows, delimiter=","
                ),
                "raw-tics.csv": self._delimited_text(
                    (
                        "Path",
                        "Description",
                        "Frame",
                        "Retention Time (s)",
                        "Retention Time",
                        "Raw TIC",
                        "Below",
                        "Above",
                    ),
                    self._raw_tic_export_rows(),
                    delimiter=",",
                ),
            }
            for name, content in exports.items():
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix=f".{name}.",
                    suffix=".tmp",
                    dir=self.export_directory,
                    text=True,
                )
                temporary_path = Path(temporary_name)
                try:
                    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                        handle.write(content)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary_path, self.export_directory / name)
                finally:
                    try:
                        temporary_path.unlink()
                    except FileNotFoundError:
                        pass
        except OSError as error:
            self.notify(f"Cannot publish browser exports: {error}", severity="warning")

    def _begin_charge_scan(self, screen: ChargeScanScreen) -> None:
        if self._analysis_running:
            self.notify(
                "A charge-area scan is already running", severity="warning"
            )
            return
        self._analysis_running = True
        self._execute_charge_scan(screen)

    @work(
        thread=True,
        exclusive=True,
        group="charge-regions",
        exit_on_error=False,
    )
    def _execute_charge_scan(self, screen: ChargeScanScreen) -> None:
        try:
            analysis = charge_regions.analyse(
                screen.dataset,
                **screen.settings.analysis_arguments(),
                progress=lambda message: self.call_from_thread(
                    screen.set_progress, message
                ),
            )
            result = adapt_charge_scan_result(analysis, screen.settings)
        except Exception as error:
            self.call_from_thread(
                self._finish_charge_scan,
                screen,
                None,
                str(error),
                traceback.format_exc(),
                analysis_error_advice(error),
            )
        else:
            self.call_from_thread(
                self._finish_charge_scan,
                screen,
                result,
                None,
                None,
                None,
            )

    def _finish_charge_scan(
        self,
        screen: ChargeScanScreen,
        result: ChargeScanResult | None,
        error: str | None,
        traceback_text: str | None,
        advice: str | None,
    ) -> None:
        self._analysis_running = False
        if error is not None or result is None:
            self.notify("Charge-area scan failed", severity="error")
            self.push_screen(
                AnalysisErrorScreen(
                    screen.dataset,
                    error or "Unknown analysis failure",
                    traceback_text or "No traceback was available.",
                    advice
                    or "Click OK, choose another .d dataset, and try again.",
                ),
                lambda _: screen.reject_after_error(),
            )
            return
        svg_url: str | None = None
        try:
            svg_path = write_dominant_charge_svg(result, self.plot_directory)
        except OSError as svg_error:
            self.notify(f"Cannot create SVG: {svg_error}", severity="warning")
        else:
            svg_url = (
                f"{self.plot_base_url}/{svg_path.name}"
                if self.plot_base_url is not None
                else svg_path.resolve().as_uri()
            )
        screen.show_result(result, svg_url)
        self.notify(f"Charge-area fit ready for review: {screen.dataset.name}")

    @staticmethod
    def _line_from_result(result: ChargeScanResult) -> tuple[float, float]:
        line = result.line_data.get("line")
        if not isinstance(line, dict):
            raise RuntimeError("Fitted line parameters are unavailable")
        try:
            intercept = float(line["intercept"])
            slope = float(line["slope"])
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Fitted line parameters are invalid") from error
        if not np.isfinite(intercept) or not np.isfinite(slope):
            raise RuntimeError("Fitted line parameters are not finite")
        return intercept, slope

    def _accepted_line(self) -> tuple[float, float] | None:
        if self.accepted_fit is None:
            return None
        try:
            return self._line_from_result(self.accepted_fit)
        except RuntimeError:
            return None

    def _begin_tic_batch(self, fit: ChargeScanResult) -> None:
        if self.chosen_path is None:
            return
        try:
            intercept, slope = self._line_from_result(fit)
        except RuntimeError as error:
            self.push_screen(
                AnalysisErrorScreen(
                    self.chosen_path,
                    str(error),
                    traceback.format_exc(),
                    "Reject this fit and choose another HeLa dataset.",
                )
            )
            return
        self._tic_running = True
        paths = [self.chosen_path] + [
            path for path in self.selected_paths if path != self.chosen_path
        ]
        self.tic_states = {
            path: DatasetTicState(status="queued") for path in paths
        }
        self._refresh_selected_pane()
        self._execute_tic_batch(tuple(paths), fit.settings, intercept, slope)

    def _set_tic_running(self, path: Path) -> None:
        self.tic_states[path] = DatasetTicState(status="running")
        self._refresh_selected_pane()
        self.query_one("#status-bar", Static).update(
            f"Calculating below/above TIC: {path.name}"
        )

    def _set_tic_progress(self, path: Path, message: str) -> None:
        self.query_one("#status-bar", Static).update(
            f"TIC {path.name}: {message}"
        )

    def _set_tic_result(
        self,
        path: Path,
        result: charge_regions.LineTicResult | None,
        error: str | None,
    ) -> None:
        if result is None:
            self.tic_states[path] = DatasetTicState(
                status="error", error=error or "unknown error"
            )
        else:
            self.tic_states[path] = DatasetTicState(
                status="complete",
                tic_below_line=result.tic_below_line,
                tic_above_line=result.tic_above_line,
                result=result,
            )
        self._refresh_selected_pane()

    @work(
        thread=True,
        exclusive=True,
        group="line-tic",
        exit_on_error=False,
    )
    def _execute_tic_batch(
        self,
        paths: tuple[Path, ...],
        settings: AlgorithmSettings,
        intercept: float,
        slope: float,
    ) -> None:
        errors: list[tuple[Path, str, str]] = []
        for path in paths:
            self.call_from_thread(self._set_tic_running, path)
            try:
                result = charge_regions.analyse_line_tic(
                    path,
                    intercept=intercept,
                    slope=slope,
                    mz_min=settings.mz_min,
                    mz_max=settings.mz_max,
                    min_intensity=settings.min_intensity,
                    threads=settings.threads,
                    frame_stride=settings.frame_stride,
                    rt_min=settings.rt_min,
                    rt_max=settings.rt_max,
                    progress=lambda message, current=path: self.call_from_thread(
                        self._set_tic_progress, current, message
                    ),
                )
            except Exception as error:
                trace = traceback.format_exc()
                errors.append((path, str(error), trace))
                self.call_from_thread(
                    self._set_tic_result, path, None, str(error)
                )
            else:
                self.call_from_thread(
                    self._set_tic_result, path, result, None
                )
        self.call_from_thread(self._finish_tic_batch, errors)

    def _finish_tic_batch(
        self, errors: list[tuple[Path, str, str]]
    ) -> None:
        self._tic_running = False
        self._update_analysis_actions()
        self._publish_exports()
        completed = sum(
            state.status == "complete" for state in self.tic_states.values()
        )
        self.query_one("#status-bar", Static).update(
            f"TIC complete: {completed} succeeded, {len(errors)} failed"
        )
        if errors:
            summary = "; ".join(
                f"{path.name}: {message}" for path, message, _ in errors
            )
            traces = "\n\n".join(
                f"Dataset: {path}\n{trace}" for path, _, trace in errors
            )
            self.push_screen(
                AnalysisErrorScreen(
                    errors[0][0],
                    f"{len(errors)} selected dataset(s) failed: {summary}",
                    traces,
                    "Failed rows remain marked ERROR and were excluded. "
                    "Click OK, inspect those datasets, and retry them later.",
                    title="SELECTED-DATASET TIC FAILED",
                ),
                lambda _: self.query_one(
                    "#selected-pane", SelectedOptionList
                ).focus(),
            )
        else:
            self.notify("Below/above TIC calculations completed")

    def _update_selected_status(self, index: int | None) -> None:
        status = self.query_one("#status-bar", Static)
        if index is None or not self.selected_paths:
            status.update("0 selected .d folders")
            self._update_analysis_actions()
            return
        status.update(
            f"{index + 1}/{len(self.selected_paths)} selected .d folders"
        )
        self._update_analysis_actions()

    @staticmethod
    def _is_dataset(entry: FileEntry) -> bool:
        return (
            entry.is_dir
            and not entry.is_symlink
            and entry.name.casefold().endswith(".d")
        )

    def _dataset_metadata(self, path: Path) -> DatasetMetadata:
        """Return cached .d metadata, reading SQLite at most once per path."""
        metadata = self.dataset_metadata_cache.get(path)
        if metadata is None:
            metadata = _read_dataset_metadata(path)
            self.dataset_metadata_cache[path] = metadata
        return metadata

    def _current_table_widths(self) -> tuple[int, int]:
        """Fit Path and right-aligned Gradient columns to the current pane."""
        current = self.query_one("#current-pane", CurrentOptionList)
        names = [
            f"{entry.name}/" if entry.is_dir else entry.name
            for entry in self.entries
        ]
        gradient_values = [
            _gradient_cell_text(
                entry, self.dataset_metadata_cache.get(entry.path)
            )
            for entry in self.entries
        ]
        desired_gradient_width = _column_width(
            ["Gradient", *gradient_values], minimum=8
        )
        available_width = current.scrollable_content_region.width
        if available_width <= 0:
            available_width = current.size.width
        if available_width > 0:
            gradient_width = min(
                desired_gradient_width,
                max(1, available_width - 2 - 3 - 1 - 1),
            )
            name_width = max(
                1, available_width - 2 - 3 - gradient_width - 1
            )
        else:
            gradient_width = desired_gradient_width
            name_width = _column_width(
                ["Path", *names], minimum=12, maximum=44
            )
        return name_width, gradient_width

    def _open_directory(
        self, path: Path, *, highlight_name: str | None = None
    ) -> None:
        try:
            listing = self.navigator.change_directory(
                path, directories_only=self.folders_only
            )
        except NavigationError as error:
            self.notify(str(error), severity="error")
            return

        self.entries = tuple(
            entry
            for entry in listing.entries
            if _matches_name_filter(entry.name, self.name_filter)
        )
        name_width, gradient_width = self._current_table_widths()
        option_list = self.query_one("#current-pane", OptionList)
        option_list.set_options(
            [
                _entry_label(
                    entry,
                    marked=entry.path in self.selected_paths,
                    metadata=self.dataset_metadata_cache.get(entry.path),
                    name_width=name_width,
                    gradient_width=gradient_width,
                )
                for entry in self.entries
            ]
        )
        self._refresh_current_marks()

        highlighted = 0 if self.entries else None
        if highlight_name is not None:
            highlighted = next(
                (
                    index
                    for index, entry in enumerate(self.entries)
                    if entry.name == highlight_name
                ),
                highlighted,
            )
        option_list.highlighted = highlighted
        if highlighted is not None:
            option_list.scroll_to_highlight()

        mode = "folders only" if self.folders_only else "folders + files"
        filter_status = f" · filter: {self.name_filter}" if self.name_filter else ""
        self.query_one("#path-bar", Static).update(
            f"{listing.path}  [{mode}{filter_status}]"
        )
        self._update_parent_pane()
        self._update_selection(highlighted)

    def _update_parent_pane(self) -> None:
        content = self.query_one("#parent-pane", Static)
        if self.navigator.current == self.navigator.root:
            root_text = Text()
            root_text.append("configured root\n", style="bold cyan")
            root_text.append(str(self.navigator.root), style="dim")
            root_text.append("\n\nNavigation is confined to this tree.", style="dim")
            root_text.append(
                "\nTo navigate the folders: ↑/↓ to move, → (or Enter, "
                "or double-click) to open one, ← to go back. .d datasets are "
                "rarely at this level - expect to do this a few times before you see any.",
                style="dim",
            )
            content.update(root_text)
            return

        try:
            listing = self.navigator.scan(
                self.navigator.current.parent,
                limit=500,
                directories_only=self.folders_only,
            )
        except NavigationError as error:
            content.update(Text(str(error), style="red"))
            return
        content.update(
            _listing_text(
                listing.entries,
                selected_name=self.navigator.current.name,
                truncated=listing.truncated,
            )
        )

    def _update_selection(self, index: int | None) -> None:
        preview = self.query_one("#preview-pane", Static)
        status = self.query_one("#status-bar", Static)

        if index is None or not 0 <= index < len(self.entries):
            preview.update(Text("empty directory", style="dim italic"))
            status.update(f"{len(self.entries)} entries · read-only")
            return

        entry = self.entries[index]
        if (
            entry.is_dir
            and self._is_dataset(entry)
            and _dataset_has_analysis_pair(entry.path)
        ):
            metadata = self._dataset_metadata(entry.path)
            preview.update(
                _dataset_metadata_text(entry.path, metadata)
            )
            self._refresh_current_marks()
        elif entry.is_dir:
            try:
                listing = self.navigator.scan(
                    entry.path,
                    limit=500,
                    directories_only=(
                        self.folders_only and not self._is_dataset(entry)
                    ),
                )
            except NavigationError as error:
                preview.update(Text(str(error), style="red"))
            else:
                if listing.entries:
                    preview.update(
                        _listing_text(listing.entries, truncated=listing.truncated)
                    )
                else:
                    preview.update(Text("empty directory", style="dim italic"))
        else:
            preview.update(self._metadata_text(entry))

        kind = "directory" if entry.is_dir else "symlink" if entry.is_symlink else "file"
        status.update(
            f"{index + 1}/{len(self.entries)} · {kind} · "
            f"{format_size(entry.size)} · read-only"
        )

    @staticmethod
    def _metadata_text(entry: FileEntry) -> Text:
        metadata = Text()
        metadata.append(entry.name, style="bold #f0f6fc")
        metadata.append("\n\n")
        metadata.append("type      ", style="dim")
        metadata.append("symbolic link" if entry.is_symlink else "file")
        metadata.append("\n")
        metadata.append("size      ", style="dim")
        metadata.append(format_size(entry.size))
        metadata.append("\n")
        metadata.append("modified  ", style="dim")
        if entry.modified is None:
            metadata.append("unknown")
        else:
            metadata.append(datetime.fromtimestamp(entry.modified).isoformat(sep=" ", timespec="seconds"))
        metadata.append("\n")
        metadata.append("mode      ", style="dim")
        metadata.append(stat.filemode(entry.mode) if entry.mode is not None else "unknown")
        if entry.is_symlink:
            metadata.append("\n")
            metadata.append("target    ", style="dim")
            try:
                metadata.append(os.readlink(entry.path))
            except OSError:
                metadata.append("unavailable", style="red")
        metadata.append("\n\nFile content previews are disabled.", style="dim italic")
        return metadata

    def _selected_entry(self) -> FileEntry | None:
        highlighted = self.query_one("#current-pane", OptionList).highlighted
        if highlighted is None or not 0 <= highlighted < len(self.entries):
            return None
        return self.entries[highlighted]


# Keep one canonical module when launched with python -m, as the controller
# imports the shell's shared widgets and dataclasses.
if __name__ == "__main__":
    import sys
    sys.modules["tickytickertextual.app"] = sys.modules[__name__]

from .workflow import WorkflowMixin


class FileViewerApp(WorkflowMixin, FileViewerShell):
    """Navigation shell with multi-HeLa analysis and browser delivery."""


class SessionBusyApp(App[None]):
    """Shown instead of the real UI when every session slot is already claimed.

    textual-serve only starts forwarding a subprocess's stdout to the browser
    once that process completes a Textual-app startup handshake; text written
    to stderr (e.g. a bare SystemExit) before that point is swallowed into the
    bridge's own log and never reaches the connecting browser. Running this
    tiny app instead means the rejection is always visible, whether the
    session was opened via the browser bridge or the `tickytickertextual` CLI.
    """

    CSS = """
    Screen {
        background: #0d1117;
        color: #c9d1d9;
        align: center middle;
    }

    #busy-message {
        width: auto;
        padding: 2 4;
        border: round #f85149;
        text-align: center;
    }
    """

    BINDINGS = [Binding("q", "quit", "Quit"), Binding("ctrl+c", "quit", "Quit")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        yield Static(self._message, id="busy-message")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--production", action="store_true", help="Suppress toast notifications")
    parser.add_argument("--bridge-url", help=argparse.SUPPRESS)
    parser.add_argument("--bridge-token", help=argparse.SUPPRESS)
    parser.add_argument("working_directory", nargs="?", type=Path, help="filesystem root to expose (default: current directory)")
    parser.add_argument(
        "--settings",
        type=Path,
        default=Path(__file__).with_name("defaults.toml"),
        help="read-only TOML defaults loaded for each session",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=Path("/tmp/tickyticker/tickytickertextual.lock"),
        help=f"Linux advisory lock capping concurrent UI instances at {DEFAULT_MAX_INSTANCES}",
    )
    parser.add_argument(
        "--plot-directory",
        type=Path,
        default=Path("/tmp/tickyticker/plots"),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--plot-base-url",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--export-directory",
        type=Path,
        default=Path("/tmp/tickyticker/exports"),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--show-hidden",
        action="store_true",
        help="show dotfiles and dot-directories initially",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    working_directory = args.working_directory or Path.cwd()

    # Claim a session slot before doing anything expensive. If every slot is
    # taken, show that via a real (tiny) Textual app rather than SystemExit -
    # see SessionBusyApp - and skip the costly setup below entirely.
    lock = BoundedInstanceLock(args.lock_file, DEFAULT_MAX_INSTANCES)
    try:
        lock.acquire()
    except InstanceAlreadyRunning as error:
        SessionBusyApp(str(error)).run()
        return

    try:
        # Start the resource tracker now, while stderr is still a real fd. Textual's
        # App.run() redirects sys.stderr to a capture object whose fileno() returns
        # -1; if numba's parallel njit functions (used by charge_regions.analyse)
        # lazily start the tracker later via a multiprocessing lock, that -1 fd
        # reaches _posixsubprocess.fork_exec and raises
        # "ValueError: bad value(s) in fds_to_keep".
        multiprocessing.resource_tracker.ensure_running()
        # Same principle, different hazard: analyse()/analyse_line_tic() split work
        # across worker processes (frame decompression dominates their runtime and
        # is single-core CPU-bound). Spawning those workers concurrently with this
        # app's asyncio event loop (once App.run() starts it) is racy - observed
        # both BrokenProcessPool and a spurious multiprocessing "bootstrapping
        # phase" RuntimeError, neither reproducible without that concurrent event
        # loop. Pre-spawning all of them now, before the loop exists, means later
        # calls only ever submit work to already-alive workers, which is safe.
        charge_regions.prewarm_worker_pool()
        app = FileViewerApp(
            working_directory,
            show_hidden=args.show_hidden,
            settings_path=args.settings,
            plot_directory=args.plot_directory,
            plot_base_url=args.plot_base_url,
            export_directory=args.export_directory,
            production=args.production,
            bridge_url=args.bridge_url,
            bridge_token=args.bridge_token,
            instance_lock=lock,
        )
        app.run()
    except (
        NavigationError,
        ConfigurationError,
        OSError,
    ) as error:
        raise SystemExit(str(error)) from error
    finally:
        lock.release()


if __name__ == "__main__":
    main()
