/* Keyboard-first navigation, TUI style: a cursor moves through the current
   pane, the selection pane follows it, and actions are single keys. The mouse
   works too (click = move the cursor, double-click = open/select). */

const state = {
  root: null,
  cwd: null,
  entries: [],        // {kind: "folder"|"dataset", ...}
  cursor: 0,
  parentEntries: [],
  picked: [],         // dataset paths, in selection order
  reference: null,
  settings: { mz_min: 350, mz_max: 1200, rt_min: 0, rt_max: 0, min_intensity: 30, frame_stride: 1 },
  fitJob: null,
  fitLine: null,
  ticJob: null,
  ticRows: [],
  busy: null,
  modal: false,
  generation: 0,
  pickedMeta: {},
};

const $ = (id) => document.getElementById(id);
const api = async (url, options) => {
  const response = await fetch(url, options);
  if (!response.ok) throw new Error(`${response.status} ${await response.text()}`);
  return response.json();
};

function setStatus(text, cls = "") {
  $("status").className = cls;
  $("status").textContent = text;
}

function keyHints() {
  const hints = [["j/k ↑↓", "move"], ["l/→/Enter", "open"], ["h/←", "up"], ["space", "select"]];
  if (state.picked.length) hints.push(["s", "settings"]);
  if (state.picked.some((p) => datasetByPath(p)?.hela)) hints.push(["f", "fit"]);
  if (state.fitLine && !state.ticJob) hints.push(["a", "accept"], ["d", "discard"]);
  if (state.ticRows.length) hints.push(["e", "export"]);
  $("keys").innerHTML = hints
    .map(([k, label]) => `<span class="key">${k}</span> ${label}`)
    .join("  ·  ");
}

function datasetByPath(path) {
  return state.entries.find((e) => e.kind === "dataset" && e.path === path)
      || state.pickedMeta?.[path];
}

// --------------------------------------------------------------------- render

function row(cls, cells) {
  const div = document.createElement("div");
  div.className = `row ${cls}`;
  for (const cell of cells) {
    const span = document.createElement("span");
    span.className = cell.cls || "";
    span.textContent = cell.text;
    if (cell.width) span.style.minWidth = cell.width;
    div.appendChild(span);
  }
  return div;
}

function renderPanes() {
  $("pathbar").textContent = state.cwd;

  const parent = $("parent-body");
  parent.innerHTML = "";
  if (state.cwd === state.root) {
    const note = document.createElement("div");
    note.className = "row";
    note.innerHTML = `<span class="grow dim">configured root<br>${state.root}<br><br>Navigation is confined to this tree.</span>`;
    parent.appendChild(note);
  } else {
    for (const entry of state.parentEntries) {
      const here = entry.path === state.cwd;
      const element = row(`${entry.kind} ${here ? "cursor" : ""}`, [
        { text: entry.kind === "folder" ? `${entry.name}/` : entry.name, cls: "grow" },
      ]);
      element.onclick = () => (entry.kind === "folder" ? open(entry.path) : null);
      parent.appendChild(element);
    }
  }

  const current = $("current-body");
  current.innerHTML = "";
  state.entries.forEach((entry, index) => {
    const classes = [entry.kind];
    if (index === state.cursor) classes.push("cursor");
    if (entry.kind === "dataset") {
      classes.push(state.picked.includes(entry.path) ? "marked" : "unmarked");
      if (entry.path === state.reference) classes.push("reference");
      else if (entry.hela) classes.push("hela");
    }
    const cells =
      entry.kind === "folder"
        ? [{ text: `${entry.name}/`, cls: "grow" }]
        : [
            { text: entry.name, cls: "grow" },
            { text: entry.gradient ?? "…", cls: "num dim", width: "5em" },
            { text: entry.volume ?? "…", cls: "num dim", width: "5em" },
          ];
    const element = row(classes.join(" "), cells);
    element.onclick = () => { state.cursor = index; renderPanes(); };
    element.ondblclick = () => activate();
    current.appendChild(element);
  });
  if (!state.entries.length) {
    current.appendChild(row("dim", [{ text: "empty", cls: "grow" }]));
  }

  renderPreview();
  renderSelected();
  keyHints();
}

