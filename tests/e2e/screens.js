#!/usr/bin/env node
/*
 * Founder OS — layout checks and a contact sheet of every page (Playwright, plain Node runner).
 *
 * Starts the backend on a throwaway SQLite database (no password), seeds a little data, then
 * for every page at 1280×720, 1536×864, 1920×1080 and 390×844:
 *   - takes a screenshot (tests/e2e/out/<viewport>/<page>.png)
 *   - checks the computed body font size, header height and rail width are the same on
 *     every page at that viewport
 *   - checks nothing scrolls horizontally (document and the #content scroller)
 *   - checks no interactive element is covered by the talk bar: each one is scrolled to the
 *     middle of the scroller and must sit fully above the bar and be the element hit-tested
 *     at its centre
 *   - opens the pipeline's sheets (lead panel, stage picker, import dialog) and checks each
 *     fits the screen, does not scroll sideways and keeps its actions in reach; Today's
 *     buttons must be at least 44px tall
 * and writes every screenshot into one contact sheet: tests/e2e/out/contact-sheet.jpg.
 *
 * Run from the repo root:   node tests/e2e/screens.js
 * Needs: Python env with the backend requirements (PYTHON env var, default `python`) and the
 * `playwright` npm package with Chromium installed. Env: PORT (default 8766), SHEET=path, PW_CHANNEL=msedge to use an installed browser.
 */
