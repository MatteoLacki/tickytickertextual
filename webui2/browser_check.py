"""Drive the real UI in a real browser and report what a person would see.

The stub-DOM tests check logic; they cannot tell you an image collapsed to
zero height, a popup blocker ate a link, or a key reached the browser. This
does, by loading the page in headless Chromium and looking.

    /root/tickyticker/vtest/bin/python3 webui2/browser_check.py [--url URL] [--shots DIR]
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

PASS, FAIL = "ok  ", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    # Printed as it happens, so an exception later still shows how far it got.
    results.append((PASS if ok else FAIL, name, detail))
    print(f"  {PASS if ok else FAIL}  {name}  {detail}", flush=True)


def run(url: str, shots: Path, with_fit: bool = False) -> int:
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as play:
        browser = play.chromium.launch()
        context = browser.new_context(viewport={"width": 1600, "height": 950})
        page = context.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(f"page error: {error}"))
        page.on("console", lambda m: problems.append(f"console {m.type}: {m.text}")
                if m.type == "error" else None)

        page.goto(url, wait_until="networkidle")

        # --- the save dialog owns the screen first -------------------------
        page.wait_for_selector("#save-modal:not([hidden])", timeout=10_000)
        panes = page.locator("#save-modal .picker-panes .pane").count()
        check("save dialog shows three panes", panes == 3, f"{panes} panes")
        page.screenshot(path=str(shots / "01-save-dialog.png"))

        page.keyboard.press("Escape")
        page.wait_for_selector("#save-modal", state="hidden", timeout=5_000)

        # --- the file browser ----------------------------------------------
        page.wait_for_selector("#current-body .row", timeout=10_000)
        check("file listing rendered", page.locator("#current-body .row").count() > 0)
        check("deployment label shown", page.locator("#deploy").inner_text().strip() != "")
        check("session count shown", "sessions" in page.locator("#sessions").inner_text())
        page.screenshot(path=str(shots / "02-browser.png"))

        # --- keys must not escape to the browser ----------------------------
        before = page.evaluate("state.cursor")
        page.keyboard.press("j")
        check("j moves the cursor", page.evaluate("state.cursor") != before)
        page.keyboard.press("x")          # not bound in this pane; must be swallowed
        check("x outside :selected: is explained, not ignored",
              "selected" in page.locator("#status").inner_text().lower(),
              page.locator("#status").inner_text())

        # --- cursor wraps, as in yazi ---------------------------------------
        page.keyboard.press("g")
        page.wait_for_timeout(150)
        count = page.evaluate("state.entries.length")
        page.keyboard.press("k")          # up from the first entry
        page.wait_for_timeout(150)
        check("up from the first wraps to the last",
              page.evaluate("state.cursor") == count - 1,
              f"cursor={page.evaluate('state.cursor')} of {count}")
        page.keyboard.press("j")          # down from the last
        page.wait_for_timeout(150)
        check("down from the last wraps to the first", page.evaluate("state.cursor") == 0,
              f"cursor={page.evaluate('state.cursor')}")

        # --- go to a folder that actually holds datasets ---------------------
        # Found through the API rather than by guessing with keystrokes, so the
        # check does not depend on what the store happens to look like.
        folder = page.evaluate("""async () => {
          const seen = [];
          const walk = async (path, depth) => {
            if (depth > 4 || seen.length) return;
            const r = await fetch(`/api/ls?path=${encodeURIComponent(path)}`);
            const listing = await r.json();
            if (listing.datasets.length) { seen.push(listing.path); return; }
            for (const f of listing.folders.slice(0, 6)) await walk(f.path, depth + 1);
          };
          await walk(state.root, 0);
          return seen[0] || null;
        }""")
        if folder:
            page.evaluate("path => load(path)", folder)
            page.wait_for_timeout(800)
        has_datasets = page.locator("#current-body .row.dataset").count() > 0
        check("reached a folder with .d datasets", has_datasets,
              page.locator("#pathbar").inner_text())

        if has_datasets:
            page.locator("#current-body .row.dataset").first.click()
            # The first read of a folder goes to the raw store over the
            # network; a fixed wait is a coin toss on a cold cache.
            try:
                page.wait_for_function(
                    """() => !document.querySelector('#preview-body')
                                      .innerText.includes('reading metadata')""",
                    timeout=20000)
            except PlaywrightTimeout:
                pass
            check("selection pane shows dataset details",
                  "Description" in page.locator("#preview-body").inner_text(),
                  page.locator("#preview-body").inner_text()[:60].replace("\n", " "))
            page.keyboard.press(" ")
            page.wait_for_timeout(400)
            check("worklist appears once something is picked",
                  not page.locator("#view-panel").is_hidden())
            page.screenshot(path=str(shots / "03-selected.png"))

            # columns must line up: every row's cell widths identical
            widths = page.evaluate("""() => {
              const rows = [...document.querySelectorAll('#view-body .row')];
              return rows.map(r => [...r.children].map(c => Math.round(c.getBoundingClientRect().width)));
            }""")
            aligned = len(widths) > 1 and all(w == widths[0] for w in widths)
            check("worklist columns line up", aligned, f"{widths[:2]}")

            # nothing may be painted over its neighbour
            overlap = page.evaluate("""() => {
              const bad = [];
              for (const row of document.querySelectorAll('#view-body .row')) {
                const cells = [...row.children];
                for (let i = 1; i < cells.length; i++) {
                  const left = cells[i - 1].getBoundingClientRect();
                  const right = cells[i].getBoundingClientRect();
                  if (left.right > right.left + 1) bad.push([i, Math.round(left.right - right.left)]);
                }
              }
              return bad;
            }""")
            check("no column overlaps the next", not overlap, str(overlap[:3]))

            # --- the injection volume column -------------------------------
            # The real numbers need a whole batch to run; the column, its
            # header and its formatting do not, so fake one finished row.
            shown = page.evaluate("""() => {
              const path = state.picked[0];
              const before = state.ticRows;
              state.ticRows = [{ path, qq: 100000000, qq_rel: 0.5,
                                 q: 10000000, q_rel: 0.5, mm_volume: 4 }];
              renderView();
              const text = document.querySelector('#view-body').innerText;
              state.ticRows = before;
              renderView();
              return text;
            }""")
            check("the worklist shows the injection volume to inject next",
                  "MM Inj. V" in shown and "4.00" in shown,
                  " ".join(shown.split("\n")[:2])[:90])

            # --- the injection inputs must be on the settings dialog --------
            fields = page.evaluate("""() => {
              const ids = ['qc_type', 'qc_amount_ng', 'target_amount_ng'];
              return ids.map(id => {
                const i = document.getElementById(id);
                return i ? `${id}=${i.value}` : `${id} MISSING`;
              });
            }""")
            check("settings offers the QC type and both amounts",
                  not any("MISSING" in f for f in fields), ", ".join(fields))

            # Changing the QC type must change what counts as a QC run, the
            # way it changes the workbook's AVERAGEIF.
            moved = page.evaluate("""() => {
              const before = state.settings.qc_type;
              const described = { description: 'a PlasmaPool run' };
              const asHela = isQc(described.description);
              state.settings.qc_type = 'PlasmaPool';
              const asPlasma = isQc(described.description);
              state.settings.qc_type = before;
              return [asHela, asPlasma];
            }""")
            check("the QC type decides what counts as a QC run",
                  moved == [False, True], f"HeLa={moved[0]}, PlasmaPool={moved[1]}")

            # --- new analysis: clears the batch, keeps the folder -----------
            labels = page.evaluate("actions().map(a => `${a.key} ${a.label}`)")
            check("a new-analysis control is offered once something is picked",
                  any("new analysis" in label for label in labels), "; ".join(labels))
            before_dir = page.evaluate("state.saveDir")
            page.evaluate("() => newAnalysis()")
            page.wait_for_timeout(400)
            cleared = page.evaluate("""() => ({
              picked: state.picked.length, rows: state.ticRows.length,
              dir: state.saveDir, cwd: state.cwd,
              mz: state.settings.mz_min, lower: document.getElementById('lower').hidden,
            })""")
            check("new analysis clears the batch but keeps folder and settings",
                  cleared["picked"] == 0 and cleared["rows"] == 0
                  and cleared["dir"] == before_dir and cleared["mz"] == 350
                  and cleared["lower"] is True,
                  str(cleared))
            # Put a dataset back, so the checks after this still have a batch.
            page.locator("#current-body .row.dataset").first.click()
            page.keyboard.press(" ")
            page.wait_for_timeout(500)

            # --- and the chromatograms tab must be gone ---------------------
            check("no chromatograms panel is left on the page",
                  page.evaluate("typeof renderChromatograms") == "undefined"
                  and "chromatograms" not in page.locator("#view-tabs").inner_text(),
                  page.locator("#view-tabs").inner_text())

        # --- the export buttons must hand back a workbook ---------------------
        # It is only on screen once a batch has run, so look at what it does.
        source = page.evaluate("exportTable.toString()")
        check("the one export control fetches .xlsx",
              ".xlsx" in source and ".tsv" not in source,
              source.split("`")[1] if "`" in source else source)
        check("there is no second export control",
              page.evaluate("typeof exportRaw") == "undefined")

        # --- the dividers must actually move, and be remembered ---------------
        panes_box = page.locator("#panes").bounding_box()
        lower_before = page.locator("#lower").bounding_box()["height"]
        row = page.locator("#row-split").bounding_box()
        page.mouse.move(row["x"] + row["width"] / 2, row["y"] + row["height"] / 2)
        page.mouse.down()
        page.mouse.move(row["x"] + row["width"] / 2, row["y"] - 120, steps=8)
        page.mouse.up()
        page.wait_for_timeout(250)
        lower_after = page.locator("#lower").bounding_box()["height"]
        check("the row divider resizes the worklist", lower_after > lower_before + 80,
              f"{round(lower_before)} -> {round(lower_after)} px")

        first = page.locator("#parent-pane").bounding_box()["width"]
        handle = page.locator("#panes .vsplit").first.bounding_box()
        page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2)
        page.mouse.down()
        page.mouse.move(handle["x"] + 140, handle["y"] + handle["height"] / 2, steps=8)
        page.mouse.up()
        page.wait_for_timeout(250)
        widened = page.locator("#parent-pane").bounding_box()["width"]
        check("a column divider resizes its neighbours", widened > first + 80,
              f"{round(first)} -> {round(widened)} px")

        # Give the seat back before reloading, so repeated runs do not fill
        # the session cap.
        page.evaluate("""() => navigator.sendBeacon('/api/session/end',
            new Blob([JSON.stringify({ session: state.session, jobs: [] })],
                     { type: 'application/json' }))""")
        page.wait_for_timeout(300)
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#save-modal:not([hidden])", timeout=10_000)
        page.keyboard.press("Escape")
        page.wait_for_selector("#save-modal", state="hidden", timeout=5_000)
        page.wait_for_timeout(400)
        check("sizes survive a reload",
              abs(page.locator("#parent-pane").bounding_box()["width"] - widened) < 12,
              f"{round(page.locator('#parent-pane').bounding_box()['width'])} vs {round(widened)}")
        page.screenshot(path=str(shots / "05-resized.png"))

        check("the empty row collapses rather than reserving space",
              page.locator("#lower").is_hidden())
        if page.locator("#row-split").is_visible():
            page.locator("#row-split").dblclick()
        page.locator("#panes .vsplit").first.dblclick()
        page.wait_for_timeout(300)
        check("double-click resets a divider",
              page.locator("#parent-pane").bounding_box()["width"] < widened - 50,
              f"{round(page.locator('#parent-pane').bounding_box()['width'])} px")

        # --- a window moved to another screen, or just resized ----------------
        def shares():
            widths = [page.locator(f"#{name}-pane").bounding_box()["width"]
                      for name in ("parent", "current", "preview")]
            return [round(w / sum(widths) * 100) for w in widths]

        page.set_viewport_size({"width": 2400, "height": 1100})
        page.wait_for_timeout(400)
        wide = shares()
        page.set_viewport_size({"width": 1100, "height": 800})
        page.wait_for_timeout(400)
        narrow = shares()
        spill = (sum(page.locator(f"#{n}-pane").bounding_box()["width"]
                     for n in ("parent", "current", "preview")) - 1100)
        check("the panes keep their shares on another screen size",
              wide == narrow and spill < 0, f"{wide} at 2400px -> {narrow} at 1100px")
        check("and do not spill off the narrower one", spill < 0, f"{round(spill)} px")

        # One line each, or the 22px bar clips its own text.
        for width in (1400, 1100, 900, 760):
            page.set_viewport_size({"width": width, "height": 700})
            page.wait_for_timeout(250)
            bars = (page.locator("#titlebar").bounding_box()["height"],
                    page.locator("#statusbar").bounding_box()["height"])
            check(f"bars stay on one line at {width}px", bars[0] <= 26 and bars[1] <= 30,
                  f"title {round(bars[0])}px · status {round(bars[1])}px")
        page.set_viewport_size({"width": 1600, "height": 900})
        page.wait_for_timeout(300)

        # --- where does "new folder" put the folder? --------------------------
        page.evaluate("showSavePicker()")
        page.wait_for_selector("#save-modal:not([hidden])", timeout=5_000)
        standing_in = page.locator("#save-path").inner_text()
        name = f"browser-check-{int(time.time())}"
        page.keyboard.press("n")
        page.wait_for_timeout(200)
        page.fill("#new-folder-name", name)
        page.keyboard.press("Enter")
        page.wait_for_timeout(800)
        landed = page.locator("#save-path").inner_text()
        check("new folder is made in the folder you are standing in",
              landed == f"{standing_in.rstrip('/')}/{name}", f"{standing_in} -> {landed}")
        check("and the picker steps into it", page.evaluate("picker.cwd") == landed, landed)
        page.keyboard.press("Escape")
        page.wait_for_selector("#save-modal", state="hidden", timeout=5_000)
        try:                      # the app has no delete; tidy up on disk
            Path(landed).rmdir()
        except OSError:
            pass

        # --- the manual must actually open a tab -----------------------------
        manual = page.locator("#actionbar a", has_text="manual")
        check("manual control is a link", manual.count() == 1,
              f"href={manual.first.get_attribute('href') if manual.count() else 'none'}")
        if manual.count():
            with context.expect_page(timeout=10_000) as opened:
                manual.first.click()
            tab = opened.value
            tab.wait_for_load_state()
            check("manual opens in a new tab", "/manual" in tab.url, tab.url)
            check("manual has content", "tickytickerweb" in tab.content())
            figures = tab.evaluate("""() => [...document.images].map(i =>
                ({ src: i.currentSrc.split('/').pop(), w: i.naturalWidth, h: i.naturalHeight }))""")
            check("manual figures load",
                  bool(figures) and all(f["w"] > 0 for f in figures), str(figures))
            tab.screenshot(path=str(shots / "04-manual.png"), full_page=True)
            tab.close()

        # --- the figure must keep its own shape at any window size ------------
        if with_fit and has_datasets:
            page.evaluate("state.settings.frame_stride = 150")
            page.evaluate("startFit()")
            page.wait_for_selector("#fit-pane:not([hidden])", timeout=300_000)
            page.wait_for_function("document.querySelector('#fit-body img')?.naturalWidth > 0",
                                   timeout=60_000)
            page.wait_for_timeout(600)
            worst = []
            for width, height in ((2400, 1000), (1600, 900), (1280, 800), (1100, 1200)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(600)
                shape = page.evaluate("""() => {
                    const i = document.querySelector('#fit-body img');
                    const r = i.getBoundingClientRect();
                    return [r.width / r.height, i.naturalWidth / i.naturalHeight];
                }""")
                worst.append((abs(shape[0] / shape[1] - 1), f"{width}x{height}"))
            error, where = max(worst)
            check("the figure keeps its proportions at every window size",
                  error < 0.10, f"worst {error * 100:.0f}% off at {where}")
            page.set_viewport_size({"width": 1600, "height": 900})
            page.wait_for_timeout(300)

        # Hand the seat back, or repeated runs fill the cap.
        page.evaluate("""() => navigator.sendBeacon('/api/session/end',
            new Blob([JSON.stringify({ session: state.session, jobs: [] })],
                     { type: 'application/json' }))""")
        page.wait_for_timeout(300)

        check("no javascript errors", not problems, "; ".join(problems[:3]))
        browser.close()

    failed = sum(1 for status, _, _ in results if status == FAIL)
    print(f"\n{len(results) - failed}/{len(results)} checks passed · screenshots in {shots}")
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8600/")
    parser.add_argument("--with-fit", action="store_true",
                        help="also run a real fit and check the figure keeps its shape "
                             "(slow: it reads a dataset)")
    parser.add_argument("--shots", type=Path,
                        default=Path("/tmp/claude-0/s/993874353253/scratchpad/shots"))
    args = parser.parse_args()
    sys.exit(run(args.url, args.shots, args.with_fit))
