"""
Tests for the autofill extension.

Default run (no flags) needs nothing but Playwright's chromium: it loads the
local harness, injects `scrape.js` and `fill.js`, resolves through the real
backend resolver in-process, and asserts on the resulting DOM.

`--integration` loads the actual unpacked extension into Chrome and drives the
widget, which is the only way to cover the service worker, chrome.runtime
messaging and the cross-frame fan-out that Glassdoor's embedded form needs. It
requires the API server to be running (`python run.py`).

    python extension/test/run_tests.py
    python extension/test/run_tests.py --integration
"""
from __future__ import annotations

import asyncio
import functools
import http.server
import socketserver
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
EXT = ROOT / "extension"
sys.path.insert(0, str(ROOT))

PORT = 8765
# The API refuses any Host that is not localhost (DNS-rebinding guard in
# backend/api/main.py), and TestClient's default host is "testserver".
LOCAL_API = "http://localhost:8000"
failures: list[str] = []


def check(name: str, got, want) -> None:
    ok = (want in got) if isinstance(want, str) and isinstance(got, str) and want else got == want
    if isinstance(want, str) and want.startswith("!"):
        ok = want[1:] != got
    print(f"  {'PASS' if ok else 'FAIL'}  {name:26} {str(got)[:52]!r}")
    if not ok:
        failures.append(f"{name}: expected {want!r}, got {got!r}")


# ── Unit: scraper + filler against the real resolver ─────────────────────────

async def run_unit() -> None:
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright

    from backend.api.main import app

    client = TestClient(app, base_url=LOCAL_API)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        await page.goto((EXT / "test" / "harness.html").as_uri())
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        fields = await page.evaluate("() => { window.__S = window.__TA.scrape(); return window.__S.fields; }")
        print(f"\nScraped {len(fields)} fields from the Workday/Glassdoor/Greenhouse harness")

        data = client.post(
            "/api/autofill/resolve",
            json={
                "url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend-Engineer_R-1/apply",
                "page_title": await page.title(),
                "fields": fields,
            },
        ).json()
        resume = client.get("/api/autofill/resume").json()

        await page.evaluate("() => window.__TA.injectStyles()")
        result = await page.evaluate(
            """async ([fills, resume]) => {
                 const file = window.__TA.base64ToFile(resume.b64, resume.filename, resume.mime);
                 const out = await window.__TA.applyFills(fills, window.__S.elements, file);
                 return { applied: out.applied.length, failed: out.failed.map(f => `${f.action}:${f.label}`) };
               }""",
            [data["fills"], resume],
        )
        print(f"Applied {result['applied']}, failed {len(result['failed'])} {result['failed']}")

        dom = await page.evaluate(
            """() => {
                 const v = (s) => { const e = document.querySelector(s); return e ? e.value : '<missing>'; };
                 const t = (s) => { const e = document.querySelector(s); return e ? e.textContent.trim() : '<missing>'; };
                 const f = (s) => { const e = document.querySelector(s); return e && e.files.length ? e.files[0].name : ''; };
                 const r = (n) => { const e = document.querySelector(`input[name="${n}"]:checked`); return e ? e.value : ''; };
                 return {
                   wd_first: v('#wd-first'), wd_city: v('#wd-city'), wd_phone: v('#wd-phone'),
                   wd_country: t('[data-automation-id="countryDropdown"]'),
                   wd_phone_type: t('[data-automation-id="phone-device-type"]'),
                   wd_source: t('[data-automation-id="multiSelectContainer"]'),
                   wd_sponsor: t('[data-automation-id="sponsorshipDropdown"]'),
                   wd_auth: t('[data-automation-id="workAuthDropdown"]'),
                   wd_resume: f('#wd-resume'),
                   gd_email: v('#gd-email'), gd_relocate: r('relocate'), gd_sponsor: r('sponsor'),
                   gh_school: v('#gh-school'), gh_degree: v('#gh-degree'), gh_gender: v('#gh-gender'),
                   gh_hear: t('.select__control'), gh_start: v('#gh-start'), gh_why: v('#gh-why'),
                   gh_resume: f('#gh-resume'), gh_cover: f('#gh-cover'),
                   gh_consent: document.querySelector('input[name="consent"]').checked,
                   honeypot: v('input[name="website_url"]'),
                 };
               }"""
        )

        print("\nWorkday — custom dropdowns, no <select> anywhere")
        check("first name", dom["wd_first"], "Ashutosh")
        check("city", dom["wd_city"], "Noida")
        # National, not E.164: the form has its own country-code control, and
        # a "+91" typed into the number box on top of that is either rejected
        # by validation or submitted as +91+91.
        check("phone has no country code", dom["wd_phone"], "9939964663")
        check("phone country code is separate", dom["wd_phone"].startswith("+"), False)
        check("country dropdown", dom["wd_country"], "India")
        check("phone device type", dom["wd_phone_type"], "Mobile")
        check("source multiselect", dom["wd_source"], "LinkedIn")
        check("sponsorship", dom["wd_sponsor"], "No")
        check("work authorization", dom["wd_auth"], "Yes")
        check("resume upload", dom["wd_resume"], "!")

        print("\nGlassdoor — fieldset/legend radio groups")
        check("email", dom["gd_email"], "@")
        check("relocate radio", dom["gd_relocate"], "yes")
        check("sponsorship radio", dom["gd_sponsor"], "no")

        print("\nGreenhouse — native selects and a react-select combobox")
        check("school select", dom["gh_school"], "National Institute")
        check("degree select", dom["gh_degree"], "Bachelor's Degree")
        check("gender select", dom["gh_gender"], "Decline")
        check("how-heard combobox", dom["gh_hear"], "LinkedIn")
        check("date input is ISO", len(dom["gh_start"]), 10)
        check("consent checkbox", dom["gh_consent"], True)
        check("resume upload", dom["gh_resume"], "!")

        print("\nMust NOT be touched")
        check("spam trap stays empty", dom["honeypot"], "")
        check("cover-letter input", dom["gh_cover"], "")
        check("subjective question", dom["gh_why"], "")
        check("flagged for the human", "Why do you want to work here?" in " ".join(data["unresolved"]), True)

        if errors:
            failures.append(f"page errors: {errors[:3]}")
        await browser.close()


# ── Unit: Workday's repeating My Experience step ─────────────────────────────

async def run_sections() -> None:
    """Work Experience / Education / Websites start empty behind an Add button."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright

    from backend.api.main import app

    client = TestClient(app, base_url=LOCAL_API)
    url = "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend-Engineer_R-1/apply"

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        await page.goto((EXT / "test" / "harness-experience.html").as_uri())
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        before = await page.evaluate("() => window.__TA.scrape().fields.length")
        first = client.post(
            "/api/autofill/resolve",
            json={"url": url, "page_title": "My Experience",
                  "fields": await page.evaluate("() => window.__TA.scrape().fields")},
        ).json()

        added = await page.evaluate("async (n) => window.__TA.expandSections(n)", first["sections_needed"])
        fields = await page.evaluate("() => { window.__S = window.__TA.scrape(); return window.__S.fields; }")

        data = client.post(
            "/api/autofill/resolve",
            json={"url": url, "page_title": "My Experience", "fields": fields},
        ).json()
        resume = client.get("/api/autofill/resume").json()
        await page.evaluate("() => window.__TA.injectStyles()")
        out = await page.evaluate(
            """async ([fills, resume]) => {
                 const file = window.__TA.base64ToFile(resume.b64, resume.filename, resume.mime);
                 const r = await window.__TA.applyFills(fills, window.__S.elements, file);
                 return { applied: r.applied.length, failed: r.failed.map(f => `${f.action}:${f.label}`) };
               }""",
            [data["fills"], resume],
        )

        dom = await page.evaluate(
            """() => {
                 const at = (auto, sel) => {
                   const p = document.querySelector(`[data-automation-id="${auto}"]`);
                   if (!p) return '<no entry>';
                   const e = p.querySelector(sel);
                   return e ? (e.value ?? e.textContent.trim()) : '<missing>';
                 };
                 const checked = (auto, sel) => {
                   const p = document.querySelector(`[data-automation-id="${auto}"]`);
                   const e = p && p.querySelector(sel);
                   return e ? e.checked : false;
                 };
                 return {
                   e1_title: at('workExperience-1','[data-automation-id="jobTitle"]'),
                   e1_company: at('workExperience-1','[data-automation-id="company"]'),
                   e1_desc: at('workExperience-1','[data-automation-id="description"]'),
                   e1_current: checked('workExperience-1','[data-automation-id="currentlyWorkHere"]'),
                   e2_title: at('workExperience-2','[data-automation-id="jobTitle"]'),
                   e2_company: at('workExperience-2','[data-automation-id="company"]'),
                   school: at('education-1','[data-automation-id="school"]'),
                   degree: at('education-1','[data-automation-id="multiSelectContainer"]'),
                   field: at('education-1','[data-automation-id="fieldOfStudy"]'),
                   gpa: at('education-1','[data-automation-id="gpa"]'),
                   w1: at('websitePanelSet-1','[data-automation-id="website"]'),
                   w3: at('websitePanelSet-3','[data-automation-id="website"]'),
                   skills: document.querySelectorAll('[data-chips] .chip').length,
                 };
               }"""
        )

        print(
            f"\nWorkday My Experience — {before} fields before, {added} entries opened, "
            f"{len(fields)} after; applied {out['applied']}, failed {out['failed']}"
        )
        check("nothing to fill at first", before <= 2, True)
        check("opened every entry", added, 6)
        check("entry 1 job title", dom["e1_title"], "Software Engineer")
        check("entry 1 company", dom["e1_company"], "Paytm")
        check("entry 1 description", dom["e1_desc"], "Indonesia IoT")
        check("entry 1 currently here", dom["e1_current"], True)
        check("entry 2 is the 2nd job", dom["e2_title"], "Software Developer Intern")
        check("entry 2 company", dom["e2_company"], "Denr")
        check("education school", dom["school"], "National Institute")
        check("education degree", dom["degree"], "Bachelor's Degree")
        check("education field", dom["field"], "Computer Science")
        check("education gpa", dom["gpa"], "7.79")
        check("website 1 = linkedin", dom["w1"], "linkedin.com")
        check("website 3 = portfolio", dom["w3"], "is-a.dev")
        check("skills picked one by one", dom["skills"] >= 5, True)
        check("no field refused", len(out["failed"]), 0)

        if errors:
            failures.append(f"page errors: {errors[:3]}")
        await browser.close()


# ── Repeating entries with unrecognisable container ids ──────────────────────

UNKNOWN_IDS_HTML = """
<h3>Work Experience</h3>
<div data-automation-id="panelSet-abc-1">
  <label for="t1">Job Title</label><input id="t1">
  <label for="c1">Company</label><input id="c1">
  <label for="d1">Role Description</label><textarea id="d1"></textarea>
</div>
<div data-automation-id="panelSet-abc-2">
  <label for="t2">Job Title</label><input id="t2">
  <label for="c2">Company</label><input id="c2">
  <label for="d2">Role Description</label><textarea id="d2"></textarea>
</div>
<h3>Websites</h3>
<div data-automation-id="panelSet-xyz-1"><label for="u1">URL</label><input id="u1"></div>
<div data-automation-id="panelSet-xyz-2"><label for="u2">URL</label><input id="u2"></div>
"""


async def run_unknown_containers() -> None:
    """
    The real failure: a tenant whose entry containers are not named
    workExperience-1. Untagged fields fall through to the flat resolver, which
    has no alias for a bare "Company" or "Role Description", so they stay empty.
    Entry membership has to be recoverable from repetition order alone.
    """
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright

    from backend.api.main import app

    client = TestClient(app, base_url=LOCAL_API)
    print("\nRepeating entries when the container ids are unknown")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(UNKNOWN_IDS_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        fields = await page.evaluate("() => window.__TA.scrape().fields")

        def tagged(label, index):
            return next(
                (f for f in fields
                 if f["label"].strip().lower() == label.lower()
                 and f.get("section_index") == index),
                None,
            )

        check("first Company is entry 1", bool(tagged("Company", 1)), True)
        check("second Company is entry 2", bool(tagged("Company", 2)), True)
        check("first Role Description is entry 1", bool(tagged("Role Description", 1)), True)
        check("second Role Description is entry 2", bool(tagged("Role Description", 2)), True)
        check("Company tagged as experience",
              (tagged("Company", 1) or {}).get("section_kind"), "experience")
        check("URL tagged as website", (tagged("URL", 1) or {}).get("section_kind"), "website")
        check("second URL is entry 2", bool(tagged("URL", 2)), True)

        # "Fill a section" on employer 2's block. Numbered inside the block
        # alone it came back as entry 1 and was overwritten with employer 1.
        scoped = await page.evaluate(
            """() => window.__TA.scrape(document.querySelector('[data-automation-id="panelSet-abc-2"]'))
                        .fields.map(f => ({ label: f.label, kind: f.section_kind, index: f.section_index,
                                            idx: f.idx, tag: f.tag, type: f.type }))"""
        )
        check("section run holds only its block", len(scoped), 3)
        check("section run: Company is entry 2",
              next((f["index"] for f in scoped if f["label"] == "Company"), None), 2)
        section_fill = client.post("/api/autofill/resolve", json={
            "url": "https://acme.wd5.myworkdayjobs.com/x/apply", "page_title": "My Experience",
            "overwrite": True,
            "fields": [{"idx": f["idx"], "label": f["label"], "tag": f["tag"], "type": f["type"],
                        "section_kind": f["kind"], "section_index": f["index"]} for f in scoped],
        }).json()
        company_idx = next(f["idx"] for f in scoped if f["label"] == "Company")
        check("section run writes employer 2",
              next((f["value"] for f in section_fill["fills"] if f["idx"] == company_idx), ""), "Denr")

        data = client.post("/api/autofill/resolve", json={
            "url": "https://acme.wd5.myworkdayjobs.com/x/apply",
            "page_title": "My Experience", "fields": fields,
        }).json()
        values = {f["label"]: f["value"] for f in data["fills"] if f["action"] != "skip"}
        filled = [f for f in data["fills"] if f["action"] != "skip"]

        # 2 entries x (Job Title, Company, Role Description) + 2 URLs
        check("every field resolved", len(filled), 8)
        by_idx = {}
        for f in data["fills"]:
            if f["action"] != "skip" and f["key"]:
                by_idx[f["key"]] = by_idx.get(f["key"], 0) + 1
        check("employer 1 is Paytm",
              any(f["value"] == "Paytm" for f in filled), True)
        check("employer 2 is the internship",
              any("Denr" in f["value"] for f in filled), True)
        check("websites are three different links",
              len({f["value"] for f in filled if f["value"].startswith("http")}), 2)

        await browser.close()


async def run_tenant_variations() -> None:
    """
    Answers that differ per Workday tenant, all reported from live forms.

    No browser needed — these are resolver decisions, and every one of them
    silently left a required field blank rather than erroring.
    """
    from fastapi.testclient import TestClient

    from backend.api.main import app

    client = TestClient(app, base_url=LOCAL_API)
    print("\nTenant variations — device type, phone format, named links, split dates")

    def resolve(fields, url="https://acme.wd5.myworkdayjobs.com/x/apply"):
        data = client.post("/api/autofill/resolve", json={
            "url": url, "page_title": "Application", "fields": fields,
        }).json()
        return {f["idx"]: f for f in data["fills"]}

    def field(idx, label, **kw):
        base = {"idx": idx, "label": label, "tag": "input", "type": "text"}
        base.update(kw)
        return base

    # Phone Device Type: the taxonomy is per tenant. "Mobile" is preferred
    # where it exists; a tenant offering only Phone/Main must still answer.
    out = resolve([
        field("1", "Phone Device Type", tag="select", options=["Select", "Home", "Mobile", "Pager"]),
        field("2", "Phone Device Type", tag="select", options=["Select", "Phone", "Main", "Fax"]),
        field("3", "Phone Device Type", tag="button", role="combobox"),
    ])
    check("device type prefers Mobile", out["1"]["value"], "Mobile")
    check("device type falls back to Phone", out["2"]["value"], "Phone")
    check("device type not skipped", out["2"]["action"], "select")
    check("listbox gets the fallback list", "Main" in out["3"]["values"], True)
    check("listbox tries Mobile first", out["3"]["values"][0], "Mobile")

    # Phone number: the country code lives in its own control.
    out = resolve([
        field("1", "Phone Number", type="tel"),
        field("2", "Country Phone Code", tag="button", role="combobox"),
    ])
    check("phone number is national", out["1"]["value"], "9939964663")
    check("phone number has no +", out["1"]["value"].startswith("+"), False)
    check("country code is separate", out["2"]["value"], "+91")

    # A link box that names the network it wants is answered by name, not by
    # the position of its panel.
    out = resolve([
        field("1", "Please provide your LinkedIn profile",
              section_kind="website", section_index=2),
        field("2", "URL", section_kind="website", section_index=2),
        field("3", "Social Network URLs"),
    ])
    check("named LinkedIn box gets LinkedIn", "linkedin.com" in out["1"]["value"], True)
    check("unnamed panel 2 still positional", "github.com" in out["2"]["value"], True)
    check("Social Network URLs resolves", "linkedin.com" in out["3"]["value"], True)

    # Split date boxes. Workday labels them "Month"/"Year"; the scraper
    # qualifies them with their From/To group, and a current job leaves To blank.
    out = resolve([
        field("1", "From Month", section_kind="experience", section_index=1),
        field("2", "From Year", section_kind="experience", section_index=1),
        field("3", "To Month", section_kind="experience", section_index=1),
        field("4", "I currently work here", tag="input", type="checkbox",
              section_kind="experience", section_index=1),
        field("5", "To Month", section_kind="experience", section_index=2),
        field("6", "I currently work here", tag="input", type="checkbox",
              section_kind="experience", section_index=2),
    ])
    check("Paytm starts 01", out["1"]["value"], "01")
    check("Paytm starts 2025", out["2"]["value"], "2025")
    check("current job leaves To blank", out["3"]["action"], "skip")
    check("Paytm is ticked current", out["4"]["action"], "checkbox")
    check("past job keeps its end month", out["5"]["value"], "06")
    check("internship is NOT ticked current", out["6"]["action"], "skip")


ENTER_SKILLS_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div id="blockA">
    <label for="fn">First Name</label><input id="fn">
    <label for="ln">Last Name</label><input id="ln">
  </div>
  <div id="blockB">
    <label for="em">Email</label><input id="em">
    <label for="ph">Phone Number</label><input id="ph" type="tel">
  </div>
  <div data-automation-id="formField-skills">
    <label id="sk-label">Skills</label>
    <div data-automation-id="multiSelectContainer">
      <span class="chips"></span>
      <input id="sk" role="combobox" data-automation-id="searchBox" aria-labelledby="sk-label">
    </div>
  </div>
  <script>
    // A tag input with no listbox whatsoever: the only way in is type + Enter,
    // which is exactly how the failing Workday tenant behaves.
    var inp = document.getElementById('sk');
    inp.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter') return;
      var v = inp.value.trim();
      if (!v) return;
      var chip = document.createElement('span');
      chip.setAttribute('data-automation-id', 'selectedItem');
      chip.textContent = v;
      document.querySelector('.chips').appendChild(chip);
      inp.value = '';
    });
  </script>
</body>
"""


