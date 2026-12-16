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
  settings: { mz_min: 350, mz_max: 1200, rt_min: 0, rt_max: 0, min_intensity: 30, frame_stride: 1,
              // The Lademengenanpassung inputs. Not analysis arguments: they
              // only decide what the table normalises to and divides by.
              qc_type: "HeLa", qc_amount_ng: 100, target_amount_ng: 200 },
  fitJob: null,
  fitLine: null,
  ticJob: null,
  ticRows: [],
  busy: null,
  modal: false,
  generation: 0,
  pickedMeta: {},
  focusPane: "current",   // "current" | "selected"
  selCursor: 0,
  helaOverride: {},       // path -> bool, when the auto-detection is wrong
  fitInfo: null,
  saveDir: null,          // where the user said to write, the parent of each run
  savedFile: null,        // the file the last run actually wrote
  armNew: false,          // "new analysis" asked once and waiting to be sure
  lastActivity: Date.now(),
  expired: false,
  session: null,
  sessions: null,
};

// Replaced at startup by whatever the config says.
let IDLE_TIMEOUT_MS = 30 * 60 * 1000;
let IDLE_WARNING_MS = 25 * 60 * 1000;

const $ = (id) => document.getElementById(id);
const api = async (url, options) => {
  const response = await fetch(url, options);
  if (!response.ok) throw new Error(`${response.status} ${await response.text()}`);
  return response.json();
};

function bar(fraction, width = 20) {
  const filled = Math.max(0, Math.min(width, Math.round((fraction || 0) * width)));
  return "▓".repeat(filled) + "░".repeat(width - filled) + ` ${Math.round((fraction || 0) * 100)}%`;
}

function setStatus(text, cls = "") {
  $("status").className = cls;
  $("status").textContent = text;
}