async function renderPreview() {
  const body = $("preview-body");
  const entry = state.entries[state.cursor];
  body.innerHTML = "";
  if (!entry) return;
  if (entry.kind === "folder") {
    const listing = await api(`/api/ls?path=${encodeURIComponent(entry.path)}`);
    for (const folder of listing.folders) {
      body.appendChild(row("folder", [{ text: `${folder.name}/`, cls: "grow" }]));
    }
    for (const dataset of listing.datasets) {
      body.appendChild(row("dataset", [{ text: dataset.name, cls: "grow" }]));
    }
    if (!listing.folders.length && !listing.datasets.length) {
      body.appendChild(row("dim", [{ text: "empty directory", cls: "grow" }]));
    }
    return;
  }
  if (entry.description === undefined) {
    body.appendChild(row("dim", [{ text: "reading metadata…", cls: "grow" }]));
    await metadataFor(entry);
    if (state.entries[state.cursor] !== entry) return;  // cursor moved on
    body.innerHTML = "";
  }
  const fields = [
    ["Description", entry.description || "unavailable"],
    ["Gradient", entry.gradient],
    ["Volume", entry.volume],
    ["Acquired m/z", entry.mz_range],
    ["analysis.tdf", entry.tdf_size],
    ["analysis.tdf_bin", entry.bin_size],
  ];
  for (const [key, value] of fields) {
    body.appendChild(row("", [
      { text: key, cls: "dim", width: "11em" },
      { text: String(value), cls: "grow" },
    ]));
  }
  body.appendChild(row("", [{ text: entry.path, cls: "grow dim" }]));
}

function renderSelected() {
  const pane = $("selected-pane");
  if (!state.picked.length) { pane.hidden = true; return; }
  pane.hidden = false;
  const body = $("selected-body");
  body.innerHTML = "";

  const withResults = state.ticRows.length > 0;
  const header = [
    { text: "", width: "1.5em" },
    { text: "Path", cls: "grow" },
    { text: "Description", width: "16em" },
    { text: "Gradient", cls: "num", width: "6em" },
    { text: "Volume", cls: "num", width: "6em" },
  ];
  if (withResults) {
    header.push(
      { text: "QQ", cls: "num", width: "9em" },
      { text: "QQ/HeLa", cls: "num", width: "7em" },
      { text: "Q", cls: "num", width: "9em" },
      { text: "Q/HeLa", cls: "num", width: "7em" },
    );
  }
  body.appendChild(row("header", header));

  state.picked.forEach((path) => {
    const meta = state.pickedMeta[path];
    const result = state.ticRows.find((r) => r.path === path);
    const classes = ["dataset"];
    if (path === state.reference) classes.push("reference");
    else if (meta.hela) classes.push("hela");
    const cells = [
      { text: path === state.reference ? "★" : meta.hela ? "H" : "", width: "1.5em" },
      { text: meta.name, cls: "grow" },
      { text: meta.description || "unavailable", width: "16em" },
      { text: meta.gradient, cls: "num", width: "6em" },
      { text: meta.volume, cls: "num", width: "6em" },
    ];
    if (withResults) {
      const pct = (v) => (v === null || v === undefined ? "—" : `${(v * 100).toFixed(2)}%`);
      cells.push(
        { text: result?.qq?.toLocaleString() ?? (result?.error ? "ERROR" : "…"), cls: "num", width: "9em" },
        { text: pct(result?.qq_rel), cls: "num", width: "7em" },
        { text: result?.q?.toLocaleString() ?? "", cls: "num", width: "9em" },
        { text: pct(result?.q_rel), cls: "num", width: "7em" },
      );
    }
    body.appendChild(row(classes.join(" "), cells));
  });
}

// -------------------------------------------------------------------- actions

async function load(path) {
  const listing = await api(`/api/ls?path=${encodeURIComponent(path || "")}`);
  state.cwd = listing.path;
  state.entries = [
    ...listing.folders.map((f) => ({ kind: "folder", ...f })),
    ...listing.datasets.map((d) => ({ kind: "dataset", ...d })),
  ];
  state.cursor = 0;
  state.generation += 1;
  renderPanes();              // draw straight away, with "…" where metadata is missing

  state.parentEntries = [];
  if (listing.parent) {
    const up = await api(`/api/ls?path=${encodeURIComponent(listing.parent)}`);
    state.parentEntries = [
      ...up.folders.map((f) => ({ kind: "folder", ...f })),
      ...up.datasets.map((d) => ({ kind: "dataset", ...d })),
    ];
    renderPanes();
  }
  fillMetadata(state.generation);
}