async def run_enter_commit_and_sections() -> None:
    """
    Two things the Workday skills picker forced.

    A picker with no listbox has to be driven by Enter, and a long form has to
    be fillable one block at a time.
    """
    from playwright.async_api import async_playwright

    print("\nEnter-commit pickers and section-scoped scraping")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(ENTER_SKILLS_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        await page.add_script_tag(path=str(EXT / "src" / "react-bridge.js"))
        await page.add_script_tag(path=str(EXT / "src" / "fill.js"))

        # Section scoping: the same page, three different answers.
        counts = await page.evaluate(
            """() => ({
                 all: window.__TA.scrape().fields.length,
                 a: window.__TA.scrape(document.querySelector('#blockA')).fields.length,
                 b: window.__TA.scrape(document.querySelector('#blockB')).fields.length,
                 bLabels: window.__TA.scrape(document.querySelector('#blockB'))
                            .fields.map(f => f.label),
               })"""
        )
        check("whole page sees every field", counts["all"] >= 5, True)
        check("section A is just its two", counts["a"], 2)
        check("section B is just its two", counts["b"], 2)
        check("section B holds Email", any("Email" in l for l in counts["bLabels"]), True)
        check("section B excludes First Name",
              any("First Name" in l for l in counts["bLabels"]), False)

        # Enter-commit: no listbox exists, so only a keypress can land a value.
        committed = await page.evaluate(
            """async () => {
                 const { fields, elements } = window.__TA.scrape();
                 const skill = fields.find(f => (f.label || '').toLowerCase().includes('skill'));
                 const res = await window.__TA.applyFills(
                   [{ idx: skill.idx, action: 'multiselect', value: 'Java',
                      values: ['Java', 'Python', 'Docker'], label: 'Skills', confidence: 'low' }],
                   elements, null);
                 return {
                   chips: Array.from(document.querySelectorAll('[data-automation-id="selectedItem"]'))
                            .map(c => c.textContent),
                   applied: res.applied.length,
                   failed: res.failed.length,
                   leftover: document.getElementById('sk').value,
                 };
               }"""
        )
        check("every skill committed", committed["chips"], ["Java", "Python", "Docker"])
        check("picker reported success", committed["applied"], 1)
        check("nothing failed", committed["failed"], 0)
        check("search box left clean", committed["leftover"], "")

        await browser.close()


# A picker whose options come from a server, which is what Workday's Skills and
# Degree prompts really are. The menu never goes blank between values: it holds
# the PREVIOUS query's rows until the new ones arrive. Deciding on the first
# non-empty render therefore reads a stale list and answers "no match" — the
# failure that looks like "manually searching and clicking works, the extension
# does not".
ASYNC_PROMPT_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div data-automation-id="formField-skills">
    <label id="sk-label">Skills</label>
    <div data-automation-id="multiSelectContainer">
      <span class="chips"></span>
      <input id="sk" role="combobox" data-automation-id="searchBox" aria-labelledby="sk-label">
    </div>
  </div>
  <div id="menu"></div>
  <script>
    var TAXONOMY = {
      java: ['Java', 'JavaScript', 'Java EE'],
      python: ['Python', 'Python 3'],
      sql: ['SQL', 'SQL Server']
    };
    var inp = document.getElementById('sk');
    var menu = document.getElementById('menu');
    var timer = null;
    window.__latency = 500;

    function render(rows) {
      menu.innerHTML = '';
      rows.forEach(function (text) {
        var row = document.createElement('div');
        row.setAttribute('data-automation-id', 'promptOption');
        row.textContent = text;
        row.addEventListener('click', function () {
          var chip = document.createElement('span');
          chip.setAttribute('data-automation-id', 'selectedItem');
          chip.textContent = text;
          document.querySelector('.chips').appendChild(chip);
          inp.value = '';
          // The menu keeps the rows it was showing, exactly as Workday does.
        });
        menu.appendChild(row);
      });
    }

    inp.addEventListener('input', function () {
      var q = inp.value.trim().toLowerCase();
      if (timer) clearTimeout(timer);
      if (!q) return;
      // Nothing changes on screen yet: the old rows stay put while the
      // request is in flight.
      timer = setTimeout(function () {
        render(TAXONOMY[q] || ['No matching results']);
      }, window.__latency);
    });

    // Enter commits nothing here: a taxonomy prompt only accepts its own rows.
  </script>
</body>
"""


async def run_async_prompt() -> None:
    """
    A server-backed picker must be given time to answer.

    The menu holds the previous value's rows while the new ones are fetched, so
    a picker that decides on the first non-empty render picks nothing from the
    second value onwards.
    """
    from playwright.async_api import async_playwright

    print("\nServer-backed prompt (stale rows before the real answer)")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(ASYNC_PROMPT_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        await page.add_script_tag(path=str(EXT / "src" / "react-bridge.js"))
        await page.add_script_tag(path=str(EXT / "src" / "fill.js"))

        out = await page.evaluate(
            """async () => {
                 const started = Date.now();
                 const { fields, elements } = window.__TA.scrape();
                 const skill = fields.find(f => (f.label || '').toLowerCase().includes('skill'));
                 const res = await window.__TA.applyFills(
                   [{ idx: skill.idx, action: 'multiselect', value: 'Java',
                      values: ['Java', 'Python', 'SQL'], label: 'Skills', confidence: 'low' }],
                   elements, null);
                 return {
                   chips: Array.from(document.querySelectorAll('[data-automation-id="selectedItem"]'))
                            .map(c => c.textContent),
                   applied: res.applied.length,
                   leftover: document.getElementById('sk').value,
                   ms: Date.now() - started,
                 };
               }"""
        )
        # The second and third values are the ones that regress: the first is
        # typed into an empty menu, so even the old code waited for it.
        check("every skill committed", out["chips"], ["Java", "Python", "SQL"])
        check("picker reported success", out["applied"], 1)
        check("search box left clean", out["leftover"], "")
        check("no page errors", errors, [])

        # A value the taxonomy does not hold must not hang on the deadline, and
        # must not click the "No matching results" row.
        miss = await page.evaluate(
            """async () => {
                 document.querySelector('.chips').innerHTML = '';
                 const started = Date.now();
                 const { fields, elements } = window.__TA.scrape();
                 const skill = fields.find(f => (f.label || '').toLowerCase().includes('skill'));
                 const res = await window.__TA.applyFills(
                   [{ idx: skill.idx, action: 'multiselect', value: 'Cobol',
                      values: ['Cobol'], label: 'Skills', confidence: 'low' }],
                   elements, null);
                 return {
                   chips: document.querySelectorAll('[data-automation-id="selectedItem"]').length,
                   failed: res.failed.length,
                   ms: Date.now() - started,
                 };
               }"""
        )
        check("unknown skill committed nothing", miss["chips"], 0)
        check("unknown skill reported failure", miss["failed"], 1)
        check("a miss does not run out the clock", miss["ms"] < 4000, True)

        await browser.close()


# Workday as it actually behaves, which no other fixture here models:
#
#   * the Skills picker is React controlled — typing into its input changes
#     nothing, the value is only accepted through React's own onKeyDown prop;
#   * its menu is a popup at body level, tied back by data-associated-widget,
#     with a second widget's popup open at the same time to prove the tie is
#     used;
#   * a date is two spinbuttons that only commit on ArrowUp;
#   * a checkbox reports through aria-checked, a tick after the click.
#
# Shapes and mechanisms from job_app_filler by Berel Levy (BSD-3-Clause).
WORKDAY_REACT_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div data-automation-id="formField-skills">
    <label id="sk-label">Skills</label>
    <div id="skillsWidget" data-automation-id="multiSelectContainer"
         role="combobox" aria-labelledby="sk-label">
      <ul data-automation-id="selectedItemList"></ul>
      <input id="sk">
    </div>
  </div>

  <div data-automation-id="formField-startDate">
    <label id="from-label">From</label>
    <div data-automation-id="dateWidget" aria-labelledby="from-label">
      <input aria-label="Month" data-automation-id="dateSectionMonth-input" data-committed="">
      <input aria-label="Year" data-automation-id="dateSectionYear-input" data-committed="">
    </div>
  </div>

  <div data-automation-id="formField-currentlyWorkHere">
    <input id="cwh" type="checkbox" aria-checked="false">
    <label for="cwh">I currently work here</label>
  </div>

  <script>
    var TAXONOMY = { python: 'Python', sql: 'SQL' };
    var AMBIGUOUS = { java: ['Java', 'JavaScript', 'Java EE'] };
    var list = document.querySelector('[data-automation-id="selectedItemList"]');

    function commit(text) {
      var li = document.createElement('li');
      li.textContent = text;
      list.appendChild(li);
      killPopups();
    }
    function killPopups() {
      var old = document.querySelectorAll('[data-automation-widget="wd-popup"]');
      for (var i = 0; i < old.length; i++) old[i].remove();
    }
    function openPopup(rows, owner) {
      var pop = document.createElement('div');
      pop.setAttribute('data-automation-widget', 'wd-popup');
      pop.setAttribute('data-associated-widget', owner);
      rows.forEach(function (text) {
        var row = document.createElement('div');
        row.setAttribute('data-automation-id', 'promptOption');
        row.textContent = text;
        row.addEventListener('click', function () { commit(text); });
        pop.appendChild(row);
      });
      document.body.appendChild(pop);
    }

    // A decoy: another control's menu, open at the same time, offering a row
    // with the same text. Picking from this one would be the page-wide scan.
    openPopup(['Java'], 'someOtherWidget');
    document.querySelector('[data-associated-widget="someOtherWidget"]')
            .firstChild.addEventListener('click', function () {
              window.__pickedWrongPopup = true;
            });

    // React's props, exactly where React puts them.
    var input = document.getElementById('sk');
    input['__reactProps$Quill'] = {
      onKeyDown: function (e) {
        if (!e || e.key !== 'Tab') return;
        var v = ((e.target && e.target.value) || '').trim();
        var k = v.toLowerCase();
        if (TAXONOMY[k]) { commit(TAXONOMY[k]); return; }
        if (AMBIGUOUS[k]) {
          // The search runs on the server: the rows land well after the
          // keystroke. This is the "it just searches and never selects" case.
          setTimeout(function () { openPopup(AMBIGUOUS[k], 'skillsWidget'); }, 700);
          return;
        }
        // Unknown: nothing commits and no menu opens.
      }
    };
    // Typing does nothing at all, which is the point.
    input.addEventListener('input', function () { window.__typedAt = Date.now(); });

    // Spinbuttons: only ArrowUp moves committed state.
    document.querySelectorAll('[data-automation-id^="dateSection"]').forEach(function (el) {
      el.addEventListener('keydown', function (e) {
        if (e.key !== 'ArrowUp') return;
        var next = parseInt(el.value || '0', 10) + 1;
        el.value = String(next);
        el.setAttribute('data-committed', String(next));
      });
    });

    // React-controlled checkbox: the click is owned, state lands a tick later.
    var cb = document.getElementById('cwh');
    cb.addEventListener('click', function (e) {
      e.preventDefault();
      setTimeout(function () {
        cb.setAttribute('aria-checked', 'true');
        cb.checked = true;
      }, 250);
    });
  </script>
</body>
"""


async def run_workday_react_widgets() -> None:
    """
    The real Workday widgets: React-controlled prompt, portal menu, spinbutton
    dates, a checkbox that answers late.
    """
    from playwright.async_api import async_playwright

    print("\nWorkday React widgets (prompt portal, spinbuttons, late checkbox)")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(WORKDAY_REACT_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        await page.add_script_tag(path=str(EXT / "src" / "react-bridge.js"))
        await page.add_script_tag(path=str(EXT / "src" / "fill.js"))

        out = await page.evaluate(
            """async () => {
                 const { fields, elements } = window.__TA.scrape();
                 const find = (needle) => fields.find(
                   f => (f.label || '').toLowerCase().includes(needle));
                 const skills = find('skill');
                 const month = fields.find(f => /month/i.test(f.label || ''));
                 const year = fields.find(f => /year/i.test(f.label || ''));
                 const here = find('currently work');
                 const res = await window.__TA.applyFills([
                   { idx: skills.idx, action: 'multiselect', value: 'Java',
                     values: ['Java', 'Python'], label: 'Skills' },
                   { idx: month.idx, action: 'text', value: '01', label: 'From Month' },
                   { idx: year.idx, action: 'text', value: '2025', label: 'From Year' },
                   { idx: here.idx, action: 'checkbox', value: 'Yes',
                     label: 'I currently work here' },
                 ], elements, null);
                 const cb = document.getElementById('cwh');
                 const part = (sel) => document.querySelector(sel).getAttribute('data-committed');
                 return {
                   chips: Array.from(document.querySelectorAll(
                            '[data-automation-id="selectedItemList"] > li')).map(li => li.textContent),
                   wrongPopup: !!window.__pickedWrongPopup,
                   month: part('[data-automation-id="dateSectionMonth-input"]'),
                   year: part('[data-automation-id="dateSectionYear-input"]'),
                   checked: cb.getAttribute('aria-checked'),
                   applied: res.applied.length,
                   failed: res.failed.map(f => f.label),
                 };
               }"""
        )

        # Java is ambiguous, so it has to come off this widget's own popup;
        # Python commits straight through React.
        check("both skills committed", out["chips"], ["Java", "Python"])
        check("did not pick from another widget's menu", out["wrongPopup"], False)
        check("month committed via spinbutton", out["month"], "1")
        check("year committed via spinbutton", out["year"], "2025")
        check("checkbox waited for aria-checked", out["checked"], "true")
        check("everything applied", out["applied"], 4)
        check("nothing failed", out["failed"], [])
        check("no page errors", errors, [])

        await browser.close()


async def run_legal_questions() -> None:
    """
    Work authorization, sponsorship and the other yes/no legal questions.

    Checked twice: once normally, and once with `custom_answers` emptied. The
    second pass is the point — several of these only ever resolved because a
    custom answer happened to cover them, so a profile edit would have
    silently turned them back into blanks or, worse, into an address.
    """
    from backend.applier.fields import resolve_value
    from backend.applier.profile import load_profile

    profile = load_profile()
    bare = load_profile()
    bare.custom_answers = {}

    print("\nLegal questions — must hold without custom_answers")
    cases = [
        ("Are you legally authorized to work in the listed work location?", "Yes"),
        ("Are you legally authorised to work in the country of the job location?", "Yes"),
        ("Do you have the legal right to work in the listed location?", "Yes"),
        ("Will you now or in future require a sponsorship?", "No"),
        ("Will you require company sponsorship now or at any time in the future?", "No"),
        ("Do you now or will you in the future require immigration sponsorship?", "No"),
        ("Have you ever been employed by this company?", "No"),
        ("Are you a current or former employee of the company?", "No"),
        ("Are you subject to any employment agreements with your current employer?", "No"),
        ("Do you require any accommodation during the interview process?", "No"),
        ("What are your total years of professional experience?", "2"),
    ]
    # These questions name no country: they mean the job's. An application to
    # an India-located job answers them; an unknown page leaves them blank.
    from backend.applier.fields import JOB_LOCATION

    token = JOB_LOCATION.set("Bengaluru, Karnataka")
    try:
        for label, want in cases:
            check(label[:26], resolve_value(bare, label), want)
    finally:
        JOB_LOCATION.reset(token)
    check("no job known -> blank",
          resolve_value(bare, "Will you now or in future require a sponsorship?"), "")

    # The precedence bug: a noun alias inside a yes/no question used to win.
    check("legal question is not an address",
          "Noida" in resolve_value(bare, "Do you have the legal right to work in the listed location?"),
          False)
    check("agreements question is not an employer",
          resolve_value(bare, "Are you subject to any employment agreements with your current employer?"),
          "No")

    # ...but a question-shaped label with no rule still falls back to the field,
    # and a plain field label is untouched by any of this.
    check("preferred work location", resolve_value(profile, "What is your preferred work location?"), "Noida")
    check("current company", resolve_value(profile, "Current Company"), "Paytm")
    check("email", resolve_value(profile, "Email Address"), "@")
    check("expected ctc", resolve_value(profile, "Expected CTC"), "2100000")
    check("linkedin", resolve_value(profile, "LinkedIn Profile"), "linkedin.com")


# ── Regressions: option matching, commit evidence, React state, orchestration ─
#
# Each fixture below was written to fail against the code it guards: revert
# the behaviour named in the check and it goes red. A check that passes both
# ways has not tested anything.

# A generic listbox (Workday selectWidget / any role=option menu) and a native
# <select>, both offering the sponsorship pair whose "Yes" row contains "now".
SPONSOR_LISTBOX_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div class="field">
    <label id="sp-l">Will you now or in the future require sponsorship?</label>
    <button type="button" id="sp" aria-haspopup="listbox" aria-labelledby="sp-l"
      data-options="Yes, I will now or in the future require sponsorship|No, I will not require sponsorship">Select One</button>
  </div>
  <div class="field">
    <label for="sp-sel">Sponsorship</label>
    <select id="sp-sel">
      <option value="">Select...</option>
      <option value="y">Yes, I will now or in the future require sponsorship</option>
      <option value="n">No, I will not require sponsorship</option>
    </select>
  </div>
  <script>
    var openList = null;
    function closeList() { if (openList) { openList.remove(); openList = null; } }
    document.querySelectorAll('[data-options]').forEach(function (t) {
      t.addEventListener('click', function () {
        closeList();
        var list = document.createElement('div');
        list.setAttribute('role', 'listbox');
        t.dataset.options.split('|').forEach(function (text) {
          var o = document.createElement('div');
          o.setAttribute('role', 'option');
          o.textContent = text;
          o.addEventListener('click', function () { t.textContent = text; closeList(); });
          list.appendChild(o);
        });
        document.body.appendChild(list);
        openList = list;
      });
    });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeList(); });
  </script>
</body>
"""

# react-select as it behaves on a value its menu does not hold: the menu keeps
# showing a row anyway ("Other"), and Enter commits whichever row is
# highlighted. `data-multi` makes it a tag picker whose commits are chips.
REACT_SELECT_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div class="field">
    <label id="rs-l">%s</label>
    <div class="select__control" role="combobox" id="rs" aria-labelledby="rs-l" %s>
      <span class="val">Select...</span><span class="tags"></span>
      <input class="rs-in" role="combobox">
    </div>
  </div>
  <script>
    var ctl = document.getElementById('rs');
    var openList = null;
    window.__committed = [];
    function closeList() { if (openList) { openList.remove(); openList = null; } }
    function commit(text) {
      if (ctl.hasAttribute('data-multi')) {
        var c = document.createElement('span');
        c.setAttribute('data-automation-id', 'selectedItem');
        c.textContent = text;
        ctl.querySelector('.tags').appendChild(c);
      } else {
        ctl.querySelector('.val').textContent = text;
      }
      window.__committed.push(text);
      closeList();
    }
    function open() {
      if (openList) return;
      var list = document.createElement('div');
      list.setAttribute('role', 'listbox');
      var o = document.createElement('div');
      o.setAttribute('role', 'option');
      o.textContent = 'Other';
      o.addEventListener('mousedown', function (e) { e.preventDefault(); });
      o.addEventListener('click', function () { commit('Other'); });
      list.appendChild(o);
      document.body.appendChild(list);
      openList = list;
    }
    ctl.addEventListener('click', open);
    var inp = ctl.querySelector('.rs-in');
    inp.addEventListener('input', open);
    inp.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && openList) commit(openList.querySelector('[role=option]').textContent);
    });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeList(); });
  </script>
</body>
"""


async def run_chip_count() -> None:
    """An empty chip container is not a chip — the selectedItemList bug's twin."""
    from playwright.async_api import async_playwright

    print("\nChip count — containers and empty shells are not values")
    html = """
      <div data-automation-id="formField-skills">
        <input id="empty" data-automation-id="searchBox">
        <div class="chips-container"></div>
      </div>
      <div data-automation-id="formField-langs">
        <input id="one" data-automation-id="searchBox">
        <div class="chips-container"><span class="chip">Java</span></div>
      </div>"""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(html)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        await page.add_script_tag(path=str(EXT / "src" / "react-bridge.js"))
        await page.add_script_tag(path=str(EXT / "src" / "fill.js"))
        counts = await page.evaluate(
            """() => ({
                 empty: window.__TA.chipCount(document.getElementById('empty')),
                 one: window.__TA.chipCount(document.getElementById('one')),
               })"""
        )
        check("empty chip container counts 0", counts["empty"], 0)
        check("one chip counts 1", counts["one"], 1)
        await browser.close()


async def run_option_matching() -> None:
    """Fixes 1 and 10: whole-word matching, and no commit without a match."""
    from playwright.async_api import async_playwright

    print("\nOption matching — whole words, polarity, no lone-row commits")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        async def load(html):
            await page.set_content(html)
            await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
            await page.add_script_tag(path=str(EXT / "src" / "react-bridge.js"))
            await page.add_script_tag(path=str(EXT / "src" / "fill.js"))

        await load(SPONSOR_LISTBOX_HTML)
        unit = await page.evaluate(
            """() => {
                 const b = window.__TA.bestOptionIndex;
                 return {
                   no: b(['Yes, I will now or in the future require sponsorship',
                          'No, I will not require sponsorship'], 'No'),
                   yes: b(['No, I will not', 'Yes, I will'], 'Yes'),
                   c: b(['C#', 'CSS', 'Cloud', 'Objective-C', 'C++'], 'C'),
                   cExact: b(['C#', 'C', 'CSS'], 'C'),
                   phone: b(['British Indian Ocean Territory (+246)', 'India (+91)'], '+91'),
                   transient: b(['No results found'], 'No'),
                   polarity: b(['Not a protected veteran'], 'Protected veteran'),
                   none: b(['None of the above'], 'No'),
                 };
               }"""
        )
        check("No picks 'No, I will not'", unit["no"], 1)
        check("Yes picks 'Yes, I will'", unit["yes"], 1)
        check("C matches none of C#/CSS/…", unit["c"], -1)
        check("C still matches C", unit["cExact"], 1)
        check("+91 matches India (+91)", unit["phone"], 1)
        check("No never picks 'No results'", unit["transient"], -1)
        check("negated option rejected", unit["polarity"], -1)
        check("No does not match None", unit["none"], -1)

        out = await page.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const idx = (id) => [...S.elements].find(([, e]) => e.id === id)[0];
                 const res = await window.__TA.applyFills([
                   { idx: idx('sp'), action: 'combobox', value: 'No', values: ['No'], label: 'sponsor' },
                   { idx: idx('sp-sel'), action: 'select', value: 'No', label: 'sponsor native' },
                 ], S.elements, null);
                 const sel = document.getElementById('sp-sel');
                 return {
                   combo: document.getElementById('sp').textContent.trim(),
                   native: sel.options[sel.selectedIndex].text,
                   applied: res.applied.length,
                 };
               }"""
        )
        # Reverting to substring matching clicks the "Yes, I will now…" row.
        check("listbox sponsorship = No", out["combo"].startswith("No, I will not"), True)
        check("native sponsorship = No", out["native"].startswith("No, I will not"), True)
        check("both applied", out["applied"], 2)

        # Fix 10: a single-value picker whose menu holds a different answer.
        await load(REACT_SELECT_HTML % ("How did you hear about us?", ""))
        combo = await page.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const idx = [...S.elements].find(([, e]) => e.id === 'rs')[0];
                 const res = await window.__TA.applyFills([
                   { idx, action: 'combobox', value: 'Company Website',
                     values: ['Company Website'], label: 'source' },
                 ], S.elements, null);
                 return { committed: window.__committed, failed: res.failed.length };
               }"""
        )
        # Reverting the settled lone-row click commits "Other".
        check("lone 'Other' row not clicked", combo["committed"], [])
        check("mismatch reported failed", combo["failed"], 1)

        # Fix 10: a tag picker — Enter would commit the highlighted "Other".
        await load(REACT_SELECT_HTML % ("Skills", "data-multi"))
        multi = await page.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const idx = [...S.elements].find(([, e]) => e.id === 'rs')[0];
                 const res = await window.__TA.applyFills([
                   { idx, action: 'multiselect', value: 'Kotlin', values: ['Kotlin'], label: 'Skills' },
                 ], S.elements, null);
                 return { committed: window.__committed, failed: res.failed.length };
               }"""
        )
        # Reverting the Enter guard lets react-select commit its first row.
        check("Enter did not commit 'Other'", multi["committed"], [])
        check("unheld skill reported failed", multi["failed"], 1)
        check("no page errors", errors, [])

        await browser.close()


# A React-controlled Workday prompt whose Tab keydown either opens this
# widget's own popup a beat later (mode "owned") or opens nothing, while some
# other widget's popup is already up (mode "unowned").
WORKDAY_PROMPT_EVIDENCE_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div data-automation-id="formField-skills">
    <label id="sk-label">Skills</label>
    <div id="skillsWidget" data-automation-id="multiSelectContainer"
         role="combobox" aria-labelledby="sk-label">
      <ul data-automation-id="selectedItemList"></ul>
      <input id="sk">
    </div>
  </div>
  <script>
    var list = document.querySelector('[data-automation-id="selectedItemList"]');
    window.__clicked = [];
    window.__mode = 'owned';
    window.__rows = [];
    function killPopups() {
      document.querySelectorAll('[data-automation-widget="wd-popup"]').forEach(function (p) { p.remove(); });
    }
    window.openPopup = function (rows, owner) {
      var pop = document.createElement('div');
      pop.setAttribute('data-automation-widget', 'wd-popup');
      pop.setAttribute('data-associated-widget', owner);
      rows.forEach(function (text) {
        var row = document.createElement('div');
        row.setAttribute('data-automation-id', 'promptOption');
        row.textContent = text;
        row.addEventListener('click', function () {
          window.__clicked.push(owner + ':' + text);
          if (owner === 'skillsWidget') {
            var li = document.createElement('li');
            li.textContent = text;
            list.appendChild(li);
          }
          // Either way the menu closes, which is all the old check looked at.
          killPopups();
        });
        pop.appendChild(row);
      });
      document.body.appendChild(pop);
    };
    window.killPopups = killPopups;
    document.getElementById('sk')['__reactProps$Quill'] = {
      onKeyDown: function (e) {
        if (!e || e.key !== 'Tab') return;
        if (window.__mode === 'owned') {
          setTimeout(function () { window.openPopup(window.__rows, 'skillsWidget'); }, 300);
        }
      }
    };
  </script>
</body>
"""


