"""A browser UI that looks and behaves like the terminal app, but isn't one.

Nothing here renders into a terminal grid, so plots are ordinary images
rather than block characters or sixel escapes. The analysis itself is
untouched: every number comes from tickyticker.charge_regions, the same
library the Textual app calls.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import time
import sqlite3
import threading
import tomllib
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook
from openpyxl.chart import Reference, ScatterChart, Series
from openpyxl.drawing.image import Image as SheetImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from PIL import Image, ImageDraw, ImageFont
from tickyticker import charge_regions

HERE = Path(__file__).resolve().parent
CHARGE_COLORS = {1: (88, 166, 255), 2: (255, 184, 108), 3: (126, 231, 135)}
SERIES_COLORS = ["#58a6ff", "#ffb86c", "#7ee787", "#ff7b72", "#d2a8ff",
                 "#79c0ff", "#ffa657", "#56d364", "#f85149", "#bc8cff"]

app = FastAPI()
ROOT = Path("/mnt/ms/RAW")
SAVE_ROOT = Path("/mnt/ms")
SESSION = {"idle_timeout_minutes": 30, "idle_warning_minutes": 5, "max_sessions": 3}
UI_LABEL = ""
SESSIONS: dict[str, float] = {}          # session id -> last time it checked in
SESSIONS_LOCK = threading.Lock()
JOBS: dict[str, "Job"] = {}


# --------------------------------------------------------------------- metadata


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _size_text(size: int | None) -> str:
    if size is None:
        return "NA"
    value = float(size)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return "NA"


def _gradient_text(seconds: float | None) -> str:
    if seconds is None:
        return "NA"
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes}m{remainder:02d}s"


_metadata_cache: dict[str, dict] = {}


def dataset_metadata(path: Path) -> dict:
    key = str(path)
    if key in _metadata_cache:
        return _metadata_cache[key]

    description = volume = unit = None
    sample_info = path / "SampleInfo.xml"
    if sample_info.is_file():
        try:
            root = ET.parse(sample_info).getroot()
            sample = next(
                (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "Sample"), None
            )
            if sample is not None:
                description = (sample.get("Description") or "").strip() or None
                raw = sample.get("Volume")
                if raw is not None:
                    try:
                        if np.isfinite(float(raw)) and float(raw) >= 0:
                            volume = raw
                    except ValueError:
                        pass
            unit = next(
                (e.get("Value") for e in root.iter() if e.get("Name") == "AutoSamplerVolumeUnit"),
                None,
            )
        except (OSError, ET.ParseError):
            pass

    gradient = mz_lower = mz_upper = None
    database = path / "analysis.tdf"
    if database.is_file():
        try:
            uri = f"{database.resolve(strict=True).as_uri()}?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=1.0) as connection:
                row = connection.execute(
                    'SELECT MAX("Time") - MIN("Time") FROM "Frames"'
                ).fetchone()
                span = float(row[0]) if row and row[0] is not None else None
                if span is not None and np.isfinite(span) and span >= 0:
                    gradient = span
                try:
                    limits = dict(
                        connection.execute(
                            'SELECT "Key", "Value" FROM "GlobalMetadata" WHERE "Key" IN (?, ?)',
                            ("MzAcqRangeLower", "MzAcqRangeUpper"),
                        ).fetchall()
                    )
                    mz_lower = float(limits["MzAcqRangeLower"])
                    mz_upper = float(limits["MzAcqRangeUpper"])
                except (sqlite3.Error, KeyError, TypeError, ValueError):
                    mz_lower = mz_upper = None
        except (OSError, sqlite3.Error, TypeError, ValueError):
            pass

    meta = {
        "path": str(path),
        "name": path.name,
        "description": description,
        "gradient": _gradient_text(gradient),
        "volume": f"{volume} {unit or ''}".strip() if volume else "NA",
        "tdf_size": _size_text(_file_size(database)),
        "bin_size": _size_text(_file_size(path / "analysis.tdf_bin")),
        "mz_range": (
            f"{mz_lower:.0f} – {mz_upper:.0f}"
            if mz_lower is not None and mz_upper is not None and np.isfinite(mz_lower)
            else "NA"
        ),
        "hela": "hela" in (description or "").lower(),
        "usable": gradient is not None and volume is not None,
    }
    _metadata_cache[key] = meta
    return meta


def save_path(raw: str) -> Path:
    """Somewhere under the save root the server may actually write."""
    resolved = Path(raw).resolve()
    if resolved != SAVE_ROOT and SAVE_ROOT not in resolved.parents:
        raise HTTPException(400, f"outside {SAVE_ROOT}")
    return resolved


def safe_path(raw: str | None) -> Path:
    path = Path(raw) if raw else ROOT
    resolved = path.resolve()
    if resolved != ROOT and ROOT not in resolved.parents:
        raise HTTPException(400, "outside the configured root")
    return resolved


# ------------------------------------------------------------------------ jobs


@dataclass
class Job:
    kind: str
    message: str = "starting…"
    done: bool = False
    error: str | None = None
    fit: object = None
    tics: dict = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    settings: dict = field(default_factory=dict)
    progress: float = 0.0
    saved: list[str] = field(default_factory=list)


_FRAMES_DONE = re.compile(r"Processed (\d+)/(\d+) MS1 frames")


def frame_fraction(text: str) -> float | None:
    """charge_regions reports "Processed n/m MS1 frames" as it works through a
    dataset; that is what lets the bar move within one dataset, not just
    between them."""
    match = _FRAMES_DONE.search(text)
    if match is None:
        return None
    done, total = int(match.group(1)), int(match.group(2))
    return done / total if total else None


def run_fit_job(job: Job, dataset: Path, settings: dict) -> None:
    def on_progress(text: str) -> None:
        job.message = text
        fraction = frame_fraction(text)
        if fraction is not None:
            job.progress = fraction

    try:
        job.fit = charge_regions.analyse(
            dataset,
            mz_min=settings["mz_min"], mz_max=settings["mz_max"],
            min_intensity=settings["min_intensity"], frame_stride=settings["frame_stride"],
            rt_min=settings["rt_min"], rt_max=settings["rt_max"],
            progress=on_progress,
        )
        job.progress = 1.0
        job.message = f"fitted in {job.fit.runtime_seconds:.1f}s"
    except Exception as error:
        job.error = f"{type(error).__name__}: {error}"
    finally:
        job.done = True


def run_tic_job(
    job: Job,
    datasets: list[Path],
    line: dict,
    settings: dict,
    fit_job: Job | None = None,
    directory: Path | None = None,
) -> None:
    try:
        for index, dataset in enumerate(datasets):
            share = 1 / len(datasets)
            job.progress = index * share
            job.message = f"{dataset.name} ({index + 1}/{len(datasets)})"

            def on_progress(text: str, index: int = index, dataset: Path = dataset) -> None:
                fraction = frame_fraction(text)
                if fraction is not None:
                    job.progress = index * share + fraction * share
                job.message = f"{dataset.name} ({index + 1}/{len(datasets)}) · {text}"

            try:
                job.tics[str(dataset)] = charge_regions.analyse_line_tic(
                    dataset,
                    intercept=line["intercept"], slope=line["slope"],
                    mz_min=settings["mz_min"], mz_max=settings["mz_max"],
                    min_intensity=settings["min_intensity"],
                    frame_stride=settings["frame_stride"],
                    rt_min=settings["rt_min"], rt_max=settings["rt_max"],
                    progress=on_progress,
                )
            except Exception as error:
                job.tics[str(dataset)] = f"{type(error).__name__}: {error}"
        job.progress = 1.0
        if directory is not None:
            try:
                job.saved = write_outputs(job, fit_job, directory)
                job.message = f"saved to {Path(job.saved[0]).parent}"
            except OSError as error:
                job.message = f"could not save: {error}"
            else:
                job.done = True
                return
        job.message = "done"
    except Exception as error:
        job.error = f"{type(error).__name__}: {error}"
    finally:
        job.done = True


# --------------------------------------------------------------------- figures


def charge_map_png(result: charge_regions.ChargeRegionResult, scale: int = 6) -> bytes:
    """Dominant charge per m/z x mobility cell, as a real raster image."""
    intensities = result.intensities
    dominant = np.argmax(intensities, axis=0)
    total = intensities.sum(axis=0)
    weight = np.zeros_like(total)
    positive = total > 0
    if positive.any():
        logged = np.log10(total[positive])
        low, high = logged.min(), logged.max()
        weight[positive] = (logged - low) / (high - low) if high > low else 1.0

    rgb = np.zeros((*dominant.shape, 3), dtype=np.uint8)
    for index, charge in enumerate(result.charges[:3]):
        colour = CHARGE_COLORS.get(int(charge), (200, 200, 200))
        mask = (dominant == index) & positive
        for channel in range(3):
            rgb[..., channel][mask] = (colour[channel] * weight[mask]).astype(np.uint8)

    # Draw the fitted separator straight into the pixel grid.
    line = result.line_data.get("line", {}) if isinstance(result.line_data, dict) else {}
    intercept, slope = line.get("intercept"), line.get("slope")
    if intercept is not None and slope is not None:
        mz_centers = (result.mz_edges[:-1] + result.mz_edges[1:]) / 2
        mobility = intercept + slope * mz_centers
        edges = result.mobility_edges
        rows = np.searchsorted(edges, mobility) - 1
        for column, row in enumerate(rows):
            if 0 <= row < rgb.shape[0]:
                rgb[row, column] = (255, 255, 255)

    image = Image.fromarray(np.flipud(rgb), mode="RGB")
    image = image.resize((image.width * scale, image.height * scale), Image.NEAREST)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def charge_map_rows(result: charge_regions.ChargeRegionResult) -> tuple[list[str], list[list]]:
    """Everything the separator picture is drawn from: one row per
    m/z x mobility cell, so it can be re-plotted without this app."""
    charges = [int(c) for c in result.charges]
    mz = (np.asarray(result.mz_edges[:-1]) + np.asarray(result.mz_edges[1:])) / 2
    mobility = (np.asarray(result.mobility_edges[:-1])
                + np.asarray(result.mobility_edges[1:])) / 2
    intensities = np.asarray(result.intensities, dtype=float)
    dominant = np.argmax(intensities, axis=0)
    total = intensities.sum(axis=0)

    line = result.line_data.get("line", {}) if isinstance(result.line_data, dict) else {}
    intercept, slope = line.get("intercept"), line.get("slope")

    header = (["mz", "mobility"]
              + [f"intensity_{c}plus" for c in charges]
              + ["dominant_charge", "total_intensity", "separator_mobility"])
    rows = []
    for row_index, mobility_value in enumerate(mobility):
        for column, mz_value in enumerate(mz):
            cell_total = float(total[row_index, column])
            rows.append([
                round(float(mz_value), 4), round(float(mobility_value), 6),
                *[int(intensities[c, row_index, column]) for c in range(len(charges))],
                charges[dominant[row_index, column]] if cell_total > 0 else None,
                int(cell_total),
                None if intercept is None or slope is None
                else round(intercept + slope * float(mz_value), 6),
            ])
    return header, rows


def chromatogram_svg(tic: charge_regions.LineTicResult, width: int = 760, height: int = 150) -> str:
    """A below/above-line chromatogram as plain SVG - no JS, no plotting library."""
    minutes = np.asarray(tic.retention_times_seconds, dtype=float) / 60.0
    below = np.asarray(tic.tic_below_line_per_frame, dtype=float)
    above = np.asarray(tic.tic_above_line_per_frame, dtype=float)
    raw = np.asarray(tic.raw_tic_per_frame, dtype=float)
    if minutes.size == 0:
        return '<svg xmlns="http://www.w3.org/2000/svg"></svg>'

    pad_left, pad_bottom, pad_top, pad_right = 52, 18, 8, 8
    plot_width = width - pad_left - pad_right
    plot_height = height - pad_top - pad_bottom
    x_max = float(minutes.max()) or 1.0
    y_max = float(max(raw.max(initial=0.0), below.max(initial=0.0), above.max(initial=0.0))) or 1.0

    def to_points(values: np.ndarray) -> str:
        xs = pad_left + minutes / x_max * plot_width
        ys = pad_top + plot_height - values / y_max * plot_height
        return " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))

    ticks = []
    for fraction in (0, 0.5, 1.0):
        x = pad_left + fraction * plot_width
        y = pad_top + plot_height - fraction * plot_height
        ticks.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" '
            f'stroke="#21262d" stroke-width="1"/>'
            f'<text x="{pad_left - 5}" y="{y + 3:.1f}" fill="#6e7681" font-size="9" '
            f'text-anchor="end" font-family="monospace">{y_max * fraction:.1e}</text>'
            f'<text x="{x:.1f}" y="{height - 5}" fill="#6e7681" font-size="9" '
            f'text-anchor="middle" font-family="monospace">{x_max * fraction:.1f}</text>'
        )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" preserveAspectRatio="xMidYMid meet">'
        f'{"".join(ticks)}'
        f'<polyline fill="none" stroke="#8b949e" stroke-width="1" points="{to_points(raw)}"/>'
        f'<polyline fill="none" stroke="#58a6ff" stroke-width="1" points="{to_points(below)}"/>'
        f'<polyline fill="none" stroke="#ffb86c" stroke-width="1" points="{to_points(above)}"/>'
        f'<text x="{width - pad_right}" y="{pad_top + 8}" fill="#8b949e" font-size="9" '
        f'text-anchor="end" font-family="monospace">raw TIC</text>'
        f'<text x="{width - pad_right}" y="{pad_top + 19}" fill="#58a6ff" font-size="9" '
        f'text-anchor="end" font-family="monospace">below line (QQ)</text>'
        f'<text x="{width - pad_right}" y="{pad_top + 30}" fill="#ffb86c" font-size="9" '
        f'text-anchor="end" font-family="monospace">above line (Q)</text>'
        f"</svg>"
    )


def combined_chromatogram_svg(
    series: list[tuple[str, charge_regions.LineTicResult]],
    width: int = 1100,
    height: int = 320,
) -> str:
    """Every dataset on one set of axes, sharing a y scale so the traces are
    directly comparable. Below-line solid, above-line dashed, colour per run."""
    if not series:
        return '<svg xmlns="http://www.w3.org/2000/svg"></svg>'

    pad_left, pad_bottom, pad_top, pad_right = 62, 20, 8, 8
    plot_width = width - pad_left - pad_right
    plot_height = height - pad_top - pad_bottom
    x_max = max(
        float(np.asarray(t.retention_times_seconds, dtype=float).max(initial=0.0)) / 60.0
        for _, t in series
    ) or 1.0
    y_max = max(
        max(
            float(np.asarray(t.raw_tic_per_frame, dtype=float).max(initial=0.0)),
            float(np.asarray(t.tic_below_line_per_frame, dtype=float).max(initial=0.0)),
            float(np.asarray(t.tic_above_line_per_frame, dtype=float).max(initial=0.0)),
        )
        for _, t in series
    ) or 1.0

    parts = []
    for fraction in (0, 0.25, 0.5, 0.75, 1.0):
        y = pad_top + plot_height - fraction * plot_height
        x = pad_left + fraction * plot_width
        parts.append(
            f'<line x1="{pad_left}" y1="{y:.1f}" x2="{width - pad_right}" y2="{y:.1f}" '
            f'stroke="#21262d" stroke-width="1"/>'
            f'<text x="{pad_left - 5}" y="{y + 3:.1f}" fill="#6e7681" font-size="9" '
            f'text-anchor="end" font-family="monospace">{y_max * fraction:.1e}</text>'
            f'<text x="{x:.1f}" y="{height - 5}" fill="#6e7681" font-size="9" '
            f'text-anchor="middle" font-family="monospace">{x_max * fraction:.1f}</text>'
        )

    for index, (name, tic) in enumerate(series):
        colour = SERIES_COLORS[index % len(SERIES_COLORS)]
        minutes = np.asarray(tic.retention_times_seconds, dtype=float) / 60.0
        xs = pad_left + minutes / x_max * plot_width
        for values, dash in (
            (np.asarray(tic.raw_tic_per_frame, dtype=float), ' stroke-dasharray="1 3"'),
            (np.asarray(tic.tic_below_line_per_frame, dtype=float), ""),
            (np.asarray(tic.tic_above_line_per_frame, dtype=float), ' stroke-dasharray="4 2"'),
        ):
            ys = pad_top + plot_height - values / y_max * plot_height
            points = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
            parts.append(
                f'<polyline fill="none" stroke="{colour}" stroke-width="1"{dash} points="{points}"/>'
            )
        parts.append(
            f'<text x="{width - pad_right}" y="{pad_top + 10 + index * 12}" fill="{colour}" '
            f'font-size="9" text-anchor="end" font-family="monospace">{name}</text>'
        )

    parts.append(
        f'<text x="{pad_left}" y="{pad_top + 10}" fill="#6e7681" font-size="9" '
        f'font-family="monospace">solid = below line (QQ) · dashed = above line (Q)</text>'
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" preserveAspectRatio="xMidYMid meet">{"".join(parts)}</svg>'
    )


# Shipped with the project rather than assumed present, so the raster plots
# look the same on a machine without the system font packages.
_FONT_PATHS = (
    HERE / "fonts" / "DejaVuSansMono.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
)


def _font(size: int):
    for path in _FONT_PATHS:
        try:
            return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    return ImageFont.load_default()


def _dashed(draw: "ImageDraw.ImageDraw", points: list[tuple[float, float]],
            colour: str, width: int, pattern: tuple[int, int] | None) -> None:
    """Pillow draws solid lines only, and the combined plot needs the three
    roles told apart when colour already means which dataset."""
    if pattern is None:
        draw.line(points, fill=colour, width=width)
        return
    on, off = pattern
    carried, drawing = 0.0, True
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        length = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        if length == 0:
            continue
        position = 0.0
        while position < length:
            span = (on if drawing else off) - carried
            step = min(span, length - position)
            if drawing:
                start = (x1 + (x2 - x1) * position / length, y1 + (y2 - y1) * position / length)
                end_at = position + step
                end = (x1 + (x2 - x1) * end_at / length, y1 + (y2 - y1) * end_at / length)
                draw.line([start, end], fill=colour, width=width)
            position += step
            carried += step
            if carried >= (on if drawing else off):
                drawing, carried = not drawing, 0.0


def _plot_png(
    series: list[tuple],
    x_max: float,
    y_max: float,
    width: int,
    height: int,
    scale: int = 2,
    caption: str = "retention time (min)",
) -> bytes:
    """Draw the same chart the SVG shows, straight into pixels.

    Nothing here can render SVG (and ImageMagick quietly drops polylines), so
    the raster copies are drawn from the numbers rather than converted.
    """
    w, h = width * scale, height * scale
    pad_left, pad_bottom, pad_top, pad_right = 62 * scale, 30 * scale, 10 * scale, 10 * scale
    plot_w, plot_h = w - pad_left - pad_right, h - pad_top - pad_bottom
    image = Image.new("RGB", (w, h), "#0d1117")
    draw = ImageDraw.Draw(image)
    font = _font(9 * scale)

    for fraction in (0, 0.25, 0.5, 0.75, 1.0):
        y = pad_top + plot_h - fraction * plot_h
        x = pad_left + fraction * plot_w
        draw.line([(pad_left, y), (w - pad_right, y)], fill="#21262d")
        draw.text((pad_left - 5 * scale, y), f"{y_max * fraction:.1e}",
                  fill="#6e7681", font=font, anchor="rm")
        anchor = "lt" if fraction == 0 else "rt" if fraction == 1 else "mt"
        draw.text((x, h - 20 * scale), f"{x_max * fraction:.1f}",
                  fill="#6e7681", font=font, anchor=anchor)

    for index, entry in enumerate(series):
        label, minutes, values, colour = entry[:4]
        pattern = entry[4] if len(entry) > 4 else None
        xs = pad_left + minutes / (x_max or 1.0) * plot_w
        ys = pad_top + plot_h - values / (y_max or 1.0) * plot_h
        _dashed(draw, list(zip(xs.tolist(), ys.tolist())), colour, scale,
                None if pattern is None else (pattern[0] * scale, pattern[1] * scale))
        draw.text((w - pad_right, pad_top + index * 12 * scale), label,
                  fill=colour, font=font, anchor="rt")

    draw.text((pad_left, h - 2 * scale), caption, fill="#6e7681", font=font, anchor="lb")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def chromatogram_png(tic: charge_regions.LineTicResult) -> bytes:
    minutes = np.asarray(tic.retention_times_seconds, dtype=float) / 60.0
    below = np.asarray(tic.tic_below_line_per_frame, dtype=float)
    above = np.asarray(tic.tic_above_line_per_frame, dtype=float)
    raw = np.asarray(tic.raw_tic_per_frame, dtype=float)
    return _plot_png(
        [("raw TIC", minutes, raw, "#8b949e"),
         ("below line (QQ)", minutes, below, "#58a6ff"),
         ("above line (Q)", minutes, above, "#ffb86c")],
        float(minutes.max(initial=0.0)),
        float(max(raw.max(initial=0.0), below.max(initial=0.0), above.max(initial=0.0))),
        760, 170,
    )


def combined_chromatogram_png(
    series: list[tuple[str, charge_regions.LineTicResult]],
) -> bytes:
    drawn, x_max, y_max = [], 0.0, 0.0
    for index, (name, tic) in enumerate(series):
        colour = SERIES_COLORS[index % len(SERIES_COLORS)]
        minutes = np.asarray(tic.retention_times_seconds, dtype=float) / 60.0
        below = np.asarray(tic.tic_below_line_per_frame, dtype=float)
        above = np.asarray(tic.tic_above_line_per_frame, dtype=float)
        raw = np.asarray(tic.raw_tic_per_frame, dtype=float)
        x_max = max(x_max, float(minutes.max(initial=0.0)))
        y_max = max(y_max, float(raw.max(initial=0.0)),
                    float(below.max(initial=0.0)), float(above.max(initial=0.0)))
        drawn.append((name, minutes, raw, colour, (1, 3)))      # dotted: raw
        drawn.append(("", minutes, below, colour, None))        # solid: below
        drawn.append(("", minutes, above, colour, (4, 2)))      # dashed: above
    return _plot_png(
        drawn, x_max, y_max, 1100, 340,
        caption="retention time (min) · dotted = raw TIC · solid = below line (QQ) · "
                "dashed = above line (Q)",
    )


def write_outputs(job: Job, fit_job: Job | None, directory: Path) -> list[str]:
    """Put the same files the browser can download next to the user's data."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = directory / f"tickyticker-{stamp}"
    target.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    def put(name: str, payload: str | bytes) -> None:
        path = target / name
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        else:
            path.write_text(payload, encoding="utf-8")
        written.append(str(path))

    # One file. It carries the table, the separator and its grid, the
    # chromatograms as charts, and every frame they are drawn from, so a
    # folder of pictures and text copies beside it would only repeat itself.
    put("analysis.xlsx", table_xlsx(job))

    return written