function openManual() {
  // A real link click, not window.open: passing a features string makes
  // browsers treat it as a popup, and popup blockers eat it silently.
  const link = document.createElement("a");
  link.href = "/manual";
  link.target = "_blank";
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function actions() {
  const list = [{ key: "?", label: "manual", run: openManual, href: "/manual" }];
  if (state.picked.length) list.push({ key: "s", label: "settings", run: openSettings });
  if (state.picked.some(isHela) && !state.fitLine)
    list.push({ key: "f", label: "estimate charge split", run: startFit, primary: true });
  if (state.fitLine && !state.ticRows.length)
    list.push(
      { key: "a", label: "accept and split TICs", run: acceptFit, primary: true },
      { key: "d", label: "discard fit", run: discardFit },
    );
  if (state.ticRows.length)
    list.push(
      { key: "e", label: "export analysis.xlsx", run: exportTable },
    );
  if (state.picked.length || state.ticRows.length)
    list.push({ key: "N",
                label: state.armNew ? "confirm: discard this batch" : "new analysis",
                run: newAnalysis });
  return list;
}

/* Everything the app binds, in any pane or state - plus "r", which it no
   longer binds but must still swallow: to Vimium and friends r means reload,
   and a reload in the middle of a batch throws the run away. */
const CLAIMED_KEYS = new Set([
  "j", "k", "g", "G", "h", "l", "x", "n", "N", "s", "f", "a", "d", "e", "r", "?",
  " ", "Enter", "Escape", "Backspace", "Delete",
  "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
]);

/* Cursors wrap, as in yazi: up from the first entry lands on the last. */
function wrap(index, delta, count) {
  if (count <= 0) return 0;
  return (index + delta + count) % count;
}

function keyButton(key, label, run, extra = "", href = null) {
  const node = document.createElement(href ? "a" : "button");
  node.className = `action ${extra}`.trim();
  node.innerHTML = `<span class="key">${key}</span> ${label}`;
  if (href) {
    node.href = href;
    node.target = "_blank";
    node.rel = "noopener";
    return node;
  }
  node.onclick = async () => {
    if (state.busy) return;
    try { await run(); } catch (error) { setStatus(String(error), "error"); }
  };
  return node;
}

function renderActions() {
  const container = $("actionbar");
  container.innerHTML = "";
  const available = actions();
  container.hidden = !available.length;
  for (const action of available) {
    container.appendChild(keyButton(
      action.key, action.label, action.run, action.primary ? "primary" : "", action.href
    ));
  }
}

function moveCursor(step) {
  if (state.focusPane === "selected") {
    state.selCursor = wrap(state.selCursor, step, state.picked.length);
    renderPanes();
  } else {
    state.cursor = wrap(state.cursor, step, state.entries.length);
    renderPanes();
    syncCursorMetadata();
  }
}

function goUp() {
  if (state.cwd !== state.root) return open(state.cwd.replace(/\/[^/]+$/, "") || "/");
  setStatus("Already at the configured root");
}

function focusPane(which) {
  state.focusPane = which;
  renderPanes();
}

/* Every key the UI advertises is also a button, for anyone who would rather
   click - or whose browser has already claimed that key. */
function keyHints() {
  const bar = $("keys");
  bar.innerHTML = "";
  const nav = state.focusPane === "selected"
    ? [["k ↑", "up", () => moveCursor(-1)],
       ["j ↓", "down", () => moveCursor(1)],
       ["space", "toggle HeLa", toggleHela],
       ["Enter", "reference", chooseReference],
       ["x", "remove", removeSelected],
       ["Ctrl+↑", "files", () => focusPane("current")]]
    : [["k ↑", "up", () => moveCursor(-1)],
       ["j ↓", "down", () => moveCursor(1)],
       ["l →", "open", activate],
       ["h ←", "parent", goUp],
       ["space", "select", toggleSelect]];
  if (state.picked.length && state.focusPane === "current") {
    nav.push(["Ctrl+↓", ":selected:", () => focusPane("selected")]);
  }
  for (const [key, label, run] of nav) bar.appendChild(keyButton(key, label, run, "nav"));
}

/* "Is this a QC run?" is a substring test on the description, the same one
   the Lademengenanpassung sheet made with AVERAGEIF - so changing QC type in
   settings changes what the batch normalises to, here and in the workbook. */
function isQc(description) {
  const needle = (state.settings.qc_type || "HeLa").trim().toLowerCase();
  return Boolean(needle) && String(description || "").toLowerCase().includes(needle);
}

function isHela(path) {
  if (path in state.helaOverride) return state.helaOverride[path];
  return isQc((state.pickedMeta[path] || datasetByPath(path) || {}).description);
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
    if (cell.ch) {
      // A fixed basis, not a minimum: a long number must not shove the
      // columns after it and knock the rows out of line with each other.
      // .cell clips, so a value too long for its column cannot be drawn
      // over the one beside it.
      span.classList.add("cell");
      span.style.flex = `0 0 ${cell.ch}ch`;
      span.style.maxWidth = `${cell.ch}ch`;
      if (cell.text) span.title = cell.text;
      if (cell.title) span.title = cell.title;
    } else if (cell.width) {
      span.style.minWidth = cell.width;
    }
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
    note.className = "note";
    note.innerHTML =
      `configured root<br><span class="root-path">${state.root}</span>`
      + `<br><br>Navigation is confined to this tree.`;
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
    if (index === state.cursor && state.focusPane === "current") classes.push("cursor");
    if (entry.kind === "dataset") {
      classes.push(state.picked.includes(entry.path) ? "marked" : "unmarked");
      if (entry.path === state.reference) classes.push("reference");
      else if (isQc(entry.description)) classes.push("hela");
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
    element.onclick = () => {
      state.focusPane = "current";
      state.cursor = index;
      renderPanes();
      syncCursorMetadata();
    };
    element.ondblclick = () => activate();
    current.appendChild(element);
  });
  if (!state.entries.length) {
    current.appendChild(row("dim", [{ text: "empty", cls: "grow" }]));
  }

  renderPreview();
  renderFitPane();
  renderView();
  renderActions();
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
    // syncCursorMetadata() is fetching this row; it repaints when it lands.
    body.appendChild(row("dim", [{ text: "reading metadata…", cls: "grow" }]));
    return;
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

function renderSelectedInto(body) {
  if (!state.picked.length) return;
  const withResults = state.ticRows.length > 0;
  const pct = (v) => (v === null || v === undefined ? "—" : `${(v * 100).toFixed(2)}%`);

  const columns = ["", "Path", "Description", "Gradient", "Volume"];
  if (withResults) columns.push("QQ", "QQ / HeLa", "Q", "Q / HeLa", "MM Inj. V (µl)");

  const bodyRows = state.picked.map((path) => {
    // Never let one unknown row throw and take the whole render with it.
    const meta = state.pickedMeta[path] || { name: path.split("/").pop(), description: "…" };
    const result = state.ticRows.find((r) => r.path === path);
    const hela = isHela(path);
    const cells = [
      path === state.reference ? "★" : hela ? "H" : "",
      meta.name,
      meta.description || "unavailable",
      meta.gradient ?? "…",
      meta.volume ?? "…",
    ];
    if (withResults) {
      cells.push(
        result?.qq?.toLocaleString() ?? (result?.error ? "ERROR" : "…"),
        pct(result?.qq_rel),
        result?.q?.toLocaleString() ?? "…",
        pct(result?.q_rel),
        // What to inject next time, the Lademengenanpassung sheet's one output.
        result?.mm_volume != null ? result.mm_volume.toFixed(2) : "—",
      );
    }
    return { path, meta, hela, cells };
  });

  // Every column is as wide as its widest value, header included, so the
  // header and all the rows share one geometry whatever the numbers say.
  const widths = columns.map((name, index) =>
    Math.max(name.length, ...bodyRows.map((r) => String(r.cells[index] ?? "").length)) + 1
  );
  widths[2] = Math.min(widths[2], 44);   // a very long one must not push the numbers away
  const numeric = (index) => index >= 3;

  // The headers stay short; hovering one says which region it sums.
  const headerTitles = {
    "QQ": "QQ: multiply charged (2+, 3+) - TIC below the separator",
    "QQ / HeLa": "QQ as a share of the HeLa QC average",
    "Q": "Q: singly charged (1+) - TIC above the separator",
    "Q / HeLa": "Q as a share of the HeLa QC average",
  };
  body.appendChild(row("header", columns.map((text, index) => ({
    text, ch: widths[index], cls: numeric(index) ? "num" : "", title: headerTitles[text],
  }))));

  bodyRows.forEach(({ path, hela, cells }, index) => {
    const classes = ["dataset"];
    if (index === state.selCursor && state.focusPane === "selected") classes.push("cursor");
    if (path === state.reference) classes.push("reference");
    else if (hela) classes.push("hela");
    const element = row(classes.join(" "), cells.map((text, column) => ({
      text, ch: widths[column], cls: numeric(column) ? "num" : "",
    })));
    element.onclick = () => {
      state.focusPane = "selected";
      state.selCursor = index;
      renderPanes();
    };
    element.ondblclick = () => chooseReference();
    body.appendChild(element);
  });
  $("current-pane").classList.toggle("focused", state.focusPane === "current");
}

// -------------------------------------------------------------------- actions

/* Actions on the :selected: worklist itself. */

function selectedPath() {
  return state.picked[state.selCursor];
}

function invalidateResults() {
  state.fitJob = state.fitLine = state.ticJob = state.fitInfo = null;
  state.ticRows = [];
  renderFitPane();
  renderView();
}

function removeSelected() {
  const path = selectedPath();
  if (path === undefined) return;
  state.picked.splice(state.selCursor, 1);
  delete state.pickedMeta[path];
  if (state.reference === path) state.reference = null;
  state.selCursor = Math.max(0, Math.min(state.selCursor, state.picked.length - 1));
  if (!state.picked.length) state.focusPane = "current";
  invalidateResults();
  renderPanes();
  setStatus(`${state.picked.length} selected`);
}

function toggleHela() {
  const path = selectedPath();
  if (path === undefined) return;
  const next = !isHela(path);
  state.helaOverride[path] = next;
  if (!next && state.reference === path) state.reference = null;
  invalidateResults();
  renderPanes();
  setStatus(next ? "marked as HeLa" : "no longer a HeLa");
}

function chooseReference() {
  const path = selectedPath();
  if (path === undefined) return;
  if (!isHela(path)) {
    setStatus("Space enables a HeLa; Enter selects it for fitting", "error");
    return;
  }
  state.reference = path;
  invalidateResults();
  renderPanes();
  setStatus(`fitting reference: ${state.pickedMeta[path].name}`);
}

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
  syncCursorMetadata();
}