async def run_workday_prompt_evidence() -> None:
    """Fixes 1 and 2 on the React prompt path: whole tokens, and evidence tied to the widget."""
    from playwright.async_api import async_playwright

    print("\nWorkday prompt — whole-token rows, success read off this widget")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(WORKDAY_PROMPT_EVIDENCE_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        await page.add_script_tag(path=str(EXT / "src" / "react-bridge.js"))
        await page.add_script_tag(path=str(EXT / "src" / "fill.js"))

        run = """async ([mode, rows, decoy, value]) => {
                   window.killPopups();
                   window.__clicked = [];
                   document.querySelector('[data-automation-id="selectedItemList"]').innerHTML = '';
                   window.__mode = mode;
                   window.__rows = rows;
                   if (decoy) window.openPopup(decoy, 'someOtherWidget');
                   const S = window.__TA.scrape();
                   const f = S.fields.find(x => (x.label || '').toLowerCase().includes('skill'));
                   const res = await window.__TA.applyFills(
                     [{ idx: f.idx, action: 'multiselect', value, values: [value], label: 'Skills' }],
                     S.elements, null);
                   return {
                     chips: [...document.querySelectorAll('[data-automation-id="selectedItemList"] > li')]
                              .map(li => li.textContent),
                     clicked: window.__clicked,
                     applied: res.applied.length,
                     failed: res.failed.length,
                   };
                 }"""

        # Skill "C" against a taxonomy holding only C#, CSS, Cloud Computing.
        c = await page.evaluate(run, ["owned", ["C#", "CSS", "Cloud Computing"], None, "C"])
        check("skill C did not commit C#", c["chips"], [])
        check("skill C reported failed", c["failed"], 1)

        # This widget opens nothing; another widget's menu offers "Java".
        # Clicking there closes a popup, which the old check read as success.
        wrong = await page.evaluate(run, ["unowned", [], ["Java"], "Java"])
        check("other popup's row is no success", wrong["applied"], 0)
        check("reported failed, not green", wrong["failed"], 1)

        # An unowned popup's row is only ever clicked on an exact match.
        near = await page.evaluate(run, ["unowned", [], ["JavaScript"], "Java"])
        check("unowned near-miss not clicked", near["clicked"], [])

        # And the happy path still commits through its own popup.
        ok = await page.evaluate(run, ["owned", ["Java EE", "Java", "JavaScript"], ["Java"], "Java"])
        check("owned exact row committed", ok["chips"], ["Java"])
        check("owned commit applied", ok["applied"], 1)
        check("no page errors", errors, [])

        await browser.close()


# React-owned controls that revert what they did not set.
REACT_STATE_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div class="field"><input type="radio" id="r-never" name="rn" value="yes"><label for="r-never">Yes</label></div>
  <div class="field"><input type="radio" id="r-late" name="rl" value="yes"><label for="r-late">Yes</label></div>
  <div data-automation-id="formField-from">
    <input id="m-rev" aria-label="Month" data-committed="">
  </div>
  <script>
    // Never accepts: the click is cancelled, and a hand-set checked state is
    // reverted on the next tick, as React does on its next render.
    var never = document.getElementById('r-never');
    never.addEventListener('click', function (e) { e.preventDefault(); });
    never.addEventListener('change', function () { setTimeout(function () { never.checked = false; }, 0); });
    // Accepts, a tick late.
    var late = document.getElementById('r-late');
    late.addEventListener('click', function (e) {
      e.preventDefault();
      setTimeout(function () { late.checked = true; late.setAttribute('aria-checked', 'true'); }, 250);
    });
    // A date part that reverts any value it did not set itself, and ignores
    // ArrowUp: nothing written here survives.
    var m = document.getElementById('m-rev');
    m.addEventListener('input', function () { setTimeout(function () { m.value = m.dataset.committed; }, 30); });
  </script>
</body>
"""


async def run_react_state() -> None:
    """Fixes 5 and 6: a radio or date part only counts once React keeps it."""
    from playwright.async_api import async_playwright

    print("\nReact-owned state — radios and date parts must hold")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(REACT_STATE_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        await page.add_script_tag(path=str(EXT / "src" / "react-bridge.js"))
        await page.add_script_tag(path=str(EXT / "src" / "fill.js"))

        out = await page.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const idx = (id) => [...S.elements].find(([, e]) => e.id === id)[0];
                 const one = async (fill) => {
                   const r = await window.__TA.applyFills([fill], S.elements, null);
                   return r.applied.length === 1;
                 };
                 const never = await one({ idx: idx('r-never'), action: 'radio', value: 'Yes', label: 'never' });
                 const late = await one({ idx: idx('r-late'), action: 'radio', value: 'Yes', label: 'late' });
                 const month = await one({ idx: idx('m-rev'), action: 'text', value: '01', label: 'From Month' });
                 await new Promise(r => setTimeout(r, 100));
                 return {
                   never, late, month,
                   neverChecked: document.getElementById('r-never').checked,
                   lateChecked: document.getElementById('r-late').checked,
                   monthValue: document.getElementById('m-rev').value,
                 };
               }"""
        )
        # Reverting to `el.checked = true` reports the never-accepting radio applied.
        check("reverted radio reported failed", out["never"], False)
        check("reverted radio really unticked", out["neverChecked"], False)
        check("late radio waited for", out["late"], True)
        check("late radio ticked", out["lateChecked"], True)
        # Reverting to an immediate read-back reports the reverted month applied.
        check("reverted date part failed", out["month"], False)
        check("reverted date part is empty", out["monthValue"], "")
        check("no page errors", errors, [])

        await browser.close()


NAMELESS_RADIOS_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <fieldset>
    <legend>Have you ever been employed by this company?</legend>
    <label><input type="radio" required> Yes</label>
    <label><input type="radio" required> No</label>
  </fieldset>
  <fieldset>
    <legend>Are you willing to relocate to Bengaluru?</legend>
    <label><input type="radio" required> Yes</label>
    <label><input type="radio" required> No</label>
  </fieldset>
</body>
"""


async def run_nameless_radios() -> None:
    """Fix 4: radios with no name are grouped by their question, and never answered blindly."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright

    from backend.api.main import app

    client = TestClient(app, base_url=LOCAL_API)
    url = "https://acme.wd5.myworkdayjobs.com/x/apply"
    print("\nNameless radios — grouped by question, own label must be the answer")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(NAMELESS_RADIOS_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        fields = await page.evaluate("() => window.__TA.scrape().fields")
        await browser.close()

    radios = [f for f in fields if f["type"] == "radio"]
    keys = [f.get("group_key", "") for f in radios]
    check("four nameless radios scraped", len(radios), 4)
    check("same question shares a key", bool(keys[0]) and keys[0] == keys[1], True)
    check("different questions differ", keys[0] != keys[2] and keys[2] == keys[3], True)

    data = client.post("/api/autofill/resolve", json={
        "url": url, "page_title": "Application", "fields": fields,
    }).json()
    fills = [f for f in data["fills"] if f["action"] == "radio"]
    chosen = {f["label"]: next(r["option_label"] for r in radios if r["idx"] == f["idx"]) for f in fills}
    check("one fill per question", len(fills), 2)
    check("employed-here radio = No",
          chosen.get("Have you ever been employed by this company?"), "No")
    check("relocate radio = Yes", chosen.get("Are you willing to relocate to Bengaluru?"), "Yes")
    # With radios grouped one-by-one, the unanswered sibling of an answered
    # question still reported that question as needing the human.
    check("answered question not flagged",
          any("employed" in u for u in data["unresolved"]), False)

    # A radio that stands alone is only clicked when its own label is the answer.
    lone = client.post("/api/autofill/resolve", json={
        "url": url, "page_title": "Application", "fields": [{
            "idx": "9", "tag": "input", "type": "radio",
            "label": "Have you ever been employed by this company?",
            "group_label": "Have you ever been employed by this company?",
            "option_label": "Yes, I am now or was previously employed here",
        }],
    }).json()
    check("lone 'Yes…' radio not clicked for No",
          [f["idx"] for f in lone["fills"] if f["action"] == "radio"], [])

    # The gate must not depend on pick_option's own behaviour: the version this
    # was written against returned the sole option of a one-item list whatever
    # was asked. Stand that in and the radio must still not be clicked.
    from unittest import mock

    from backend.api import autofill as autofill_api
    from backend.applier.profile import load_profile

    lone_field = autofill_api.ScrapedField(
        idx="9", tag="input", type="radio",
        label="Have you ever been employed by this company?",
        group_label="Have you ever been employed by this company?",
        option_label="Yes, I am now or was previously employed here",
    )
    with mock.patch.object(autofill_api, "pick_option", lambda options, desired: options[0] if options else None):
        blind = autofill_api._resolve_radio_group(load_profile(), [lone_field], "", "")
    check("radio gate ignores a blind pick", [f.idx for f in blind], [])


# ── content.js / widget.js with a stubbed chrome.runtime ─────────────────────
#
# The real messaging only exists in the integration suite, but the logic that
# decides when a tally closes, what reaches innerHTML, and whether a panel can
# come back after a close is all in these two files, so a stub that records
# what they send is enough to pin it down.

CHROME_STUB_JS = """
(function () {
  window.__sent = [];
  window.__listeners = [];
  window.__resolveDelay = 0;
  window.__resolveReply = { ok: true, data: {
    fills: [], unresolved: [], sections_needed: {}, job_title: '', company: '',
    ats: 'unknown', known_job: false, has_resume: true } };
  function reply(msg) {
    if (msg.type === 'resolve') {
      return new Promise(function (r) { setTimeout(function () { r(window.__resolveReply); }, window.__resolveDelay); });
    }
    if (msg.type === 'ping') return { ok: true, data: { name: 'Test', ready: true, has_resume: true, missing: [] } };
    // Per-type replies a test sets: a value, or a function of the message.
    var custom = window.__replies && window.__replies[msg.type];
    if (custom) return typeof custom === 'function' ? custom(msg) : custom;
    return { ok: true };
  }
  window.chrome = { runtime: {
    id: 'test-extension', lastError: undefined,
    sendMessage: function (msg, cb) {
      window.__sent.push(msg);
      Promise.resolve(reply(msg)).then(function (r) { if (cb) cb(r); });
    },
    onMessage: { addListener: function (fn) { window.__listeners.push(fn); } },
  } };
  window.__deliver = function (msg) {
    window.__listeners.forEach(function (fn) { fn(msg, {}, function () {}); });
  };
  window.__count = function (type) { return window.__sent.filter(function (m) { return m.type === type; }).length; };
})();
"""

CONTENT_FORM_HTML = """
<!doctype html><meta charset="utf-8"><title>Apply</title><body>
  <form>
    <label for="e">Email</label><input id="e" type="email" name="email">
    <label for="a">A</label><input id="a">
    <label for="b">B</label><input id="b">
    <label for="c">C</label><input id="c">
  </form>
</body>
"""


async def _load_content(frame) -> None:
    await frame.add_script_tag(content=CHROME_STUB_JS)
    for name in ("react-bridge.js", "scrape.js", "fill.js", "widget.js", "content.js"):
        await frame.add_script_tag(path=str(EXT / "src" / name))


async def run_widget_lifecycle() -> None:
    """Fix 8: mount is idempotent, and a closed panel can be shown again."""
    from playwright.async_api import async_playwright

    print("\nWidget lifecycle — idempotent mount, close then show")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content("<!doctype html><body></body>")
        await page.add_script_tag(path=str(EXT / "src" / "widget.js"))
        out = await page.evaluate(
            """() => {
                 let clicks = 0;
                 // Fresh closures per mount, exactly as content.js passes them —
                 // addEventListener would silently dedupe one shared function.
                 const handlers = () => ({ onFill: () => { clicks += 1; }, onRefill() {}, onApplied() {},
                                           onTodoClick() {} });
                 const W = window.__TA.widget;
                 const first = W.mount(handlers()), second = W.mount(handlers());
                 W.mount(handlers());
                 const h = handlers();
                 const press = (sel) => {
                   const host = document.getElementById('Quill-widget-host');
                   if (host) host.shadowRoot.querySelector(sel).click();
                 };
                 press('[data-fill]');
                 const afterMounts = clicks;
                 press('[data-close]');
                 const closed = W.isMounted();
                 const again = W.mount(h);
                 const reopened = W.isMounted();
                 press('[data-fill]');
                 return { first, second, afterMounts, closed, again, reopened, total: clicks,
                          hosts: document.querySelectorAll('#Quill-widget-host').length };
               }"""
        )
        # Reverting: three mounts wire three click listeners, and a closed
        # panel never comes back because `host` is still set.
        check("first mount wires", out["first"], True)
        check("second mount is a no-op", out["second"], False)
        check("one click, one handler run", out["afterMounts"], 1)
        check("close unmounts", out["closed"], False)
        check("show after close rebuilds", out["reopened"], True)
        check("rebuilt panel is wired once", out["total"], 2)
        check("one panel on the page", out["hosts"], 1)

        # Reloading the extension invalidates chrome.runtime.getURL on open tabs;
        # mounting the panel must not throw Extension context invalidated.
        inv = await page.evaluate(
            """() => {
                 window.chrome = {
                   runtime: {
                     id: 'ext',
                     getURL() { throw new Error('Extension context invalidated.'); },
                   },
                 };
                 const host = document.getElementById('Quill-widget-host');
                 if (host) host.shadowRoot.querySelector('[data-close]').click();
                 const ok = window.__TA.widget.mount({
                   onFill() {}, onRefill() {}, onApplied() {}, onTodoClick() {},
                 });
                 return { ok, mounted: window.__TA.widget.isMounted() };
               }"""
        )
        check("mount survives invalidated chrome.runtime.getURL", inv["ok"] and inv["mounted"], True)
        await browser.close()


JD_TEXT = "We are looking for a backend engineer to build distributed payment systems. " * 6
WORKDAY_POSTING_HTML = f"""
<!doctype html><meta charset="utf-8"><title>Backend Engineer</title><body>
  <div data-automation-id="jobPostingDescription"><p>{JD_TEXT}</p></div>
  {CONTENT_FORM_HTML.split('<body>')[1].split('</body>')[0]}
</body>"""
GENERIC_MAIN_HTML = f"""
<!doctype html><body><main><p>{"Application form instructions and field help. " * 10}</p></main></body>"""


async def run_tailor_button() -> None:
    """Tailor resume: where the description comes from, and what the panel says."""
    from playwright.async_api import async_playwright

    print("\nTailor resume — finding the description, starting and polling a run")
    shadow = "document.getElementById('Quill-widget-host').shadowRoot"

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        # ── Finding the description ──
        await page.set_content(WORKDAY_POSTING_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        jd = await page.evaluate("() => window.__TA.jobDescription()")
        check("Workday posting container found", (jd or {}).get("source"), "page")
        check("...and it is an ATS container", (jd or {}).get("specific"), True)
        picked = await page.evaluate(
            """() => { const r = document.createRange();
                       r.selectNodeContents(document.querySelector('[data-automation-id="jobPostingDescription"] p'));
                       const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
                       return window.__TA.jobDescription(); }"""
        )
        check("a selection wins", (picked or {}).get("source"), "selection")
        await page.set_content(GENERIC_MAIN_HTML)
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        generic = await page.evaluate("() => window.__TA.jobDescription()")
        check("a generic <main> is not trusted as the JD", (generic or {}).get("specific"), False)
        await page.set_content("<!doctype html><body><main>Too short.</main></body>")
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        check("too little text is no description", await page.evaluate("() => window.__TA.jobDescription()"), None)

        # ── The run, on a posting page with a form below ──
        await page.set_content(WORKDAY_POSTING_HTML)
        await _load_content(page)
        await page.evaluate(
            """() => {
                 window.__TA.tailorPollMs = 50;
                 let polls = 0;
                 window.__replies = {
                   tailor: { ok: true, data: { job_id: 'job-1234abcd', state: 'running', source: 'this page' } },
                   tailorStatus: () => (++polls < 3)
                     ? { ok: true, data: { state: 'running' } }
                     : { ok: true, data: { state: 'done', ok: true, reworded: 3, refused: 1, pages: 1,
                                            pdf_url: 'http://localhost:8000/api/autopilot/resume/job-1234abcd' } },
                 };
               }"""
        )
        await page.wait_for_timeout(1300)            # watch() -> remember + mount
        check("the posting's JD is remembered for later steps", await page.evaluate("() => window.__count('rememberJd')"), 1)
        await page.evaluate(f"() => {shadow}.querySelector('[data-tailor]').click()")
        await page.wait_for_timeout(900)
        out = await page.evaluate(
            f"""() => {{
                 const sent = window.__sent.find((m) => m.type === 'tailor');
                 const m = {shadow}.querySelector('[data-msg]');
                 const a = m.querySelector('a');
                 return {{ source: sent && sent.payload.jd_source, chars: sent ? sent.payload.jd_text.length : 0,
                           text: m.textContent, href: a && a.getAttribute('href'),
                           button: {shadow}.querySelector('[data-tailor]').disabled }};
               }}"""
        )
        check("the page's JD is sent", out["source"], "page")
        check("...in full", out["chars"] >= 300, True)
        check("the panel reports the result", "3 line(s) reworded, 1 refused" in out["text"], True)
        check("...with a link to the PDF", out["href"], "http://localhost:8000/api/autopilot/resume/job-1234abcd")
        check("the button is usable again", out["button"], False)

        # ── A form step with no description: the remembered one is used ──
        await page.set_content(CONTENT_FORM_HTML)
        await _load_content(page)
        await page.evaluate(
            f"""() => {{
                 window.__TA.tailorPollMs = 50;
                 window.__replies = {{
                   recallJd: {{ ok: true, data: {{ text: {JD_TEXT!r} }} }},
                   tailor: {{ ok: false, error: '<img src=x onerror="window.__xss=1">' }},
                 }};
               }}"""
        )
        await page.wait_for_timeout(1300)
        await page.evaluate(f"() => {shadow}.querySelector('[data-tailor]').click()")
        await page.wait_for_timeout(400)
        out = await page.evaluate(
            f"""() => {{
                 const sent = window.__sent.find((m) => m.type === 'tailor');
                 const m = {shadow}.querySelector('[data-msg]');
                 return {{ source: sent && sent.payload.jd_source, imgs: m.querySelectorAll('img').length,
                           xss: !!window.__xss, text: m.textContent }};
               }}"""
        )
        check("no JD on the step -> the remembered one", out["source"], "remembered")
        check("a backend error is shown", "Could not tailor" in out["text"], True)
        check("...as text, not markup", (out["imgs"], out["xss"]), (0, False))
        check("no page errors", errors, [])
        await browser.close()


async def run_content_orchestration() -> None:
    """Fixes 7, 8 and 9 through content.js itself."""
    from playwright.async_api import async_playwright

    print("\ncontent.js — frame tally, busy frames, escaping, close/show")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        # ── Top frame ──
        await page.set_content(CONTENT_FORM_HTML)
        await _load_content(page)
        await page.wait_for_timeout(1300)          # watch() -> mount after its quiet spell

        shadow = "document.getElementById('Quill-widget-host').shadowRoot"
        state = await page.evaluate(
            f"""() => ({{ mounted: window.__TA.widget.isMounted(), pings: window.__count('ping') }})"""
        )
        check("panel mounted on its own", state["mounted"], True)
        check("one ping for one panel", state["pings"], 1)

        # Close, then let the page mutate: the panel stays closed, no re-ping.
        await page.evaluate(f"() => {shadow}.querySelector('[data-close]').click()")
        for _ in range(2):
            await page.evaluate("() => document.body.appendChild(document.createElement('div'))")
            await page.wait_for_timeout(900)
        state = await page.evaluate(
            """() => ({ mounted: window.__TA.widget.isMounted(), pings: window.__count('ping'),
                        hosts: document.querySelectorAll('#Quill-widget-host').length })"""
        )
        check("closed panel stays closed", state["mounted"], False)
        check("no ping per DOM mutation", state["pings"], 1)

        await page.evaluate("() => window.__deliver({ type: 'TA_SHOW' })")
        await page.wait_for_timeout(200)
        state = await page.evaluate(
            """() => ({ mounted: window.__TA.widget.isMounted(), pings: window.__count('ping'),
                        hosts: document.querySelectorAll('#Quill-widget-host').length })"""
        )
        # Reverting the host reset: Show after a close does nothing.
        check("Show brings the panel back", state["mounted"], True)
        check("still exactly one panel", state["hosts"], 1)

        # Fix 9: a page-controlled label in the failed list is text, not HTML.
        await page.evaluate(
            """() => {
                 window.__resolveReply = { ok: true, data: {
                   fills: [{ idx: '999', action: 'text', value: 'x',
                             label: '<img src=x onerror=__xss=1>' }],
                   unresolved: [], sections_needed: {}, job_title: '', company: '',
                   ats: 'unknown', known_job: false, has_resume: true } };
               }"""
        )
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.wait_for_timeout(1500)
        msg = await page.evaluate(
            f"""() => {{ const m = {shadow}.querySelector('[data-msg]');
                        return {{ text: m.textContent, imgs: m.querySelectorAll('img').length,
                                  xss: !!window.__xss }}; }}"""
        )
        check("failed label shown as text", "<img" in msg["text"], True)
        check("failed label is not markup", msg["imgs"], 0)
        check("page label ran no script", msg["xss"], False)

        # Fix 9, backend error path.
        await page.evaluate(
            """() => { window.__resolveReply = { ok: false, error: '<img src=x onerror="window.__xss2=1">' }; }"""
        )
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.wait_for_timeout(900)
        err = await page.evaluate(
            f"""() => ({{ imgs: {shadow}.querySelector('[data-msg]').querySelectorAll('img').length,
                         xss: !!window.__xss2 }})"""
        )
        check("backend error is not markup", err["imgs"], 0)
        check("backend error ran no script", err["xss"], False)

        # Fix 7: a frame that said "starting" and never reports is named.
        await page.evaluate(
            """() => {
                 window.__resolveReply = { ok: true, data: {
                   fills: [], unresolved: [], sections_needed: {}, job_title: '', company: '',
                   ats: 'unknown', known_job: false, has_resume: true } };
                 window.__TA.frameReportCapMs = 1200;
               }"""
        )
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.evaluate("() => window.__deliver({ type: 'TA_FRAME_STARTING' })")
        await page.wait_for_timeout(700)
        early = await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').disabled")
        await page.wait_for_timeout(1600)
        late = await page.evaluate(
            f"""() => ({{ busy: {shadow}.querySelector('[data-fill]').disabled,
                         text: {shadow}.querySelector('[data-msg]').textContent }})"""
        )
        check("tally waits for the frame", early, True)
        check("silent frame named, not dropped", "did not report" in late["text"], True)
        check("tally closed at the cap", late["busy"], False)

        # Fix 7: a stale report from another run is not counted; this run's is.
        await page.evaluate("() => { window.__TA.frameReportCapMs = 20000; }")
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.evaluate("() => window.__deliver({ type: 'TA_FRAME_STARTING' })")
        await page.wait_for_timeout(300)
        await page.evaluate(
            """() => {
                 const run = window.__sent.filter(m => m.type === 'broadcast'
                   && m.message.type === 'TA_RUN_FRAME').pop().message.opts.runId;
                 window.__deliver({ type: 'TA_REPORT', result: { runId: 'stale', scraped: 9, filled: 9,
                                    low: 0, failed: 0, unresolved: [] } });
                 window.__deliver({ type: 'TA_REPORT', result: { runId: run, scraped: 3, filled: 2,
                                    low: 0, failed: 0, unresolved: [] } });
               }"""
        )
        await page.wait_for_timeout(900)
        n_ok = await page.evaluate(f"() => {shadow}.querySelector('[data-n-ok]').textContent")
        check("only this run's report counted", n_ok, "2")

        # ── Child frame: a second run while the first is still filling ──
        child_src = CONTENT_FORM_HTML.replace('"', "&quot;")
        await page.set_content(f'<!doctype html><body><iframe id="f" srcdoc="{child_src}"></iframe></body>')
        await page.wait_for_timeout(300)
        frame = page.frames[1]
        await _load_content(frame)
        child = await frame.evaluate(
            """async () => {
                 window.__resolveDelay = 800;
                 window.__deliver({ type: 'TA_RUN_FRAME', opts: { runId: 'r1' } });
                 window.__deliver({ type: 'TA_RUN_FRAME', opts: { runId: 'r2' } });
                 await new Promise(r => setTimeout(r, 1600));
                 return {
                   resolves: window.__count('resolve'),
                   starting: window.__count('starting'),
                   reports: window.__sent.filter(m => m.type === 'report')
                              .map(m => `${m.result.runId}:${m.result.busyFrame ? 'busy' : 'done'}`),
                 };
               }"""
        )
        # Reverting the busy guard starts a second concurrent fill: 2 resolves.
        check("second run did not start a fill", child["resolves"], 1)
        check("both runs acked", child["starting"], 2)
        check("busy frame said so", child["reports"], ["r2:busy", "r1:done"])
        check("no page errors", errors, [])

        await browser.close()


# ── Integration: the real extension in Chrome ────────────────────────────────

def _serve(directory: Path):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", PORT), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


# Every other suite injects fill.js with a <script> tag, which puts it in the
# page's JS world, where Workday's `__reactProps$…` keys are visible. The real
# content script runs in an isolated world and cannot see them, so the React
# commit path passed here for weeks and never ran on a live tenant. This runs
# the same fixture through the unpacked extension and evaluates inside the
# content script's own world.
_ISOLATED_PROBE = """(async () => {
  const input = document.querySelector('[data-automation-id="multiSelectContainer"] input');
  const TA = window.__TA;
  if (!TA) return { hasTA: false };
  const { fields, elements } = TA.scrape();
  const skills = fields.find(f => (f.label || '').toLowerCase().includes('skill'));
  const res = await TA.applyFills([{ idx: skills.idx, action: 'multiselect', value: 'Java',
      values: ['Java', 'Python'], label: 'Skills' }], elements, null);
  return {
    hasTA: true,
    seesReactKeys: Object.keys(input).some(k => k.startsWith('__react')),
    chips: Array.from(document.querySelectorAll(
      '[data-automation-id="selectedItemList"] > li')).map(li => li.textContent),
    applied: res.applied.length,
  };
})()"""


async def run_real_extension_worlds() -> None:
    from playwright.async_api import async_playwright

    print("\nIntegration — real extension, Workday prompt from the isolated world")
    serve_dir = Path(tempfile.mkdtemp(prefix="ta-iso-"))
    (serve_dir / "wd.html").write_text(WORKDAY_REACT_HTML, encoding="utf-8")
    # Its own ephemeral port, so it never contends with PORT for the suite
    # after it (Windows refuses a rebind while the old one sits in TIME_WAIT).
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(serve_dir))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=tempfile.mkdtemp(prefix="ta-chrome-"),
            headless=False,  # the bundled headless shell does not load extensions
            args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}",
                  "--no-first-run", "--no-default-browser-check"],
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            cdp = await ctx.new_cdp_session(page)
            contexts: list[dict] = []
            cdp.on("Runtime.executionContextCreated", lambda e: contexts.append(e["context"]))
            await cdp.send("Runtime.enable")
            await page.goto(f"http://127.0.0.1:{port}/wd.html")
            await page.wait_for_timeout(2500)
            ours = [c for c in contexts
                    if c.get("auxData", {}).get("type") == "isolated" and "Quill" in c.get("name", "")]
            check("content script world found", bool(ours), True)
            if not ours:
                return
            r = await cdp.send("Runtime.evaluate", {"expression": _ISOLATED_PROBE, "contextId": ours[-1]["id"],
                                                    "awaitPromise": True, "returnByValue": True})
            out = r.get("result", {}).get("value") or {}
            check("fill.js loaded", out.get("hasTA"), True)
            # The premise: if this ever reads True the probe is in the wrong world.
            check("React keys invisible here", out.get("seesReactKeys"), False)
            check("skills committed", out.get("chips"), ["Java", "Python"])
            check("skills applied", out.get("applied"), 1)
        finally:
            await ctx.close()
            httpd.shutdown()
            httpd.server_close()