/* Metadata arrives in small batches after the folder is already on screen, and
   stops as soon as the user has navigated somewhere else. */
async function fillMetadata(generation) {
  const pending = () =>
    state.entries.filter((e) => e.kind === "dataset" && e.description === undefined);
  while (generation === state.generation) {
    const batch = pending().slice(0, 8);
    if (!batch.length) return;
    const { datasets } = await api("/api/meta", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths: batch.map((e) => e.path) }),
    });
    if (generation !== state.generation) return;
    for (const meta of datasets) {
      const entry = state.entries.find((e) => e.path === meta.path);
      if (entry) Object.assign(entry, meta);
      if (state.pickedMeta[meta.path]) state.pickedMeta[meta.path] = meta;
    }
    renderPanes();
  }
}

/* The cursor must never wait for a background batch to reach it. */
async function metadataFor(entry) {
  if (entry.kind !== "dataset" || entry.description !== undefined) return entry;
  const { datasets } = await api("/api/meta", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paths: [entry.path] }),
  });
  Object.assign(entry, datasets[0]);
  return entry;
}

async function open(path) { await load(path); }

async function activate() {
  const entry = state.entries[state.cursor];
  if (!entry) return;
  if (entry.kind === "folder") await open(entry.path);
  else await toggleSelect();
}

async function toggleSelect() {
  const entry = state.entries[state.cursor];
  if (!entry || entry.kind !== "dataset") return;
  await metadataFor(entry);   // can't judge HeLa or usability without it
  if (!entry.usable) {
    setStatus(`Cannot select ${entry.name}: Gradient or Volume is NA`, "error");
    return;
  }
  state.pickedMeta = state.pickedMeta || {};
  const index = state.picked.indexOf(entry.path);
  if (index >= 0) {
    state.picked.splice(index, 1);
    if (state.reference === entry.path) state.reference = null;
  } else {
    state.picked.push(entry.path);
    state.pickedMeta[entry.path] = entry;
    if (!state.reference && entry.hela) state.reference = entry.path;
  }
  // Any change to the batch invalidates results computed for the old one.
  state.fitJob = state.fitLine = state.ticJob = null;
  state.ticRows = [];
  $("fit-section").hidden = true;
  $("chromatogram-section").hidden = true;
  if (state.cursor < state.entries.length - 1) state.cursor += 1;
  renderPanes();
  setStatus(`${state.picked.length} selected`);
}

function readSettings() {
  for (const key of Object.keys(state.settings)) {
    const input = $(key);
    if (input) state.settings[key] = Number(input.value);
  }
}

function settingsPayload() {
  const s = state.settings;
  return {
    mz_min: s.mz_min, mz_max: s.mz_max,
    rt_min: s.rt_min, rt_max: s.rt_max > 0 ? s.rt_max : Infinity,
    min_intensity: s.min_intensity, frame_stride: Math.max(1, s.frame_stride),
  };
}

async function poll(jobId, onUpdate) {
  for (;;) {
    const job = await api(`/api/job/${jobId}`);
    onUpdate(job);
    if (job.done) return job;
    await new Promise((resolve) => setTimeout(resolve, 400));
  }
}

async function startFit() {
  if (!state.reference) { setStatus("No HeLa reference selected", "error"); return; }
  const payload = { dataset: state.reference, settings: settingsPayload() };
  payload.settings.rt_max = payload.settings.rt_max === Infinity ? 1e30 : payload.settings.rt_max;
  state.busy = "fit";
  setStatus("fitting…", "busy");
  const { job } = await api("/api/fit", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  });
  const done = await poll(job, (j) => setStatus(j.message, "busy"));
  state.busy = null;
  if (done.error) { setStatus(done.error, "error"); return; }
  state.fitJob = job;
  state.fitLine = done.line;
  $("fit-section").hidden = false;
  $("fit-caption").textContent =
    `separator  intercept ${done.line.intercept.toFixed(4)} · slope ${done.line.slope.toFixed(6)} · `
    + `${done.frames} MS1 frames · ${done.runtime.toFixed(1)}s`;
  $("fit-actions").innerHTML = `<span class="key">a</span> accept · <span class="key">d</span> discard`;
  const a = done.axes;
  $("fit-plot").innerHTML = `
    <div class="figure">
      <div class="y-axis">
        <span>${a.mobility_max.toFixed(2)}</span>
        <span class="axis-name">1/K0</span>
        <span>${a.mobility_min.toFixed(2)}</span>
      </div>
      <div class="plot-area">
        <img src="/api/plot/charge/${job}.png" alt="dominant charge per m/z and mobility cell">
        <div class="x-axis">
          <span>${a.mz_min.toFixed(0)}</span>
          <span class="axis-name">m/z</span>
          <span>${a.mz_max.toFixed(0)}</span>
        </div>
        <div class="legend">
          <span class="c1">■ 1+</span><span class="c2">■ 2+</span><span class="c3">■ 3+</span>
          <span class="c4">▬ fitted separator</span>
        </div>
      </div>
    </div>`;
  setStatus("fit ready — a to accept, d to discard");
  keyHints();
}