/* The only datasets ever read are the one under the cursor and the ones put
   into :selected:. Nothing is read for rows merely on screen. */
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

async function syncCursorMetadata() {
  const entry = state.entries[state.cursor];
  if (!entry || entry.kind !== "dataset" || entry.description !== undefined) return;
  const generation = state.generation;
  await metadataFor(entry);
  // Ignore it if the user has moved on; otherwise repaint once, now that this
  // one row knows its gradient and volume.
  if (generation === state.generation && state.entries[state.cursor] === entry) renderPanes();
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
    if (!state.reference && isQc(entry.description)) state.reference = entry.path;
  }
  // Any change to the batch invalidates results computed for the old one.
  state.fitJob = state.fitLine = state.ticJob = state.fitInfo = null;
  state.ticRows = [];
  renderFitPane();
  renderView();
  if (state.cursor < state.entries.length - 1) state.cursor += 1;
  renderPanes();
  setStatus(`${state.picked.length} selected`);
}

function readSettings() {
  for (const key of Object.keys(state.settings)) {
    const input = $(key);
    if (!input) continue;
    state.settings[key] =
      input.type === "number" ? Number(input.value) : input.value.trim();
  }
}

/* Kept out of settingsPayload: charge_regions is called with those keys as
   arguments, and would not know what to do with an amount in nanograms. */
function injectionPayload() {
  const s = state.settings;
  return {
    qc_type: s.qc_type || "HeLa",
    qc_amount_ng: s.qc_amount_ng,
    target_amount_ng: s.target_amount_ng,
  };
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
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
}

async function startFit() {
  if (!state.reference) {
    // A HeLa marked in :selected: after the fact never became the reference.
    const helas = state.picked.filter(isHela);
    if (helas.length === 1) state.reference = helas[0];
    else if (helas.length > 1) {
      setStatus("Several HeLa runs — highlight one in :selected: and press Enter", "error");
      return;
    } else {
      setStatus("No HeLa among the selected datasets — mark one with space in :selected:", "error");
      return;
    }
  }
  const payload = { dataset: state.reference, settings: settingsPayload() };
  payload.settings.rt_max = payload.settings.rt_max === Infinity ? 1e30 : payload.settings.rt_max;
  state.busy = "fit";
  setStatus("fitting…", "busy");
  let done;
  try {
    const { job: started } = await api("/api/fit", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    var job = started;
    done = await poll(job, (j) => setStatus(`${bar(j.progress)}  ${j.message}`, "busy"));
  } finally {
    state.busy = null;   // a failed request must not wedge every other key
  }
  if (done.error) { setStatus(done.error, "error"); return; }
  state.fitJob = job;
  state.fitLine = done.line;
  state.fitInfo = {
    job, line: done.line, frames: done.frames, runtime: done.runtime, axes: done.axes,
  };
  renderFitPane();        // the picture lives in the top row, not in a tab
  renderView();
  setStatus("fit ready");
  renderActions();
  keyHints();
}

function discardFit() {
  state.fitJob = state.fitLine = state.fitInfo = null;
  renderFitPane();
  renderView();
  setStatus("fit discarded");
  renderActions();
  keyHints();
}

async function acceptFit() {
  if (!state.fitJob) return;
  state.busy = "tic";
  setStatus("splitting TICs…", "busy");
  let job, done;
  try {
    ({ job } = await api("/api/tic", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fit_job: state.fitJob, datasets: state.picked,
                             save_dir: state.saveDir, injection: injectionPayload() }),
    }));
    state.ticJob = job;
    done = await poll(job, (j) => {
      state.ticRows = j.results || [];
      setStatus(`${bar(j.progress)}  ${j.message}`, "busy");
      renderView();
    });
  } finally {
    state.busy = null;
  }
  state.ticRows = done.results || [];
  renderView();
  if (done.error) { setStatus(done.error, "error"); return; }
  if (done.saved && done.saved.length) {
    // The server makes a timestamped folder inside the chosen one; report
    // that, not the parent the user picked.
    state.savedFile = done.saved[0];
    setStatus(`done · saved to ${state.savedFile}`);
  } else {
    setStatus("done");
  }
  renderActions();
  keyHints();
}