async def run_integration() -> None:
    import urllib.error
    import urllib.request

    from playwright.async_api import async_playwright

    try:
        urllib.request.urlopen("http://localhost:8000/api/autofill/ping", timeout=3).read()
    except (urllib.error.URLError, OSError) as exc:
        print(f"\nSKIP integration: backend not reachable ({exc}). Start it with `python run.py`.")
        return

    httpd = _serve(EXT / "test")
    profile = Path(tempfile.mkdtemp(prefix="ta-chrome-"))

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=False,
            args=[
                f"--disable-extensions-except={EXT}",
                f"--load-extension={EXT}",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"http://127.0.0.1:{PORT}/harness-iframe.html")
            await page.wait_for_timeout(3000)

            print("\nIntegration — real extension, form inside an iframe")
            check("service worker running", len(ctx.service_workers), 1)
            check("widget mounted from iframe", await page.locator("#Quill-widget-host").count(), 1)

            panel = page.locator("#Quill-widget-host").locator("css=.panel")
            check("backend connected", await panel.locator("[data-dot]").get_attribute("class"), "up")

            await panel.locator("[data-fill]").click()
            await page.wait_for_timeout(6000)

            n_ok = await panel.locator("[data-n-ok]").inner_text()
            n_low = await panel.locator("[data-n-low]").inner_text()
            n_todo = await panel.locator("[data-n-todo]").inner_text()
            msg = (await panel.locator("[data-msg]").inner_text()) if await panel.locator("[data-msg]").is_visible() else ""
            print(f"    panel counters: filled={n_ok} check={n_low} you={n_todo} msg={msg!r}")
            check("fields reported filled", int(n_ok) >= 7, True)
            check("top frame filled", await page.locator("#top-email").input_value(), "@")

            frame = page.frames[1]
            check("iframe first name", await frame.locator("#f").input_value(), "Ashutosh")
            check("iframe phone", await frame.locator("#p").input_value(), "9939964663")
            check(
                "iframe radio group",
                await frame.evaluate(
                    "() => { const e = document.querySelector('input[name=\"auth\"]:checked'); return e ? e.value : ''; }"
                ),
                "yes",
            )
            check(
                "iframe resume upload",
                await frame.evaluate("() => document.querySelector('#r').files.length"),
                1,
            )
        finally:
            await ctx.close()
            httpd.shutdown()


# ── New regressions: widget overflow, Lever form, Workday Skills variants ────

LEVER_FORM_HTML = """
<!doctype html><meta charset="utf-8"><title>Backend Engineer — Acme | Lever</title><body>
  <form id="application-form">
    <div class="section page-centered application-form">
      <h4>Submit your application</h4>
      <ul>
        <li class="application-question resume">
          <label>
            <div class="application-label">Resume/CV<span class="required">✱</span></div>
            <div class="application-field">
              <a href="#" class="postings-btn visible-resume-upload">
                <span class="default-label">ATTACH RESUME/CV</span>
                <input class="application-file-input invisible-resume-upload" id="resume-upload-input"
                       name="resume" type="file" style="opacity:0;width:1px;height:1px">
              </a>
            </div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">Full name<span class="required">✱</span></div>
            <div class="application-field"><input id="lv-name" type="text" name="name" required></div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">Email<span class="required">✱</span></div>
            <div class="application-field"><input id="lv-email" type="email" name="email" required></div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">
              <div class="text">Phone<span class="required">✱</span></div>
              <div class="description">Include country code if outside the US</div>
            </div>
            <div class="application-field"><input id="lv-phone" type="text" name="phone" required></div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">Current location</div>
            <div class="application-field">
              <input id="location-input" class="location-input" type="text" name="location" autocomplete="off">
              <input id="selected-location" type="hidden" name="selectedLocation">
              <div class="dropdown-results" id="loc-results" style="display:none"></div>
            </div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">Current company</div>
            <div class="application-field"><input id="lv-org" type="text" name="org"></div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">LinkedIn URL</div>
            <div class="application-field"><input id="lv-li" type="text" name="urls[LinkedIn]"></div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">GitHub URL</div>
            <div class="application-field"><input id="lv-gh" type="text" name="urls[GitHub]"></div>
          </label>
        </li>
        <li class="application-question">
          <label>
            <div class="application-label">Website</div>
            <div class="application-field"><input id="lv-web" type="text" name="urls[Portfolio]"></div>
          </label>
        </li>
        <li class="application-question custom-question">
          <label>
            <div class="application-label">
              <div class="text">Country<span class="required">✱</span></div>
            </div>
            <div class="application-field">
              <select id="lv-country" name="cards[c1][field0]" required>
                <option value="">Select ...</option>
                <option value="Afghanistan">Afghanistan</option>
                <option value="Australia">Australia</option>
                <option value="Canada">Canada</option>
                <option value="Germany">Germany</option>
                <option value="India">India</option>
                <option value="United Kingdom">United Kingdom</option>
                <option value="United States">United States</option>
              </select>
            </div>
          </label>
        </li>
        <li class="application-question custom-question">
          <div class="application-label">
            <div class="text">Will you now or in the future require sponsorship?<span class="required">✱</span></div>
          </div>
          <div class="application-field">
            <ul data-qa="multiple-choice">
              <li><label><input type="radio" name="cards[c1][field1]" value="Yes" required><span>Yes</span></label></li>
              <li><label><input type="radio" name="cards[c1][field1]" value="No" required><span>No</span></label></li>
            </ul>
          </div>
        </li>
      </ul>
    </div>
    <div class="section page-centered application-form">
      <h4>Additional information</h4>
      <textarea id="additional-information" name="comments"
        placeholder="Add a cover letter or anything else you want to share."></textarea>
    </div>
  </form>
  <script>
    window.__fieldsWhenFileUploaded = null;
    document.getElementById('resume-upload-input').addEventListener('change', function () {
      window.__fieldsWhenFileUploaded = {
        name: document.getElementById('lv-name').value,
        email: document.getElementById('lv-email').value,
      };
    });
    var loc = document.getElementById('location-input');
    var results = document.getElementById('loc-results');
    loc.addEventListener('input', function () {
      if (!loc.value.trim()) { results.style.display = 'none'; results.innerHTML = ''; return; }
      setTimeout(function () {
        results.innerHTML = '';
        ['Noida, Uttar Pradesh, India', 'Bengaluru, Karnataka, India'].forEach(function (place) {
          var item = document.createElement('div');
          item.className = 'dropdown-location';
          item.textContent = place;
          item.addEventListener('click', function () {
            loc.value = place;
            document.getElementById('selected-location').value = place;
            results.style.display = 'none';
          });
          results.appendChild(item);
        });
        results.style.display = 'block';
      }, 150);
    });
  </script>
</body>
"""


async def run_lever_form() -> None:
    """Lever /apply: wrapping <label>, <select>, radios, location autocomplete, file upload order."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright

    from backend.api.main import app

    client = TestClient(app, base_url=LOCAL_API)
    url = "https://jobs.lever.co/acme/1111-2222/apply"
    print("\nLever /apply — wrapping labels, selects, radios, location autocomplete")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(LEVER_FORM_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        fields = await page.evaluate("() => { window.__S = window.__TA.scrape(); return window.__S.fields; }")
        country_field = next((f for f in fields if f["id"] == "lv-country"), None)
        phone_field = next((f for f in fields if f["id"] == "lv-phone"), None)
        radios = [f for f in fields if f["type"] == "radio"]

        # Reverting labelText() dumps every <option> into the <select>'s label.
        check("Lever select label excludes options", (country_field or {}).get("label") == "Country", True)
        # Reverting .application-label > .text includes the country-code description.
        check("Lever phone label excludes description", (phone_field or {}).get("label") == "Phone", True)
        # Reverting groupLabelFor() tags the No radio with "Yes".
        check("Lever No radio keeps real question",
              all("sponsorship" in (r.get("group_label") or "").lower() for r in radios) and len(radios) == 2,
              True)

        data = client.post(
            "/api/autofill/resolve",
            json={"url": url, "page_title": await page.title(), "fields": fields},
        ).json()
        resume = client.get("/api/autofill/resume").json()
        res = await page.evaluate(
            """async ([fills, resume]) => {
                 const file = window.__TA.base64ToFile(resume.b64, resume.filename, resume.mime);
                 const out = await window.__TA.applyFills(fills, window.__S.elements, file);
                 const r = document.querySelector('input[name="cards[c1][field1]"]:checked');
                 return {
                   applied: out.applied.length,
                   failed: out.failed.map(f => f.label),
                   name: document.getElementById('lv-name').value,
                   email: document.getElementById('lv-email').value,
                   phone: document.getElementById('lv-phone').value,
                   location: document.getElementById('location-input').value,
                   selectedLocation: document.getElementById('selected-location').value,
                   org: document.getElementById('lv-org').value,
                   linkedin: document.getElementById('lv-li').value,
                   github: document.getElementById('lv-gh').value,
                   website: document.getElementById('lv-web').value,
                   country: document.getElementById('lv-country').value,
                   sponsor: r ? r.value : '',
                   resume: document.getElementById('resume-upload-input').files.length,
                   whenUploaded: window.__fieldsWhenFileUploaded,
                 };
               }""",
            [data["fills"], resume],
        )
        check("Lever full name", res["name"], "Ashutosh")
        check("Lever email", res["email"], "@")
        check("Lever phone is national number", res["phone"], "9939964663")
        check("Lever location selected", res["selectedLocation"], "Noida")
        check("Lever current company", res["org"], "Paytm")
        check("Lever LinkedIn", res["linkedin"], "linkedin.com")
        check("Lever GitHub", res["github"], "github.com")
        check("Lever Website gets portfolio, not LinkedIn", "is-a.dev" in res["website"], True)
        check("Lever country select", res["country"], "India")
        check("Lever sponsorship radio = No", res["sponsor"], "No")
        check("Lever resume attached", res["resume"], 1)
        # Reverting file-last ordering uploads resume before name/email are filled.
        check("Lever file uploaded after text fields",
              bool((res["whenUploaded"] or {}).get("name")) and bool((res["whenUploaded"] or {}).get("email")),
              True)
        check("Lever nothing failed", res["failed"], [])
        check("no page errors", errors, [])
        await browser.close()


async def run_widget_overflow() -> None:
    """Long errors must never push the widget header / minimize button off-screen."""
    from playwright.async_api import async_playwright

    print("\nWidget layout — tall errors stay scrollable and header stays reachable")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1024, "height": 560})
        await page.set_content("<!doctype html><body></body>")
        await page.add_script_tag(path=str(EXT / "src" / "widget.js"))

        out = await page.evaluate(
            """() => {
                 const W = window.__TA.widget;
                 W.mount({ onFill() {}, onRefill() {}, onApplied() {}, onTodoClick() {} });
                 const host = document.getElementById('Quill-widget-host');
                 const sr = host.shadowRoot;
                 const panel = sr.querySelector('.panel');
                 const toggle = sr.querySelector('[data-toggle]');
                 const actionsRow = sr.querySelector('[data-actions]');
                 const hiddenInitially = getComputedStyle(actionsRow).display === 'none';

                 W.showResults({ filled: 2, low: 1, todo: 18 });
                 W.showTodo(Array.from({ length: 18 }, (_, i) => `Required question number ${i + 1} with a long label`));
                 const hugeErr = 'VeryLongUnbrokenErrorToken'.repeat(60) + '<br>' + 'Line of error detail.<br>'.repeat(40);
                 W.message(hugeErr, 'err');

                 const pr = panel.getBoundingClientRect();
                 const tr = toggle.getBoundingClientRect();
                 toggle.click();
                 const collapsed = panel.classList.contains('collapsed');
                 const cr = panel.getBoundingClientRect();
                 return {
                   hiddenInitially,
                   panelTop: pr.top,
                   panelBottom: pr.bottom,
                   panelHeight: pr.height,
                   toggleTop: tr.top,
                   toggleBottom: tr.bottom,
                   vh: window.innerHeight,
                   collapsed,
                   collapsedHeight: cr.height,
                 };
               }"""
        )
        check("hidden row stays display:none initially", out["hiddenInitially"], True)
        check("panel top stays inside viewport", out["panelTop"] >= 0, True)
        check("panel height capped to viewport", out["panelHeight"] <= out["vh"], True)
        check("minimize button is on-screen", out["toggleTop"] >= 0 and out["toggleBottom"] <= out["vh"], True)
        check("minimize button collapses panel", out["collapsed"], True)
        check("collapsed panel shrinks to header", out["collapsedHeight"] <= 60, True)
        await browser.close()


# Real Workday Skills searchBox: typing updates React state, Enter submits the
# server search (Tab does nothing), chips live in a sibling selectedItemList,
# empty container shows "0 items selected", rows are menuItem+checkbox+promptOption,
# and previous rows stay visible while the next query is in flight.
WORKDAY_SKILLS_ENTER_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div data-automation-id="formField-skills">
    <label id="sk-l">Skills</label>
    <ul data-automation-id="selectedItemList">
      <li><div data-automation-id="selectedItem">Python</div></li>
    </ul>
    <div id="sk-widget" data-automation-id="multiSelectContainer" role="combobox" aria-labelledby="sk-l">
      <span class="sr">0 items selected</span>
      <input id="sk-in" data-automation-id="searchBox" placeholder="Search">
    </div>
  </div>
  <script>
    var TAXONOMY = {
      python: ['Python', 'Python 3'],
      java: ['Java', 'JavaScript', 'Java EE'],
      sql: ['SQL', 'SQL Server'],
      docker: ['Docker', 'Docker Compose'],
    };
    var list = document.querySelector('[data-automation-id="selectedItemList"]');
    var inp = document.getElementById('sk-in');
    var popup = null;

    function toggleChip(text) {
      var existing = [...list.querySelectorAll('li')].find(li => li.textContent.trim() === text);
      if (existing) { existing.remove(); return; }
      var li = document.createElement('li');
      var inner = document.createElement('div');
      inner.setAttribute('data-automation-id', 'selectedItem');
      inner.textContent = text;
      li.appendChild(inner);
      list.appendChild(li);
    }

    function openPopup(rows) {
      if (!popup) {
        popup = document.createElement('div');
        popup.setAttribute('data-automation-widget', 'wd-popup');
        popup.setAttribute('data-associated-widget', 'sk-widget');
        document.body.appendChild(popup);
      }
      popup.innerHTML = '';
      rows.forEach(function (text) {
        var mi = document.createElement('div');
        mi.setAttribute('data-automation-id', 'menuItem');
        mi.setAttribute('role', 'option');
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        var opt = document.createElement('div');
        opt.setAttribute('data-automation-id', 'promptOption');
        opt.textContent = text;
        // Only clicking the checkbox or menuItem toggles the skill, not Tab.
        cb.addEventListener('click', function (e) { e.stopPropagation(); toggleChip(text); });
        mi.addEventListener('click', function () { cb.checked = !cb.checked; toggleChip(text); });
        mi.append(cb, opt);
        popup.appendChild(mi);
      });
    }

    var searchVal = '';
    inp.addEventListener('input', function () { searchVal = inp.value; });
    inp['__reactProps$Quill'] = {
      onKeyDown: function (e) {
        // Tab does nothing on this Workday Skills searchBox — only Enter searches.
        if (!e || e.key !== 'Enter') return;
        var q = (searchVal || (e.target && e.target.value) || '').trim().toLowerCase();
        setTimeout(function () { openPopup(TAXONOMY[q] || ['No items found']); }, 250);
      }
    };
  </script>
</body>
"""

# Generic Enter-to-search picker with NO React props: typing opens no menu;
# pressing Enter fetches options asynchronously into [role="option"].
ENTER_TO_SEARCH_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div class="field">
    <label for="sk2">Skills</label>
    <div class="chips" id="chips2"></div>
    <input id="sk2" role="combobox" placeholder="Search">
  </div>
  <div id="menu2"></div>
  <script>
    var MAP = { java: ['Java', 'JavaScript'], python: ['Python'], sql: ['SQL'] };
    var inp = document.getElementById('sk2');
    var menu = document.getElementById('menu2');
    inp.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter') return;
      var q = inp.value.trim().toLowerCase();
      setTimeout(function () {
        menu.innerHTML = '';
        (MAP[q] || []).forEach(function (text) {
          var row = document.createElement('div');
          row.setAttribute('role', 'option');
          row.textContent = text;
          row.addEventListener('click', function () {
            var c = document.createElement('span');
            c.className = 'chip';
            c.textContent = text;
            document.getElementById('chips2').appendChild(c);
            inp.value = '';
            menu.innerHTML = '';
          });
          menu.appendChild(row);
        });
      }, 200);
    });
  </script>