function discardFit() {
  state.fitJob = state.fitLine = null;
  $("fit-section").hidden = true;
  setStatus("fit discarded");
  keyHints();
}

async function acceptFit() {
  if (!state.fitJob) return;
  state.busy = "tic";
  setStatus("splitting TICs…", "busy");
  const { job } = await api("/api/tic", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ fit_job: state.fitJob, datasets: state.picked }),
  });
  state.ticJob = job;
  const done = await poll(job, (j) => {
    state.ticRows = j.results || [];
    setStatus(`${j.message}  ${"▓".repeat(Math.round(j.progress * 20)).padEnd(20, "░")}`, "busy");
    renderSelected();
  });
  state.busy = null;
  state.ticRows = done.results || [];
  renderSelected();
  if (done.error) { setStatus(done.error, "error"); return; }
  $("chromatogram-section").hidden = false;
  $("export-actions").innerHTML = `<span class="key">e</span> export .tsv`;
  const container = $("chromatograms");
  container.innerHTML = "";
  for (const r of state.ticRows) {
    if (r.qq === undefined) continue;
    const block = document.createElement("div");
    block.className = "chrom";
    block.innerHTML =
      `<div class="label">${r.name} — ${r.description}<span class="axis-name"> · x: retention time (min)</span></div>`
      + `<img src="/api/plot/chromatogram/${job}.svg?dataset=${encodeURIComponent(r.path)}" alt="chromatogram">`;
    container.appendChild(block);
  }
  setStatus("done");
  keyHints();
}

function exportTsv() {
  if (!state.ticJob) return;
  window.location = `/api/export/${state.ticJob}.tsv`;
}

// ------------------------------------------------------------------ keyboard

function openSettings() {
  state.modal = true;
  $("settings-modal").hidden = false;
  $("mz_min").focus();
}

function closeSettings(save) {
  if (save) readSettings();
  state.modal = false;
  $("settings-modal").hidden = true;
  setStatus(save ? "settings updated" : "settings unchanged");
}

document.addEventListener("keydown", async (event) => {
  if (state.modal) {
    if (event.key === "Escape") closeSettings(false);
    if (event.key === "Enter") closeSettings(true);
    return;
  }
  if (state.busy) return;

  const key = event.key;
  const last = state.entries.length - 1;
  if (key === "j" || key === "ArrowDown") state.cursor = Math.min(last, state.cursor + 1);
  else if (key === "k" || key === "ArrowUp") state.cursor = Math.max(0, state.cursor - 1);
  else if (key === "g") state.cursor = 0;
  else if (key === "G") state.cursor = Math.max(0, last);
  else if (key === "l" || key === "ArrowRight" || key === "Enter") { await activate(); return; }
  else if (key === "h" || key === "ArrowLeft" || key === "Backspace") {
    if (state.cwd !== state.root) { await open(state.cwd.replace(/\/[^/]+$/, "") || "/"); }
    else setStatus("Already at the configured root");
    return;
  }
  else if (key === " ") { event.preventDefault(); await toggleSelect(); return; }
  else if (key === "s" && state.picked.length) { openSettings(); return; }
  else if (key === "f" && state.picked.length) { await startFit(); return; }
  else if (key === "a" && state.fitLine) { await acceptFit(); return; }
  else if (key === "d" && state.fitLine) { discardFit(); return; }
  else if (key === "e" && state.ticRows.length) { exportTsv(); return; }
  else return;
  event.preventDefault();
  renderPanes();
});

setInterval(() => {
  $("clock").textContent = new Date().toLocaleTimeString();
}, 1000);

(async () => {
  const { root } = await api("/api/root");
  state.root = root;
  state.pickedMeta = {};
  await load(root);
  setStatus("ready");
})();