/* Start over without reloading the page: the picks, the fit and the results
   go, the folder and the settings stay. The batch is dropped on the server
   too - that is where the memory is, a run holding every frame of every
   dataset. Results nobody wrote to a folder take a second press to discard. */
async function newAnalysis() {
  if (state.ticRows.length && !state.savedFile && !state.armNew) {
    state.armNew = true;
    renderActions();
    setStatus("this batch was never written to a folder \u2014 press N again to discard it",
              "error");
    return;
  }
  const jobs = [state.fitJob, state.ticJob].filter(Boolean);
  if (jobs.length) {
    try {
      await api("/api/jobs/release", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jobs }),
      });
    } catch (error) { /* it goes when the session does, either way */ }
  }
  Object.assign(state, {
    picked: [], reference: null, helaOverride: {}, pickedMeta: {},
    fitJob: null, fitLine: null, fitInfo: null,
    ticJob: null, ticRows: [], savedFile: null,
    selCursor: 0, focusPane: "current", armNew: false,
  });
  renderPanes();
  renderView();
  renderActions();
  keyHints();
  setStatus("new analysis \u2014 the batch is cleared; the folder and settings are kept");
}

/* One export, one file: the workbook holds the table, the separator, the
   chromatograms as charts and every number behind them, so there is nothing
   left for a second button to offer. */
function exportTable() {
  if (!state.ticJob) return;
  window.location = `/api/export/${state.ticJob}.xlsx`;
}

/* The bottom row is the worklist and nothing else. The chromatograms used to
   be a tab beside it; they are charts in the workbook now, drawn from every
   frame, so a second copy of them on the page was one to keep in step for no
   one's benefit. */
function renderView() {
  const panel = $("view-panel");
  const showing = state.picked.length > 0;
  panel.hidden = !showing;
  // Nothing below means no row at all - a remembered height must not reserve
  // a band of empty space.
  $("lower").hidden = !showing;
  $("row-split").hidden = !showing;
  if (!showing) return;

  $("view-tabs").textContent = ":selected:";
  const body = $("view-body");
  body.innerHTML = "";
  renderSelectedInto(body);
  panel.classList.toggle("focused", state.focusPane === "selected");
}

/* The fit has a pane of its own in the top row now, beside the file panes. */
function renderFitPane() {
  const pane = $("fit-pane");
  pane.hidden = !state.fitInfo;
  $("fit-split").hidden = !state.fitInfo;
  if (!state.fitInfo) return;
  renderFit($("fit-body"));
}

function renderFit(body) {
  // Measured after the picture arrives: before that it has no natural size.
  setTimeout(() => {
    const image = document.querySelector("#fit-body img");
    if (image) image.addEventListener("load", fitFigureToPane, { once: true });
  }, 0);
  const { job, line, frames, runtime, axes } = state.fitInfo;
  body.innerHTML = `
    <div class="caption">separator  intercept ${line.intercept.toFixed(4)} ·
      slope ${line.slope.toFixed(6)} · ${frames} MS1 frames · ${runtime.toFixed(1)}s</div>
    <div class="figure">
      <div class="y-axis">
        <span>${axes.mobility_max.toFixed(2)}</span>
        <span class="axis-name">1/K0</span>
        <span>${axes.mobility_min.toFixed(2)}</span>
      </div>
      <div class="plot-area">
        <img src="/api/plot/charge/${job}.png" alt="dominant charge per m/z and mobility cell">
        <div class="x-axis">
          <span>${axes.mz_min.toFixed(0)}</span>
          <span class="axis-name">m/z</span>
          <span>${axes.mz_max.toFixed(0)}</span>
        </div>
        <div class="legend">
          <span class="c1">■ 1+</span><span class="c2">■ 2+</span><span class="c3">■ 3+</span>
          <span class="c4">▬ separator: Q above, QQ below</span>
        </div>
      </div>
    </div>`;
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
  if (picker.open) { await pickerKey(event); return; }
  if (state.modal) {
    if (event.key === "Escape") closeSettings(false);
    if (event.key === "Enter") closeSettings(true);
    return;
  }
  if (state.busy) return;
  const key = event.key;

  // Any other key cancels an armed "new analysis": a stray keystroke now must
  // not count as the confirmation for something pressed a minute ago.
  if (state.armNew && key !== "N") { state.armNew = false; renderActions(); }

  // Claim every key we act on, so neither the browser nor a keyboard
  // extension also acts on it - "x" is close-tab in Vimium and friends.
  const mine = () => { event.preventDefault(); event.stopPropagation(); };

  if (event.ctrlKey && (key === "ArrowDown" || key === "ArrowUp")) {
    mine();
    if (key === "ArrowDown" && state.picked.length) state.focusPane = "selected";
    if (key === "ArrowUp") state.focusPane = "current";
    renderPanes();
    return;
  }
  if (event.ctrlKey || event.metaKey || event.altKey) return;  // leave real browser shortcuts alone

  // Claim every key this app uses ANYWHERE, before working out whether the
  // pane with focus happens to act on it. A key that falls through reaches
  // the browser, and in Vimium-style extensions "x" closes the tab - which
  // is exactly what happened when x was pressed outside :selected:.
  if (CLAIMED_KEYS.has(key)) mine();
  if (key === "x" && state.focusPane !== "selected") {
    setStatus("x removes a row from :selected: — Ctrl+↓ moves there first");
    return;
  }

  // Keys that work whichever pane has focus, from the same table as the buttons.
  const action = actions().find((candidate) => candidate.key === key);
  if (action) {
    mine();
    try { await action.run(); } catch (error) { setStatus(String(error), "error"); }
    return;
  }

  if (state.focusPane === "selected") {
    const lastRow = state.picked.length - 1;
    if (key === "j" || key === "ArrowDown") state.selCursor = wrap(state.selCursor, 1, state.picked.length);
    else if (key === "k" || key === "ArrowUp") state.selCursor = wrap(state.selCursor, -1, state.picked.length);
    else if (key === "g") state.selCursor = 0;
    else if (key === "G") state.selCursor = Math.max(0, lastRow);
    else if (key === " ") { mine(); toggleHela(); return; }
    else if (key === "Enter") { mine(); chooseReference(); return; }
    else if (key === "x" || key === "Delete") { mine(); removeSelected(); return; }
    else if (key === "h" || key === "ArrowLeft") { state.focusPane = "current"; }
    else return;
    mine();
    renderPanes();
    return;
  }

  const last = state.entries.length - 1;
  if (key === "j" || key === "ArrowDown") state.cursor = wrap(state.cursor, 1, state.entries.length);
  else if (key === "k" || key === "ArrowUp") state.cursor = wrap(state.cursor, -1, state.entries.length);
  else if (key === "g") state.cursor = 0;
  else if (key === "G") state.cursor = Math.max(0, last);
  else if (key === "l" || key === "ArrowRight" || key === "Enter") { mine(); await activate(); return; }
  else if (key === "h" || key === "ArrowLeft" || key === "Backspace") {
    mine();
    if (state.cwd !== state.root) { await open(state.cwd.replace(/\/[^/]+$/, "") || "/"); }
    else setStatus("Already at the configured root");
    return;
  }
  else if (key === " ") { mine(); await toggleSelect(); return; }
  else return;
  mine();
  renderPanes();
  syncCursorMetadata();
});