</body>
"""


async def run_workday_skills_variants() -> None:
    """Skills filling: Enter-to-search Workday searchBox, pre-selected skill preservation, generic Enter-to-search."""
    from playwright.async_api import async_playwright

    print("\nSkills pickers — Workday Enter-to-search, empty placeholder, generic Enter-to-search")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        # 1. Empty multiSelectContainer showing "0 items selected" must scrape value == "".
        await page.set_content("""<!doctype html><body>
          <div data-automation-id="formField-skills">
            <label id="l">Skills</label>
            <div data-automation-id="multiSelectContainer" aria-labelledby="l">
              <ul data-automation-id="selectedItemList"></ul>
              <span>0 items selected</span><input data-automation-id="searchBox">
            </div>
          </div></body>""")
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        scraped_empty = await page.evaluate("() => window.__TA.scrape().fields[0].value")
        check("'0 items selected' scrapes as empty", scraped_empty, "")

        # 2. Workday Enter-to-search Skills picker with pre-selected Python.
        await page.set_content(WORKDAY_SKILLS_ENTER_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))
        out = await page.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const f = S.fields.find(x => (x.label || '').toLowerCase().includes('skill'));
                 const res = await window.__TA.applyFills(
                   [{ idx: f.idx, action: 'multiselect', value: 'Python',
                      values: ['Python', 'Java', 'SQL', 'Docker'], label: 'Skills' }],
                   S.elements, null);
                 return {
                   chips: [...document.querySelectorAll('[data-automation-id="selectedItem"]')]
                            .map(n => n.textContent.trim()),
                   applied: res.applied.length,
                   failed: res.failed.length,
                 };
               }"""
        )
        check("Python preserved and all 3 new skills added", out["chips"], ["Python", "Java", "SQL", "Docker"])
        check("Workday Enter-to-search applied", out["applied"], 1)
        check("Workday Enter-to-search no failure", out["failed"], 0)

        # 3. Generic Enter-to-search picker without React props.
        await page.set_content(ENTER_TO_SEARCH_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))
        gen = await page.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const f = S.fields.find(x => (x.label || '').toLowerCase().includes('skill'));
                 const res = await window.__TA.applyFills(
                   [{ idx: f.idx, action: 'multiselect', value: 'Java',
                      values: ['Java', 'Python', 'SQL'], label: 'Skills' }],
                   S.elements, null);
                 return {
                   chips: [...document.querySelectorAll('#chips2 .chip')].map(n => n.textContent.trim()),
                   applied: res.applied.length,
                 };
               }"""
        )
        check("generic Enter-to-search adds all skills", gen["chips"], ["Java", "Python", "SQL"])
        check("generic Enter-to-search applied", gen["applied"], 1)
        check("no page errors", errors, [])
        await browser.close()


# Live-shaped 2026 Workday My Experience dates:
#   * non-consecutive block ids (`workExperience-16`, `workExperience-17`, `education-9`)
#   * deeply nested (>6 levels) formField wrappers
#   * `dateSection*-display` overlaid over opacity:0 inputs
#   * placeholder "MM" / "YYYY" in .value
#   * Month=01 clamping spinbutton (0+ArrowUp stays 0; 2+ArrowDown commits 01)
#   * Month=06 auto-focus-advancing spinbutton (input before ArrowUp corrupts focus;
#     DOM value without input + ArrowUp commits cleanly)
#   * Education Year spinbuttons that ONLY respond to MAIN-world React onKeyDown
#   * A broken date part whose -display stays "MM" (must report failed)
WORKDAY_DATES_HARDENING_HTML = r"""
<!doctype html><meta charset="utf-8"><body>
  <div data-automation-id="workExperienceSection">
    <div data-automation-id="workExperience-16">
      <div data-automation-id="formField-jobTitle">
        <label for="jt1">Job Title</label><input id="jt1" data-automation-id="jobTitle">
      </div>
      <div data-automation-id="formField-startDate">
        <label>From</label>
        <div><div><div><div><div><div>
          <div data-automation-id="dateInputWrapper">
            <div class="seg">
              <div data-automation-id="dateSectionMonth-display">MM</div>
              <input id="workExperience-16--startDate-dateSectionMonth-input"
                     data-automation-id="dateSectionMonth-input"
                     role="spinbutton" aria-label="Month" aria-valuenow="0"
                     value="MM" style="opacity:0;width:24px;height:20px">
            </div>
            <div class="seg">
              <div data-automation-id="dateSectionYear-display">YYYY</div>
              <input id="workExperience-16--startDate-dateSectionYear-input"
                     data-automation-id="dateSectionYear-input"
                     role="spinbutton" aria-label="Year" aria-valuenow="0"
                     value="YYYY" style="opacity:0;width:44px;height:20px">
            </div>
          </div>
        </div></div></div></div></div></div>
      </div>
      <div data-automation-id="formField-endDate">
        <label>To</label>
        <div data-automation-id="dateInputWrapper">
          <div class="seg">
            <div data-automation-id="dateSectionMonth-display">MM</div>
            <input id="workExperience-16--endDate-dateSectionMonth-input"
                   data-automation-id="dateSectionMonth-input"
                   role="spinbutton" aria-label="Month" value="">
          </div>
          <div class="seg">
            <div data-automation-id="dateSectionYear-display">YYYY</div>
            <input id="workExperience-16--endDate-dateSectionYear-input"
                   data-automation-id="dateSectionYear-input"
                   role="spinbutton" aria-label="Year" value="">
          </div>
        </div>
      </div>
    </div>

    <div data-automation-id="workExperience-17">
      <div data-automation-id="formField-jobTitle">
        <label for="jt2">Job Title</label><input id="jt2" data-automation-id="jobTitle">
      </div>
      <div data-automation-id="formField-startDate">
        <label>From</label>
        <div data-automation-id="dateInputWrapper">
          <div class="seg">
            <div data-automation-id="dateSectionMonth-display">MM</div>
            <input id="workExperience-17--startDate-dateSectionMonth-input"
                   data-automation-id="dateSectionMonth-input"
                   role="spinbutton" aria-label="Month" value="">
          </div>
          <div class="seg">
            <div data-automation-id="dateSectionYear-display">YYYY</div>
            <input id="workExperience-17--startDate-dateSectionYear-input"
                   data-automation-id="dateSectionYear-input"
                   role="spinbutton" aria-label="Year" value="">
          </div>
        </div>
      </div>
      <div data-automation-id="formField-endDate">
        <label>To</label>
        <div data-automation-id="dateInputWrapper">
          <div class="seg">
            <div data-automation-id="dateSectionMonth-display">MM</div>
            <input id="workExperience-17--endDate-dateSectionMonth-input"
                   data-automation-id="dateSectionMonth-input"
                   role="spinbutton" aria-label="Month" value="">
          </div>
          <div class="seg">
            <div data-automation-id="dateSectionYear-display">YYYY</div>
            <input id="workExperience-17--endDate-dateSectionYear-input"
                   data-automation-id="dateSectionYear-input"
                   role="spinbutton" aria-label="Year" value="">
          </div>
        </div>
      </div>
    </div>
  </div>

  <div data-automation-id="educationSection">
    <div data-automation-id="education-9">
      <div data-automation-id="formField-school">
        <label for="edu-sch">School</label><input id="edu-sch">
      </div>
      <div data-automation-id="formField-firstYearAttended">
        <label>From</label>
        <div data-automation-id="dateInputWrapper">
          <div class="seg">
            <div data-automation-id="dateSectionYear-display">YYYY</div>
            <input id="edu-start-year" data-automation-id="dateSectionYear-input"
                   role="spinbutton" aria-label="Year" value="">
          </div>
        </div>
      </div>
      <div data-automation-id="formField-lastYearAttended">
        <label>To (Actual or Expected)</label>
        <div data-automation-id="dateInputWrapper">
          <div class="seg">
            <div data-automation-id="dateSectionYear-display">YYYY</div>
            <input id="edu-end-year" data-automation-id="dateSectionYear-input"
                   role="spinbutton" aria-label="Year" value="">
          </div>
        </div>
      </div>
    </div>
  </div>

  <div data-automation-id="formField-brokenDate">
    <label>Broken Date</label>
    <div data-automation-id="dateInputWrapper">
      <div class="seg">
        <div data-automation-id="dateSectionMonth-display">MM</div>
        <input id="broken-month" data-automation-id="dateSectionMonth-input"
               role="spinbutton" aria-label="Month" value="">
      </div>
    </div>
  </div>

  <div data-automation-id="formField-digitDate">
    <label>Digit Date</label>
    <div data-automation-id="dateInputWrapper">
      <input id="digit-year" data-automation-id="dateSectionYear-input"
             role="spinbutton" aria-label="Year" value="">
    </div>
  </div>

  <script>
    function setSeg(el, num, pad) {
      var s = String(num).padStart(pad, '0');
      el.value = s;
      el.setAttribute('aria-valuenow', String(num));
      var disp = el.parentElement.querySelector('[data-automation-id$="-display"]');
      if (disp) disp.textContent = s;
    }

    // Experience 1 (workExperience-16) Month: clamps 0+ArrowUp (does not land on 1),
    // requires ArrowDown from 2 (keyCode 40) to land on 01.
    var m1 = document.getElementById('workExperience-16--startDate-dateSectionMonth-input');
    m1.addEventListener('keydown', function (e) {
      var cur = parseInt(m1.value, 10);
      if (e.key === 'ArrowUp' && e.keyCode === 38) {
        if (cur >= 1 && cur < 12) setSeg(m1, cur + 1, 2);
      } else if (e.key === 'ArrowDown' && e.keyCode === 40) {
        if (cur > 1 && cur <= 12) setSeg(m1, cur - 1, 2);
      }
    });

    // Standard spinbuttons requiring keyCode 38/40 and NO prior `input` auto-tab bug:
    // if an `input` event fires with a 2+ digit number, simulate Workday shifting focus away!
    [
      ['workExperience-16--startDate-dateSectionYear-input', 4],
      ['workExperience-17--startDate-dateSectionMonth-input', 2],
      ['workExperience-17--startDate-dateSectionYear-input', 4],
      ['workExperience-17--endDate-dateSectionMonth-input', 2],
      ['workExperience-17--endDate-dateSectionYear-input', 4],
    ].forEach(function (pair) {
      var el = document.getElementById(pair[0]);
      var pad = pair[1];
      var shifted = false;
      el.addEventListener('input', function () {
        if (el.value.length >= 2) { shifted = true; el.blur(); }
      });
      el.addEventListener('keydown', function (e) {
        if (shifted) return;
        if (e.key === 'ArrowUp' && e.keyCode === 38 && e.cancelable) {
          var next = parseInt(el.value || '0', 10) + 1;
          setSeg(el, next, pad);
        }
      });
    });

    // Education years: ONLY accept MAIN-world React onKeyDown (`date-spin`),
    // reverting any direct DOM input.
    ['edu-start-year', 'edu-end-year'].forEach(function (id) {
      var el = document.getElementById(id);
      var state = '';
      el.addEventListener('input', function () {
        setTimeout(function () { el.value = state; }, 30);
      });
      el['__reactProps$Quill'] = {
        onKeyDown: function (e) {
          if (!e || !e.nativeEvent || e.nativeEvent.key !== 'Up') return;
          var cur = parseInt((e.currentTarget && e.currentTarget.value) || '0', 10);
          if (cur > 1900) {
            state = String(cur + 1);
            setSeg(el, cur + 1, 4);
          }
        }
      };
    });

    // Digit-only date input: ignores ArrowUp/Down and multi-char pastes,
    // only commits single-digit InputEvent('input', { data: ch }).
    (function () {
      var el = document.getElementById('digit-year');
      var buf = '';
      el.addEventListener('input', function (e) {
        if (e && e.data && e.data.length === 1 && /\d/.test(e.data)) {
          buf = (buf + e.data).slice(0, 4);
          el.value = buf;
        } else {
          setTimeout(function () { el.value = buf; }, 20);
        }
      });
    })();
  </script>