def asset_version() -> str:
    """Changes whenever a static file does, so a browser cannot keep serving
    yesterday's UI from cache."""
    newest = max(
        (path.stat().st_mtime for path in (HERE / "static").iterdir() if path.is_file()),
        default=0.0,
    )
    return str(int(newest))


@app.get("/", response_class=HTMLResponse)
def index() -> Response:
    html = (HERE / "static" / "index.html").read_text(encoding="utf-8")
    version = asset_version()
    html = html.replace("/static/app.css", f"/static/app.css?v={version}")
    html = html.replace("/static/app.js", f"/static/app.js?v={version}")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# A live page checks in every 20 seconds, so three missed check-ins means the
# tab is gone - closed, reloaded, crashed or asleep. Tying this to the idle
# timeout instead would hold a slot for an hour after a browser died.
SESSION_GRACE_SECONDS = 90


def _prune_sessions() -> None:
    """Forget sessions that stopped checking in. Done under the same lock that
    hands them out, so the count and the cap cannot disagree."""
    cutoff = time.monotonic() - SESSION_GRACE_SECONDS
    for key in [k for k, seen in SESSIONS.items() if seen < cutoff]:
        SESSIONS.pop(key, None)


@app.post("/api/session/start")
def api_session_start() -> dict:
    with SESSIONS_LOCK:
        _prune_sessions()
        limit = int(SESSION["max_sessions"])
        if len(SESSIONS) >= limit:
            raise HTTPException(
                503,
                f"All {limit} sessions are in use right now. "
                "Please try again once someone finishes.",
            )
        session_id = uuid.uuid4().hex
        SESSIONS[session_id] = time.monotonic()
        return {"session": session_id, "active": len(SESSIONS), "max": limit}