/* --------------------------------------------------------------- splitters */

const LAYOUT_KEY = "tickytickerweb.layout";

function readLayout() {
  try { return JSON.parse(localStorage.getItem(LAYOUT_KEY)) || {}; }
  catch (error) { return {}; }
}

function writeLayout(layout) {
  try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout)); }
  catch (error) { /* a browser that refuses storage still resizes, just forgets */ }
}

function applyLayout() {
  const layout = readLayout();
  if (layout.lower) setLowerHeight(layout.lower);
  for (const [id, weight] of Object.entries(layout.panes || {})) {
    const pane = document.getElementById(id);
    if (pane) pane.style.flex = `${weight} 1 0`;
  }
}

/* Sizes are kept as proportions, never pixels: a window moved to another
   screen, or just resized, then keeps the same shares of whatever room it
   now has instead of overflowing or leaving a gap. The browser does the
   rescaling - grow weights for the columns, vh for the row - so there is
   nothing to recompute when the window changes. */
function setLowerHeight(fraction) {
  const lower = $("lower");
  lower.style.flex = `0 0 ${Math.max(8, Math.min(70, fraction))}vh`;
  lower.style.maxHeight = "none";
  lower.style.minHeight = "0";
}

function paneWeights() {
  const panes = [...document.querySelectorAll("#panes > .pane")].filter((p) => !p.hidden);
  return new Map(panes.map((p) => [p, p.getBoundingClientRect().width]));
}

function storePanes() {
  const layout = readLayout();
  layout.panes = {};
  for (const [pane, width] of paneWeights()) layout.panes[pane.id] = Math.round(width);
  writeLayout(layout);
}

function initSplitters() {
  for (const handle of document.querySelectorAll("#panes .vsplit")) {
    handle.addEventListener("mousedown", (event) => {
      const before = handle.previousElementSibling;
      const after = [...document.querySelectorAll("#panes > .pane")]
        .find((p) => !p.hidden && p.compareDocumentPosition(handle) & Node.DOCUMENT_POSITION_PRECEDING);
      if (!before || !after) return;
      event.preventDefault();
      for (const [pane, width] of paneWeights()) pane.style.flex = `${width} 1 0`;
      const startX = event.clientX;
      const startBefore = before.getBoundingClientRect().width;
      const startAfter = after.getBoundingClientRect().width;
      handle.classList.add("dragging");
      document.body.classList.add("resizing");

      const move = (e) => {
        const delta = Math.max(-startBefore + 80, Math.min(startAfter - 80, e.clientX - startX));
        // Total weight is unchanged, so the panes track the pointer exactly.
        before.style.flex = `${startBefore + delta} 1 0`;
        after.style.flex = `${startAfter - delta} 1 0`;
      };
      const stop = () => {
        document.removeEventListener("mousemove", move);
        document.removeEventListener("mouseup", stop);
        handle.classList.remove("dragging");
        document.body.classList.remove("resizing");
        storePanes();
      };
      document.addEventListener("mousemove", move);
      document.addEventListener("mouseup", stop);
    });
    handle.addEventListener("dblclick", () => {
      for (const pane of document.querySelectorAll("#panes > .pane")) pane.style.flex = "";
      const layout = readLayout();
      delete layout.panes;
      writeLayout(layout);
    });
  }

  const row = $("row-split");
  row.addEventListener("mousedown", (event) => {
    event.preventDefault();
    const lower = $("lower");
    const startY = event.clientY;
    const startHeight = lower.getBoundingClientRect().height;
    row.classList.add("dragging");
    document.body.classList.add("resizing");

    const move = (e) => {
      const height = Math.max(60, Math.min(window.innerHeight - 220, startHeight - (e.clientY - startY)));
      setLowerHeight(height / window.innerHeight * 100);
    };
    const stop = () => {
      document.removeEventListener("mousemove", move);
      document.removeEventListener("mouseup", stop);
      row.classList.remove("dragging");
      document.body.classList.remove("resizing");
      const layout = readLayout();
      layout.lower = lower.getBoundingClientRect().height / window.innerHeight * 100;
      writeLayout(layout);
    };
    document.addEventListener("mousemove", move);
    document.addEventListener("mouseup", stop);
  });
  row.addEventListener("dblclick", () => {
    const lower = $("lower");
    lower.style.flex = "";
    lower.style.maxHeight = "";
    lower.style.minHeight = "";
    const layout = readLayout();
    delete layout.lower;
    writeLayout(layout);
  });
}