const { spawn, spawnSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const ROOT = path.resolve(__dirname, "..", "..");
const OUT = path.join(__dirname, "out");
const PORT = Number(process.env.PORT || 8766);
const BASE = `http://127.0.0.1:${PORT}`;
const PYTHON = process.env.PYTHON || "python";

const VIEWPORTS = [
  { name: "1280x720", width: 1280, height: 720 },
  { name: "1536x864", width: 1536, height: 864 },
  { name: "1920x1080", width: 1920, height: 1080 },
  { name: "390x844", width: 390, height: 844, mobile: true },
];
// "page:state" opens a page and then one of its sub-views (see show()).
const PAGES = ["home", "timetable", "health", "syllabus", "history", "agents", "agents:detail", "business", "business:clients", "business:client",
  "business:portfolio", "business:brand", "warroom", "annual", "applications", "guide", "settings"];
// Extra states worth seeing on the sheet (not part of the per-page consistency checks).
const EXTRAS = ["stage", "menu", "lead-panel", "lead-stage", "lead-import"];

let failures = 0;
const problems = [];
function check(cond, msg) {
  if (cond) return true;
  failures++;
  problems.push(msg);
  console.log("  ✗ " + msg);
  return false;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(method, p, body) {
  const r = await fetch(BASE + p, {
    method,
    headers: body && !(body instanceof FormData) ? { "Content-Type": "application/json" } : {},
    body: body ? (body instanceof FormData ? body : JSON.stringify(body)) : undefined,
  });
  let json = null;
  try { json = await r.json(); } catch (_) {}
  return { status: r.status, json };
}

async function waitForServer(ms = 60000) {
  const start = Date.now();
  while (Date.now() - start < ms) {
    try { const r = await fetch(BASE + "/ping"); if (r.ok) return; } catch (_) {}
    await sleep(500);
  }
  throw new Error("backend did not start");
}

// A date n days from today in local time, as the backend sees it (toISOString() alone is
// UTC, which is still yesterday for the first hours after local midnight).
function localDay(n) {
  const d = new Date(Date.now() + n * 86400000);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

async function seed() {
  const due = localDay(1);
  await api("POST", "/todos", { text: "Finalise Bel Baby delivery", priority: 1, category: "business", due, source: "manual" });
  await api("POST", "/todos", { text: "Economics P1 prep", priority: 2, category: "academics", due, source: "manual" });
  await api("POST", "/annual-targets", { name: "AI services revenue", target_value: 2000, current_value: 520 });
  await api("POST", "/annual-targets", { name: "Apply to Wharton", display_value: "Essays drafted" });
  await api("POST", "/documents", { title: "Operating doctrine", content: "Character before status. Execute the plan.", source_type: "paste" });
  const csv = fs.readFileSync(path.join(ROOT, "backend", "tests", "fixtures", "syllabus_sample.csv"));
  const fd = new FormData();
  fd.set("file", new Blob([csv], { type: "text/csv" }), "tracker.csv");
  fd.set("subject_code", "9709");
  fd.set("subject_name", "Maths 9709");
  fd.set("level", "AS");
  fd.set("papers", "P1,S1");
  await api("POST", "/syllabus/import", fd);
  // A short conversation for the Conversations page (saved like live-voice transcript lines).
  await api("POST", "/voice/realtime/transcript", { role: "user", text: "Revised S1 probability, still shaky on conditional probability." });
  await api("POST", "/voice/realtime/transcript", { role: "assistant", text: "Marked S1 Probability as revised and saved the note about conditional probability." });
  await seedBusiness();
}

// The synthetic pipeline files, as the import dialog sends them: a CSV and three lead.json files.
function pipelineFiles() {
  const fx = path.join(ROOT, "backend", "tests", "fixtures");
  const fd = new FormData();
  fd.append("files", new Blob([fs.readFileSync(path.join(fx, "pipeline_leads.csv"))], { type: "text/csv" }), "pipeline_leads.csv");
  for (const f of fs.readdirSync(path.join(fx, "pipeline_bundle"))) {
    fd.append("files", new Blob([fs.readFileSync(path.join(fx, "pipeline_bundle", f))], { type: "application/json" }), `leads/${f.replace(".json", "")}/lead.json`);
  }
  fd.append("demo_base_url", "https://demo.example");
  return fd;
}

// Leads, a draft, a client with a contact, a deal, payments and a conversation (all synthetic).
async function seedBusiness() {
  const day = localDay;
  const leads = [
    { name: "Mercy Banda", company: "Sunrise Pharmacy", segment: "Lusaka pharmacies", location: "Lusaka", whatsapp: "+260 977 123 456" },
    { name: "Joseph Phiri", company: "Golden Crust Bakery", segment: "Kitwe bakeries", location: "Kitwe", email: "joseph@goldencrust.example" },
    { name: "Chanda Mwila", company: "Mwila Salon", segment: "Lusaka pharmacies", location: "Ndola", phone: "0977 555 010" },
    { name: "Ruth Zulu", company: "Hope Academy", segment: "Schools", location: "Lusaka", email: "ruth@hopeacademy.example" },
  ];
  const ids = [];
  for (const l of leads) ids.push((await api("POST", "/leads", l)).json.id);
  await api("PATCH", `/leads/${ids[1]}`, { status: "contacted" });
  await api("PATCH", `/leads/${ids[2]}`, { status: "qualified" });
  await api("POST", `/leads/${ids[3]}/replied`, { summary: "Wants a demo on Friday" });
  await api("POST", "/leads/import/run", pipelineFiles());       // Today: leads ready to contact, with drafts
  const c = (await api("POST", "/clients", { name: "Wamu's Bakes & Cakes", company: "Wamu's Bakes", status: "active", service: "Website" })).json;
  await api("POST", `/clients/${c.id}/contacts`, { name: "Wamu Tembo", role: "Owner", phone: "+260 966 100 200", is_primary: true });
  await api("POST", "/deals", { client_id: c.id, title: "Online ordering", amount: 8000, currency: "ZMW", stage: "proposal", expected_close: day(20) });
  await api("POST", "/payments", { client_id: c.id, amount: 2000, currency: "ZMW", title: "Website deposit", due_date: day(-3) });
  await api("POST", "/payments", { client_id: c.id, amount: 1500, currency: "ZMW", title: "Final invoice", due_date: day(10) });
  await api("POST", "/recurring", { client_id: c.id, title: "Hosting retainer", amount: 600, currency: "ZMW", interval: "monthly", start: day(12) });
  await api("POST", "/communications", { client_id: c.id, channel: "call", direction: "out", summary: "Agreed the gallery page and the order form" });
  await api("POST", "/clients", { name: "Hope Clinic", status: "prospect" });
  // Projects: one for the client (blocked), one in focus, a stale one and a paused one.
  const ordering = (await api("POST", "/projects", { title: "Online ordering", client_id: c.id, expected_value: 8000, currency: "ZMW", due_date: day(5), priority: 2 })).json;
  await api("PATCH", `/projects/${ordering.id}`, { blocked_reason: "waiting on the product photos" });
  await api("POST", "/projects", { title: "Founder OS Phase 5", priority: 1, due_date: day(21), next_action: "Ship the leads importer" });
  await api("POST", "/projects", { title: "Newsletter", priority: 4, expected_value: 1500, currency: "ZMW" });
  const side = (await api("POST", "/projects", { title: "Study planner app", priority: 3 })).json;
  await api("POST", `/projects/${side.id}/status`, { status: "paused" });
  // Agents: a standing research objective and a couple of runs for the activity log.
  await api("POST", "/research/objectives", { objective: "Painful admin problems in Lusaka pharmacies", cadence_days: 14 });
  await api("POST", "/agents/portfolio_reviewer/run");
  await api("POST", "/agents/crm_housekeeper/run");
  await api("POST", "/agents/market_intel/run");
  // Applications: one with a deadline, requirements in every state and gaps; one with nothing yet.
  const wharton = (await api("POST", "/applications", { name: "Wharton", institution: "University of Pennsylvania", programme: "Huntsman Program", deadline: day(12) })).json;
  const reqs = [
    { title: "Personal essay", kind: "essay", details: "650 words", due_date: day(5) },
    { title: "Huntsman essay", kind: "essay", details: "A global issue, 500 words" },
    { title: "SAT or ACT scores", kind: "test" },
    { title: "School transcript", kind: "transcript", details: "From your counsellor" },
  ];
  const rids = [];
  for (const r of reqs) rids.push((await api("POST", `/applications/${wharton.id}/requirements`, r)).json.id);
  await api("POST", `/requirements/${rids[1]}/advance`);
  await api("PATCH", `/requirements/${rids[2]}`, { status: "ready" });
  await api("PATCH", `/requirements/${rids[3]}`, { status: "submitted" });
  await api("POST", `/requirements/${rids[0]}/todo`);
  await api("POST", "/applications", { name: "Mastercard Foundation Scholarship", kind: "scholarship" });
  // Brand: a LinkedIn export, ideas on the calendar and in the backlog.
  const li = fs.readFileSync(path.join(ROOT, "backend", "tests", "fixtures", "linkedin_content_sample.csv"));
  const bf = new FormData();
  bf.set("file", new Blob([li], { type: "text/csv" }), "content.csv");
  bf.set("platform", "linkedin");
  await api("POST", "/brand/import", bf);
  await api("POST", "/brand/ideas", { title: "A short on how I built the bakery site", format: "short", platform: "youtube", scheduled_for: day(0) });
  await api("POST", "/brand/ideas", { title: "Three pricing mistakes", format: "post", platform: "linkedin", scheduled_for: day(3) });
  const loose = (await api("POST", "/brand/ideas", { title: "Why WhatsApp is the only system most shops need", format: "post" })).json;
  await api("POST", `/brand/ideas/${loose.id}/advance`);
  return { leadId: ids[0], clientId: c.id };
}

// A draft needs the model, which the checks never call: write one straight into the database.
function seedDraft(env) {
  const code = [
    "import models",
    "from database import SessionLocal",
    "db = SessionLocal()",
    "lead = db.query(models.Lead).filter(models.Lead.name == 'Mercy Banda').first()",
    "db.add(models.OutreachMessage(lead_id=lead.id, channel='whatsapp', status='draft', brief='intro', " +
      "body='Hi Mercy, I am Bandile. I build small stock-alert tools for pharmacies in Lusaka.\\n\\nCould I show you a two-minute demo this week?'))",
    "import json",
    "project = models.ResearchProject(title='Lusaka pharmacy pain scan', objective='Painful admin problems in Lusaka pharmacies', status='completed')",
    "db.add(project)",
    "db.flush()",
    "scores = {'pain_severity': 8, 'frequency': 8, 'financial_value': 7, 'market_size': 6, 'competition_gap': 7, 'founder_fit': 9, 'speed_to_mvp': 8, 'overall': 7.8}",
    "db.add(models.ResearchFinding(project_id=project.id, problem='Independent pharmacies in Lusaka lose sales to manual stock tracking', " +
      "industry='retail pharmacy', customer_segment='independent pharmacies, Lusaka', scores=json.dumps(scores), overall_score=7.8, " +
      "recommendation='pursue', status='surfaced', first_customer_path='Walk into five pharmacies with a demo', " +
      "evidence=json.dumps([{'source_type': 'web', 'title': 'Pharmacy stockouts in Lusaka', 'ref': 'https://example.com/stockouts'}])))",
    "db.add(models.SocialAccount(platform='youtube', handle='@bandile', external_id='UCsynthetic', access='api_key', status='error', last_error='YOUTUBE_API_KEY not set'))",
    "db.add(models.BrandInsight(week_start=__import__('datetime').date.today() - __import__('datetime').timedelta(days=__import__('datetime').date.today().weekday()), platform='all', " +
      "text='The build-log posts earned the most reactions for their reach. The pricing post was seen least. Try one more build log this week.'))",
    "wharton = db.query(models.Application).filter(models.Application.name == 'Wharton').first()",
    "db.add(models.ApplicationGap(application_id=wharton.id, gap='No evidence of leadership outside school', severity='high', " +
      "evidence='The profile lists projects but no team or community role', suggested_action='Write up the client work as a leadership example', status='open'))",
    "db.add(models.ApplicationGap(application_id=wharton.id, gap='Maths syllabus is half revised', severity='medium', " +
      "evidence='Syllabus progress', suggested_action='Finish P1 revision before the test date', status='open'))",
    "from datetime import datetime, timedelta",
    "wharton.gaps_reviewed_at = datetime.utcnow() - timedelta(days=2)",
    "stale = db.query(models.Project).filter(models.Project.title == 'Newsletter').first()",
    "stale.last_activity_at = datetime.utcnow() - timedelta(days=20)",
    // Phase 6C/6D: a paired phone, a connected calendar with two events today, and a few notifications.
    "import integrations, integrations_telegram",
    "from agents import schedule",
    "integrations_telegram.pair(db, 4455667788, 'bandile')",
    "google = integrations.get_or_create(db, 'google_calendar')",
    "google.status, google.account_label, google.last_sync_at = 'connected', 'primary', datetime.utcnow() - timedelta(minutes=12)",
    "google.secret_json = json.dumps({'access_token': 'synthetic-access', 'refresh_token': 'synthetic-refresh', 'expiry': '2099-01-01T00:00:00'})",
    "today_local = schedule.to_local(datetime.utcnow()).date()",
    "def at(hour, minute=0):",
    "    return schedule.to_utc(datetime(today_local.year, today_local.month, today_local.day, hour, minute, tzinfo=schedule.tz()))",
    "db.add(models.CalendarEvent(provider='google', external_id='evt-a', title='Further Maths P1 past paper', start_at=at(9), end_at=at(10, 30), start_date=today_local, location='Library'))",
    "db.add(models.CalendarEvent(provider='google', external_id='evt-b', title='Clinic demo', start_at=at(23), end_at=at(23, 45), start_date=today_local, created_by_us=True))",
    "db.add(models.CalendarEvent(provider='google', external_id='evt-c', title='Mock exams', start_at=at(0), end_at=at(23, 59), start_date=today_local, all_day=True))",
    "db.add(models.Notification(kind='briefing', body='Good morning. Three things need you today.', status='sent', sent_at=datetime.utcnow() - timedelta(hours=1), dedupe_key='briefing:seed', source='agent:briefing_courier'))",
    "db.add(models.Notification(kind='alert', title='CRITICAL', body='No revenue logged in the last 30 days.', status='suppressed', suppressed_reason='daily_cap', dedupe_key='alert:seed'))",
    "db.add(models.Notification(kind='reminder', title='Reminder', body='Call the clinic', status='queued', send_at=datetime.utcnow() + timedelta(hours=3), source='assistant'))",
    "db.commit()",
  ].join("\n");
  const r = spawnSync(PYTHON, ["-c", code], { cwd: path.join(ROOT, "backend"), env, encoding: "utf8" });
  if (r.status !== 0) console.log("  (draft seed failed: " + String(r.stderr).slice(-300) + ")");
}

// Runs in the page: shell measurements, overflow and dock coverage for the active page.
function measure() {
  const r = (el) => el.getBoundingClientRect();
  const content = document.getElementById("content");
  const header = document.getElementById("header");
  const nav = document.getElementById("nav");
  const navVisible = r(nav).right > 1;
  const res = {
    bodyFont: getComputedStyle(document.body).fontSize,
    headerH: Math.round(r(header).height * 100) / 100,
    railW: navVisible ? Math.round(r(nav).width * 100) / 100 : 0,
    docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    contentOverflow: content.scrollWidth - content.clientWidth,
    covered: [],
  };
  const bar = document.querySelector("#cmd-dock .cmd-dock-bar");
  const dockFixed = getComputedStyle(document.getElementById("cmd-dock")).position === "fixed";
  if (!bar || !dockFixed) return res;          // docked in the home grid: it is content, not an overlay
  const dockTop = r(bar).top;
  const page = document.querySelector(".page.active");
  const sel = "button, a[href], input, select, textarea, [role='button'], [role='checkbox'], [tabindex='0']";
  const els = [...page.querySelectorAll(sel)].filter((el) => {
    if (el.closest("#cmd-dock")) return false;
    const b = r(el);
    return b.width > 0 && b.height > 0 && getComputedStyle(el).visibility !== "hidden";
  });
  res.tested = els.length;
  for (const el of els) {
    el.scrollIntoView({ block: "center", inline: "nearest" });
    const b = r(el);
    const cx = Math.min(Math.max(b.left + b.width / 2, 0), innerWidth - 1);
    const cy = b.top + b.height / 2;
    const hit = cy >= 0 && cy < innerHeight ? document.elementFromPoint(cx, cy) : null;
    const underDock = b.bottom > dockTop + 0.5 || (hit && hit.closest("#cmd-dock"));
    if (underDock) {
      const label = (el.getAttribute("aria-label") || el.textContent || el.placeholder || el.tagName).trim().replace(/\s+/g, " ").slice(0, 40);
      res.covered.push(`${el.tagName.toLowerCase()} "${label}" bottom ${Math.round(b.bottom)} > dock top ${Math.round(dockTop)}`);
    }
  }
  content.scrollTop = 0;
  return res;
}

// Runs in the page: an open sheet must fit the screen, not scroll sideways, and keep every
// action button on screen, tall enough for a thumb and not covered by anything.
function measureSheet(id) {
  const modal = document.getElementById(id);
  const panel = modal.querySelector(".modal-panel");
  const p = panel.getBoundingClientRect();
  const res = {
    open: modal.classList.contains("show"),
    overflow: panel.scrollWidth - panel.clientWidth,
    docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    fits: p.left >= -0.5 && p.top >= -0.5 && p.right <= innerWidth + 0.5 && p.bottom <= innerHeight + 0.5,
    buttons: 0,
    bad: [],
  };
  for (const el of panel.querySelectorAll(".sheet-acts .btn, .acts .btn")) {
    const b = el.getBoundingClientRect();
    if (!b.width || !b.height) continue;
    res.buttons++;
    const label = (el.textContent || "").trim().slice(0, 24);
    if (b.height < 43.5) res.bad.push(`"${label}" is ${Math.round(b.height)}px tall`);
    if (b.left < p.left - 0.5 || b.right > p.right + 0.5) res.bad.push(`"${label}" is wider than the sheet`);
    if (!el.closest(".sheet-acts")) continue;                      // only the sticky bar must be on screen now
    const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
    if (b.bottom > innerHeight + 0.5 || !(hit === el || el.contains(hit))) res.bad.push(`"${label}" cannot be tapped`);
  }
  return res;
}

async function show(page, name) {
  const [base, state] = name.split(":");
  await page.evaluate(async ([base, state]) => {
    if (typeof closeStage === "function" && STAGE.open) closeStage();
    closeSidebar();
    if (base === "agents") closeAgentDetail();
    if (base === "business") {
      BIZ.clientId = null;
      BIZ.tab = state === "clients" || state === "client" ? "clients" : (state || "pipeline");
      BIZ.showPaused = true;
    }
    const el = document.querySelector(`.nav-item[onclick*="nav('${base}'"]`);
    nav(base, el);
  }, [base, state || ""]);
  await page.waitForTimeout(base === "home" ? 1200 : 900);
  if (base === "agents" && state === "detail") {
    await page.evaluate(() => openAgentDetail("market_intel"));
    await page.waitForTimeout(900);
    await page.locator("#ag-projects .row--tap").first().click();
    await page.waitForTimeout(500);
  }
  if (state === "client") {
    await page.locator("#biz-body .row--tap", { hasText: "Wamu" }).first().click();
    await page.waitForTimeout(700);
  }
}

async function main() {
  fs.mkdirSync(OUT, { recursive: true });
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "fos-screens-"));
  const env = { ...process.env, DATABASE_URL: `sqlite:///${path.join(tmp, "screens.db")}`, VAULT_REPO_URL: "https://127.0.0.1/none.git",
    FOUNDER_OS_TZ: Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC" };   // the server's "today" = this machine's
  delete env.FOUNDER_OS_PASSWORD;
  delete env.OPENAI_API_KEY;
  const server = spawn(PYTHON, ["-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", String(PORT)], { cwd: path.join(ROOT, "backend"), env });
  let serverLog = "";
  server.stdout.on("data", (d) => (serverLog += d));
  server.stderr.on("data", (d) => (serverLog += d));

  const { chromium } = require("playwright");
  let browser;
  const shots = [];          // {vp, page, file}
  const table = {};          // vp -> page -> measurements
  try {
    await waitForServer();
    await seed();
    seedDraft(env);
    browser = await chromium.launch(process.env.PW_CHANNEL ? { channel: process.env.PW_CHANNEL } : {});
    for (const vp of VIEWPORTS) {
      console.log(`${vp.name}`);
      const ctx = await browser.newContext({ viewport: { width: vp.width, height: vp.height }, isMobile: !!vp.mobile, hasTouch: !!vp.mobile, deviceScaleFactor: 1 });
      const page = await ctx.newPage();
      const errors = [];
      page.on("pageerror", (e) => errors.push(e.message));
      await page.goto(BASE + "/app/");
      await page.waitForFunction(() => document.querySelectorAll("#cc-items .cc-item").length > 0, null, { timeout: 30000 });
      await page.evaluate(() => document.fonts && document.fonts.ready);
      fs.mkdirSync(path.join(OUT, vp.name), { recursive: true });
      table[vp.name] = {};
      for (const name of PAGES) {
        await show(page, name);
        const file = path.join(OUT, vp.name, `${name.replace(":", "-")}.png`);
        await page.screenshot({ path: file });
        shots.push({ vp: vp.name, page: name, file });
        const m = await page.evaluate(measure);
        table[vp.name][name] = m;
        check(m.docOverflow <= 0 && m.contentOverflow <= 0, `${vp.name} ${name}: horizontal overflow (document ${m.docOverflow}px, content ${m.contentOverflow}px)`);
        if (vp.name === VIEWPORTS[0].name || vp.mobile) console.log(`  ${name}: ${m.tested ?? "home grid (bar is not an overlay)"} controls checked against the talk bar`);
        check(m.covered.length === 0, `${vp.name} ${name}: covered by the talk bar: ${m.covered.join("; ")}`);
      }
      // consistency across pages at this viewport
      for (const key of ["bodyFont", "headerH", "railW"]) {
        const vals = new Set(PAGES.map((n) => String(table[vp.name][n][key])));
        check(vals.size === 1, `${vp.name}: ${key} differs between pages: ${[...vals].join(", ")}`);
      }
      // The pipeline: Today's buttons, then each sheet.
      await show(page, "business");
      const today = await page.evaluate(() => ({
        heights: [...document.querySelectorAll("#pl-today .acts .btn")].map((b) => Math.round(b.getBoundingClientRect().height)),
        sections: [...document.querySelectorAll("#pl-today .section-label")].map((e) => e.textContent.trim()),
      }));
      check(today.heights.length > 0 && today.heights.every((h) => h >= 44), `${vp.name}: Today's ${today.heights.length} buttons are at least 44px tall`);
      check(today.sections.some((s) => /^Ready to contact/i.test(s)), `${vp.name}: Today shows Ready to contact (${today.sections.join(", ")})`);
      const sheets = [
        ["lead-panel", "lead-sheet", () => openLead(Object.values(BIZ.today).find((t) => t.kind === "lead").id)],
        ["lead-stage", "lead-sheet", () => openStagePicker(LEADSHEET.id)],
        ["lead-import", "lead-import-modal", () => { closeLead(); return openLeadImport(); }],
      ];
      for (const [label, id, open] of sheets) {
        await page.evaluate(open);
        await page.waitForTimeout(800);
        const file = path.join(OUT, vp.name, `${label}.png`);
        await page.screenshot({ path: file });
        shots.push({ vp: vp.name, page: label, file });
        const m = await page.evaluate(measureSheet, id);
        check(m.open && m.fits, `${vp.name} ${label}: the sheet is open and fits the screen`);
        check(m.overflow <= 0 && m.docOverflow <= 0, `${vp.name} ${label}: horizontal overflow (sheet ${m.overflow}px, document ${m.docOverflow}px)`);
        check(m.buttons > 0 && m.bad.length === 0, `${vp.name} ${label}: ${m.bad.join("; ") || "no action buttons"}`);
        if (vp.mobile) console.log(`  ${label}: ${m.buttons} buttons checked`);
      }
      await page.evaluate(() => { closeLead(); closeLeadImport(); });
      const t0 = table[vp.name].home;
      console.log(`  body ${t0.bodyFont} · header ${t0.headerH}px · rail ${t0.railW}px`);
      // extra states: a stage view, and the open menu
      await show(page, "home");
      await page.evaluate(() => handleUiDirective({ view: "syllabus", params: {} }));
      await page.waitForTimeout(1200);
      let file = path.join(OUT, vp.name, "stage.png");
      await page.screenshot({ path: file });
      shots.push({ vp: vp.name, page: "stage", file });
      await page.evaluate(() => closeStage());
      await show(page, "syllabus");
      await page.evaluate(() => toggleSidebar());
      await page.waitForTimeout(500);
      file = path.join(OUT, vp.name, "menu.png");
      await page.screenshot({ path: file });
      shots.push({ vp: vp.name, page: "menu", file });
      const menuOk = await page.evaluate(() => document.body.classList.contains("nav-open"));
      await page.evaluate(() => { const b = document.querySelector(".nav-item[onclick*=\"nav('health'\"]"); b.click(); });
      await page.waitForTimeout(400);
      const closed = await page.evaluate(() => !document.body.classList.contains("nav-open") && document.getElementById("p-health").classList.contains("active"));
      check(menuOk && closed, `${vp.name}: the menu opens and closes after navigating`);
      check(errors.length === 0, `${vp.name}: page errors: ${errors.join(" | ")}`);
      await ctx.close();
    }

    // ── contact sheet: one row per page, one column per viewport ──
    const rows = [...PAGES, ...EXTRAS];
    const cell = (s) => `<figure><img src="data:image/png;base64,${fs.readFileSync(s.file).toString("base64")}"><figcaption>${s.page} · ${s.vp}</figcaption></figure>`;
    const html = `<!doctype html><meta charset="utf-8"><style>
      body{margin:0;padding:24px;background:#05070a;color:#cfe;font:14px system-ui}
      h1{font-size:20px;margin:0 0 16px}
      .grid{display:grid;grid-template-columns:repeat(3,360px) 140px;gap:16px;align-items:start}
      figure{margin:0}img{width:100%;display:block;border:1px solid #234;border-radius:6px}
      figcaption{margin-top:4px;color:#8ab}
    </style><h1>Founder OS — every page at 1280×720, 1536×864, 1920×1080 and 390×844</h1><div class="grid">${
      rows.map((p) => VIEWPORTS.map((vp) => { const s = shots.find((x) => x.vp === vp.name && x.page === p); return s ? cell(s) : "<div></div>"; }).join("")).join("")
    }</div>`;
    const sheetCtx = await browser.newContext({ viewport: { width: 1700, height: 1000 } });
    const sheet = await sheetCtx.newPage();
    await sheet.setContent(html, { waitUntil: "load" });
    const sheetPath = process.env.SHEET || path.join(OUT, "contact-sheet.jpg");
    await sheet.screenshot({ path: sheetPath, fullPage: true, type: "jpeg", quality: 82 });
    fs.writeFileSync(path.join(OUT, "measurements.json"), JSON.stringify(table, null, 2));
    console.log(`contact sheet: ${path.relative(ROOT, sheetPath)}`);
  } catch (e) {
    failures++;
    console.log("✗ run aborted: " + e.message);
    console.log(serverLog.slice(-2000));
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  console.log(failures ? `\n${failures} check(s) failed` : "\nall layout checks passed");
  process.exit(failures ? 1 : 0);
}

main();