</body>
"""


async def run_workday_dates_hardening() -> None:
    """Workday date filler across all real-world tenant variants and verification traps."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright
    from backend.api.main import app
    from backend.applier.sections import _split_month_year, section_value
    from backend.applier.profile import load_profile

    print("\nWorkday dates hardening — non-consecutive ids, overlays, clamping, React spin, display audit")

    # 1. sections.py date parsing formats
    check("split 'Jan 2025'", _split_month_year("Jan 2025"), ("01", "2025"))
    check("split '2024-05-15'", _split_month_year("2024-05-15"), ("05", "2024"))
    check("split '12/31/2024'", _split_month_year("12/31/2024"), ("12", "2024"))
    prof = load_profile()
    check("education From Month with bare year stays empty",
          section_value(prof, "education", 1, "From Month"), "")
    check("education To (Actual or Expected) Year resolves",
          section_value(prof, "education", 1, "To (Actual or Expected) Year"),
          prof.education[0].end_year)

    client = TestClient(app, base_url="http://127.0.0.1")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(WORKDAY_DATES_HARDENING_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        scraped = await page.evaluate("() => window.__TA.scrape().fields")
        # Non-consecutive workExperience-16/17 normalized to 1/2; opacity:0 and "MM" scraped as empty.
        exp1_m = next(f for f in scraped if f["id"] == "workExperience-16--startDate-dateSectionMonth-input")
        exp2_m = next(f for f in scraped if f["id"] == "workExperience-17--endDate-dateSectionMonth-input")
        edu_end = next(f for f in scraped if f["id"] == "edu-end-year")
        check("workExperience-16 normalized to experience #1", (exp1_m["section_kind"], exp1_m["section_index"]), ("experience", 1))
        check("deeply nested Month qualified as From Month", exp1_m["label"], "From Month")
        check("'MM' value scraped as empty", exp1_m["value"], "")
        check("workExperience-17 normalized to experience #2", (exp2_m["section_kind"], exp2_m["section_index"]), ("experience", 2))
        check("education-9 normalized to education #1", (edu_end["section_kind"], edu_end["section_index"]), ("education", 1))

        resp = client.post("/api/autofill/resolve", json={
            "url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend_R-1/apply",
            "page_title": "My Experience",
            "fields": scraped,
        })
        check("resolve 200", resp.status_code, 200)
        fills = resp.json()["fills"]

        res = await page.evaluate(
            """async (fills) => {
                 const S = window.__TA.scrape();
                 const r = await window.__TA.applyFills(fills, S.elements, null);
                 const brokenIdx = [...S.elements].find(([, e]) => e.id === 'broken-month')[0];
                 const digitIdx = [...S.elements].find(([, e]) => e.id === 'digit-year')[0];
                 const rBroken = await window.__TA.applyFills(
                   [{ idx: brokenIdx, action: 'text', value: '05', label: 'Broken Month' }], S.elements, null
                 );
                 const rDigit = await window.__TA.applyFills(
                   [{ idx: digitIdx, action: 'text', value: '2025', label: 'Digit Year' }], S.elements, null
                 );
                 const seg = (id) => {
                   const el = document.getElementById(id);
                   const d = el.parentElement.querySelector('[data-automation-id$="-display"]');
                   return { v: el.value, d: d ? d.textContent : '' };
                 };
                 return {
                   e1m: seg('workExperience-16--startDate-dateSectionMonth-input'),
                   e1y: seg('workExperience-16--startDate-dateSectionYear-input'),
                   e1em: seg('workExperience-16--endDate-dateSectionMonth-input'),
                   e2sm: seg('workExperience-17--startDate-dateSectionMonth-input'),
                   e2sy: seg('workExperience-17--startDate-dateSectionYear-input'),
                   e2em: seg('workExperience-17--endDate-dateSectionMonth-input'),
                   e2ey: seg('workExperience-17--endDate-dateSectionYear-input'),
                   eduS: seg('edu-start-year'),
                   eduE: seg('edu-end-year'),
                   failed: r.failed.map(f => f.label),
                   brokenFailed: rBroken.failed.length,
                   digitVal: document.getElementById('digit-year').value,
                   digitApplied: rDigit.applied.length,
                 };
               }""",
            fills,
        )
        e1_m, e1_y = _split_month_year(prof.experience[0].start_date)
        e2_sm, e2_sy = _split_month_year(prof.experience[1].start_date)
        e2_em, e2_ey = _split_month_year(prof.experience[1].end_date)
        check("exp1 start Month (ArrowDown clamp fallback) committed", res["e1m"], {"v": e1_m, "d": e1_m})
        check("exp1 start Year committed", res["e1y"], {"v": e1_y, "d": e1_y})
        check("exp1 current job end Month stays empty", res["e1em"]["v"], "")
        check("exp2 start Month committed", res["e2sm"], {"v": e2_sm, "d": e2_sm})
        check("exp2 start Year committed", res["e2sy"], {"v": e2_sy, "d": e2_sy})
        check("exp2 end Month committed without auto-tab corruption", res["e2em"], {"v": e2_em, "d": e2_em})
        check("exp2 end Year committed", res["e2ey"], {"v": e2_ey, "d": e2_ey})
        check("edu start Year committed via MAIN-world React date-spin", res["eduS"], {"v": prof.education[0].start_year, "d": prof.education[0].start_year})
        check("edu end Year committed via MAIN-world React date-spin", res["eduE"], {"v": prof.education[0].end_year, "d": prof.education[0].end_year})
        check("no resolved date failed", res["failed"], [])
        check("broken -display='MM' date reported failed", res["brokenFailed"], 1)
        check("digit-by-digit masked date committed", res["digitVal"], "2025")
        check("digit-by-digit masked date applied", res["digitApplied"], 1)

        # Heading-based repeating sections (no workExperience-N / education-N container ids)
        await page.set_content("""<!doctype html><body>
          <fieldset><h4>Work Experience 1</h4>
            <div data-automation-id="formField-startDate"><label>From</label>
              <input data-automation-id="dateSectionMonth-input" aria-label="Month">
              <input data-automation-id="dateSectionYear-input" aria-label="Year">
            </div>
          </fieldset>
          <fieldset><h4>Education 1</h4>
            <div data-automation-id="formField-firstYearAttended"><label>From</label>
              <input data-automation-id="dateSectionYear-input" aria-label="Year">
            </div>
          </fieldset></body>""")
        await page.add_script_tag(path=str(EXT / "src" / "scrape.js"))
        sec_tags = await page.evaluate(
            "() => window.__TA.scrape().fields.map(f => [f.label, f.section_kind, f.section_index])"
        )
        check("heading-based Work Experience & Education dates tagged right", sec_tags, [
            ["From Month", "experience", 1],
            ["From Year", "experience", 1],
            ["From Year", "education", 1],
        ])
        check("no page errors", errors, [])
        await browser.close()


# Live-shaped 2026 Workday Skills picker:
#   * outer multiselectInputContainer (holds id used by data-associated-widget!)
#   * inner multiSelectContainer + <input role="combobox" data-automation-id="searchBox">
#   * pre-populated "Python" chip (from Autofill with Resume)
#   * decoy wd-popup from another widget already open showing exact "Java"
#   * real React fiber delegation (Enter must fire ONCE, never double-fire)
#   * slow 1450ms server round-trip with stale previous rows
#   * taxonomy labels like "Java (Programming Language)" and data-automation-label
#   * checkbox ticks immediately, chip renders 650ms later (must NOT double-click/untick)
WORKDAY_SKILLS_HARDENING_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div data-automation-id="formField-skillsPrompt">
    <label id="sk-lbl">Type to Add Skills</label>
    <ul data-automation-id="selectedItemList">
      <li><div data-automation-id="selectedItem">Python</div></li>
    </ul>
    <div id="skills-outer-id" data-automation-id="multiselectInputContainer">
      <div data-automation-id="multiSelectContainer" aria-labelledby="sk-lbl">
        <input id="sk-box" role="combobox" data-automation-id="searchBox" placeholder="Search">
      </div>
    </div>
  </div>
  <script>
    var TAX = {
      java: [
        { label: 'Java (Programming Language)', text: 'Java (Programming Language)' },
        { label: 'JavaScript', text: 'JavaScript' }
      ],
      sql: [
        { label: 'SQL (Structured Query Language)', text: 'SQL (Structured Query Language)' }
      ],
      docker: [
        { label: 'Docker', text: 'Docker (12 matches)' }
      ]
    };
    window.__enterCount = 0;
    window.__decoyClicked = false;
    var list = document.querySelector('[data-automation-id="selectedItemList"]');
    var inp = document.getElementById('sk-box');
    var popup = null;

    // Pre-existing decoy popup with exact "Java" row from another widget.
    var decoy = document.createElement('div');
    decoy.setAttribute('data-automation-widget', 'wd-popup');
    decoy.setAttribute('data-associated-widget', 'unrelatedWidget99');
    var drow = document.createElement('div');
    drow.setAttribute('data-automation-id', 'promptOption');
    drow.textContent = 'Java';
    drow.addEventListener('click', function () { window.__decoyClicked = true; });
    decoy.appendChild(drow);
    document.body.appendChild(decoy);

    function toggleChipDelayed(label, checked) {
      setTimeout(function () {
        var existing = [...list.querySelectorAll('li')].find(li => li.textContent.trim() === label);
        if (!checked) { if (existing) existing.remove(); return; }
        if (existing) return;
        var li = document.createElement('li');
        var d = document.createElement('div');
        d.setAttribute('data-automation-id', 'selectedItem');
        d.textContent = label;
        li.appendChild(d);
        list.appendChild(li);
      }, 650);
    }

    function renderOwnPopup(rows) {
      if (!popup) {
        popup = document.createElement('div');
        popup.setAttribute('data-automation-widget', 'wd-popup');
        // Owned via OUTER multiselectInputContainer id!
        popup.setAttribute('data-associated-widget', 'skills-outer-id');
        document.body.appendChild(popup);
      }
      popup.innerHTML = '';
      rows.forEach(function (item) {
        var mi = document.createElement('div');
        mi.setAttribute('data-automation-id', 'menuItem');
        mi.setAttribute('role', 'option');
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        var opt = document.createElement('div');
        opt.setAttribute('data-automation-id', 'promptOption');
        opt.setAttribute('data-automation-label', item.label);
        opt.textContent = item.text;
        function flip() {
          cb.checked = !cb.checked;
          mi.setAttribute('aria-selected', cb.checked ? 'true' : 'false');
          toggleChipDelayed(item.label, cb.checked);
        }
        cb.addEventListener('click', function (e) {
          e.stopPropagation();
          mi.setAttribute('aria-selected', cb.checked ? 'true' : 'false');
          toggleChipDelayed(item.label, cb.checked);
        });
        opt.addEventListener('click', function () { flip(); });
        mi.append(cb, opt);
        popup.appendChild(mi);
      });
    }

    // Simulate real React 18 fiber + delegated keydown listener on document.
    inp['__reactFiber$Quill'] = { tag: 5 };
    inp['__reactProps$Quill'] = {
      onKeyDown: function (e) {
        if (!e || e.key !== 'Enter') return;
        window.__enterCount += 1;
        var q = (inp.value || '').trim().toLowerCase();
        var delay = q === 'sql' ? 1450 : 250; // SQL exceeds 1200ms STALE_GRACE_MS!
        setTimeout(function () {
          renderOwnPopup(TAX[q] || [{ label: 'No Items.', text: 'No Items.' }]);
        }, delay);
      }
    };
    document.addEventListener('keydown', function (e) {
      if (e.target === inp) inp['__reactProps$Quill'].onKeyDown(e);
    });
  </script>
</body>
"""


async def run_workday_skills_hardening() -> None:
    """Workday Skills: dedup scrape, pre-filled merge, outer-id popup, single Enter, slow rows, no untick."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright
    from backend.api.main import app

    print("\nWorkday skills hardening — dedup, pre-filled merge, outer-id popup, single Enter, slow rows")

    client = TestClient(app, base_url="http://127.0.0.1")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(WORKDAY_SKILLS_HARDENING_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        scraped = await page.evaluate("() => window.__TA.scrape().fields")
        # Must NOT double-scrape multiselectInputContainer + multiSelectContainer + inner input[role="combobox"]!
        check("nested Workday skills scrapes as exactly 1 field", len(scraped), 1)
        check("scraped existing chip value", scraped[0]["value"], "Python")

        # Backend must NOT skip Skills as 'already filled' just because Python is pre-populated.
        resp = client.post("/api/autofill/resolve", json={
            "url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend_R-1/apply",
            "page_title": "My Experience",
            "fields": scraped,
        })
        check("resolve 200", resp.status_code, 200)
        fill = resp.json()["fills"][0]
        check("pre-filled skills still emits multiselect", fill["action"], "multiselect")
        check("Python excluded from remaining list", "Python" not in fill["values"], True)
        check("Java included in remaining list", "Java" in fill["values"], True)

        out = await page.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const res = await window.__TA.applyFills(
                   [{ idx: S.fields[0].idx, action: 'multiselect', value: 'Java',
                      values: ['Python', 'Java', 'SQL', 'Docker'], label: 'Skills' }],
                   S.elements, null
                 );
                 return {
                   chips: [...document.querySelectorAll('[data-automation-id="selectedItem"]')]
                            .map(n => n.textContent.trim()),
                   enterCount: window.__enterCount,
                   decoyClicked: window.__decoyClicked,
                   applied: res.applied.length,
                   failed: res.failed.length,
                 };
               }"""
        )
        check("all 4 skills committed (Python kept, Java/SQL/Docker added without unticking)",
              out["chips"],
              ["Python", "Java (Programming Language)", "SQL (Structured Query Language)", "Docker"])
        check("Enter fired exactly once per added skill (3, never double-fired)", out["enterCount"], 3)
        check("pre-existing decoy popup never clicked", out["decoyClicked"], False)
        check("skills applied", out["applied"], 1)
        check("skills no failure", out["failed"], 0)
        check("no page errors", errors, [])
        await browser.close()


# Workday My Experience page wrapped in a single #root div where Work
# Experience, Education, Languages, and Websites ALL start collapsed behind
# `button[data-automation-id="add-button"]` with section aria-labels.
WORKDAY_MY_EXPERIENCE_COLLAPSED_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div id="root">
    <div class="sec">
      <h3>Work Experience</h3>
      <div id="exp-list"></div>
      <button type="button" data-automation-id="add-button" aria-label="Add Work Experience">Add</button>
    </div>
    <div class="sec">
      <h3>Education</h3>
      <div id="edu-list"></div>
      <button type="button" data-automation-id="add-button" aria-label="Add Education">Add</button>
    </div>
    <div class="sec">
      <h3>Languages</h3>
      <div id="lang-list"></div>
      <button type="button" data-automation-id="add-button" aria-label="Add Languages">Add</button>
    </div>
    <div class="sec">
      <h3>Websites</h3>
      <div id="web-list"></div>
      <button type="button" data-automation-id="add-button" aria-label="Add Websites">Add</button>
    </div>
  </div>
  <div id="menu"></div>
  <script>
    var expN = 0, eduN = 0, langN = 0, webN = 0;
    function wireDropdown(btn, opts) {
      btn.addEventListener('click', function () {
        var menu = document.getElementById('menu');
        menu.innerHTML = '';
        opts.forEach(function (t) {
          var o = document.createElement('div');
          o.setAttribute('role', 'option');
          o.textContent = t;
          o.addEventListener('click', function () {
            btn.textContent = t;
            menu.innerHTML = '';
          });
          menu.appendChild(o);
        });
      });
    }
    document.querySelector('[aria-label="Add Work Experience"]').addEventListener('click', function () {
      expN += 1;
      var d = document.createElement('div');
      d.setAttribute('data-automation-id', 'workExperience-' + expN);
      d.innerHTML =
        '<div data-automation-id="formField-jobTitle"><label>Job Title</label><input class="jt"></div>' +
        '<div data-automation-id="formField-company"><label>Company</label><input class="co"></div>';
      document.getElementById('exp-list').appendChild(d);
    });
    document.querySelector('[aria-label="Add Education"]').addEventListener('click', function () {
      eduN += 1;
      var d = document.createElement('div');
      d.setAttribute('data-automation-id', 'education-' + eduN);
      d.innerHTML =
        '<div data-automation-id="formField-school"><label>School or University</label><input class="sch"></div>' +
        '<div data-automation-id="formField-degree"><label>Degree</label>' +
          '<button type="button" aria-haspopup="listbox" class="deg">Select One</button></div>';
      document.getElementById('edu-list').appendChild(d);
      wireDropdown(d.querySelector('.deg'), ["High School", "Associate's Degree", "Bachelor's Degree", "Master's Degree"]);
    });
    document.querySelector('[aria-label="Add Languages"]').addEventListener('click', function () {
      langN += 1;
      var d = document.createElement('div');
      d.setAttribute('data-automation-id', 'language-' + langN);
      d.innerHTML =
        '<div data-automation-id="formField-language"><label>Language</label>' +
          '<button type="button" aria-haspopup="listbox" class="lang">Select One</button></div>' +
        '<div data-automation-id="formField-fluent">' +
          '<input type="checkbox" class="fl" id="fl-' + langN + '"><label for="fl-' + langN + '">I am fluent in this language</label></div>' +
        '<div data-automation-id="formField-reading"><label>Reading</label>' +
          '<button type="button" aria-haspopup="listbox" class="rd">Select One</button></div>' +
        '<div data-automation-id="formField-speaking"><label>Speaking</label>' +
          '<button type="button" aria-haspopup="listbox" class="sp">Select One</button></div>';
      document.getElementById('lang-list').appendChild(d);
      wireDropdown(d.querySelector('.lang'), ['English', 'Hindi', 'German']);
      wireDropdown(d.querySelector('.rd'), ['Basic', 'Intermediate', 'Full Professional']);
      wireDropdown(d.querySelector('.sp'), ['Basic', 'Intermediate', 'Full Professional']);
    });
    document.querySelector('[aria-label="Add Websites"]').addEventListener('click', function () {
      webN += 1;
      var d = document.createElement('div');
      d.setAttribute('data-automation-id', 'websitePanelSet-' + webN);
      d.innerHTML = '<div data-automation-id="formField-url"><label>URL</label><input class="url"></div>';
      document.getElementById('web-list').appendChild(d);
    });
  </script>
</body>
"""


async def run_workday_my_experience_sections() -> None:
    """Collapsed Work Experience, Education, Languages, Websites expand cleanly and fill via fallbacks."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright
    from backend.api.main import app
    from backend.applier.profile import load_profile
    from backend.applier.sections import skill_list

    print("\nWorkday My Experience — collapsed sections (Work, Education, Languages, Websites) + skills count")
    prof = load_profile()
    skills = skill_list(prof)
    check("skill_list provides >10 skills from resume", len(skills) > 10, True)

    client = TestClient(app, base_url="http://127.0.0.1")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(WORKDAY_MY_EXPERIENCE_COLLAPSED_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        before = await page.evaluate(
            "() => ({ fields: window.__TA.scrape().fields.length, hasAdd: window.__TA.hasExpandableSections() })"
        )
        check("page starts with 0 scraped inputs", before["fields"], 0)
        check("hasExpandableSections detects collapsed Add buttons", before["hasAdd"], True)

        first = client.post("/api/autofill/resolve", json={
            "url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend_R-1/apply",
            "page_title": "My Experience",
            "fields": [],
        }).json()
        added = await page.evaluate("async (n) => window.__TA.expandSections(n)", first["sections_needed"])
        check("expanded Work + Education + Language + Websites blocks", added >= 5, True)

        scraped = await page.evaluate("() => window.__TA.scrape().fields")
        second = client.post("/api/autofill/resolve", json={
            "url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend_R-1/apply",
            "page_title": "My Experience",
            "fields": scraped,
        }).json()

        dom = await page.evaluate(
            """async (fills) => {
                 const S = window.__TA.scrape();
                 const r = await window.__TA.applyFills(fills, S.elements, null);
                 return {
                   companies: [...document.querySelectorAll('.co')].map(i => i.value),
                   school: document.querySelector('.sch')?.value || '',
                   degree: document.querySelector('.deg')?.textContent || '',
                   language: document.querySelector('.lang')?.textContent || '',
                   fluent: !!document.querySelector('.fl')?.checked,
                   reading: document.querySelector('.rd')?.textContent || '',
                   speaking: document.querySelector('.sp')?.textContent || '',
                   urls: [...document.querySelectorAll('.url')].map(i => i.value),
                   failed: r.failed.map(f => f.label),
                 };
               }""",
            second["fills"],
        )
        check("both employers filled", dom["companies"], ["Paytm", "Denr Financial Services"])
        check("school filled", "Jalandhar" in dom["school"], True)
        check("degree matched Bachelor's Degree via fallback", dom["degree"], "Bachelor's Degree")
        check("language filled", dom["language"], "English")
        check("language fluent checkbox ticked", dom["fluent"], True)
        check("reading proficiency matched Full Professional via fallback", dom["reading"], "Full Professional")
        check("speaking proficiency matched Full Professional via fallback", dom["speaking"], "Full Professional")
        check("websites include LinkedIn and GitHub", any("linkedin" in u for u in dom["urls"]) and any("github" in u for u in dom["urls"]), True)
        check("nothing failed", dom["failed"], [])
        check("no page errors", errors, [])
        await browser.close()


# The harness forms stand in for real postings the scanner found, which are
# India-located. Their URLs are registered as such jobs in a throwaway
# database, so "Will you require sponsorship?" resolves exactly as it would on
# a real application — and the suite never reads or writes Quill.db.
HARNESS_JOBS = (
    ("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/Backend-Engineer_R-1/apply", "Bengaluru, Karnataka"),
    ("https://acme.wd5.myworkdayjobs.com/x/apply", "Bengaluru, Karnataka"),
    ("https://jobs.lever.co/acme/1111-2222/apply", "Bengaluru, Karnataka"),
)


def install_test_db() -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from backend.api import autofill as autofill_api
    from backend.api.main import app
    from backend.applier import profile as profile_mod
    from backend.db.models import Base, Job, get_db

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        for i, (url, location) in enumerate(HARNESS_JOBS):
            db.add(Job(id=f"harness-job-{i:04d}", title="Backend Engineer", company="Acme",
                       platform="test", url=url, location=location, status="discovered"))
        db.commit()

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override

    # If local gitignored profile/resume are absent (fresh clone), install an
    # in-memory fixture so the suite runs without touching config/ or resumes/.
    real = profile_mod.load_profile()
    if real.missing_required() or not real.experience or real.resume_file() is None:
        tmp_pdf = Path(tempfile.mkdtemp(prefix="quill-test-pdf-")) / "resume.pdf"
        tmp_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

        def _fixture_profile() -> profile_mod.ApplicantProfile:
            p = profile_mod.ApplicantProfile(
                first_name="Ashutosh",
                last_name="Jha",
                full_name="Ashutosh Jha",
                email="ashutosh@example.com",
                phone="9939964663",
                city="Noida",
                state="Uttar Pradesh",
                country="India",
                postal_code="201301",
                linkedin="https://linkedin.com/in/ashutosh",
                github="https://github.com/ashutosh",
                portfolio="https://ashutosh.is-a.dev",
                current_title="Software Engineer",
                current_company="Paytm",
                years_experience="2",
                salary_expectation="2100000",
                skills="Java, Python, SQL, C++, C, TypeScript, Spring Boot, Kafka, AWS, Docker, Kubernetes, MySQL, PostgreSQL, Redis, MongoDB, Microservices, REST API, FastAPI",
                education=[
                    profile_mod.Education(
                        school="National Institute of Technology, Jalandhar",
                        degree="Bachelor's Degree",
                        major="Computer Science",
                        start_year="2021",
                        end_year="2025",
                    )
                ],
                languages=[
                    profile_mod.Language(
                        language="English",
                        fluent=True,
                        reading="Fluent",
                        speaking="Fluent",
                        writing="Fluent",
                        overall="Fluent",
                    )
                ],
                experience=[
                    profile_mod.Experience(
                        title="Software Engineer",
                        company="Paytm",
                        location="Noida",
                        start_date="01/2025",
                        end_date="Present",
                        description="Built Indonesia IoT backend services",
                    ),
                    profile_mod.Experience(
                        title="Software Developer Intern",
                        company="Denr Financial Services",
                        location="Bengaluru",
                        start_date="01/2024",
                        end_date="06/2024",
                        description="Backend services",
                    ),
                ],
                custom_answers={
                    "gpa": "7.79",
                    "expected ctc": "2100000",
                    "current employer": "Paytm",
                    "employment agreements": "No",
                    "preferred work location": "Noida",
                },
            )
            p.resume_file = lambda: tmp_pdf  # type: ignore[method-assign]
            return p

        profile_mod.load_profile = _fixture_profile
        autofill_api.load_profile = _fixture_profile


WORKDAY_MY_INFO_AND_CURRENT_WORK_HTML = """
<!doctype html><html><body>
<div data-automation-id="formField-preferredFirstName">
  <label for="pref-first">Preferred First Name</label>
  <input id="pref-first" type="text" data-automation-id="legalNameSection_preferredFirstName">
</div>

<div data-automation-id="formField-source">
  <label id="src-lbl">How Did You Hear About Us?*</label>
  <div data-automation-id="multiSelectContainer" id="src-ms" aria-labelledby="src-lbl" role="combobox">
    <ul data-automation-id="selectedItemList" id="src-chips"></ul>
    <input id="src-in" type="text" placeholder="Search" aria-labelledby="src-lbl">
  </div>
</div>

<div class="field">
  <label for="src-select">How Did You Hear About Us?</label>
  <select id="src-select">
    <option value="">Select One</option>
    <option value="fair">Career Fair</option>
    <option value="li">LinkedIn</option>
  </select>
</div>

<fieldset>
  <legend>Work Experience 1</legend>
  <div data-automation-id="formField-jobTitle">
    <label for="workExperience-1--jobTitle">Job Title</label>
    <input id="workExperience-1--jobTitle" type="text" value="Software Engineer">
  </div>
  <div data-automation-id="formField-company">
    <label for="workExperience-1--company">Company</label>
    <input id="workExperience-1--company" type="text" value="Paytm">
  </div>
  <div data-automation-id="formField-currentlyWorkHere">
    <label for="workExperience-1--currentlyWorkHere">I currently work here</label>
    <div data-automation-id="checkboxPanel" id="cb1-panel" style="width:20px;height:20px;display:inline-block;">
      <input id="workExperience-1--currentlyWorkHere" type="checkbox"
             data-automation-id="currentlyWorkHere" aria-checked="false"
             style="opacity:0;width:1px;height:1px;">
    </div>
  </div>
</fieldset>

<fieldset>
  <legend>Work Experience 2</legend>
  <div data-automation-id="formField-jobTitle">
    <label for="workExperience-2--jobTitle">Job Title</label>
    <input id="workExperience-2--jobTitle" type="text" value="Software Developer Intern">
  </div>
  <div data-automation-id="formField-company">
    <label for="workExperience-2--company">Company</label>
    <input id="workExperience-2--company" type="text" value="Denr Financial Services">
  </div>
  <div data-automation-id="formField-currentlyWorkHere">
    <label for="workExperience-2--currentlyWorkHere">I currently work here</label>
    <div data-automation-id="checkboxPanel" id="cb2-panel">
      <input id="workExperience-2--currentlyWorkHere" type="checkbox"
             data-automation-id="currentlyWorkHere" aria-checked="false">
    </div>
  </div>
</fieldset>

<script>
// Cascading Workday "How Did You Hear About Us?*" prompt:
// Level 1 categories -> clicking "Job Board" drills into Level 2 choices -> commits chip.
(function() {
  const ms = document.getElementById('src-ms');
  const inp = document.getElementById('src-in');
  const chips = document.getElementById('src-chips');
  let popup = null;
  function renderRows(items, onPick) {
    if (!popup) {
      popup = document.createElement('div');
      popup.setAttribute('data-automation-widget', 'wd-popup');
      popup.setAttribute('data-associated-widget', 'src-ms');
      document.body.appendChild(popup);
    }
    popup.innerHTML = '';
    for (const label of items) {
      const row = document.createElement('div');
      row.setAttribute('data-automation-id', 'promptOption');
      row.setAttribute('data-automation-label', label);
      row.textContent = label;
      row.addEventListener('click', () => onPick(label));
      popup.appendChild(row);
    }
  }
  function openRoot() {
    renderRows(['Job Board', 'Referral', 'Social Media'], (cat) => {
      if (cat === 'Job Board') {
        renderRows(['Indeed', 'LinkedIn', 'Glassdoor'], (sub) => {
          const li = document.createElement('li');
          li.setAttribute('data-automation-id', 'selectedItem_0');
          li.textContent = sub;
          chips.appendChild(li);
          popup.remove();
          popup = null;
        });
      }
    });
  }
  ms.addEventListener('click', openRoot);
  inp.addEventListener('click', (e) => { e.stopPropagation(); openRoot(); });

  // Custom checkboxPanel handler (simulates Workday hiding native input with opacity:0).
  const cb1 = document.getElementById('workExperience-1--currentlyWorkHere');
  const cb1Panel = document.getElementById('cb1-panel');
  const toggle1 = (e) => {
    e.preventDefault();
    setTimeout(() => {
      const next = cb1.getAttribute('aria-checked') !== 'true';
      cb1.setAttribute('aria-checked', String(next));
      cb1.checked = next;
    }, 30);
  };
  cb1Panel.addEventListener('click', toggle1);
  document.querySelector('label[for="workExperience-1--currentlyWorkHere"]').addEventListener('click', toggle1);
})();
</script>
</body></html>
"""


async def run_workday_my_info_and_current_work() -> None:
    """Preferred First Name, cascading How Did You Hear first-option, and Work Experience 1 'I currently work here' inside <fieldset>."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright

    from backend.api.main import app

    client = TestClient(app, base_url=LOCAL_API)
    url = "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/SWE_R-99/apply"

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.route("https://acme.wd5.myworkdayjobs.com/**", lambda r: r.fulfill(
            status=200, content_type="text/html", body=WORKDAY_MY_INFO_AND_CURRENT_WORK_HTML,
        ))
        await page.goto(url)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        scraped = await page.evaluate("() => { window.__s = window.__TA.scrape(); return window.__s.fields; }")
        resp = client.post("/api/autofill/resolve", json={"url": url, "fields": scraped})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        await page.evaluate("(fills) => window.__TA.applyFills(fills, window.__s.elements)", data["fills"])

        dom = await page.evaluate("""() => ({
          prefFirst: document.getElementById('pref-first').value,
          srcChip: (document.querySelector('#src-chips li') || {}).textContent || '',
          srcSelect: document.getElementById('src-select').value,
          cb1: document.getElementById('workExperience-1--currentlyWorkHere').checked,
          cb2: document.getElementById('workExperience-2--currentlyWorkHere').checked,
        })""")

        print("\nWorkday My Info + Current Work checkbox")
        check("Preferred First Name -> Ashutosh", dom["prefFirst"], "Ashutosh")
        check("How Did You Hear cascading -> first option (Indeed)", dom["srcChip"], "Indeed")
        check("How Did You Hear <select> -> first non-placeholder (fair)", dom["srcSelect"], "fair")
        check("Paytm 'I currently work here' checked inside <fieldset>", dom["cb1"], True)
        check("Denr 'I currently work here' stays unchecked", dom["cb2"], False)

        # Case 1: Live Workday How Did You Hear About Us?* — slow async XHR category
        # open (350ms), async Loading... sub-list (550ms), activeListContainer linked
        # via data-uxi-multiselect-id, and Row #1 radio leaf with aria-selected="true"
        # while unchecked (aria-checked="false").
        p_async = await browser.new_page()
        await p_async.set_content(
            """<!doctype html><body>
            <div data-automation-id="formField-source">
              <label for="src-live-in">How Did You Hear About Us?*</label>
              <div id="wd-src-1" data-automation-id="multiSelectContainer">
                <ul role="listbox" data-automation-id="selectedItemList" id="src-live-chips"></ul>
                <div data-automation-id="multiselectInputContainer">
                  <input id="src-live-in" data-automation-id="searchBox" placeholder="Search" />
                </div>
                <span data-automation-id="promptIcon" id="src-live-icon">▼</span>
              </div>
            </div>
            <script>
              const ms = document.getElementById('wd-src-1');
              const icon = document.getElementById('src-live-icon');
              const chips = document.getElementById('src-live-chips');
              let pop = null;
              let openTimer = null;
              function ensurePop() {
                if (!pop) {
                  pop = document.createElement('div');
                  pop.setAttribute('data-automation-id', 'activeListContainer');
                  pop.setAttribute('role', 'listbox');
                  document.body.appendChild(pop);
                }
                return pop;
              }
              function renderCategories() {
                const p = ensurePop();
                p.innerHTML = '';
                ['Job Board', 'Social Media'].forEach((cat, idx) => {
                  const mi = document.createElement('div');
                  mi.setAttribute('data-automation-id', 'menuItem');
                  mi.setAttribute('role', 'option');
                  mi.setAttribute('aria-selected', idx === 0 ? 'true' : 'false');
                  const leaf = document.createElement('div');
                  leaf.setAttribute('data-automation-id', 'promptLeafNode');
                  leaf.setAttribute('data-uxi-multiselect-id', 'wd-src-1');
                  const opt = document.createElement('div');
                  opt.setAttribute('data-automation-id', 'promptOption');
                  opt.textContent = cat;
                  opt.addEventListener('click', () => {
                    p.innerHTML = '<div data-automation-id="promptOption">Loading...</div>';
                    setTimeout(renderLeaves, 550);
                  });
                  leaf.appendChild(opt);
                  mi.appendChild(leaf);
                  p.appendChild(mi);
                });
              }
              function renderLeaves() {
                const p = ensurePop();
                p.innerHTML = '';
                ['LinkedIn', 'Indeed'].forEach((item, idx) => {
                  const mi = document.createElement('div');
                  mi.setAttribute('data-automation-id', 'menuItem');
                  mi.setAttribute('role', 'option');
                  mi.setAttribute('aria-selected', idx === 0 ? 'true' : 'false');
                  const leaf = document.createElement('div');
                  leaf.setAttribute('data-automation-id', 'promptLeafNode');
                  leaf.setAttribute('data-uxi-multiselect-id', 'wd-src-1');
                  const rWrap = document.createElement('div');
                  rWrap.setAttribute('data-automation-id', 'radioBtn');
                  const r = document.createElement('input');
                  r.type = 'radio';
                  r.setAttribute('aria-checked', 'false');
                  rWrap.appendChild(r);
                  const opt = document.createElement('div');
                  opt.setAttribute('data-automation-id', 'promptOption');
                  opt.textContent = item;
                  const commit = () => {
                    r.checked = true;
                    r.setAttribute('aria-checked', 'true');
                    const li = document.createElement('li');
                    li.innerHTML = '<div data-automation-id="selectedItem"><p data-automation-id="promptOption">' + item + '</p></div>';
                    chips.appendChild(li);
                    p.remove();
                    pop = null;
                  };
                  r.addEventListener('click', commit);
                  leaf.append(rWrap, opt);
                  mi.appendChild(leaf);
                  p.appendChild(mi);
                });
              }
              icon.addEventListener('click', (e) => {
                e.stopPropagation();
                openTimer = setTimeout(renderCategories, 350);
              });
              // Clicking container while menu is opening toggles it closed (real Workday trap!)
              ms.addEventListener('click', () => {
                if (openTimer) { clearTimeout(openTimer); openTimer = null; }
                if (pop) { pop.remove(); pop = null; }
              });
            </script>
            </body>"""
        )
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await p_async.add_script_tag(path=str(EXT / "src" / name))
        async_fields = await p_async.evaluate("() => { window.__s = window.__TA.scrape(); return window.__s.fields; }")
        async_resp = client.post("/api/autofill/resolve", json={"url": url, "fields": async_fields}).json()
        async_res = await p_async.evaluate(
            """async (fills) => {
                 const r = await window.__TA.applyFills(fills, window.__s.elements, null);
                 return {
                   applied: r.applied.length,
                   failed: r.failed.length,
                   chips: [...document.querySelectorAll('[data-automation-id="selectedItem"]')].map(n => n.textContent.trim()),
                 };
               }""",
            async_resp["fills"],
        )
        check("async cascading How Did You Hear + radio row#1 aria-selected=true commits LinkedIn",
              async_res["chips"], ["LinkedIn"])
        check("async cascading How Did You Hear no failure", async_res["failed"], 0)

        # Case 2: Search-only How Did You Hear About Us?* (bare click opens nothing; Enter search returns leaf).
        p_search = await browser.new_page()
        await p_search.set_content(
            """<!doctype html><body>
            <div data-automation-id="formField-source">
              <label for="src-s-in">How Did You Hear About Us?*</label>
              <div id="wd-src-2" data-automation-id="multiSelectContainer">
                <ul role="listbox" data-automation-id="selectedItemList" id="src-s-chips"></ul>
                <input id="src-s-in" data-automation-id="searchBox" placeholder="Search" />
              </div>
            </div>
            <script>
              const inp = document.getElementById('src-s-in');
              const chips = document.getElementById('src-s-chips');
              let pop = null;
              inp.addEventListener('keydown', (e) => {
                if (e.key !== 'Enter') return;
                const q = (inp.value || '').trim().toLowerCase();
                if (!q) return; // bare Enter returns nothing; requires typed query!
                setTimeout(() => {
                  if (!pop) {
                    pop = document.createElement('div');
                    pop.setAttribute('data-automation-id', 'activeListContainer');
                    pop.setAttribute('role', 'listbox');
                    document.body.appendChild(pop);
                  }
                  pop.innerHTML = '';
                  const label = q.includes('website') ? 'Company Career Site' : 'LinkedIn Job Post';
                  const mi = document.createElement('div');
                  mi.setAttribute('data-automation-id', 'menuItem');
                  mi.setAttribute('role', 'option');
                  mi.setAttribute('aria-selected', 'true');
                  const leaf = document.createElement('div');
                  leaf.setAttribute('data-automation-id', 'promptLeafNode');
                  leaf.setAttribute('data-uxi-multiselect-id', 'wd-src-2');
                  const r = document.createElement('input');
                  r.type = 'radio';
                  r.setAttribute('aria-checked', 'false');
                  const opt = document.createElement('div');
                  opt.setAttribute('data-automation-id', 'promptOption');
                  opt.textContent = label;
                  const commit = () => {
                    r.checked = true;
                    r.setAttribute('aria-checked', 'true');
                    const li = document.createElement('li');
                    li.innerHTML = '<div data-automation-id="selectedItem">' + label + '</div>';
                    chips.appendChild(li);
                    pop.remove();
                    pop = null;
                  };
                  opt.addEventListener('click', commit);
                  r.addEventListener('click', commit);
                  leaf.append(r, opt);
                  mi.appendChild(leaf);
                  pop.appendChild(mi);
                }, 150);
              });
            </script>
            </body>"""
        )
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await p_search.add_script_tag(path=str(EXT / "src" / name))
        s_fields = await p_search.evaluate("() => { window.__s = window.__TA.scrape(); return window.__s.fields; }")
        s_resp = client.post("/api/autofill/resolve", json={"url": url, "fields": s_fields}).json()
        s_res = await p_search.evaluate(
            """async (fills) => {
                 const r = await window.__TA.applyFills(fills, window.__s.elements, null);
                 return {
                   applied: r.applied.length,
                   failed: r.failed.length,
                   chips: [...document.querySelectorAll('[data-automation-id="selectedItem"]')].map(n => n.textContent.trim()),
                   leftover: document.getElementById('src-s-in').value,
                 };
               }""",
            s_resp["fills"],
        )
        check("search-only How Did You Hear selects returned leaf", len(s_res["chips"]), 1)
        check("search-only How Did You Hear clears search input", s_res["leftover"], "")
        check("search-only How Did You Hear no failure", s_res["failed"], 0)

        # Case 3: Bare <input data-automation-id="searchBox" placeholder="Search"> for How Did You Hear resolves as combobox + pick_first=True.
        bare_resp = client.post(
            "/api/autofill/resolve",
            json={
                "url": url,
                "fields": [{
                    "idx": "0", "selector": "#src", "tag": "input", "type": "text",
                    "automation": "searchBox", "placeholder": "Search",
                    "label": "How Did You Hear About Us?*", "role": "",
                }],
            },
        ).json()
        check("bare searchBox How Did You Hear resolves as combobox", bare_resp["fills"][0]["action"], "combobox")
        check("bare searchBox How Did You Hear sets pick_first=True", bare_resp["fills"][0]["pick_first"], True)
        await browser.close()


WORKDAY_SKILLS_BUGFIXES_HTML = """
<!doctype html><meta charset="utf-8"><body>
  <div data-automation-id="formField-skillsPrompt">
    <label id="sk-lbl">Skills</label>
    <ul data-automation-id="selectedItemList">
      <li><div data-automation-id="selectedItem">Python</div></li>
      <li><div data-automation-id="selectedItem">React Native</div></li>
    </ul>
    <div id="skills-wrap" data-automation-id="multiselectInputContainer">
      <div data-automation-id="multiSelectContainer" aria-labelledby="sk-lbl">
        <input id="sk-inp" role="combobox" data-automation-id="searchBox" placeholder="Search">
      </div>
    </div>
  </div>
  <script>
    var TAX = {
      java: [
        { label: 'Java (Programming Language)', text: 'Java (Programming Language)' },
        { label: 'JavaScript', text: 'JavaScript' }
      ],
      docker: [
        { label: 'Docker', text: 'Docker' }
      ],
      react: [
        { label: 'React', text: 'React' },
        { label: 'React Native', text: 'React Native' }
      ]
    };
    window.__inputValues = [];
    window.__rowClicks = {};
    window.__assocMode = 'owned';
    var list = document.querySelector('[data-automation-id="selectedItemList"]');
    var inp = document.getElementById('sk-inp');
    var popup = null;

    inp.addEventListener('input', function () {
      window.__inputValues.push(inp.value);
    });

    function toggleChipDelayed(label, checked) {
      setTimeout(function () {
        var existing = [...list.querySelectorAll('li')].find(li => li.textContent.trim() === label);
        if (!checked) { if (existing) existing.remove(); return; }
        if (existing) return;
        var li = document.createElement('li');
        var d = document.createElement('div');
        d.setAttribute('data-automation-id', 'selectedItem');
        d.textContent = label;
        li.appendChild(d);
        list.appendChild(li);
      }, 1050);
    }

    window.renderPopup = function (rows, assocId) {
      if (!popup) {
        popup = document.createElement('div');
        popup.setAttribute('data-automation-widget', 'wd-popup');
        document.body.appendChild(popup);
      }
      popup.setAttribute('data-associated-widget', assocId || (window.__assocMode === 'owned' ? 'skills-wrap' : 'wd-synth-999'));
      popup.innerHTML = '';
      rows.forEach(function (item) {
        var mi = document.createElement('div');
        mi.setAttribute('data-automation-id', 'menuItem');
        mi.setAttribute('role', 'option');
        // Real Workday structure: checkboxPanel WRAPS input[type="checkbox"]
        // and menuItem does NOT set aria-selected.
        var panel = document.createElement('div');
        panel.setAttribute('data-automation-id', 'checkboxPanel');
        var cb = document.createElement('input');
        cb.type = 'checkbox';
        panel.appendChild(cb);
        var opt = document.createElement('div');
        opt.setAttribute('data-automation-id', 'promptOption');
        opt.setAttribute('data-automation-label', item.label);
        opt.textContent = item.text;
        function flip() {
          window.__rowClicks[item.label] = (window.__rowClicks[item.label] || 0) + 1;
          cb.checked = !cb.checked;
          toggleChipDelayed(item.label, cb.checked);
        }
        panel.addEventListener('click', function (e) { e.stopPropagation(); flip(); });
        opt.addEventListener('click', function () { flip(); });
        mi.append(panel, opt);
        popup.appendChild(mi);
      });
    };

    window.resetPopup = function () {
      if (popup) { popup.remove(); popup = null; }
    };

    inp['__reactFiber$Quill'] = { tag: 5 };
    inp['__reactProps$Quill'] = {
      onKeyDown: function (e) {
        // Tab does nothing; only Enter searches.
        if (!e || e.key !== 'Enter') return;
        var q = (inp.value || '').trim().toLowerCase();
        setTimeout(function () {
          window.renderPopup(TAX[q] || [{ label: 'No Items.', text: 'No Items.' }]);
        }, 200);
      }
    };
    document.addEventListener('keydown', function (e) {
      if (e.target === inp) inp['__reactProps$Quill'].onKeyDown(e);
    });
  </script>
</body>
"""


async def run_workday_skills_bugfixes() -> None:
    """Regression suite for all 6 Skills bugs: stale popup, unowned taxonomy, nested checkboxPanel, empty-input race, skill cap, false green."""
    from playwright.async_api import async_playwright
    from backend.applier.profile import ApplicantProfile
    from backend.applier.sections import skill_list

    print("\nWorkday skills bugfixes — stale popup, unowned taxonomy, checkboxPanel, input race, cap, false green")

    # Keep all profile skills (no 20-skill truncation).
    many = ", ".join(f"Skill{i}" for i in range(1, 36))
    check("skill_list keeps all 35 profile skills", len(skill_list(ApplicantProfile(skills=many))), 35)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(WORKDAY_SKILLS_BUGFIXES_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        # Bugs 1, 3, 4, 6a:
        # - Pre-open stale owned popup ("Accounting", "Marketing") so Tab sees stale rows;
        #   Enter fallback must still run!
        # - checkboxPanel wraps input[type="checkbox"] with 1050ms delayed chip and no aria-selected;
        #   must NOT double-click/untick!
        # - Pre-existing "React Native" must NOT suppress "React"!
        # - No mid-loop "" input event between skills!
        res1 = await page.evaluate(
            """async () => {
                 window.__assocMode = 'owned';
                 window.__inputValues = [];
                 window.__rowClicks = {};
                 window.renderPopup([{ label: 'Accounting', text: 'Accounting' }, { label: 'Marketing', text: 'Marketing' }], 'skills-wrap');
                 const S = window.__TA.scrape();
                 const res = await window.__TA.applyFills(
                   [{ idx: S.fields[0].idx, action: 'multiselect', value: 'Java',
                      values: ['Java', 'Docker', 'React'], label: 'Skills' }],
                   S.elements, null
                 );
                 return {
                   chips: [...document.querySelectorAll('[data-automation-id="selectedItem"]')]
                            .map(n => n.textContent.trim()),
                   clicks: window.__rowClicks,
                   inputs: window.__inputValues,
                   finalInput: document.getElementById('sk-inp').value,
                   applied: res.applied.length,
                   failed: res.failed.length,
                 };
               }"""
        )
        check("stale owned popup did not block Enter + React Native did not skip React",
              res1["chips"],
              ["Python", "React Native", "Java (Programming Language)", "Docker", "React"])
        check("nested checkboxPanel clicked exactly once per skill (no untick)",
              res1["clicks"],
              {"Java (Programming Language)": 1, "Docker": 1, "React": 1})
        # Input sequence should have no "" between Java, Docker, React — only one "" at the very end.
        mid_inputs = res1["inputs"][:-1]
        check("no mid-loop empty input events between skills", "" in mid_inputs, False)
        check("search box cleared once after loop", res1["finalInput"], "")
        check("skills applied", res1["applied"], 1)

        # Bug 2: freshly opened unowned popup (synthetic data-associated-widget)
        # must still match Workday taxonomy prefix "Java (Programming Language)".
        page2 = await browser.new_page()
        page2.on("pageerror", lambda e: errors.append(str(e)))
        await page2.set_content(WORKDAY_SKILLS_BUGFIXES_HTML)
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page2.add_script_tag(path=str(EXT / "src" / name))
        res2 = await page2.evaluate(
            """async () => {
                 window.__assocMode = 'unowned';
                 window.resetPopup();
                 const S = window.__TA.scrape();
                 const res = await window.__TA.applyFills(
                   [{ idx: S.fields[0].idx, action: 'multiselect', value: 'Java',
                      values: ['Java'], label: 'Skills' }],
                   S.elements, null
                 );
                 return {
                   chips: [...document.querySelectorAll('[data-automation-id="selectedItem"]')]
                            .map(n => n.textContent.trim()),
                   applied: res.applied.length,
                   failed: res.failed.length,
                 };
               }"""
        )
        check("fresh unowned popup still commits taxonomy label Java (Programming Language)",
              "Java (Programming Language)" in res2["chips"], True)
        check("unowned taxonomy commit applied", res2["applied"], 1)

        # Bug 6b: pre-existing "Python" + missing "Cobol" must report failed (not false green).
        res3 = await page2.evaluate(
            """async () => {
                 window.__assocMode = 'owned';
                 window.resetPopup();
                 const S = window.__TA.scrape();
                 const res = await window.__TA.applyFills(
                   [{ idx: S.fields[0].idx, action: 'multiselect', value: 'Python',
                      values: ['Python', 'Cobol'], label: 'Skills' }],
                   S.elements, null
                 );
                 return { applied: res.applied.length, failed: res.failed.length };
               }"""
        )
        check("0 new skills added with pre-existing chip is not false green", res3["applied"], 0)
        check("0 new skills added reports failure", res3["failed"], 1)

        # Live Workday DOM regression (observed 2026-12-18):
        # - multiSelectContainer wraps multiselectInputContainer (must scrape as 1 field)
        # - selectedItemList has role="listbox" AND child <p data-automation-id="promptOption">
        #   (must NEVER be mistaken for the search results popup!)
        # - activeListContainer has assoc=null and ties back via data-uxi-multiselect-id
        # - Row #1 has aria-selected="true" (keyboard highlight) while unchecked
        #   (aria-label="Caching not checked", data-automationcheckboxchecked="false",
        #    input[type="checkbox" aria-checked="false"]) — MUST still be clicked!
        # - Existing "Structured Query Language (SQL)" chip skips "SQL".
        page3 = await browser.new_page()
        page3.on("pageerror", lambda e: errors.append(str(e)))
        await page3.set_content(
            """<!doctype html><meta charset="utf-8"><body>
            <div data-automation-id="formField-skills" data-fkit-id="skills--skills">
              <label for="skills--skills">Type to Add Skills</label>
              <div data-automation-id="multiSelectContainer" id="wd-ms-1"
                   data-uxi-element-id="wd-ms-1" data-uxi-widget-type="multiselect">
                <div data-automation-id="multiselectInputContainer">
                  <div data-automation-id="monikerSearchBox">
                    <input id="skills--skills" data-automation-id="searchBox"
                           data-uxi-multiselect-id="wd-ms-1" placeholder="Search">
                  </div>
                  <ul role="listbox" data-automation-id="selectedItemList"
                      aria-label="items selected" data-uxi-multiselect-id="wd-ms-1">
                    <li role="presentation" data-automation-id="menuItem">
                      <div role="option" data-automation-id="selectedItem">
                        <div data-automation-id="DELETE_charm"></div>
                        <p data-automation-id="promptOption" data-automation-label="Structured Query Language (SQL)">Structured Query Language (SQL)</p>
                      </div>
                    </li>
                  </ul>
                </div>
              </div>
            </div>
            <script>
              var list = document.querySelector('[data-automation-id="selectedItemList"]');
              var inp = document.getElementById('skills--skills');
              var pop = null;
              var TAX = {
                caching: ['Caching', 'Web Caching'],
                docker: ['Docker', 'Docker Compose'],
              };
              function addChip(label) {
                var li = document.createElement('li');
                li.setAttribute('data-automation-id', 'menuItem');
                li.innerHTML = '<div role="option" data-automation-id="selectedItem"><p data-automation-id="promptOption" data-automation-label="' + label + '">' + label + '</p></div>';
                list.appendChild(li);
              }
              function openMenu(items) {
                if (!pop) {
                  pop = document.createElement('div');
                  pop.setAttribute('data-automation-id', 'activeListContainer');
                  pop.setAttribute('role', 'listbox');
                  document.body.appendChild(pop);
                }
                pop.innerHTML = '';
                items.forEach(function (label, idx) {
                  var mi = document.createElement('div');
                  mi.setAttribute('data-automation-id', 'menuItem');
                  mi.setAttribute('role', 'option');
                  mi.setAttribute('aria-label', label + ' not checked');
                  // Row #1 is highlighted with aria-selected="true" even when NOT checked!
                  mi.setAttribute('aria-selected', idx === 0 ? 'true' : 'false');
                  mi.setAttribute('data-automation-selected', idx === 0 ? 'true' : 'false');
                  var leaf = document.createElement('div');
                  leaf.setAttribute('data-automation-id', 'promptLeafNode');
                  leaf.setAttribute('data-automation-checked', 'Not Checked');
                  leaf.setAttribute('data-uxi-multiselect-id', 'wd-ms-1');
                  leaf.setAttribute('data-uxi-multiselectlistitem-isselected', 'false');
                  var cbWrap = document.createElement('div');
                  cbWrap.setAttribute('data-automation-id', 'checkbox');
                  cbWrap.setAttribute('data-automationcheckboxchecked', 'false');
                  var cb = document.createElement('input');
                  cb.type = 'checkbox';
                  cb.setAttribute('aria-checked', 'false');
                  cb.setAttribute('data-automation-id', 'checkboxPanel');
                  cbWrap.appendChild(cb);
                  var opt = document.createElement('div');
                  opt.setAttribute('data-automation-id', 'promptOption');
                  opt.setAttribute('data-automation-label', label);
                  opt.textContent = label;
                  opt.addEventListener('click', function () {
                    cb.checked = true;
                    cb.setAttribute('aria-checked', 'true');
                    cbWrap.setAttribute('data-automationcheckboxchecked', 'true');
                    leaf.setAttribute('data-automation-checked', 'Checked');
                    leaf.setAttribute('data-uxi-multiselectlistitem-isselected', 'true');
                    addChip(label);
                  });
                  leaf.append(cbWrap, opt);
                  mi.appendChild(leaf);
                  pop.appendChild(mi);
                });
              }
              inp['__reactFiber$Quill'] = { tag: 5 };
              inp['__reactProps$Quill'] = {
                onKeyDown: function (e) {
                  if (!e || e.key !== 'Enter') return;
                  var q = (inp.value || '').trim().toLowerCase();
                  setTimeout(function () { openMenu(TAX[q] || []); }, 150);
                }
              };
              document.addEventListener('keydown', function (e) {
                if (e.target === inp) inp['__reactProps$Quill'].onKeyDown(e);
              });
            </script>
            </body>"""
        )
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page3.add_script_tag(path=str(EXT / "src" / name))
        live = await page3.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const res = await window.__TA.applyFills(
                   [{ idx: S.fields[0].idx, action: 'multiselect', value: 'SQL',
                      values: ['SQL', 'Caching', 'Docker'], label: 'Type to Add Skills' }],
                   S.elements, null
                 );
                 return {
                   scrapedCount: S.fields.length,
                   chips: [...document.querySelectorAll('[data-automation-id="selectedItem"]')]
                            .map(n => n.textContent.trim()),
                   applied: res.applied.length,
                   failed: res.failed.length,
                 };
               }"""
        )
        check("live Workday nested multiSelectContainer scrapes as 1 field", live["scrapedCount"], 1)
        check("live Workday activeListContainer + row#1 aria-selected=true commits Caching & Docker (and keeps SQL)",
              live["chips"],
              ["Structured Query Language (SQL)", "Caching", "Docker"])
        check("live Workday skills applied", live["applied"], 1)
        check("live Workday skills no failure", live["failed"], 0)
        long_val = await page3.evaluate(
            """() => {
                 const list = document.querySelector('[data-automation-id="selectedItemList"]');
                 for (let i = 0; i < 12; i += 1) {
                   const li = document.createElement('li');
                   li.innerHTML = '<div data-automation-id="selectedItem"><p data-automation-id="promptOption">SkillNumberLongName' + i + '</p></div>';
                   list.appendChild(li);
                 }
                 return window.__TA.scrape().fields[0].value;
               }"""
        )
        check("selectedItemList value is not truncated at 120 chars", "SkillNumberLongName11" in long_val, True)
        check("no page errors", errors, [])
        await browser.close()


async def run_stop_filling() -> None:
    """Stop filling button: appears during fill, halts slow multiselect immediately, broadcasts TA_STOP, allows refill."""
    from playwright.async_api import async_playwright

    print("\nStop filling button — halts mid-fill, broadcasts TA_STOP, cleans up state")
    shadow = "document.getElementById('Quill-widget-host').shadowRoot"

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(
            """<!doctype html><meta charset="utf-8"><body>
            <h2>Job application</h2>
            <form>
              <label for="fn">First Name</label><input id="fn" type="text">
              <div data-automation-id="formField-skills">
                <label id="sk-l">Skills</label>
                <div id="sk-w" data-automation-id="multiSelectContainer" role="combobox" aria-labelledby="sk-l">
                  <ul data-automation-id="selectedItemList"></ul>
                  <input id="sk-i" data-automation-id="searchBox" placeholder="Search">
                </div>
              </div>
              <label for="ln">Last Name</label><input id="ln" type="text">
            </form>
            <script>
              document.getElementById('sk-i')['__reactProps$Quill'] = { onKeyDown() {} };
            </script>
            </body>"""
        )
        await page.evaluate(
            """() => {
                 window.__sent = [];
                 window.chrome = {
                   runtime: {
                     id: 'test-ext',
                     sendMessage(msg, cb) {
                       window.__sent.push(msg);
                       if (msg.type === 'ping') return cb({ ok: true, data: { name: 'A', ready: true, has_resume: true } });
                       if (msg.type === 'resolve') {
                         const fields = msg.payload.fields;
                         const byId = (id) => fields.find((f) => f.id === id);
                         const fills = [
                           { idx: byId('fn').idx, selector: '#fn', label: 'First Name', action: 'text', value: 'Ashutosh', key: 'first_name', confidence: 'high' },
                           { idx: byId('sk-w').idx, selector: '#sk-w', label: 'Skills', action: 'multiselect', value: 'S1',
                             values: ['S1','S2','S3','S4','S5','S6','S7','S8','S9','S10'], key: 'skills', confidence: 'low' },
                           { idx: byId('ln').idx, selector: '#ln', label: 'Last Name', action: 'text', value: 'Jha', key: 'last_name', confidence: 'high' },
                         ];
                         return cb({ ok: true, data: { fills, unresolved: [], sections_needed: {}, job_title: '', company: '', ats: 'workday', known_job: false, has_resume: true } });
                       }
                       cb({ ok: true });
                     },
                     onMessage: { addListener() {} },
                   },
                 };
               }"""
        )
        for name in ("react-bridge.js", "scrape.js", "fill.js", "widget.js", "content.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))

        await page.wait_for_selector("#Quill-widget-host", state="attached", timeout=5000)
        stop_hidden_before = await page.evaluate(f"() => {shadow}.querySelector('[data-stop]').hidden")
        check("stop button hidden before fill", stop_hidden_before, True)

        # Start filling; it will enter the slow 10-skill multiselect.
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.wait_for_timeout(350)

        during = await page.evaluate(
            f"""() => ({{
                  stopHidden: {shadow}.querySelector('[data-stop]').hidden,
                  fillDisabled: {shadow}.querySelector('[data-fill]').disabled,
                }})"""
        )
        check("stop button visible during fill", during["stopHidden"], False)
        check("autofill button disabled during fill", during["fillDisabled"], True)

        # Click Stop filling and measure how quickly the fill settles.
        t0 = asyncio.get_event_loop().time()
        await page.evaluate(f"() => {shadow}.querySelector('[data-stop]').click()")
        await page.wait_for_function(
            f"() => !{shadow}.querySelector('[data-fill]').disabled",
            timeout=3000,
        )
        elapsed_ms = (asyncio.get_event_loop().time() - t0) * 1000

        after = await page.evaluate(
            f"""() => ({{
                  stopHidden: {shadow}.querySelector('[data-stop]').hidden,
                  msg: {shadow}.querySelector('[data-msg]').textContent,
                  fn: document.getElementById('fn').value,
                  ln: document.getElementById('ln').value,
                  failedMarks: document.querySelectorAll('.ta-mark-fail').length,
                  broadcastStop: window.__sent.some(m => m.type === 'broadcast' && m.message && m.message.type === 'TA_STOP'),
                }})"""
        )
        check("stopped quickly (< 1.5s)", elapsed_ms < 1500, True)
        check("stop button hidden again after stop", after["stopHidden"], True)
        check("message says Stopped filling", "Stopped filling" in after["msg"], True)
        check("TA_STOP broadcast to child frames", after["broadcastStop"], True)
        check("field before stop was filled", after["fn"], "Ashutosh")
        check("field after stop was not touched", after["ln"], "")
        check("interrupted field not marked red fail", after["failedMarks"], 0)

        # A subsequent run after stopping resets cancellation and fills normally.
        await page.evaluate(
            """() => {
                 const prev = window.chrome.runtime.sendMessage;
                 window.chrome.runtime.sendMessage = (msg, cb) => {
                   if (msg.type === 'resolve') {
                     const ln = msg.payload.fields.find((f) => f.id === 'ln');
                     return cb({ ok: true, data: {
                       fills: [{ idx: ln.idx, selector: '#ln', label: 'Last Name', action: 'text', value: 'Jha', key: 'last_name', confidence: 'high' }],
                       unresolved: [], sections_needed: {}, job_title: '', company: '', ats: 'workday', known_job: false, has_resume: true,
                     } });
                   }
                   return prev(msg, cb);
                 };
               }"""
        )
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.wait_for_function(
            f"() => document.getElementById('ln').value === 'Jha' && !{shadow}.querySelector('[data-fill]').disabled",
            timeout=3000,
        )
        ln_after_retry = await page.evaluate("() => document.getElementById('ln').value")
        check("subsequent fill works after stopping", ln_after_retry, "Jha")
        check("no page errors", errors, [])
        await browser.close()


async def run_replace_resume_and_texts() -> None:
    """Replace pre-filled text fields and delete+reupload an existing resume without touching cover letters or section delete buttons."""
    from fastapi.testclient import TestClient
    from playwright.async_api import async_playwright
    from backend.api.main import app

    print("\nReplace pre-filled texts and replace already-uploaded resume")
    shadow = "document.getElementById('Quill-widget-host').shadowRoot"

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        # Scenario A: file input present alongside uploaded resume (remounts on delete),
        # plus pre-filled texts, cover letter item (must NOT delete), and workExperience delete button (must NOT click).
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content(
            """<!doctype html><body>
            <form>
              <div data-automation-id="workExperience-1">
                <button type="button" data-automation-id="panel-set-delete-button" id="exp-del">Delete</button>
                <div data-automation-id="formField-jobTitle">
                  <label for="jt">Job Title</label>
                  <input id="jt" type="text" value="Old Outdated Title" />
                </div>
                <div data-automation-id="formField-roleDescription">
                  <label for="rd">Role Description</label>
                  <textarea id="rd">Stale bullets from last year</textarea>
                </div>
              </div>
              <div data-automation-id="formField-custom">
                <label for="why">Why do you want to join Acme?</label>
                <textarea id="why">Keep my hand-written answer</textarea>
              </div>
              <div data-automation-id="resumeSection">
                <h3>Resume</h3>
                <div data-automation-id="file-upload-item" id="old-resume-item">
                  <div data-automation-id="file-upload-item-name">Old_Resume.pdf</div>
                  <button type="button" data-automation-id="delete-file" id="del-resume" aria-label="Delete">Delete</button>
                </div>
                <div id="resume-drop" data-automation-id="file-upload-drop-zone">
                  <input id="resume-input" type="file" data-automation-id="file-upload-input-ref" />
                </div>
              </div>
              <div data-automation-id="formField-coverLetter">
                <label>Cover Letter</label>
                <div data-automation-id="file-upload-item" id="old-cover-item">
                  <div data-automation-id="file-upload-item-name">Old_Cover.pdf</div>
                  <button type="button" data-automation-id="delete-file" id="del-cover" aria-label="Delete">Delete</button>
                </div>
              </div>
            </form>
            <script>
              window.__log = { expDel: 0, coverDel: 0, resumeDel: 0, uploadedName: '' };
              document.getElementById('exp-del').addEventListener('click', () => { window.__log.expDel += 1; });
              document.getElementById('del-cover').addEventListener('click', () => {
                window.__log.coverDel += 1;
                document.getElementById('old-cover-item').remove();
              });
              function wireInput(inp) {
                inp.addEventListener('change', () => {
                  window.__log.uploadedName = inp.files && inp.files[0] ? inp.files[0].name : '';
                });
              }
              wireInput(document.getElementById('resume-input'));
              document.getElementById('del-resume').addEventListener('click', () => {
                window.__log.resumeDel += 1;
                setTimeout(() => {
                  const item = document.getElementById('old-resume-item');
                  if (item) item.remove();
                  // Simulate React remounting a fresh file input after deletion
                  const drop = document.getElementById('resume-drop');
                  drop.innerHTML = '<input id="resume-input-fresh" type="file" data-automation-id="file-upload-input-ref" />';
                  wireInput(document.getElementById('resume-input-fresh'));
                }, 120);
              });
            </script>
            </body>"""
        )
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))
        scraped = await page.evaluate("() => window.__TA.scrape().fields")
        client = TestClient(app, base_url=LOCAL_API)
        resolved = client.post(
            "/api/autofill/resolve",
            json={"url": "https://acme.wd5.myworkdayjobs.com/en-US/careers/job/SWE/apply", "fields": scraped},
        ).json()
        b64 = "JVBERi0xLjQK"  # "%PDF-1.4\n"
        out = await page.evaluate(
            """async ({ fills, b64 }) => {
                 const S = window.__TA.scrape();
                 const file = window.__TA.base64ToFile(b64, 'Ashutosh_Tailored.pdf', 'application/pdf');
                 const res = await window.__TA.applyFills(fills, S.elements, file);
                 return {
                   applied: res.applied.length,
                   failed: res.failed.length,
                   jt: document.getElementById('jt').value,
                   rd: document.getElementById('rd').value,
                   why: document.getElementById('why').value,
                   oldResumeGone: !document.getElementById('old-resume-item'),
                   coverStillThere: !!document.getElementById('old-cover-item'),
                   log: window.__log,
                 };
               }""",
            {"fills": resolved["fills"], "b64": b64},
        )
        check("pre-filled Job Title replaced on normal Autofill", out["jt"], "Software Engineer")
        check("pre-filled Role Description replaced on normal Autofill",
              "Migrated 5M deployed devices" in out["rd"], True)
        check("unknown custom answer preserved", out["why"], "Keep my hand-written answer")
        check("old uploaded resume was deleted", out["oldResumeGone"], True)
        check("delete-file clicked once for resume", out["log"]["resumeDel"], 1)
        check("new resume uploaded to remounted file input", out["log"]["uploadedName"], "Ashutosh_Tailored.pdf")
        check("Work Experience delete button NOT clicked", out["log"]["expDel"], 0)
        check("Cover Letter delete button NOT clicked", out["log"]["coverDel"], 0)
        check("Cover Letter still present", out["coverStillThere"], True)
        check("no failures in Scenario A", out["failed"], 0)

        # Scenario C: null resumeFile must NEVER delete an existing uploaded resume.
        page_null = await browser.new_page()
        page_null.on("pageerror", lambda e: errors.append(str(e)))
        await page_null.set_content(
            """<!doctype html><body>
            <div data-automation-id="resumeSection">
              <div data-automation-id="file-upload-item" id="keep-item">
                <button type="button" data-automation-id="delete-file" id="del-keep">Delete</button>
              </div>
              <input id="f" type="file" />
            </div>
            <script>
              window.__deleted = false;
              document.getElementById('del-keep').addEventListener('click', () => { window.__deleted = true; });
            </script>
            </body>"""
        )
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await page_null.add_script_tag(path=str(EXT / "src" / name))
        null_res = await page_null.evaluate(
            """async () => {
                 const S = window.__TA.scrape();
                 const res = await window.__TA.applyFills(
                   [{ idx: S.fields[0].idx, action: 'file', key: 'resume', label: 'Resume' }],
                   S.elements, null
                 );
                 return { deleted: window.__deleted, failed: res.failed.length };
               }"""
        )
        check("missing replacement resume never deletes existing upload", null_res["deleted"], False)
        check("missing replacement resume reports failure", null_res["failed"], 1)

        # Scenario B: portal hides <input type="file"> until old resume is deleted; content.js handles it end-to-end.
        page_hidden = await browser.new_page()
        page_hidden.on("pageerror", lambda e: errors.append(str(e)))
        await page_hidden.set_content(
            """<!doctype html><body>
            <form>
              <div data-automation-id="resumeSection">
                <h3>Resume</h3>
                <div data-automation-id="file-upload-item" id="hidden-old-item">
                  <div data-automation-id="file-upload-item-name">Legacy_Resume.pdf</div>
                  <button type="button" data-automation-id="delete-file" id="hidden-del" aria-label="Delete">Delete</button>
                </div>
                <div id="mount-point"></div>
              </div>
            </form>
            <script>
              window.__hiddenUploaded = '';
              document.getElementById('hidden-del').addEventListener('click', () => {
                setTimeout(() => {
                  const it = document.getElementById('hidden-old-item');
                  if (it) it.remove();
                  document.getElementById('mount-point').innerHTML =
                    '<input id="late-file" type="file" data-automation-id="file-upload-input-ref" />';
                  const inp = document.getElementById('late-file');
                  inp.addEventListener('change', () => {
                    window.__hiddenUploaded = inp.files && inp.files[0] ? inp.files[0].name : '';
                  });
                }, 120);
              });
            </script>
            </body>"""
        )
        await page_hidden.evaluate(
            """(b64) => {
                 window.__onMessage = null;
                 window.chrome = {
                   runtime: {
                     id: 'test-ext',
                     getURL: (p) => '',
                     onMessage: { addListener: (fn) => { window.__onMessage = fn; } },
                     sendMessage: (msg, cb) => {
                       if (msg.type === 'ping') return cb({ ok: true, data: { name: 'Ashutosh', ready: true, has_resume: true } });
                       if (msg.type === 'resolve') {
                         return cb({ ok: true, data: {
                           fills: [], unresolved: [], sections_needed: {},
                           job_title: 'SWE', company: 'Acme', ats: 'workday', known_job: true, has_resume: true,
                         } });
                       }
                       if (msg.type === 'resume') {
                         return cb({ ok: true, data: {
                           filename: 'Ashutosh_New.pdf', mime: 'application/pdf', b64, tailored: true, job_id: 'j1',
                         } });
                       }
                       cb({ ok: true, data: {} });
                     },
                   },
                 };
               }""",
            b64,
        )
        for name in ("react-bridge.js", "scrape.js", "fill.js", "widget.js", "content.js"):
            await page_hidden.add_script_tag(path=str(EXT / "src" / name))
        await page_hidden.evaluate("() => window.__onMessage({ type: 'TA_SHOW' }, {}, () => {})")
        await page_hidden.wait_for_selector("#Quill-widget-host", state="attached", timeout=3000)
        await page_hidden.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page_hidden.wait_for_function(
            "() => window.__hiddenUploaded === 'Ashutosh_New.pdf'", timeout=5000
        )
        hidden_out = await page_hidden.evaluate(
            "() => ({ uploaded: window.__hiddenUploaded, oldGone: !document.getElementById('hidden-old-item') })"
        )
        check("hidden file input: old resume deleted", hidden_out["oldGone"], True)
        check("hidden file input: new resume uploaded after mount", hidden_out["uploaded"], "Ashutosh_New.pdf")
        check("no page errors", errors, [])
        await browser.close()


async def run_auto_next_page() -> None:
    """
    Auto next page option:
      - OFF by default: clean fill never advances.
      - ON: chains Step 1 -> Step 2 -> Step 3 (Review), auto-filling each step,
        and NEVER clicks Submit (even when Submit uses pageFooterNextButton).
      - Stops on unresolved required fields, pre-existing page errors, and
        post-click validation errors (never loops).
      - Refuses native <button type="submit">Continue</button> on single-page
        application forms.
    """
    print("\nAuto next page — multi-step chain, error blockers, never submits")
    from playwright.async_api import async_playwright

    shadow = "document.getElementById('Quill-widget-host').shadowRoot"

    def wire_mock_chrome(resolve_fn_js: str) -> str:
        return f"""() => {{
          window.__store = {{}};
          window.__listeners = [];
          window.chrome = {{
            storage: {{
              local: {{
                get: (k, cb) => cb({{ [k]: window.__store[k] }}),
                set: (obj) => Object.assign(window.__store, obj),
              }},
              onChanged: {{ addListener: () => {{}} }},
            }},
            runtime: {{
              id: 'test-ext',
              getURL: (p) => '',
              onMessage: {{ addListener: (fn) => window.__listeners.push(fn) }},
              sendMessage: (msg, cb) => {{
                if (msg.type === 'ping') return cb({{ ok: true, data: {{ ready: true, has_resume: true, name: 'Ashutosh' }} }});
                if (msg.type === 'resolve') return cb(({resolve_fn_js})(msg.payload));
                return cb({{ ok: true, data: {{}} }});
              }},
            }},
          }};
          window.__TA = window.__TA || {{}};
          window.__TA.autoNextDelayMs = 40;
          window.__TA.autoNextPollMs = 40;
          window.__TA.autoNextSettleMs = 40;
          window.__TA.autoNextWaitMs = 1500;
        }}"""

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        errors: list[str] = []

        # ── Scenario 1: 3-step Workday wizard (Step 1 -> Step 2 -> Review/Submit) ──
        page = await browser.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.set_content("""<!doctype html><body>
          <div id="wizard"></div>
          <script>
            window.__step = 1;
            window.__nextClicks = 0;
            window.__submitted = false;
            window.__saved = {};
            function render() {
              const root = document.getElementById('wizard');
              if (window.__step === 1) {
                root.innerHTML = `
                  <div data-automation-id="progressBarActiveStep">Step 1 of 3 My Information</div>
                  <h1>My Information</h1>
                  <div data-automation-id="formField-firstName">
                    <label for="f-first">First Name*</label>
                    <input id="f-first" type="text" required />
                  </div>
                  <div data-automation-id="formField-email">
                    <label for="f-email">Email Address*</label>
                    <input id="f-email" type="email" required />
                  </div>
                  <button id="next-btn" type="submit" data-automation-id="pageFooterNextButton">Save and Continue</button>
                `;
                document.getElementById('next-btn').addEventListener('click', (e) => {
                  e.preventDefault();
                  window.__nextClicks += 1;
                  window.__saved.first = document.getElementById('f-first').value;
                  window.__saved.email = document.getElementById('f-email').value;
                  window.__step = 2;
                  setTimeout(render, 60);
                });
              } else if (window.__step === 2) {
                root.innerHTML = `
                  <div data-automation-id="progressBarActiveStep">Step 2 of 3 My Experience</div>
                  <h1>My Experience</h1>
                  <div data-automation-id="formField-city">
                    <label for="f-city">City*</label>
                    <input id="f-city" type="text" required />
                  </div>
                  <button id="next-btn" type="submit" data-automation-id="pageFooterNextButton">Save and Continue</button>
                `;
                document.getElementById('next-btn').addEventListener('click', (e) => {
                  e.preventDefault();
                  window.__nextClicks += 1;
                  window.__saved.city = document.getElementById('f-city').value;
                  window.__step = 3;
                  setTimeout(render, 60);
                });
              } else {
                // Deliberate trap: Submit rendered under pageFooterNextButton!
                root.innerHTML = `
                  <div data-automation-id="progressBarActiveStep">Step 3 of 3 Review</div>
                  <h1>Review</h1>
                  <p>Please review your application before submitting.</p>
                  <button id="submit-btn" type="submit" data-automation-id="pageFooterNextButton">Submit</button>
                `;
                document.getElementById('submit-btn').addEventListener('click', (e) => {
                  e.preventDefault();
                  window.__submitted = true;
                });
              }
            }
            render();
          </script>
        </body>""")

        resolve_js = """(payload) => {
          const fills = [];
          const unresolved = [];
          for (const f of payload.fields) {
            const lbl = (f.label || '').toLowerCase();
            if (lbl.includes('first name')) fills.push({ idx: f.idx, selector: f.selector, action: 'text', value: 'Ashutosh', label: f.label, confidence: 'high' });
            else if (lbl.includes('email')) fills.push({ idx: f.idx, selector: f.selector, action: 'text', value: 'ashutosh@example.com', label: f.label, confidence: 'high' });
            else if (lbl.includes('city')) fills.push({ idx: f.idx, selector: f.selector, action: 'text', value: 'Noida', label: f.label, confidence: 'high' });
            else if (f.required) unresolved.push(f.label);
          }
          return { ok: true, data: { fills, unresolved, sections_needed: {}, job_title: 'SWE', company: 'Acme', ats: 'workday', known_job: true, has_resume: true } };
        }"""
        await page.evaluate(wire_mock_chrome(resolve_js))
        for name in ("react-bridge.js", "scrape.js", "fill.js", "widget.js", "content.js"):
            await page.add_script_tag(path=str(EXT / "src" / name))
        await page.evaluate("() => window.__listeners.forEach((fn) => fn({ type: 'TA_SHOW' }, {}, () => {}))")
        await page.wait_for_selector("#Quill-widget-host", state="attached", timeout=3000)

        # Default OFF: filling Step 1 stays on Step 1.
        default_checked = await page.evaluate(f"() => {shadow}.querySelector('[data-auto-next]').checked")
        check("Auto next page defaults to OFF", default_checked, False)
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.wait_for_function("() => document.getElementById('f-first').value === 'Ashutosh'", timeout=3000)
        await page.wait_for_timeout(300)
        check("OFF: stays on Step 1 after clean fill", await page.evaluate("() => window.__step"), 1)
        check("OFF: Next button not clicked", await page.evaluate("() => window.__nextClicks"), 0)

        # Turn ON: chains Step 1 -> Step 2 (auto-fills City) -> Step 3 (Review) and NEVER clicks Submit!
        await page.evaluate(f"() => {shadow}.querySelector('[data-auto-next]').click()")
        check("ON persisted to chrome.storage.local", await page.evaluate("() => window.__store.autoNextPage"), True)
        await page.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await page.wait_for_function("() => window.__step === 3", timeout=5000)
        await page.wait_for_timeout(350)
        out = await page.evaluate(f"""() => ({{
          step: window.__step,
          clicks: window.__nextClicks,
          submitted: window.__submitted,
          saved: window.__saved,
          msg: {shadow}.querySelector('[data-msg]').textContent,
        }})""")
        check("ON: advanced through Step 1 & Step 2 to Step 3 (Review)", out["step"], 3)
        check("ON: filled Step 1 First Name", out["saved"].get("first"), "Ashutosh")
        check("ON: auto-filled Step 2 City", out["saved"].get("city"), "Noida")
        check("ON: NEVER clicked Submit on Review step", out["submitted"], False)
        check("ON: tells user to review before submitting", "review" in out["msg"].lower(), True)

        # ── Scenario 2: Stops on unresolved required question ──
        p_todo = await browser.new_page()
        p_todo.on("pageerror", lambda e: errors.append(str(e)))
        await p_todo.set_content("""<!doctype html><body>
          <div data-automation-id="progressBarActiveStep">Step 1 of 3 Application Questions</div>
          <label for="q-first">First Name*</label><input id="q-first" type="text" required />
          <label for="q-why">Why do you want to join Acme?*</label><textarea id="q-why" required></textarea>
          <button id="next-btn" type="button" data-automation-id="pageFooterNextButton">Save and Continue</button>
          <script>
            window.__nextClicked = false;
            document.getElementById('next-btn').addEventListener('click', () => { window.__nextClicked = true; });
          </script>
        </body>""")
        await p_todo.evaluate(wire_mock_chrome(resolve_js))
        await p_todo.evaluate("() => { window.__store.autoNextPage = true; }")
        for name in ("react-bridge.js", "scrape.js", "fill.js", "widget.js", "content.js"):
            await p_todo.add_script_tag(path=str(EXT / "src" / name))
        await p_todo.evaluate("() => window.__listeners.forEach((fn) => fn({ type: 'TA_SHOW' }, {}, () => {}))")
        await p_todo.wait_for_selector("#Quill-widget-host", state="attached", timeout=3000)
        await p_todo.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await p_todo.wait_for_function("() => document.getElementById('q-first').value === 'Ashutosh'", timeout=3000)
        await p_todo.wait_for_timeout(350)
        check("unresolved required question blocks auto-next", await p_todo.evaluate("() => window.__nextClicked"), False)

        # ── Scenario 3: Stops on visible page error & post-click validation rejection (no loop) ──
        p_err = await browser.new_page()
        p_err.on("pageerror", lambda e: errors.append(str(e)))
        await p_err.set_content("""<!doctype html><body>
          <div data-automation-id="progressBarActiveStep">Step 1 of 3 My Information</div>
          <label for="e-first">First Name*</label><input id="e-first" type="text" required />
          <div id="err-box" role="alert" style="display:none"></div>
          <button id="next-btn" type="button" data-automation-id="pageFooterNextButton">Save and Continue</button>
          <script>
            window.__clicks = 0;
            document.getElementById('next-btn').addEventListener('click', () => {
              window.__clicks += 1;
              const box = document.getElementById('err-box');
              box.style.display = 'block';
              box.textContent = 'Error: Please enter a valid postal code';
            });
          </script>
        </body>""")
        await p_err.evaluate(wire_mock_chrome(resolve_js))
        await p_err.evaluate("() => { window.__store.autoNextPage = true; }")
        for name in ("react-bridge.js", "scrape.js", "fill.js", "widget.js", "content.js"):
            await p_err.add_script_tag(path=str(EXT / "src" / name))
        await p_err.evaluate("() => window.__listeners.forEach((fn) => fn({ type: 'TA_SHOW' }, {}, () => {}))")
        await p_err.wait_for_selector("#Quill-widget-host", state="attached", timeout=3000)
        await p_err.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await p_err.wait_for_function("() => window.__clicks === 1", timeout=3000)
        await p_err.wait_for_timeout(400)
        err_out = await p_err.evaluate(f"""() => ({{
          clicks: window.__clicks,
          msg: {shadow}.querySelector('[data-msg]').textContent,
        }})""")
        check("post-click validation error stops without retrying", err_out["clicks"], 1)
        check("post-click validation error surfaces portal error", "postal code" in err_out["msg"].lower(), True)

        # ── Scenario 4: Native <button type="submit">Continue</button> on application form is REFUSED ──
        p_sub = await browser.new_page()
        p_sub.on("pageerror", lambda e: errors.append(str(e)))
        await p_sub.set_content("""<!doctype html><body>
          <form onsubmit="window.__formSubmitted = true; return false;">
            <label for="s-email">Email</label>
            <input id="s-email" type="email" value="a@b.com" required />
            <button type="submit">Continue</button>
          </form>
        </body>""")
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await p_sub.add_script_tag(path=str(EXT / "src" / name))
        found_unsafe = await p_sub.evaluate("() => window.__TA.findNextButton() !== null")
        check("native submitter 'Continue' on email form refused", found_unsafe, False)

        # ── Scenario 5: Visible pre-existing error blocks before clicking Next ──
        p_pre = await browser.new_page()
        p_pre.on("pageerror", lambda e: errors.append(str(e)))
        await p_pre.set_content("""<!doctype html><body>
          <label for="p-first">First Name*</label><input id="p-first" type="text" value="Ashutosh" required />
          <div data-automation-id="errorMessage">Invalid phone number</div>
          <button type="button" data-automation-id="pageFooterNextButton">Save and Continue</button>
        </body>""")
        for name in ("react-bridge.js", "scrape.js", "fill.js"):
            await p_pre.add_script_tag(path=str(EXT / "src" / name))
        blockers = await p_pre.evaluate("() => window.__TA.pageBlockers()")
        check("pre-existing errorMessage detected as blocker", blockers["ok"], False)

        # ── Scenario 6: next step renders its fields late; auto-next waits and fills it ──
        p_late = await browser.new_page()
        p_late.on("pageerror", lambda e: errors.append(str(e)))
        await p_late.set_content("""<!doctype html><body>
          <div id="wizard">
            <div data-automation-id="progressBarActiveStep">Step 1 of 3 My Information</div>
            <h1>My Information</h1>
            <label for="l-first">First Name*</label><input id="l-first" type="text" required />
            <button id="next-btn" type="button" data-automation-id="pageFooterNextButton">Save and Continue</button>
          </div>
          <script>
            window.__step = 1;
            document.getElementById('next-btn').addEventListener('click', () => {
              window.__step = 2;
              document.getElementById('wizard').innerHTML = `
                <div data-automation-id="progressBarActiveStep">Step 2 of 3 My Experience</div>
                <h1>My Experience</h1>
                <div id="late-slot"></div>
                <button type="button" data-automation-id="pageFooterNextButton">Save and Continue</button>`;
              setTimeout(() => {
                document.getElementById('late-slot').innerHTML =
                  '<label for="l-city">City*</label><input id="l-city" type="text" required />';
              }, 250);
            });
          </script>
        </body>""")
        await p_late.evaluate(wire_mock_chrome(resolve_js))
        await p_late.evaluate("() => { window.__store.autoNextPage = true; }")
        for name in ("react-bridge.js", "scrape.js", "fill.js", "widget.js", "content.js"):
            await p_late.add_script_tag(path=str(EXT / "src" / name))
        await p_late.evaluate("() => window.__listeners.forEach((fn) => fn({ type: 'TA_SHOW' }, {}, () => {}))")
        await p_late.wait_for_selector("#Quill-widget-host", state="attached", timeout=3000)
        scraped_labels = await p_late.evaluate("() => window.__TA.scrape(null).fields.map((f) => f.label || '')")
        check("widget controls are not scraped as form fields",
              any("auto next" in l.lower() for l in scraped_labels), False)
        await p_late.evaluate(f"() => {shadow}.querySelector('[data-fill]').click()")
        await p_late.wait_for_function(
            "() => window.__step === 2 && document.getElementById('l-city') && document.getElementById('l-city').value === 'Noida'",
            timeout=4000)
        check("late-rendered next step is auto-filled",
              await p_late.evaluate("() => document.getElementById('l-city').value"), "Noida")

        check("no page errors", errors, [])
        await browser.close()


async def main() -> None:
    install_test_db()
    await run_unit()
    await run_sections()
    await run_unknown_containers()
    await run_tenant_variations()
    await run_legal_questions()
    await run_enter_commit_and_sections()
    await run_async_prompt()
    await run_workday_react_widgets()
    await run_option_matching()
    await run_chip_count()
    await run_workday_prompt_evidence()
    await run_react_state()
    await run_nameless_radios()
    await run_widget_lifecycle()
    await run_content_orchestration()
    await run_tailor_button()
    await run_widget_overflow()
    await run_lever_form()
    await run_workday_skills_variants()
    await run_workday_dates_hardening()
    await run_workday_skills_hardening()
    await run_workday_my_experience_sections()
    await run_workday_my_info_and_current_work()
    await run_workday_skills_bugfixes()
    await run_stop_filling()
    await run_replace_resume_and_texts()
    await run_auto_next_page()
    if "--integration" in sys.argv:
        await run_real_extension_worlds()
        await run_integration()

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S):")
        for line in failures:
            print(f"  - {line}")
        sys.exit(1)
    print("All checks passed.")


if __name__ == "__main__":
    asyncio.run(main())