/* A plot has a shape of its own - the charge separator is taller than it is
   wide - and squashing it to whatever the pane happens to be makes it hard
   to read. So the pane follows the
   picture: it takes the width that shows it at its own proportions within
   the row, rather than the picture being stretched to fill the column. */
function fitFigureToPane() {
  const pane = $("fit-pane");
  const image = document.querySelector("#fit-body img");
  const figure = document.querySelector("#fit-body .figure");
  if (pane.hidden || !image || !figure || !image.naturalWidth) return;

  figure.style.maxHeight = "";          // measure the room, not last time's answer
  const ratio = image.naturalWidth / image.naturalHeight;
  const visible = [...document.querySelectorAll("#panes > .pane")].filter((p) => !p.hidden);
  const widths = new Map(visible.map((p) => [p, p.getBoundingClientRect().width]));
  const total = [...widths.values()].reduce((sum, w) => sum + w, 0);
  const box = image.getBoundingClientRect();
  if (!box.height || !total) return;

  // Everything in the pane that is not the picture: axis labels, padding.
  const furniture = widths.get(pane) - box.width;
  const extra = figure.getBoundingClientRect().height - box.height;   // x axis, legend
  let target = widths.get(pane);

  if (!(readLayout().panes || {})["fit-pane"]) {     // unless they chose a width
    const wanted = box.height * ratio + furniture;
    target = Math.max(total * 0.15, Math.min(total * 0.45, wanted));
    if (Math.abs(target - widths.get(pane)) >= 8) {
      const rest = total - widths.get(pane);         // others keep their shares
      const scale = rest > 0 ? (total - target) / rest : 1;
      for (const [other, width] of widths) {
        other.style.flex = other === pane ? `${target} 1 0` : `${width * scale} 1 0`;
      }
    } else {
      target = widths.get(pane);
    }
  }

  // Whatever width the pane ends up with - capped, or one they dragged - the
  // picture gives up height rather than its shape. Fitting the row is what
  // keeps it readable; a tall thin slice of it is not.
  const allowed = (target - furniture) / ratio;
  if (allowed < box.height) figure.style.maxHeight = `${Math.round(allowed + extra)}px`;
}

/* ------------------------------------------------------------- inactivity */

function markActivity() {
  if (state.expired) return;
  state.lastActivity = Date.now();
}
for (const name of ["keydown", "mousedown", "wheel", "touchstart"]) {
  document.addEventListener(name, markActivity, true);
}

async function expireSession() {
  state.expired = true;
  const jobs = [state.fitJob, state.ticJob].filter(Boolean);
  try {
    await api("/api/session/end", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ jobs, session: state.session }),
    });
  } catch (error) { /* the server times it out anyway */ }
  state.session = null;
  const rows = state.ticRows.filter((r) => r.qq !== undefined);
  const minutes = Math.round(IDLE_TIMEOUT_MS / 60000);
  $("idle-body").innerHTML = rows.length
    ? `<div class="hint">No activity for ${minutes} minutes. Your last results:</div>`
      + `<table class="idle-table"><tr><th>dataset</th><th>QQ</th><th>QQ/HeLa</th>`
      + `<th>Q</th><th>Q/HeLa</th></tr>`
      + rows.map((r) => `<tr><td>${r.name}</td><td>${r.qq.toLocaleString()}</td>`
          + `<td>${r.qq_rel === null ? "—" : (r.qq_rel * 100).toFixed(2) + "%"}</td>`
          + `<td>${r.q.toLocaleString()}</td>`
          + `<td>${r.q_rel === null ? "—" : (r.q_rel * 100).toFixed(2) + "%"}</td></tr>`).join("")
      + `</table>`
      + (state.savedFile
          ? `<div class="hint">Written to <span class="path">${state.savedFile}</span></div>`
          : state.saveDir
            ? `<div class="hint">Nothing was written yet; results were set to go to ${state.saveDir}</div>`
            : "")
    : `<div class="hint">No activity for ${minutes} minutes. Nothing was calculated.</div>`;
  $("idle-modal").hidden = false;
}

