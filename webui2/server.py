"""A browser UI that looks and behaves like the terminal app, but isn't one.

Nothing here renders into a terminal grid, so plots are ordinary images
rather than block characters or sixel escapes. The analysis itself is
untouched: every number comes from tickyticker.charge_regions, the same
library the Textual app calls.
"""

from __future__ import annotations

import argparse
import inspect
import io
import json
import os
import re
import time
import sqlite3
import threading
import tomllib
import subprocess
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook
from openpyxl.chart import Reference, ScatterChart, Series
from openpyxl.chart.text import RichText, Text
from openpyxl.chart.title import Title
from openpyxl.drawing.text import (CharacterProperties, Paragraph,
                                   ParagraphProperties, RegularTextRun)
from openpyxl.drawing.image import Image as SheetImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from PIL import Image
from tickyticker import charge_regions

HERE = Path(__file__).resolve().parent
CHARGE_COLORS = {1: (88, 166, 255), 2: (255, 184, 108), 3: (126, 231, 135)}
SERIES_COLORS = ["#58a6ff", "#ffb86c", "#7ee787", "#ff7b72", "#d2a8ff",
                 "#79c0ff", "#ffa657", "#56d364", "#f85149", "#bc8cff"]

app = FastAPI()
ROOT = Path("/mnt/ms/RAW")
SAVE_ROOT = Path("/mnt/ms")
SESSION = {"idle_timeout_minutes": 30, "idle_warning_minutes": 5, "max_sessions": 3}
# Overridden by [injection] in the config, then by the settings dialog. The
# terminal app kept the same three under [injection] in defaults.toml.
INJECTION: dict = {}
# Processes the fit, and opentimspy threads the TIC, run on. Set only in
# config.toml, never from the page; None keeps the library's default.
WORKER_PROCESSES: int | None = None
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


# Microlitres are what the autosampler and the Lademengenanpassung sheet both
# speak, so everything downstream works in them whatever the file wrote.
_VOLUME_SCALES = {"nl": 1e-3, "ul": 1.0, "µl": 1.0, "ml": 1e3, "l": 1e6}


def _volume_ul(volume: str | None, unit: str | None) -> float | None:
    """The injection volume as a number of microlitres, for the arithmetic.
    The display string keeps whatever unit the instrument wrote; this does
    not, because a column you divide by cannot carry a unit with it."""
    if volume is None:
        return None
    # Greek mu and the micro sign look alike and both turn up in these files.
    scale = _VOLUME_SCALES.get((unit or "ul").strip().lower().replace("μ", "µ"))
    if scale is None:
        return None
    try:
        microlitres = float(volume) * scale
    except (TypeError, ValueError):
        return None
    return round(microlitres, 6) if np.isfinite(microlitres) else None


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
        "volume_ul": _volume_ul(volume, unit),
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
    # Kept apart from settings on purpose: these go nowhere near
    # charge_regions, they only decide what the table divides by.
    injection: dict = field(default_factory=dict)
    progress: float = 0.0
    saved: list[str] = field(default_factory=list)
    # The dataset the line was fitted on; the workbook's settings sheet names it.
    reference: str = ""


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


def worker_arguments() -> dict:
    return {} if WORKER_PROCESSES is None else {"worker_processes": WORKER_PROCESSES}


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
            **worker_arguments(),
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
                    **worker_arguments(),
                )
            except Exception as error:
                job.tics[str(dataset)] = f"{type(error).__name__}: {error}"
        job.progress = 1.0
        if directory is not None:
            try:
                job.saved = write_outputs(job, fit_job, directory)
                job.message = f"saved to {job.saved[0]}"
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


# The two regions the separator divides the map into. Above it (higher 1/K0 at
# a given m/z) is where singly charged ions sit, and what Q sums; below it the
# multiply charged ones, what QQ sums. On a HeLa fit 99.8 % of the 2+ and 3+
# evidence lies below the line, but so does about a quarter of the 1+: the
# names say what dominates a region, not that it is pure. The page, the picture, the
# chart legends and the workbook columns all use these words.
SINGLY = "singly charged"
MULTIPLY = "multiply charged"
# Faint versions of the 1+ blue and 2+ amber, behind the data: they say which
# region a cell belongs to without competing with the charges drawn on top.
REGION_TINTS = {"singly": (16, 30, 52), "multiply": (52, 34, 14)}
LINE_COLOUR = (255, 255, 255)


