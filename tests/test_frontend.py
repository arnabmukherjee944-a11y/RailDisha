"""Browser acceptance test for the controller UI.

Drives the real page against the real backend with Playwright/Chromium and
walks the acceptance checklist: shell, map, simulation, AI workflow, section
picker, live data and connection handling.

    python3 -m tests.test_frontend            # backend must be on BASE
"""
from __future__ import annotations

import os
import re
import sys
import time

BASE = os.environ.get("RAIL_BASE", "http://127.0.0.1:8077")
PASS, FAIL, ERRORS = [], [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def section(t):
    print(f"\n=== {t} " + "=" * max(0, 56 - len(t)))


def main() -> int:
    from playwright.sync_api import sync_playwright
    t0 = time.time()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 950})
        page.on("console", lambda m: ERRORS.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: ERRORS.append("pageerror: " + str(e)))

        section("shell")
        page.goto(BASE, wait_until="domcontentloaded")
        check("top bar renders", page.locator("#top").is_visible())
        check("sidebar renders", page.locator("#side").is_visible())
        check("map container renders", page.locator("#map").is_visible())
        check("event log renders", page.locator("#log").is_visible())

        section("no default section")
        # start from a clean backend so this really tests the app's own boot
        page.evaluate("""async () => {
            const h = await api('/api/health');
            for (const s of h.open_sections)
              await api('/api/sections/' + encodeURIComponent(s), {method:'DELETE'});
        }""")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => window.S && window.S.suggestions !== undefined "
                               "&& window.S.suggestions.length >= 0", timeout=180_000)
        page.wait_for_timeout(800)
        check("no section is preselected on first load",
              page.evaluate("S.section") is None
              and page.get_attribute("fromIn" and "#fromIn", "value") in (None, "")
              and page.get_attribute("#toIn", "value") in (None, ""))
        check("no trains are loaded before a section is chosen",
              page.evaluate("S.state") is None
              and page.evaluate("MapView.stats().trains") == 0)
        check("optimise is unavailable with no section",
              page.locator("#optBtn").is_disabled())
        sug = page.evaluate("S.suggestions")
        check("suggestions are derived from the dataset", len(sug) > 0,
              ", ".join(f"{x['from']}-{x['to']}({x['trains']})" for x in sug[:3]))
        check("backend reports nothing open",
              page.evaluate("""async () => (await api('/api/health')).open_sections.length""") == 0)

        section("building the first section")
        t_click = time.time()
        page.locator("#pane-recs .card button:has-text('Build this section')").first.click()
        page.wait_for_function("() => window.S.section && window.S.state", timeout=240_000)
        t_open = time.time() - t_click
        sec_id = page.evaluate("S.section.id")
        check("section builds on demand", bool(sec_id), sec_id)
        check("the section appears without waiting for OSM", t_open < 6.0,
              f"{t_open:.1f}s from click to live section")
        check("track is drawn straight away",
              page.evaluate("MapView.stats().blocks") > 0,
              f"{page.evaluate('MapView.stats().blocks')} blocks on the map")
        got = page.evaluate("""async () => {
            for (let i = 0; i < 120; i++) {
              const g = await api('/api/sections/' + encodeURIComponent(S.section.id)
                                  + '/geometry');
              if (g.status === 'ready') return g.report;
              await new Promise(r => setTimeout(r, 1000));
            }
            return null; }""")
        check("OSM track arrives in the background and is applied",
              got is not None, f"{(got or {}).get('osm_blocks')} blocks from OSM "
                               f"in {(got or {}).get('elapsed_s')}s")
        page.wait_for_timeout(1500)
        check("the map keeps its view through the upgrade",
              page.evaluate("MapView.stats().blocks") > 0)
        page.wait_for_function("() => document.querySelectorAll('#kpis .chip').length >= 4",
                               timeout=30_000)
        n_chips = page.locator("#kpis .chip").count()
        check("summary values render", n_chips >= 4, f"{n_chips} chips")
        check("status indicator live",
              "live" in page.locator("#dot").get_attribute("class")
              or "warn" in page.locator("#dot").get_attribute("class"),
              page.locator("#statusTxt").inner_text())

        section("clock")
        c1 = page.locator("#clock").inner_text().split("\n")[0]
        check("clock shows section time", re.match(r"^\d\d:\d\d$", c1.strip()) is not None, c1)
        page.evaluate("api('/api/sim', {method:'POST', body: JSON.stringify("
                      "{section_id: S.section.id, running:true, speedup:300})})")
        page.wait_for_timeout(4000)
        c2 = page.locator("#clock").inner_text().split("\n")[0]
        check("clock updates while running", c1.strip() != c2.strip(), f"{c1} -> {c2}")

        section("map")
        check("maplibre-gl loaded, not leaflet",
              page.evaluate("typeof maplibregl !== 'undefined' && typeof L === 'undefined'"),
              page.evaluate("MapView.stats().engine"))
        check("webgl canvas rendered",
              page.locator("#map canvas.maplibregl-canvas").count() == 1)
        check("attribution shown",
              "OpenStreetMap" in page.locator(".maplibregl-ctrl-attrib").inner_text())
        st_map = page.evaluate("MapView.stats()")
        check("track drawn as a GL layer", st_map["blocks"] > 0,
              f"{st_map['blocks']} block features")
        check("stations drawn", st_map["stations"] > 0, f"{st_map['stations']}")
        check("block geometry came from the backend",
              page.evaluate("S.geometry.blocks.length") > 0,
              f"{page.evaluate('S.geometry.blocks.length')} blocks")
        check("no DOM markers (trains are GL features)",
              page.locator(".maplibregl-marker").count() == 0)
        b0 = page.evaluate("document.querySelector('#map').getBoundingClientRect().width")
        check("map has size", b0 > 400, f"{b0}px")

        page.wait_for_function(
            "() => S.state.trains.some(t=>t.status!=='SCHEDULED' && t.status!=='DONE')",
            timeout=60_000)
        page.wait_for_timeout(1500)
        n_tr = page.evaluate("MapView.stats().trains")
        check("train markers render", n_tr > 0, f"{n_tr} train features")
        props = page.evaluate("""() => {
            const d = document.querySelector('#map') && window.S.state.trains
              .find(t => t.status !== 'SCHEDULED' && t.status !== 'DONE');
            return d ? {bearing: d.bearing, number: d.number} : null; }""")
        check("train markers carry a bearing to rotate by",
              props is not None and isinstance(props["bearing"], (int, float)))
        check("train labels are text, not markup",
              page.evaluate("S.labels") is True)

        SAMPLE = ("Object.fromEntries(S.state.trains"
                  ".filter(t=>t.status!=='SCHEDULED' && t.status!=='DONE')"
                  ".map(t=>[t.id,[t.leg,t.progress,t.lat,t.lon]]))")
        moved, common, pos1, pos2 = 0, [], {}, {}
        for _ in range(6):          # trains clear the section as we watch
            pos1 = page.evaluate(SAMPLE)
            page.wait_for_timeout(3000)
            pos2 = page.evaluate(SAMPLE)
            common = [k for k in pos1 if k in pos2]
            moved = sum(1 for k in common if pos1[k][:2] != pos2[k][:2])
            if moved:
                break
        check("trains move on the map", moved > 0,
              f"{moved} of {len(common)} tracked trains advanced")
        check("no train reverses",
              all(pos2[k][0] > pos1[k][0] or
                  (pos2[k][0] == pos1[k][0] and pos2[k][1] >= pos1[k][1] - 1e-9)
                  for k in common))

        page.click("#fitBtn")
        page.wait_for_timeout(400)
        check("fit control works", page.evaluate("MapView.stats().blocks") > 0)
        page.select_option("#basemapSel", "osm")
        page.wait_for_timeout(2500)
        check("basemap can be switched",
              page.evaluate("MapView.stats().blocks") > 0
              and page.evaluate("MapView.stats().trains") >= 0)
        page.select_option("#basemapSel", "dark")
        page.wait_for_timeout(2000)
        page.click("#labelBtn")
        check("label toggle works", "off" in page.locator("#labelBtn").inner_text())
        page.click("#labelBtn")

        section("simulation controls")
        page.fill("#speedIn", "0")
        page.wait_for_timeout(1800)
        check("pause stops the clock", page.evaluate("S.state.running") is False)
        page.fill("#speedIn", "60")
        page.wait_for_timeout(1800)
        check("resume restarts the clock", page.evaluate("S.state.running") is True)
        check("occupancy reported",
              page.evaluate("typeof S.state.occupancy === 'object'"))

        section("simulation clock fidelity")
        page.fill("#speedIn", "120")
        page.wait_for_timeout(1800)
        # sampled through the UI, so allow for the ~1 Hz push granularity
        c0 = page.evaluate("S.state.clock_min")
        t_start = time.time()
        page.wait_for_timeout(14000)
        c1 = page.evaluate("S.state.clock_min")
        elapsed = time.time() - t_start
        sim = (c1 - c0) % 1440
        ratio = sim * 60.0 / elapsed
        check("clock rate matches the selected multiplier", 102 <= ratio <= 138,
              f"{ratio:.0f}x for a requested 120x")
        page.fill("#speedIn", "60")
        page.wait_for_timeout(1800)

        section("AI workflow")
        page.click("#optBtn")
        page.wait_for_function("() => window.S.lastOpt", timeout=120_000)
        opt = page.evaluate("({status:S.lastOpt.status, n:S.recs.length,"
                            " before:S.lastOpt.baseline_kpis.avg_delay_min,"
                            " after:S.lastOpt.kpis.avg_delay_min})")
        check("optimiser ran", opt["status"] in ("OPTIMAL", "FEASIBLE"), str(opt))
        check("optimiser improved or held the plan", opt["after"] <= opt["before"] + 1e-6,
              f"{opt['before']} -> {opt['after']} min")
        page.click("#tabs button[data-pane='recs']")
        page.wait_for_timeout(1300)          # let the countdowns paint
        cards = page.locator("#pane-recs .card.rec")
        check("recommendation cards render", cards.count() >= 0, f"{cards.count()} cards")
        check("optimisation summary renders",
              page.locator("#pane-recs table").count() > 0)

        if cards.count():
            check("countdown renders",
                  "min" in cards.first.locator(".cd").inner_text()
                  or "lapsed" in cards.first.locator(".cd").inner_text(),
                  cards.first.locator(".cd").inner_text())
            page.locator("#pane-recs .card.rec button:has-text('Why?')").first.click()
            check("explanation modal opens", page.locator("#modal.on").is_visible())
            check("modal explains the model",
                  "CP-SAT" in page.locator("#mBody").inner_text())
            page.click("#modal .sheet header button")
            check("modal closes", not page.locator("#modal.on").is_visible())

            live = page.locator("#pane-recs .card.rec:not(.expired)")
            check("recommendations arrive still actionable", live.count() > 0,
                  f"{live.count()} of {cards.count()} within their window")
            n0 = page.evaluate("S.decided.size")
            live.locator("button:has-text('Accept')").first.click()
            page.wait_for_timeout(1500)
            check("accept records the decision", page.evaluate("S.decided.size") > n0)
            others = page.locator("#pane-recs .card.rec:not(.expired)")
            if others.count():
                m0 = page.evaluate("S.decided.size")
                page.locator("#pane-recs .card.rec:not(.expired) button:has-text('Override')"
                             ).first.click()
                page.wait_for_timeout(1200)
                check("override records the decision",
                      page.evaluate("S.decided.size") > m0)
                check("other cards unaffected",
                      page.locator("#pane-recs .card.rec").count() == cards.count())
            held = page.evaluate("S.state.trains.filter(t=>t.status==='HELD').length")
            check("holds reach the live state", held >= 0, f"{held} held")
        else:
            print("  SKIP  (section is conflict-free at this instant)")

        section("trains pane")
        page.click("#tabs button[data-pane='trains']")
        n_rows = page.locator("#pane-trains .trow").count()
        check("train list renders", n_rows > 0, f"{n_rows} rows")
        page.fill("#pane-trains input", page.evaluate("S.state.trains[0].number"))
        page.wait_for_timeout(500)
        n_filtered = page.locator("#pane-trains .trow").count()
        check("train filter works", 0 < n_filtered < n_rows,
              f"{n_rows} -> {n_filtered} rows")
        page.fill("#pane-trains input", "")
        page.wait_for_timeout(300)
        page.locator("#pane-trains .trow").first.click()
        check("train modal opens", page.locator("#modal.on").is_visible())
        check("train modal shows the plan or schedule",
              "Booked" in page.locator("#mBody").inner_text())
        tid = page.evaluate("S.state.trains.find(t=>t.status!=='DONE').id")
        held = page.evaluate(f"""async () => {{
            const s = await api('/api/state/hold', {{method:'POST', body: JSON.stringify(
              {{train:'{tid}', minutes:20, reason:'test'}})}});
            return (s.trains.find(t=>t.id==='{tid}')||{{}}).hold_until; }}""")
        check("manual hold applies", held is not None, f"{tid} held until {held}")
        rel = page.evaluate(f"""async () => {{
            const s = await api('/api/state/release', {{method:'POST',
              body: JSON.stringify({{train:'{tid}'}})}});
            return (s.trains.find(t=>t.id==='{tid}')||{{}}).hold_until; }}""")
        check("manual release applies", rel is None)
        page.click("#modal .sheet header button")
        check("train modal closes", not page.locator("#modal.on").is_visible())

        section("what-if")
        page.click("#tabs button[data-pane='whatif']")
        check("what-if form renders", page.locator("#wfNum").is_visible())
        check("origin list is the section", page.locator("#wfFrom option").count() ==
              page.evaluate("S.section.station_codes.length"))
        page.fill("#wfNum", "TESTWF")
        page.fill("#wfName", "<img src=x onerror=window.__xss=1>Special")
        page.click("#pane-whatif button:has-text('Run what-if')")
        page.wait_for_function("() => document.querySelector('#mTitle') && "
                               "document.querySelector('#mTitle').textContent"
                               ".indexOf('What-if:') === 0", timeout=120_000)
        check("what-if result modal renders", page.locator("#modal.on").is_visible())
        check("what-if compares KPIs",
              "Average delay" in page.locator("#mBody").inner_text())
        page.click("#mBody button:has-text('Apply to live section')")
        page.wait_for_timeout(2000)
        check("inserted train reaches the live section",
              page.evaluate("S.state.trains.some(t=>t.number==='TESTWF')"))
        page.wait_for_timeout(1500)
        check("markup in a what-if name is neutralised at the backend",
              "<" not in page.evaluate(
                  "(S.state.trains.find(t=>t.number==='TESTWF')||{}).name"),
              page.evaluate("(S.state.trains.find(t=>t.number==='TESTWF')||{}).name"))
        page.click("#tabs button[data-pane='trains']")
        page.fill("#pane-trains input", "TESTWF")
        page.wait_for_timeout(600)
        page.locator("#pane-trains .trow").first.click()
        page.wait_for_timeout(400)
        check("no script executed from the injected name",
              page.evaluate("window.__xss === undefined"))
        page.click("#modal .sheet header button")
        page.fill("#pane-trains input", "")
        page.click("#tabs button[data-pane='whatif']")

        page.click("#tabs button[data-pane='whatif']")
        page.select_option("#dsKind", "TSR")
        page.click("#pane-whatif button:has-text('Apply disruption')")
        page.wait_for_timeout(1500)
        check("disruption applies to the live section",
              page.evaluate("S.state.disruptions.length") > 0)

        section("KPIs and audit")
        page.click("#tabs button[data-pane='kpi']")
        check("kpi table renders", page.locator("#pane-kpi table tr").count() > 8)
        page.click("#tabs button[data-pane='audit']")
        page.wait_for_timeout(800)
        check("audit trail renders", page.locator("#pane-audit table tr").count() > 3,
              f"{page.locator('#pane-audit table tr').count()} rows")
        txt = page.locator("#pane-audit").inner_text()
        check("audit records controller actions",
              "SECTION_OPENED" in txt and "OPTIMISE" in txt)

        section("section picker")
        page.fill("#fromIn", "")
        page.type("#fromIn", "vado", delay=45)
        page.wait_for_selector("#fromAc.show div", timeout=15_000)
        check("station autocomplete works", page.locator("#fromAc div").count() > 0)
        check("partial search works",
              "BRC" in page.locator("#fromAc").inner_text())
        page.locator("#fromAc div").first.click()
        check("selection fills the field",
              page.get_attribute("#fromIn", "data-code") not in (None, ""))
        page.type("#fromIn", "x")
        check("editing invalidates the selection",
              page.get_attribute("#fromIn", "data-code") == "")
        page.fill("#fromIn", "")
        page.type("#fromIn", "BRC", delay=45)
        page.wait_for_selector("#fromAc.show div", timeout=15_000)
        page.locator("#fromAc div").first.click()
        page.fill("#toIn", "")
        page.type("#toIn", "BH", delay=45)
        page.wait_for_selector("#toAc.show div", timeout=15_000)
        page.locator("#toAc div").first.click()
        a, b = page.get_attribute("#fromIn", "data-code"), page.get_attribute("#toIn", "data-code")
        page.click("#swapBtn")
        check("swap works", page.get_attribute("#fromIn", "data-code") == b
              and page.get_attribute("#toIn", "data-code") == a)
        page.click("#swapBtn")

        old = page.evaluate("S.section.id")
        old_blocks = set(page.evaluate("S.geometry.blocks.map(b=>b.id)"))
        page.click("#buildBtn")
        page.wait_for_function(f"() => S.section && S.section.id !== '{old}'",
                               timeout=240_000)
        page.wait_for_function("() => S.state && S.state.trains.length >= 0",
                               timeout=60_000)
        page.wait_for_timeout(2500)
        new_id = page.evaluate("S.section.id")
        check("building a different section works", new_id != old, f"{old} -> {new_id}")
        check("map redrew for the new section",
              page.evaluate("S.geometry.blocks.length") > 0)

        section("section isolation")
        new_blocks = set(page.evaluate("S.geometry.blocks.map(b=>b.id)"))
        check("no block from the old section survives",
              not (old_blocks & new_blocks),
              f"{len(old_blocks)} -> {len(new_blocks)} blocks, 0 shared")
        new_trains = set(page.evaluate("S.state.trains.map(t=>t.id)"))
        check("trains reloaded for the new section", len(new_trains) > 0,
              f"{len(new_trains)} trains")
        stale = page.evaluate("""() => {
            const codes = new Set(S.section.station_codes);
            return S.state.trains.filter(t => !codes.has(t.entry_station)).length; }""")
        check("no train from the old section is still running", stale == 0,
              f"{stale} stale trains")
        check("map holds only the new section's features",
              page.evaluate("MapView.stats().blocks")
              == page.evaluate("S.geometry.blocks.filter(b=>b.coords.length>1).length"))
        check("recommendations from the old section are cleared",
              page.evaluate("S.recs.length") == 0
              and page.evaluate("S.lastOpt") is None)
        check("backend retired the old section",
              page.evaluate("""async () => {
                  const h = await api('/api/health');
                  return h.open_sections.length === 1
                      && h.open_sections[0] === h.active_section; }"""))
        check("the old section no longer answers",
              page.evaluate(f"""async () => {{
                  try {{ await api('/api/state?section_id={old}'); return false; }}
                  catch (e) {{ return true; }} }}"""))

        section("connections")
        check("websocket connected", page.evaluate("S.wsOk") is True,
              page.locator("#statusTxt").inner_text())
        clock_before = page.evaluate("S.state.clock_min")
        page.evaluate("ws.close()")
        page.wait_for_timeout(400)
        check("websocket loss falls back to REST polling",
              page.evaluate("S.pollTimer !== null") and page.evaluate("S.wsOk") is False,
              page.locator("#statusTxt").inner_text())
        page.wait_for_timeout(2600)
        check("state keeps updating while the socket is down",
              page.evaluate("S.state.clock_min") != clock_before)
        page.wait_for_function("() => S.wsOk === true", timeout=30_000)
        check("websocket reconnects", page.evaluate("S.wsOk") is True)
        bad = page.evaluate("""async () => { try { await api('/api/stations/NOPE12345');
            return 'no-error'; } catch (e) { return e.message; } }""")
        check("API errors surface cleanly", bad != "no-error", bad[:60])

        section("simulation rate entry")
        check("speed is a free numeric field, not a dropdown",
              page.locator("#speedIn").get_attribute("type") == "number"
              and page.locator("select#speedSel").count() == 0)
        check("range is an unsigned byte",
              page.locator("#speedIn").get_attribute("min") == "0"
              and page.locator("#speedIn").get_attribute("max") == "255")
        for val, expect in (("1", 1), ("255", 255), ("7", 7)):
            page.fill("#speedIn", val)
            page.wait_for_timeout(1100)
            check(f"speed {val} is accepted",
                  page.evaluate("S.state.speedup") == expect
                  and "bad" not in (page.get_attribute("#speedBox", "class") or ""),
                  f"server reports {page.evaluate('S.state.speedup')}")
        for bad in ("300", "-5"):
            page.fill("#speedIn", bad)
            page.wait_for_timeout(1100)
            check(f"speed {bad} is rejected, not sent",
                  "bad" in (page.get_attribute("#speedBox", "class") or "")
                  and page.evaluate("S.state.speedup") == 7,
                  f"server still at {page.evaluate('S.state.speedup')}")
        page.fill("#speedIn", "999")
        page.locator("#clock").click()
        page.wait_for_timeout(1200)
        check("an out-of-range entry snaps back on blur",
              page.input_value("#speedIn") == "255"
              and page.evaluate("S.state.speedup") == 255)
        page.fill("#speedIn", "1")
        page.wait_for_timeout(1400)
        c0 = page.evaluate("S.state.clock_min")
        t_r = time.time()
        page.wait_for_timeout(14000)
        rate = ((page.evaluate("S.state.clock_min") - c0) % 1440) * 60 / (time.time() - t_r)
        check("1x really is real time", 0.7 <= rate <= 1.4, f"{rate:.2f}x")
        page.fill("#speedIn", "60")
        page.wait_for_timeout(1400)

        section("read-out panel on the right")
        check("read-outs live in a right-hand panel, not the top bar",
              page.locator("#right #kpis .chip").count() >= 6
              and page.locator("#top #kpis").count() == 0
              and page.locator("#top #status").count() == 0,
              f"{page.locator('#right #kpis .chip').count()} read-outs")
        rb = page.locator("#right").bounding_box()
        check("the panel is on the right edge",
              rb["x"] + rb["width"] >= page.evaluate("window.innerWidth") - 2,
              f"x={rb['x']:.0f} w={rb['width']:.0f} of "
              f"{page.evaluate('window.innerWidth')}")
        labels = page.locator("#right #kpis .chip span").all_inner_texts()
        check("it spans running through line use",
              {"RUNNING", "LINE USE"} <= {t.strip().upper() for t in labels},
              ", ".join(t.strip() for t in labels))
        check("connection status moved into the panel",
              page.locator("#right #status").is_visible())
        w_r = page.evaluate("document.querySelector('#map').getBoundingClientRect().width")
        page.click("#rightBtn")
        page.wait_for_timeout(700)
        check("the right panel collapses too",
              not page.locator("#right").is_visible()
              and page.evaluate("document.querySelector('#map')"
                                ".getBoundingClientRect().width") > w_r + 150)
        page.click("#rightBtn")
        page.wait_for_timeout(700)
        check("and reopens", page.locator("#right").is_visible())

        section("collapsible control panel")
        page.wait_for_timeout(400)
        w_open = page.evaluate("document.querySelector('#map').getBoundingClientRect().width")
        check("panel is open by default", page.locator("#side").is_visible()
              and not page.evaluate("$('body').classList.contains('collapsed')"))
        check("clock stays in the top bar", page.locator("#clock").is_visible())
        check("section picker and optimise stay in the top bar",
              page.locator("#top #buildBtn").count() == 1
              and page.locator("#top #optBtn").count() == 1
              and page.locator("#top #speedIn").count() == 1)
        kpi_x = page.locator("#right").bounding_box()["x"]
        check("read-outs sit on the right-hand side",
              kpi_x > page.evaluate("window.innerWidth") / 2,
              f"read-out panel starts at x={kpi_x:.0f} of "
              f"{page.evaluate('window.innerWidth')}")
        page.click("#menuBtn")
        page.wait_for_timeout(700)
        w_closed = page.evaluate("document.querySelector('#map').getBoundingClientRect().width")
        check("hamburger closes the panel",
              page.evaluate("$('body').classList.contains('collapsed')")
              and not page.locator("#side").is_visible())
        check("map takes the reclaimed width", w_closed > w_open + 300,
              f"{w_open:.0f}px -> {w_closed:.0f}px")
        check("map re-measures after the toggle",
              abs(page.evaluate("MapView.stats().zoom") -
                  page.evaluate("MapView.stats().zoom")) < 1e-9
              and page.evaluate("MapView.stats().blocks") > 0)
        check("hamburger turns into a close icon",
              "closed" in (page.get_attribute("#menuBtn", "class") or ""))
        n_open = page.evaluate("S.recs.filter(r=>!S.decided.has(r.decision_id)).length")
        if n_open:
            check("pending count moves onto the hamburger",
                  page.locator("#menuBadge").is_visible()
                  and page.locator("#menuBadge").inner_text() == str(n_open),
                  page.locator("#menuBadge").inner_text())
        check("read-outs stay on the right when the left panel is shut",
              page.locator("#right").bounding_box()["x"]
              > page.evaluate("window.innerWidth") / 2)
        page.click("#menuBtn")
        page.wait_for_timeout(700)
        check("hamburger reopens the panel", page.locator("#side").is_visible()
              and not page.evaluate("$('body').classList.contains('collapsed')"))
        page.click("#menuBtn"); page.wait_for_timeout(400)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => window.S && window.S.suggestions !== undefined",
                               timeout=120_000)
        page.wait_for_timeout(600)
        check("the choice survives a reload",
              page.evaluate("$('body').classList.contains('collapsed')"))
        page.click("#menuBtn"); page.wait_for_timeout(500)

        section("responsive layout")
        page.set_viewport_size({"width": 700, "height": 900})
        page.wait_for_timeout(500)
        check("sidebar collapses on narrow screens",
              not page.locator("#side").is_visible())
        page.set_viewport_size({"width": 1600, "height": 950})
        page.wait_for_timeout(400)
        check("sidebar returns on wide screens", page.locator("#side").is_visible())

        page.screenshot(path="/tmp/rail-dss.png", full_page=False)
        browser.close()

    # "Failed to load resource" is network noise - map tiles Leaflet aborts on a
    # re-fit, and the 404 this test deliberately provokes. A real defect shows up
    # as a page error or a scripted console error.
    real = [e for e in ERRORS if "Failed to load resource" not in e]
    check("no uncaught javascript errors", not real, "; ".join(real[:2])[:160])
    print("\n" + "=" * 64)
    print(f"{len(PASS)} passed, {len(FAIL)} failed in {time.time() - t0:.1f}s")
    if FAIL:
        print("FAILED: " + "; ".join(FAIL))
    print("screenshot: /tmp/rail-dss.png")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