@app.post("/api/session/ping")
def api_session_ping(payload: dict) -> dict:
    """Keeps a session alive and reports how many are open."""
    with SESSIONS_LOCK:
        _prune_sessions()
        session_id = payload.get("session")
        alive = session_id in SESSIONS
        if alive:
            SESSIONS[session_id] = time.monotonic()
        return {"alive": alive, "active": len(SESSIONS), "max": int(SESSION["max_sessions"])}


@app.get("/manual", response_class=HTMLResponse)
def manual() -> Response:
    """The user manual, opened in its own tab from the app."""
    path = HERE / "static" / "manual.html"
    if not path.is_file():
        raise HTTPException(404, "manual not installed")
    return HTMLResponse(path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/api/root")
def api_root() -> dict:
    return {
        "root": str(ROOT),
        "results_root": str(SAVE_ROOT),
        "idle_timeout_minutes": SESSION["idle_timeout_minutes"],
        "idle_warning_minutes": SESSION["idle_warning_minutes"],
        "max_sessions": int(SESSION["max_sessions"]),
        "label": UI_LABEL,
    }


@app.get("/api/ls")
def api_ls(path: str | None = None) -> dict:
    """Names only. Reading SampleInfo.xml and opening analysis.tdf costs ~9 ms
    per dataset, which is half a second for a folder of 45 - so metadata is
    fetched on demand through /api/meta instead, as the cursor reaches it."""
    target = safe_path(path)
    folders, datasets = [], []
    try:
        for entry in sorted(target.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            entry_info = {"path": str(entry), "name": entry.name}
            if entry.suffix == ".d":
                cached = _metadata_cache.get(str(entry))
                datasets.append(cached if cached is not None else entry_info)
            else:
                folders.append(entry_info)
    except OSError as error:
        raise HTTPException(400, str(error))
    return {
        "path": str(target),
        "parent": None if target == ROOT else str(target.parent),
        "folders": folders,
        "datasets": datasets,
    }


@app.post("/api/meta")
def api_meta(payload: dict) -> dict:
    """Metadata for the handful of datasets the UI actually needs right now."""
    return {
        "datasets": [dataset_metadata(safe_path(raw)) for raw in payload.get("paths", [])[:64]]
    }


@app.get("/api/dirs")
def api_dirs(path: str | None = None) -> dict:
    """Directories under the save root, for choosing where results land."""
    target = save_path(path) if path else SAVE_ROOT
    directories = []
    try:
        for entry in sorted(target.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                directories.append({"path": str(entry), "name": entry.name})
    except OSError as error:
        raise HTTPException(400, str(error))
    files = []
    try:
        files = sorted(e.name for e in target.iterdir() if e.is_file())[:40]
    except OSError:
        pass
    return {
        "path": str(target),
        "root": str(SAVE_ROOT),
        "parent": None if target == SAVE_ROOT else str(target.parent),
        "dirs": directories,
        "files": files,
        "writable": os.access(target, os.W_OK),
    }


@app.post("/api/mkdir")
def api_mkdir(payload: dict) -> dict:
    """Make a results folder from inside the app, under the results root."""
    parent = save_path(payload["parent"])
    name = (payload.get("name") or "").strip()
    if not name or "/" in name or name in {".", ".."}:
        raise HTTPException(400, "give the folder a plain name")
    target = parent / name
    try:
        target.mkdir(parents=False, exist_ok=False)
    except FileExistsError:
        raise HTTPException(400, f"{name} already exists")
    except OSError as error:
        raise HTTPException(400, str(error))
    return {"path": str(target)}


@app.post("/api/session/end")
def api_session_end(payload: dict) -> dict:
    """Let an expired session drop whatever it was holding on the server."""
    for job_id in payload.get("jobs", []):
        JOBS.pop(job_id, None)
    with SESSIONS_LOCK:
        SESSIONS.pop(payload.get("session"), None)
        return {"ok": True, "active": len(SESSIONS)}


@app.post("/api/fit")
def api_fit(payload: dict) -> dict:
    dataset = safe_path(payload["dataset"])
    settings = payload["settings"]
    job = Job(kind="fit", settings=settings)
    job_id = uuid.uuid4().hex
    JOBS[job_id] = job
    threading.Thread(target=run_fit_job, args=(job, dataset, settings), daemon=True).start()
    return {"job": job_id}


@app.post("/api/tic")
def api_tic(payload: dict) -> dict:
    fit_job = JOBS.get(payload["fit_job"])
    if fit_job is None or fit_job.fit is None:
        raise HTTPException(404, "no such fit")
    datasets = [safe_path(p) for p in payload["datasets"]]
    line = fit_job.fit.line_data["line"]
    directory = save_path(payload["save_dir"]) if payload.get("save_dir") else None
    job = Job(kind="tic", settings=fit_job.settings)
    job.fit = fit_job.fit          # the workbook embeds the separator picture
    job.order = [str(p) for p in datasets]
    job_id = uuid.uuid4().hex
    JOBS[job_id] = job
    threading.Thread(
        target=run_tic_job,
        args=(job, datasets, line, fit_job.settings, fit_job, directory),
        daemon=True,
    ).start()
    return {"job": job_id}


@app.get("/api/job/{job_id}")
def api_job(job_id: str) -> dict:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    payload = {
        "kind": job.kind,
        "message": job.message,
        "done": job.done,
        "error": job.error,
        "progress": job.progress,
    }
    if job.kind == "fit" and job.fit is not None:
        line = job.fit.line_data.get("line", {})
        payload["line"] = {"intercept": line.get("intercept"), "slope": line.get("slope")}
        payload["frames"] = int(job.fit.visited_ms1_frames)
        payload["runtime"] = float(job.fit.runtime_seconds)
        payload["axes"] = {
            "mz_min": float(job.fit.mz_edges[0]),
            "mz_max": float(job.fit.mz_edges[-1]),
            "mobility_min": float(job.fit.mobility_edges[0]),
            "mobility_max": float(job.fit.mobility_edges[-1]),
            "charges": [int(c) for c in job.fit.charges],
        }
    if job.kind == "tic":
        payload["results"] = tic_rows(job)
        payload["saved"] = job.saved
    return payload


def tic_rows(job: Job) -> list[dict]:
    finished = {
        path: result
        for path, result in job.tics.items()
        if isinstance(result, charge_regions.LineTicResult)
    }
    helas = [p for p in finished if dataset_metadata(Path(p))["hela"]]
    below_mean = float(np.mean([finished[p].tic_below_line for p in helas])) if helas else None
    above_mean = float(np.mean([finished[p].tic_above_line for p in helas])) if helas else None

    rows = []
    for path in job.order:
        meta = dataset_metadata(Path(path))
        result = job.tics.get(path)
        row = {
            "path": path,
            "name": meta["name"],
            "description": meta["description"] or "unavailable",
            "gradient": meta["gradient"],
            "volume": meta["volume"],
            "hela": meta["hela"],
        }
        if isinstance(result, charge_regions.LineTicResult):
            row["qq"] = int(result.tic_below_line)
            row["q"] = int(result.tic_above_line)
            row["qq_rel"] = result.tic_below_line / below_mean if below_mean else None
            row["q_rel"] = result.tic_above_line / above_mean if above_mean else None
        elif result is not None:
            row["error"] = str(result)
        rows.append(row)
    return rows


@app.get("/api/plot/charge/{job_id}.png")
def api_charge_plot(job_id: str) -> Response:
    job = JOBS.get(job_id)
    if job is None or job.fit is None:
        raise HTTPException(404, "no such fit")
    return Response(charge_map_png(job.fit), media_type="image/png")


@app.get("/api/plot/chromatogram/{job_id}.svg")
def api_chromatogram(job_id: str, dataset: str) -> Response:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    result = job.tics.get(str(safe_path(dataset)))
    if not isinstance(result, charge_regions.LineTicResult):
        raise HTTPException(404, "no chromatogram for that dataset")
    return Response(chromatogram_svg(result), media_type="image/svg+xml")


@app.get("/api/plot/chromatograms/{job_id}.svg")
def api_combined_chromatogram(job_id: str) -> Response:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    series = [
        (Path(path).name, result)
        for path, result in ((p, job.tics.get(p)) for p in job.order)
        if isinstance(result, charge_regions.LineTicResult)
    ]
    if not series:
        raise HTTPException(404, "nothing calculated yet")
    return Response(combined_chromatogram_svg(series), media_type="image/svg+xml")


def raw_tsv(job: Job) -> str:
    """Per-frame numbers behind the chromatograms, not just the totals."""
    lines = ["\t".join(
        ["dataset", "description", "frame_id", "retention_time_s",
         "tic_below_line", "tic_above_line", "raw_tic"]
    )]
    for path in job.order:
        result = job.tics.get(path)
        if not isinstance(result, charge_regions.LineTicResult):
            continue
        meta = dataset_metadata(Path(path))
        for frame, seconds, below, above, raw in zip(
            result.frame_ids, result.retention_times_seconds,
            result.tic_below_line_per_frame, result.tic_above_line_per_frame,
            result.raw_tic_per_frame,
        ):
            lines.append("\t".join([
                meta["name"], meta["description"] or "", str(int(frame)),
                f"{float(seconds):.3f}", str(int(below)), str(int(above)), str(int(raw)),
            ]))
    return "\n".join(lines) + "\n"


def _fill(sheet, header: list[str], rows: list[list], formats: dict[int, str]) -> None:
    """A plain data sheet: no formulas, so nothing to recalculate."""
    sheet.append(header)
    for index in range(1, len(header) + 1):
        cell = sheet.cell(row=1, column=index)
        cell.font = Font(name="Arial", bold=True)
        cell.alignment = Alignment(horizontal="left")
    for row in rows:
        sheet.append(row)
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.font = Font(name="Arial")
    for column, number_format in formats.items():
        for cell in sheet[get_column_letter(column)][1:]:
            cell.number_format = number_format
    for index, text in enumerate(header, start=1):
        widest = max([len(str(text))] + [len(str(r[index - 1])) for r in rows] or [0])
        sheet.column_dimensions[get_column_letter(index)].width = min(48, widest + 3)
    sheet.freeze_panes = "A2"


def _workbook(sheet_name: str, header: list[str], rows: list[list],
              formats: dict[int, str]) -> bytes:
    book = Workbook()
    book.active.title = sheet_name
    _fill(book.active, header, rows, formats)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _trace(sheet, x_column: int, y_column: int, first: int, last: int, label: str) -> Series:
    """One line on a chart, read straight out of the data sheet."""
    values = Reference(sheet, min_col=y_column, min_row=first, max_row=last)
    times = Reference(sheet, min_col=x_column, min_row=first, max_row=last)
    series = Series(values, times, title=label)
    series.marker.symbol = "none"
    series.smooth = False
    return series


def _chart(title: str, width: int = 30, height: int = 9) -> ScatterChart:
    chart = ScatterChart()
    chart.title = title
    chart.style = 2
    chart.x_axis.title = "retention time (min)"
    chart.y_axis.title = "TIC"
    chart.width, chart.height = width, height
    chart.roundedCorners = False
    # Without these Excel is free to draw the title over the plot, or no axes.
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    chart.title.overlay = False
    chart.x_axis.title.overlay = False
    chart.y_axis.title.overlay = False
    if chart.legend is not None:
        chart.legend.overlay = False
        chart.legend.position = "r"
    return chart


PLOT_STRIDE_DEFAULT = 3


def table_xlsx(job: Job) -> bytes:
    """One workbook with the lot: the table on top, the chromatograms under
    it as real Excel charts, and the numbers they are drawn from on a second
    sheet. The charts are live - they redraw from the cells, so they zoom,
    restyle, and follow any edit to the numbers."""
    book = Workbook()
    summary = book.active
    summary.title = "selected"

    header = ["dataset", "description", "gradient", "volume",
              "QQ", "QQ / QQ-HeLa", "Q", "Q / Q-HeLa"]
    rows = [[row["name"], row["description"], row["gradient"], row["volume"],
             row.get("qq"), row.get("qq_rel"), row.get("q"), row.get("q_rel")]
            for row in tic_rows(job)]
    _fill(summary, header, rows, {5: "#,##0", 6: "0.00%", 7: "#,##0", 8: "0.00%"})

    # Every frame is kept. The charts read a thinned copy of it, because a
    # run of several thousand frames makes Excel crawl, and the curve looks
    # the same either way. How thinned is a cell someone can change.
    control = len(rows) + 3
    summary.cell(row=control, column=1, value="plot every Nth point").font = Font(
        name="Arial", bold=True)
    knob = summary.cell(row=control, column=2, value=PLOT_STRIDE_DEFAULT)
    knob.font = Font(name="Arial", color="0000FF")      # an input, not a result
    knob.fill = PatternFill("solid", fgColor="FFFF00")
    knob.number_format = "0"
    summary.cell(
        row=control, column=3,
        value="1 draws every frame. The charts redraw when this changes; "
              "no data is lost either way - every frame stays on the 'raw tics' sheet.",
    ).font = Font(name="Arial", italic=True, color="808080")
    book.defined_names.add(
        DefinedName("plot_stride", attr_text=f"selected!$B${control}"))

    data = book.create_sheet("raw tics")
    raw_header = ["dataset", "description", "frame_id", "retention_time_min",
                  "tic_below_line", "tic_above_line", "raw_tic"]
    raw_rows: list[list] = []
    spans: list[tuple[str, int, int]] = []
    for path in job.order:
        result = job.tics.get(path)
        if not isinstance(result, charge_regions.LineTicResult):
            continue
        meta = dataset_metadata(Path(path))
        first = len(raw_rows) + 2          # +1 for the header, +1 for 1-based
        for frame, seconds, below, above, raw in zip(
            result.frame_ids, result.retention_times_seconds,
            result.tic_below_line_per_frame, result.tic_above_line_per_frame,
            result.raw_tic_per_frame,
        ):
            raw_rows.append([meta["name"], meta["description"] or "", int(frame),
                             round(float(seconds) / 60.0, 4),
                             int(below), int(above), int(raw)])
        if len(raw_rows) + 1 >= first:
            spans.append((meta["name"], first, len(raw_rows) + 1))
    _fill(data, raw_header, raw_rows,
          {4: "0.000", 5: "#,##0", 6: "#,##0", 7: "#,##0"})

    # The thinned copies the charts actually read. NA() is what makes Excel
    # leave a point out and carry the line straight through the gap; a blank
    # or a zero would put a notch in the curve instead.
    plotted = {8: ("below line, plotted", "E"),
               9: ("above line, plotted", "F"),
               10: ("raw TIC, plotted", "G")}
    for column, (title, source) in plotted.items():
        letter = get_column_letter(column)
        cell = data.cell(row=1, column=column, value=title)
        cell.font = Font(name="Arial", bold=True)
        cell.alignment = Alignment(horizontal="left")
        for row in range(2, len(raw_rows) + 2):
            formula = data.cell(
                row=row, column=column,
                value=f"=IF(MOD(ROW()-2,MAX(1,plot_stride))=0,{source}{row},NA())",
            )
            formula.font = Font(name="Arial")
            formula.number_format = "#,##0"
        data.column_dimensions[letter].width = len(title) + 3

    anchor = control + 2
    # The separator is a picture, not a chart: it is a two-dimensional map of
    # which charge wins in each m/z x mobility cell, which no Excel chart type
    # draws. Its numbers travel beside the run as charge-separator.tsv.
    held = []
    if job.fit is not None:
        label = summary.cell(row=anchor, column=1,
                             value="charge separator — dominant charge per m/z × mobility cell")
        label.font = Font(name="Arial", bold=True)
        picture = SheetImage(io.BytesIO(charge_map_png(job.fit)))
        held.append(picture)
        summary.add_image(picture, f"A{anchor + 1}")
        anchor += 2 + int(picture.height / 20) + 1

    if len(spans) > 1:
        combined = _chart("raw TIC, every dataset on one scale")
        for name, first, last in spans:
            combined.series.append(_trace(data, 4, 10, first, last, name))
        summary.add_chart(combined, f"A{anchor}")
        anchor += 19
    for name, first, last in spans:
        chart = _chart(f"{name} — raw TIC and its split")
        chart.series.append(_trace(data, 4, 10, first, last, "raw TIC"))
        chart.series.append(_trace(data, 4, 8, first, last, "below line (QQ)"))
        chart.series.append(_trace(data, 4, 9, first, last, "above line (Q)"))
        summary.add_chart(chart, f"A{anchor}")
        anchor += 19

    if job.fit is not None:
        grid = book.create_sheet("charge separator")
        grid_header, grid_rows = charge_map_rows(job.fit)
        _fill(grid, grid_header, grid_rows,
              {1: "0.0000", 2: "0.000000",
               **{c: "#,##0" for c in range(3, len(grid_header))},
               len(grid_header): "0.000000"})

    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def raw_xlsx(job: Job) -> bytes:
    header = ["dataset", "description", "frame_id", "retention_time_s",
              "tic_below_line", "tic_above_line", "raw_tic"]
    rows = []
    for path in job.order:
        result = job.tics.get(path)
        if not isinstance(result, charge_regions.LineTicResult):
            continue
        meta = dataset_metadata(Path(path))
        for frame, seconds, below, above, raw in zip(
            result.frame_ids, result.retention_times_seconds,
            result.tic_below_line_per_frame, result.tic_above_line_per_frame,
            result.raw_tic_per_frame,
        ):
            rows.append([meta["name"], meta["description"] or "", int(frame),
                         round(float(seconds), 3), int(below), int(above), int(raw)])
    return _workbook("raw tics", header, rows,
                     {4: "0.000", 5: "#,##0", 6: "#,##0", 7: "#,##0"})


@app.get("/api/export/{job_id}.xlsx")
def api_export_xlsx(job_id: str) -> Response:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    return Response(
        table_xlsx(job),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="analysis.xlsx"'},
    )


@app.get("/api/export/{job_id}/raw.xlsx")
def api_export_raw_xlsx(job_id: str) -> Response:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    return Response(
        raw_xlsx(job),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="raw-tics.xlsx"'},
    )


@app.get("/api/export/{job_id}/raw.tsv", response_class=PlainTextResponse)
def api_export_raw(job_id: str) -> Response:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    return Response(
        raw_tsv(job),
        media_type="text/tab-separated-values",
        headers={"Content-Disposition": 'attachment; filename="raw-tics.tsv"'},
    )


def table_tsv(job: Job) -> str:
    header = ["dataset", "description", "gradient", "volume", "QQ", "QQ/QQ-HeLa", "Q", "Q/Q-HeLa"]
    lines = ["\t".join(header)]
    for row in tic_rows(job):
        lines.append(
            "\t".join(
                [
                    row["name"], row["description"], row["gradient"], row["volume"],
                    str(row.get("qq", "")),
                    f"{row['qq_rel']:.4f}" if row.get("qq_rel") is not None else "",
                    str(row.get("q", "")),
                    f"{row['q_rel']:.4f}" if row.get("q_rel") is not None else "",
                ]
            )
        )
    return "\n".join(lines) + "\n"


@app.get("/api/export/{job_id}.tsv", response_class=PlainTextResponse)
def api_export(job_id: str) -> Response:
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    return Response(
        table_tsv(job),
        media_type="text/tab-separated-values",
        headers={"Content-Disposition": 'attachment; filename="selected.tsv"'},
    )


class NoCacheStatic(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-store"
        return response


app.mount("/static", NoCacheStatic(directory=HERE / "static"), name="static")


def load_config(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def main() -> None:
    global ROOT, SAVE_ROOT, SESSION, UI_LABEL
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("working_directory", nargs="?", type=Path,
                        help="the .d store to browse (overrides paths.data)")
    parser.add_argument("--config", type=Path, default=HERE / "config.toml")
    parser.add_argument("--results", type=Path, help="overrides paths.results")
    parser.add_argument("--host", help="overrides server.host")
    parser.add_argument("--port", type=int, help="overrides server.port")
    args = parser.parse_args()

    config = load_config(args.config)
    paths = config.get("paths", {})
    server = config.get("server", {})

    session = config.get("session", {})
    SESSION = {
        "idle_timeout_minutes": float(session.get("idle_timeout_minutes", 30)),
        "idle_warning_minutes": float(session.get("idle_warning_minutes", 5)),
        "max_sessions": int(session.get("max_sessions", 3)),
    }
    UI_LABEL = str(config.get("ui", {}).get("label", ""))
    data = args.working_directory or Path(paths.get("data", "/mnt/ms/RAW"))
    results = args.results or Path(paths.get("results", "~/tickytickerresults"))
    ROOT = data.expanduser().resolve(strict=True)
    SAVE_ROOT = results.expanduser().resolve()
    # The results tree is ours to make; the data tree must already exist.
    SAVE_ROOT.mkdir(parents=True, exist_ok=True)
    if SAVE_ROOT == ROOT or SAVE_ROOT in ROOT.parents:
        raise SystemExit(f"results directory {SAVE_ROOT} must not contain the data store {ROOT}")

    print(f"reading  {ROOT}")
    print(f"writing  {SAVE_ROOT}")
    print(f"idle     {SESSION['idle_timeout_minutes']:g} min "
          f"(warning {SESSION['idle_warning_minutes']:g} min before), "
          f"{SESSION['max_sessions']} sessions at once")
    uvicorn.run(
        app,
        host=args.host or server.get("host", "0.0.0.0"),
        port=args.port or int(server.get("port", 8600)),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