function tickIdle() {
  if (state.expired) return;
  const idle = Date.now() - state.lastActivity;
  const left = Math.max(0, IDLE_TIMEOUT_MS - idle);
  if (state.busy) {               // work in progress counts as being there
    state.lastActivity = Date.now();
    $("idle").textContent = "busy · idle timer paused";
    return;
  }
  if (left === 0) { expireSession(); return; }
  const minutes = Math.floor(left / 60000);
  const seconds = Math.floor((left % 60000) / 1000);
  const text = `idle timeout in ${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
  $("idle").textContent = text;
  $("idle").className = idle >= IDLE_WARNING_MS ? "idle warn" : "idle";
}

setInterval(() => {
  $("clock").textContent = new Date().toLocaleTimeString();
  tickIdle();
}, 1000);

$("idle-restart").onclick = () => window.location.reload();

/* ------------------------------------------------- where results are saved */

/* The save picker is the same three-pane, keyboard-driven browser as the main
   window, restricted to the results tree - plus a way to make a folder. */

const picker = {
  open: false, cwd: null, root: null, dirs: [], files: [],
  parentDirs: [], cursor: 0, writable: false, naming: false, token: 0,
};

async function showSavePicker(path) {
  // A move is a round trip. If the dialog is dismissed while one is in
  // flight, the arriving listing must not put it back on screen.
  const token = ++picker.token;
  const listing = await api(`/api/dirs${path ? `?path=${encodeURIComponent(path)}` : ""}`);
  if (token !== picker.token) return;
  picker.open = true;
  picker.cwd = listing.path;
  picker.root = listing.root;
  picker.dirs = listing.dirs;
  picker.files = listing.files || [];
  picker.writable = listing.writable;
  picker.cursor = 0;
  picker.parentDirs = [];
  if (listing.parent) {
    const up = await api(`/api/dirs?path=${encodeURIComponent(listing.parent)}`);
    if (token !== picker.token) return;
    picker.parentDirs = up.dirs;
  }
  $("save-modal").hidden = false;
  picker.naming = false;              // a half-typed name does not survive a move
  $("new-folder").hidden = true;
  $("pick-new").onclick = () => startNaming();
  $("pick-save").onclick = () => {
    if (picker.writable) closePicker(picker.cwd);
    else $("save-note").textContent = "this folder is not writable — choose another";
  };
  $("pick-skip").onclick = () => closePicker(null);
  renderPicker();
}

function renderPicker() {
  $("save-path").textContent = picker.cwd;
  $("save-note").textContent = picker.writable
    ? "" : "this folder is not writable — choose another";
  const keys = $("save-keys");
  keys.innerHTML = "";
  const step = (delta) => {
    picker.cursor = wrap(picker.cursor, delta, picker.dirs.length);
    renderPicker();
  };
  const nav = [
    ["k ↑", "up", () => step(-1)],
    ["j ↓", "down", () => step(1)],
    ["l →", "open", () => {
      const entry = picker.dirs[picker.cursor];
      if (entry) return showSavePicker(entry.path);
    }],
    ["h ←", "parent", () => {
      if (picker.cwd !== picker.root) {
        return showSavePicker(picker.cwd.replace(/\/[^/]+$/, "") || "/");
      }
    }],
  ];
  for (const [key, label, run] of nav) keys.appendChild(keyButton(key, label, run, "nav"));

  const parent = $("save-parent");
  parent.innerHTML = "";
  if (picker.cwd === picker.root) {
    const note = document.createElement("div");
    note.className = "note";
    note.innerHTML = `results root<br><span class="root-path">${picker.root}</span>`;
    parent.appendChild(note);
  } else {
    for (const entry of picker.parentDirs) {
      const here = entry.path === picker.cwd;
      const element = row(`folder ${here ? "cursor" : ""}`, [{ text: `${entry.name}/`, cls: "grow" }]);
      element.onclick = () => showSavePicker(entry.path);
      parent.appendChild(element);
    }
  }

  const list = $("save-dirs");
  list.innerHTML = "";
  picker.dirs.forEach((entry, index) => {
    const element = row(`folder ${index === picker.cursor ? "cursor" : ""}`,
                        [{ text: `${entry.name}/`, cls: "grow" }]);
    element.onclick = () => { picker.cursor = index; renderPicker(); };
    element.ondblclick = () => showSavePicker(entry.path);
    list.appendChild(element);
  });
  if (!picker.dirs.length) {
    list.appendChild(row("dim", [{ text: "no sub-folders — n makes one", cls: "grow" }]));
  }

  const preview = $("save-preview");
  preview.innerHTML = "";
  const highlighted = picker.dirs[picker.cursor];
  if (highlighted) {
    preview.appendChild(row("dim", [{ text: `${highlighted.name}/`, cls: "grow" }]));
    previewFolder(highlighted.path, preview);
  } else {
    for (const name of picker.files) preview.appendChild(row("", [{ text: name, cls: "grow" }]));
    if (!picker.files.length) preview.appendChild(row("dim", [{ text: "empty", cls: "grow" }]));
  }
}

async function previewFolder(path, into) {
  const listing = await api(`/api/dirs?path=${encodeURIComponent(path)}`);
  if (!picker.open) return;
  into.innerHTML = "";
  for (const entry of listing.dirs) into.appendChild(row("folder", [{ text: `${entry.name}/`, cls: "grow" }]));
  for (const name of listing.files || []) into.appendChild(row("", [{ text: name, cls: "grow" }]));
  if (!listing.dirs.length && !(listing.files || []).length) {
    into.appendChild(row("dim", [{ text: "empty", cls: "grow" }]));
  }
}

function renderSessions(active, max) {
  if (active === undefined) return;
  state.sessions = { active, max };
  const element = $("sessions");
  element.textContent = `${active}/${max} sessions`;
  element.className = active >= max ? "sessions full" : "sessions";
}

/* Checking in both keeps this session counted and refreshes the number of
   other people in the app. */
async function pingSession() {
  if (!state.session || state.expired) return;
  try {
    const info = await api("/api/session/ping", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session: state.session }),
    });
    renderSessions(info.active, info.max);
    if (!info.alive) {            // the server forgot us - we were gone too long
      state.session = null;
      expireSession();
    }
  } catch (error) { /* a blip should not end the session */ }
}

function renderSaveDir() {
  const element = $("savedir");
  element.innerHTML = state.saveDir
    ? `saving to <span class="path">${state.saveDir}</span>`
    : `<span class="none">not saving</span> · downloads only`;
  element.title = state.saveDir
    ? `results are written to ${state.saveDir} — click to change`
    : "results stay in the browser — click to choose a folder";
  element.onclick = () => { if (!state.busy) showSavePicker(state.saveDir || undefined); };
}

function closePicker(chosen) {
  picker.token += 1;          // abandon any listing still on its way
  picker.open = false;
  picker.naming = false;
  $("new-folder").hidden = true;
  $("save-modal").hidden = true;
  state.saveDir = chosen;
  state.savedFile = null;
  renderSaveDir();
  setStatus(chosen ? `results will be saved to ${chosen}`
                   : "results stay in the browser — use the export buttons");
}

function startNaming() {
  picker.naming = true;
  $("new-folder").hidden = false;
  const input = $("new-folder-name");
  input.value = "";
  input.focus();
}

async function createFolder() {
  const name = $("new-folder-name").value.trim();
  if (!name) { picker.naming = false; $("new-folder").hidden = true; return; }
  try {
    const { path } = await api("/api/mkdir", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ parent: picker.cwd, name }),
    });
    picker.naming = false;
    $("new-folder").hidden = true;
    await showSavePicker(path);          // step into what was just made
  } catch (error) {
    $("save-note").textContent = String(error).replace(/^Error:\s*/, "");
  }
}

async function pickerKey(event) {
  const key = event.key;
  // As in the main handler: claim what we act on, so neither the browser nor
  // a keyboard extension gets a second go at it.
  const mine = () => { event.preventDefault(); event.stopPropagation(); };

  if (picker.naming) {
    if (key === "Enter") { mine(); await createFolder(); }
    else if (key === "Escape") { mine(); picker.naming = false; $("new-folder").hidden = true; }
    return;   // every other key belongs to the text box
  }
  const last = picker.dirs.length - 1;
  if (key === "j" || key === "ArrowDown") picker.cursor = wrap(picker.cursor, 1, picker.dirs.length);
  else if (key === "k" || key === "ArrowUp") picker.cursor = wrap(picker.cursor, -1, picker.dirs.length);
  else if (key === "g") picker.cursor = 0;
  else if (key === "G") picker.cursor = Math.max(0, last);
  else if (key === "l" || key === "ArrowRight" || key === "Enter") {
    const entry = picker.dirs[picker.cursor];
    if (entry) { mine(); await showSavePicker(entry.path); }
    return;
  }
  else if (key === "h" || key === "ArrowLeft" || key === "Backspace") {
    mine();
    if (picker.cwd !== picker.root) await showSavePicker(picker.cwd.replace(/\/[^/]+$/, "") || "/");
    return;
  }
  else if (key === "n") { mine(); startNaming(); return; }
  else if (key === "s") {
    mine();
    if (picker.writable) closePicker(picker.cwd);
    else $("save-note").textContent = "this folder is not writable — choose another";
    return;
  }
  else if (key === "Escape") { mine(); closePicker(null); return; }
  else return;
  mine();
  renderPicker();
}

(async () => {
  // Anything thrown in here used to vanish into an unhandled rejection,
  // taking the rest of startup with it in silence.
  try {
    let started;
    try {
      started = await api("/api/session/start", { method: "POST" });
    } catch (error) {
      $("full-body").innerHTML =
        `<div class="hint">${String(error).replace(/^Error:\s*\d+\s*/, "")}</div>`;
      $("full-modal").hidden = false;
      $("full-retry").onclick = () => window.location.reload();
      setStatus("all sessions are in use", "error");
      return;
    }
    state.session = started.session;
    renderSessions(started.active, started.max);
    setInterval(pingSession, 20000);
    // pagehide fires where beforeunload does not - a reload, a bfcache
    // navigation, a tab closed on mobile - so the seat comes back at once
    // instead of waiting for the check-in grace period to lapse.
    const release = () => {
      if (!state.session) return;
      navigator.sendBeacon?.(
        "/api/session/end",
        new Blob([JSON.stringify({ session: state.session, jobs: [] })],
                 { type: "application/json" }),
      );
      state.session = null;
    };
    window.addEventListener("pagehide", release);
    window.addEventListener("beforeunload", release);

    const info = await api("/api/root");
    state.root = info.root;
    $("deploy").textContent = info.label || "";
    IDLE_TIMEOUT_MS = info.idle_timeout_minutes * 60 * 1000;
    IDLE_WARNING_MS = IDLE_TIMEOUT_MS - info.idle_warning_minutes * 60 * 1000;
    // The config's [injection] section is where these start; the dialog shows
    // them so they can be changed for one batch without editing the server.
    if (info.injection) {
      Object.assign(state.settings, info.injection);
      for (const key of ["qc_type", "qc_amount_ng", "target_amount_ng"]) {
        const input = $(key);
        if (input) input.value = state.settings[key];
      }
    }
    state.pickedMeta = {};
    renderSaveDir();
    initSplitters();
    applyLayout();
    let resizing = null;
    window.addEventListener("resize", () => {
      clearTimeout(resizing);
      resizing = setTimeout(fitFigureToPane, 120);
    });
    await load(state.root);
    setStatus("ready");
    await showSavePicker();
  } catch (error) {
    setStatus(`startup failed: ${error}`, "error");
    throw error;
  }
})();