def _region_label(image: Image.Image, text: str, colour: tuple, corner: str) -> None:
    """Text on a dark box, in a corner of the picture - corners are as deep in
    their region as the picture goes, and the box keeps it readable over data.
    Pillow's built-in scalable font: no font file to ship or find."""
    from PIL import ImageDraw, ImageFont

    font = ImageFont.load_default(size=max(12, image.height // 32))
    draw = ImageDraw.Draw(image, "RGBA")
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    pad, margin = 5, 6
    width, height = right - left + 2 * pad, bottom - top + 2 * pad
    x = margin if "left" in corner else image.width - margin - width
    y = margin if "top" in corner else image.height - margin - height
    draw.rectangle((x, y, x + width, y + height), fill=(0, 0, 0, 190),
                   outline=colour + (255,))
    draw.text((x + pad - left, y + pad - top), text, font=font, fill=colour + (255,))


def charge_map_png(result: charge_regions.ChargeRegionResult, scale: int = 6) -> bytes:
    """Dominant charge per m/z x mobility cell, as a real raster image, with
    the fitted separator across it and its two regions tinted and named."""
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

    line = result.line_data.get("line", {}) if isinstance(result.line_data, dict) else {}
    intercept, slope = line.get("intercept"), line.get("slope")
    labels = []
    if intercept is not None and slope is not None:
        mz_centers = (result.mz_edges[:-1] + result.mz_edges[1:]) / 2
        mobility_centers = (result.mobility_edges[:-1] + result.mobility_edges[1:]) / 2
        separator = intercept + slope * mz_centers
        # Rows are mobility (low first), columns m/z. A cell belongs to the
        # side its centre is on; the tint only lifts cells darker than it.
        singly = mobility_centers[:, None] > separator[None, :]
        for side, region in (("singly", singly), ("multiply", ~singly)):
            rgb[region] = np.maximum(rgb[region], np.array(REGION_TINTS[side], dtype=np.uint8))

        rows = np.searchsorted(result.mobility_edges, separator) - 1
        for column, row in enumerate(rows):
            if 0 <= row < rgb.shape[0]:
                rgb[row, column] = LINE_COLOUR

        # Label each region in the corner deepest inside it: for a rising
        # line that is top-left for singly charged and bottom-right for
        # multiply charged, and the other way round for a falling one.
        mz_low, mz_high = result.mz_edges[0], result.mz_edges[-1]
        mobility_top = result.mobility_edges[-1]
        def height_above(mz: float, mobility: float) -> float:
            return mobility - (intercept + slope * mz)
        top_corners = {"top-left": mz_low, "top-right": mz_high}
        singly_corner = max(top_corners, key=lambda c: height_above(top_corners[c], mobility_top))
        multiply_corner = {"top-left": "bottom-right", "top-right": "bottom-left"}[singly_corner]
        labels = [(f"{SINGLY} (1+) · Q", CHARGE_COLORS[1], singly_corner),
                  (f"{MULTIPLY} (2+, 3+) · QQ", CHARGE_COLORS[2], multiply_corner)]

    image = Image.fromarray(np.flipud(rgb), mode="RGB")
    image = image.resize((image.width * scale, image.height * scale), Image.NEAREST)
    for text, colour, corner in labels:
        _region_label(image, text, colour, corner)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def write_outputs(job: Job, fit_job: Job | None, directory: Path) -> list[str]:
    """Write the run into the folder the user chose. One run is one file, so
    it goes straight in: a directory holding a single file is a level to click
    through, and the timestamp distinguishes runs better in a filename than in
    a folder name above an always-identical one."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"tickyticker-{time.strftime('%Y%m%d-%H%M%S')}.xlsx"
    target.write_bytes(table_xlsx(job))
    return [str(target)]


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
        "injection": injection_settings(INJECTION),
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


@app.post("/api/jobs/release")
def api_jobs_release(payload: dict) -> dict:
    """Drop a finished batch without ending the session, so starting a new
    analysis frees what the old one held. That is where the memory is: a batch
    keeps every frame of every dataset for the charts and the raw sheet."""
    dropped = sum(1 for job_id in payload.get("jobs", [])
                  if JOBS.pop(job_id, None) is not None)
    return {"dropped": dropped, "held": len(JOBS)}


@app.post("/api/fit")
def api_fit(payload: dict) -> dict:
    dataset = safe_path(payload["dataset"])
    settings = payload["settings"]
    job = Job(kind="fit", settings=settings, reference=str(dataset))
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
    job = Job(kind="tic", settings=fit_job.settings,
              injection=injection_settings(payload.get("injection") or INJECTION))
    job.fit = fit_job.fit          # the workbook embeds the separator picture
    job.reference = fit_job.reference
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
    # The QC type is a substring of the description, exactly as the
    # Lademengenanpassung sheet's AVERAGEIF matched it.
    injection = injection_settings(job.injection)
    needle = injection["qc_type"].lower()
    helas = [p for p in finished
             if needle in (dataset_metadata(Path(p))["description"] or "").lower()]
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
            "volume_ul": meta["volume_ul"],
            "hela": meta["hela"],
        }
        if isinstance(result, charge_regions.LineTicResult):
            row["qq"] = int(result.tic_below_line)
            row["q"] = int(result.tic_above_line)
            row["qq_rel"] = result.tic_below_line / below_mean if below_mean else None
            row["q_rel"] = result.tic_above_line / above_mean if above_mean else None
            # What the pre-tickyticker sheet was for: how much to inject next
            # time so this sample lands on the target amount on column.
            row["mm_volume"] = (
                round(below_mean / result.tic_below_line
                      * (injection["target_amount_ng"] / injection["qc_amount_ng"])
                      * meta["volume_ul"], 2)
                if below_mean and result.tic_below_line and meta["volume_ul"]
                else None
            )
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


def _trace(sheet, x_column: int, y_column: int, first: int, last: int, label: str) -> Series:
    """One line on a chart, read straight out of the data sheet."""
    values = Reference(sheet, min_col=y_column, min_row=first, max_row=last)
    times = Reference(sheet, min_col=x_column, min_row=first, max_row=last)
    series = Series(values, times, title=label)
    series.marker.symbol = "none"
    series.smooth = False
    return series


def _curve_label(name: str, description: str) -> str:
    """What the legend calls a dataset: the file name and what it is. A legend
    of bare file names says nothing about which sample is which. Nothing is
    trimmed - a cut-off name is worse than a wide legend, and the legend sits
    under the plot where it has the chart's whole width to use."""
    return f"{name} — {description}".strip(" —")


def _stacked_title(*lines: str) -> Title:
    """A title on as many lines as it is given. One long line gets clipped by
    the plot area; a paragraph each for the file name and the description
    fits, and reads in the order you look for them."""
    paragraphs = []
    for index, line in enumerate(lines):
        if not line:
            continue
        style = CharacterProperties(sz=1200 if index == 0 else 1000,
                                    b=index == 0, i=index > 0)
        paragraphs.append(Paragraph(pPr=ParagraphProperties(defRPr=style),
                                    r=[RegularTextRun(t=line, rPr=style)]))
    return Title(tx=Text(rich=RichText(p=paragraphs)))


def _chart(title, width: int = 30, height: int = 9) -> ScatterChart:
    chart = ScatterChart()
    chart.title = title if isinstance(title, Title) else str(title)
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
        # Under the plot, not beside it: a right-hand legend is a narrow
        # column, and "M250303_001_... - 2026-111-001 Casari" does not fit in
        # one. Along the bottom it has the chart's full width.
        chart.legend.position = "b"
    return chart


# The Lademengenanpassung template's inputs: which runs are the QC, how much QC
# the pre-measurement put on column, and how much the main measurement should.
# The terminal app had the last two under [injection]; these are the same.
QC_TYPE_DEFAULT = "HeLa"
QC_AMOUNT_NG_DEFAULT = 100.0
MM_TARGET_NG_DEFAULT = 200.0


def injection_settings(raw: dict | None) -> dict:
    """What the page sent, made safe. A typo in an amount must not fail a batch
    that took ten minutes to compute, so anything unusable falls back to the
    default and the sheet shows what was used."""
    raw = raw or {}

    def amount(key: str, default: float) -> float:
        try:
            value = float(raw.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if np.isfinite(value) and value > 0 else default

    return {
        "qc_type": str(raw.get("qc_type") or QC_TYPE_DEFAULT).strip() or QC_TYPE_DEFAULT,
        "qc_amount_ng": amount("qc_amount_ng", QC_AMOUNT_NG_DEFAULT),
        "target_amount_ng": amount("target_amount_ng", MM_TARGET_NG_DEFAULT),
    }


# Arguments that decide how fast a result comes, not what it is: left off the
# settings sheet. worker_processes in particular stays out of sight of users.
_NOT_SETTINGS = {"dataset_path", "output_dir", "progress", "threads", "worker_processes"}


def _setting_value(value):
    """A cell can hold a number or text, not infinity or None. The page sends
    1e30 for "to the end of the run", which charge_regions takes as such."""
    if isinstance(value, bool) or value is None:
        return str(value)
    if isinstance(value, (int, float, np.integer, np.floating)):
        value = float(value) if isinstance(value, (float, np.floating)) else int(value)
        return "inf" if isinstance(value, float) and (np.isinf(value) or value >= 1e29) else value
    return str(value)


# The third column of the settings sheet, so it reads without the manual. Keys
# without a step prefix cover both steps; a prefixed one overrides that.
SETTING_DESCRIPTIONS = {
    "exported_at": "when this workbook was written",
    "reference_dataset": "the run the separator line was fitted on",
    "isotope_count": "isotope peaks after the monoisotopic one, each strictly weaker than the last, "
                     "that a peak needs to count as evidence for a charge",
    "mobility_bins": "number of equal 1/K0 bins in the charge map",
    "mz_min": "lower end of the m/z window (Th)",
    "mz_max": "upper end of the m/z window (Th)",
    "fit.mz_min": "lower end of the m/z window of the charge map (Th)",
    "fit.mz_max": "upper end of the m/z window of the charge map (Th)",
    "tic.mz_min": "lower end of the m/z window the TICs are summed over (Th)",
    "tic.mz_max": "upper end of the m/z window the TICs are summed over (Th)",
    "mz_bin_width": "width of the charge map's m/z bins (Th)",
    "fit.min_intensity": "peaks weaker than this do not enter the charge map or count as charge evidence",
    "tic.min_intensity": "peaks weaker than this are left out of QQ and Q (the raw TIC keeps them)",
    "border_mz_left": "lower end of the m/z range the separator line is fitted in (Th)",
    "border_mz_right": "upper end of the m/z range the separator line is fitted in (Th)",
    "frame_stride": "every n-th MS1 frame is read; 1 reads them all",
    "rt_min": "retention time from which MS1 frames are read (s)",
    "rt_max": "retention time up to which MS1 frames are read (s); inf reads to the end of the run",
    "scans_per_mobility_bin": "scans sampled per 1/K0 bin in the fit; 0 uses every scan",
    "tic.intercept": "separator line: 1/K0 = intercept + slope * m/z; this is the intercept (Vs/cm2)",
    "tic.slope": "separator line: 1/K0 = intercept + slope * m/z; this is the slope (Vs/cm2 per Th). "
                 f"Above it is {SINGLY} (Q), below it {MULTIPLY} (QQ)",
    "injection.qc_type": "the word in a run's description that marks it as a QC run, to normalise to",
    "injection.qc_amount_ng": "how much QC the pre-measurement runs put on column (ng)",
    "injection.target_amount_ng": "how much the main measurement should put on column (ng); "
                                  "MM Inj. V is computed for this",
    "software.tickyticker": "version of the analysis package",
    "software.opentimspy": "version of the timsTOF reader, with its git commit when built from git",
    "software.numpy": "version of NumPy",
    "software.webui": "commit of this web app; -dirty means it ran with uncommitted edits",
}


def _describe(key: str) -> str:
    return SETTING_DESCRIPTIONS.get(key) or SETTING_DESCRIPTIONS.get(key.split(".", 1)[-1], "")


def _arguments(function, given: dict, prefix: str) -> list[list]:
    """Every argument the call ran with: what the app passed, and the library
    default for the rest - those decide the result as much as the ones shown
    in settings, and a later version may change them."""
    rows = []
    for name, parameter in inspect.signature(function).parameters.items():
        if name in _NOT_SETTINGS:
            continue
        if name in given:
            value = given[name]
        elif parameter.default is not inspect.Parameter.empty:
            value = parameter.default
        else:
            continue
        rows.append([f"{prefix}.{name}", _setting_value(value)])
    return rows


def _package_version(name: str) -> str:
    """Version, plus the commit when pip installed it from git - which is how
    opentimspy comes in until sum_intensity_in_tof_ranges is released."""
    try:
        version = metadata.version(name)
        direct = metadata.distribution(name).read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return "not installed"
    if direct:
        info = json.loads(direct)
        commit = info.get("vcs_info", {}).get("commit_id")
        if commit:
            return f"{version} ({info.get('url', '')} @ {commit[:12]})"
    return version


def _webui_commit() -> str:
    """The commit the server runs, marked -dirty when it has edits on top."""
    try:
        return subprocess.run(
            ["git", "-C", str(HERE), "describe", "--always", "--dirty", "--abbrev=7"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def settings_rows(job: Job) -> list[list]:
    """What the run was made with, for whoever has to reproduce it: one
    key/value pair per row, and what it means. Keys say which step used the value - fit is the
    separator fitted on the reference run, tic the split applied to each
    dataset - so a value the two share appears under both."""
    settings = dict(job.settings)
    line = job.fit.line_data["line"] if job.fit is not None else {}
    rows: list[list] = [
        ["exported_at", time.strftime("%Y-%m-%d %H:%M:%S %z")],
        ["reference_dataset", job.reference or "unknown"],
    ]
    rows += _arguments(charge_regions.analyse, settings, "fit")
    rows += _arguments(charge_regions.analyse_line_tic,
                       {**settings, "intercept": line.get("intercept"),
                        "slope": line.get("slope")}, "tic")
    injection = injection_settings(job.injection)
    rows += [[f"injection.{key}", _setting_value(value)] for key, value in injection.items()]
    rows += [
        ["software.tickyticker", _package_version("tickyticker")],
        ["software.opentimspy", _package_version("opentimspy")],
        ["software.numpy", _package_version("numpy")],
        ["software.webui", _webui_commit()],
    ]
    return [[key, value, _describe(key)] for key, value in rows]


def table_xlsx(job: Job) -> bytes:
    """One workbook with the lot: the table on top, the chromatograms under
    it as real Excel charts, the numbers they are drawn from on a second
    sheet, and what the run was made with on a third. The charts are live -
    they redraw from the cells, so they zoom, restyle, and follow any edit to
    the numbers."""
    book = Workbook()
    summary = book.active
    summary.title = "selected"
    injection = injection_settings(job.injection)

    # The volume goes in as a number, not "0.5 µl": the injection volume
    # column divides by it, and the unit belongs in the header anyway.
    header = ["dataset", "description", "gradient", "volume (µl)",
              f"QQ ({MULTIPLY})", "QQ / QQ-HeLa", f"Q ({SINGLY})", "Q / Q-HeLa"]
    rows = [[row["name"], row["description"], row["gradient"], row["volume_ul"],
             row.get("qq"), row.get("qq_rel"), row.get("q"), row.get("q_rel")]
            for row in tic_rows(job)]
    _fill(summary, header, rows,
          {4: "0.###", 5: "#,##0", 6: "0.00%", 7: "#,##0", 8: "0.00%"})

    # The knobs under the table. Yellow with blue text is the convention the
    # Lademengenanpassung template used for "fill this in"; grey italic to the
    # right says what it does, so the sheet explains itself away from the app.
    control = len(rows) + 3

    def knob(offset: int, label: str, value, number_format: str, note: str,
             name: str, computed: bool = False) -> None:
        where = control + offset
        summary.cell(row=where, column=1, value=label).font = Font(
            name="Arial", bold=True)
        cell = summary.cell(row=where, column=2, value=value)
        cell.font = Font(name="Arial", color="000000" if computed else "0000FF")
        if not computed:                       # an input, not a result
            cell.fill = PatternFill("solid", fgColor="FFFF00")
        cell.number_format = number_format
        summary.cell(row=where, column=3, value=note).font = Font(
            name="Arial", italic=True, color="808080")
        book.defined_names.add(DefinedName(name, attr_text=f"selected!$B${where}"))

    last = max(2, len(rows) + 1)
    knob(0, "QC type (normalise to)", injection["qc_type"], "@",
         "the word that marks a QC run in the description - HeLa for cell or "
         "tissue lysates, PlasmaPool for raw plasma",
         "qc_type")
    knob(1, "QC amount on column (ng)", injection["qc_amount_ng"], "0.##",
         "how much QC the pre-measurement runs of this batch put on column",
         "qc_amount_ng")
    knob(2, "target amount on column (ng)", injection["target_amount_ng"], "0.##",
         "what the main measurement should put on column - change it and every "
         "MM Inj. V follows",
         "target_amount_ng")
    knob(3, "QC average QQ",
         f'=IFERROR(AVERAGEIF($B$2:$B${last},"*"&qc_type&"*",$E$2:$E${last}),"")',
         "#,##0",
         "averaged over the rows whose description contains the QC type, the "
         "same test the app makes", "qc_average_qq", computed=True)

    # The column the Lademengenanpassung sheet existed to produce: the volume
    # to inject next time so this sample lands on the target amount on column.
    # QC average over this sample, scaled by how much more is wanted than the
    # QC carried, times the volume this run was actually injected at - which is
    # where the per-run injection volume earns its place in the table.
    title = summary.cell(row=1, column=9, value="MM Inj. V (µl)")
    title.font = Font(name="Arial", bold=True)
    title.alignment = Alignment(horizontal="left")
    for index in range(2, len(rows) + 2):
        cell = summary.cell(
            row=index, column=9,
            value=f"=IFERROR(ROUND(qc_average_qq/E{index}"
                  f"*(target_amount_ng/qc_amount_ng)*D{index},2),\"\")")
        cell.font = Font(name="Arial")
        cell.number_format = "0.00"
    summary.column_dimensions["I"].width = len("MM Inj. V (µl)") + 3

    data = book.create_sheet("raw tics")
    raw_header = ["dataset", "description", "frame_id", "retention_time_min",
                  "tic_multiply_charged", "tic_singly_charged", "raw_tic"]
    raw_rows: list[list] = []
    spans: list[tuple[str, str, int, int]] = []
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
            spans.append((meta["name"], meta["description"] or "unavailable",
                          first, len(raw_rows) + 1))
    _fill(data, raw_header, raw_rows,
          {4: "0.000", 5: "#,##0", 6: "#,##0", 7: "#,##0"})

    anchor = control + 4
    # The separator is a picture. It was tried as a scatter chart, a series
    # per charge, and it read worse: flat markers lose the shading that says
    # how much signal is in a cell, and 2,500 squares do not look like a map.
    held = []
    if job.fit is not None:
        label = summary.cell(row=anchor, column=1,
                             value="charge separator — dominant charge per m/z × mobility cell; "
                                   f"{SINGLY} (Q) above the line, {MULTIPLY} (QQ) below it")
        label.font = Font(name="Arial", bold=True)
        picture = SheetImage(io.BytesIO(charge_map_png(job.fit)))
        held.append(picture)          # openpyxl reads this again at save time
        summary.add_image(picture, f"A{anchor + 1}")
        anchor += 2 + int(picture.height / 20) + 1

    # Columns 7, 5 and 6 are the raw TIC and its two parts, read whole: every
    # frame is drawn. A legend entry or a title is the only place the sample
    # description appears on a chart, so both carry it - a filename alone does
    # not say which sample a curve belongs to.
    if len(spans) > 1:
        combined = _chart("raw TIC, every dataset on one scale")
        for name, description, first, last in spans:
            combined.series.append(
                _trace(data, 4, 7, first, last, _curve_label(name, description)))
        summary.add_chart(combined, f"A{anchor}")
        anchor += 19
    for name, description, first, last in spans:
        chart = _chart(_stacked_title(name, description))
        chart.series.append(_trace(data, 4, 7, first, last, "raw TIC"))
        chart.series.append(_trace(data, 4, 5, first, last, f"{MULTIPLY} (QQ)"))
        chart.series.append(_trace(data, 4, 6, first, last, f"{SINGLY} (Q)"))
        summary.add_chart(chart, f"A{anchor}")
        anchor += 19

    _fill(book.create_sheet("settings"), ["key", "value", "description"],
          settings_rows(job), {})

    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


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
    global ROOT, SAVE_ROOT, SESSION, UI_LABEL, INJECTION, WORKER_PROCESSES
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
    INJECTION = injection_settings(config.get("injection", {}))
    workers = config.get("analysis", {}).get("worker_processes")
    if workers is not None:
        if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
            raise SystemExit(f"analysis.worker_processes must be a positive integer, not {workers!r}")
        WORKER_PROCESSES = workers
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
    print(f"QC       {INJECTION['qc_type']}, "
          f"{INJECTION['qc_amount_ng']:g} ng on column, "
          f"target {INJECTION['target_amount_ng']:g} ng")
    print(f"idle     {SESSION['idle_timeout_minutes']:g} min "
          f"(warning {SESSION['idle_warning_minutes']:g} min before), "
          f"{SESSION['max_sessions']} sessions at once")
    print(f"workers  {WORKER_PROCESSES or 'library default'}")
    uvicorn.run(
        app,
        host=args.host or server.get("host", "0.0.0.0"),
        port=args.port or int(server.get("port", 8600)),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
