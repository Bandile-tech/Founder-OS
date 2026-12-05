# CLAUDE.md

Guidance for Claude Code (claude.ai/code) when working in this repository. It describes the
system as it is after the intelligence-layer rebuild, Phases 5 and 6, and Phase 7 (merged to
`main` and live: model routing, the personal finance ledger, the live vault, Web Push).
`docs/FOUNDER_OS_2_SPEC.md` is the product vision with what is built and what is missing;
`docs/REBUILD_SPEC.md` is the spec that produced the rebuild; `docs/phases/` holds the Phase 5
and 6 specs, the build order and `PROGRESS.md` (what was built and every decision, Phase 7 included);
`docs/REBUILD_HANDOFF.md` has every endpoint shape; `docs/CONVENTIONS.md` has the patterns new
code follows; `ROADMAP.md` has the phases.

## Product principles (these govern every decision)

1. **Founder OS must never need maintaining.** Information gets in through conversation or a
   single tap, never through forms or sliders.
2. **Conversation is the primary input.** Screens are for viewing and one-tap corrections.
3. **Not every sentence is a task.** Distinguish commitments from ideas and discussion.
4. **Act, then show what changed, with undo.** Ask first only before deleting anything.
5. **Keep running costs low.** One model gateway, a history budget, one briefing summary per
   day, embed only new or changed text, log every call.

## Running the project

```
cd backend
pip install -r requirements.txt      # Python 3.12 (the pins do not build on 3.13)
uvicorn main:app --reload
```
Visit `http://127.0.0.1:8000/app/` — the backend serves `frontend/` at `/app/` and the API on
the same origin; `/` redirects (307) to `/app/`. The frontend must load from `/app/`: its
relative `assets/…` URLs would otherwise hit `/assets/…`, which the auth middleware blocks.
Production is the same single host: Render serves the app at `/app/` and the API beside it
(there is no Netlify site). Frontend-only use (`open frontend/index.html`) still works for
viewing local state but every feature that matters needs the backend.

Environment (`backend/.env` locally, Render env vars in production):

| Var | Default | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | unset | OpenAI's key. Each provider works with only its own key. With no key at all everything non-AI works and AI endpoints return 503. Embeddings, voice and transcription need this one |
| `ANTHROPIC_API_KEY` | unset | Claude's key. Needed for a route that points at Claude, and for fallback from OpenAI |
| `FALLBACK_MAP` | the seeded pairs | Which model stands in for which on the other provider (`a=b,c=d` or JSON). Seeded: `gpt-5.4-mini` and `claude-haiku-5-5`, `gpt-5.4` and `claude-sonnet-5-5` |
| `MONTHLY_LLM_CAP_USD` | unset | Monthly spend cap. Past 80 percent the dearer routes run on the cheapest configured model and the briefing shows one alert |
| `LLM_TIMEOUT_SECONDS` | `90` | How long a provider call may take before it counts as failed (and is retried on the other provider) |
| `FOUNDER_OS_PASSWORD` | unset | **Set in production.** Gates every route except /health, /ping, /auth/* |
| `FOUNDER_OS_ORIGINS` | local dev origins | Comma-separated CORS allow-list. Not needed in production: app and API share one origin |
| `ASSISTANT_MODEL` | `gpt-5.4-mini` | SEED ONLY: the model the text routes start with on a new database. After m026 has run, `model_routes` decides; change a route in Settings or by saying it |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Seed for the embedding route (vault / notes / memory retrieval) |
| `ZMW_PER_USD` | `27` | Kwacha → dollar for the revenue scoreboard |
| `DEFAULT_CURRENCY` | `ZMW` | The currency of a client when none is given (`ZMW` or `USD`); also what m016 gives clients that predate the column |
| `DEFAULT_COUNTRY_CODE` | `260` | Country code put on a local phone number (leading `0`, or no code at all) when a WhatsApp link is built |
| `REALTIME_MODEL` | `gpt-realtime-2.1-mini` | Seed for the real-time voice route (voice stays on OpenAI) |
| `ASSISTANT_HISTORY_TURNS` / `ASSISTANT_SUMMARY_BATCH` | `20` / `10` | History budget |
| `INTENT_CONFIDENCE_MIN` | `0.7` | Below this an extracted item becomes a suggestion |
| `RESEARCH_MODEL` | the assistant model | Seed for the market-intelligence route |
| `JOBS_TOKEN` | unset | Secret for `POST /jobs/tick` (the scheduler). Unset, or shorter than 16 characters: the endpoint answers 503. Use 32+ random characters |
| `FOUNDER_OS_TZ` | `Africa/Lusaka` | The user's zone: "today" everywhere (briefing, tasks, habits, payments), agent schedules and notification times. Never the server's clock |
| `JOBS_TICK_BUDGET` | `80` | Seconds a tick may spend starting agents; the rest run on the next tick |
| `JOBS_IN_PROCESS` | `1` | `0` turns off the in-process 15-minute tick (the external tick still works) |
| `YOUTUBE_API_KEY` | unset | YouTube Data API v3 key for the Brand tab. Unset: the YouTube account shows an error and nothing is estimated |
| `FOUNDER_OS_API_URL` | unset | The backend's public base URL (no trailing slash). Needed for the Telegram webhook and the Google sign-in redirect |
| `TELEGRAM_BOT_TOKEN` | unset | The bot's token from @BotFather. Unset: notifications are recorded as not sent |
| `TELEGRAM_BOT_USERNAME` | unset | The bot's username, for the pairing link in Settings |
| `TELEGRAM_WEBHOOK_SECRET` | unset | Random string Telegram must send back with each update. 32+ characters; under 16 the webhook refuses every update |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | unset | The Google OAuth client for the calendar. Unset: the calendar shows "not connected" |
| `GOOGLE_CALENDAR_ID` | `primary` | Which calendar to read and write |
| `EMAIL_ADDRESS` / `EMAIL_APP_PASSWORD` | unset | The Gmail address and its App Password. Unset: email shows "not connected" and outreach email cannot send |
| `EMAIL_IMAP_HOST` / `EMAIL_SMTP_HOST` / `EMAIL_SMTP_PORT` | `imap.gmail.com` / `smtp.gmail.com` / `465` | Mail servers |
| `EMAIL_FROM_NAME` | `Bandile Masocha` | The name on sent mail |
| `GITHUB_WEBHOOK_SECRET` | unset | Secret of the vault repository's push webhook. 32+ random characters; under 16 the webhook refuses every push |
| `VAULT_REPO` / `VAULT_WRITE_TOKEN` | unset | The vault repository (`owner/name`) and a fine-grained token with Contents read and write on it only. Both needed for the daily export to `Founder OS/`; unset means the export is skipped |
| `VAULT_BRANCH` | `main` | The vault branch that is pulled, watched and written |
| `LEAD_QUIET_DAYS` / `LEAD_RETRY_DAYS` | `5` / `30` | A followed-up lead with no reply moves to Later after the first; Later sets a date to try again the second number of days out |
| `VAULT_MIN_SCORE` | `0.35` | The weakest meaning match a vault search still counts. Below it the assistant is told nothing relevant was found |
| `VAPID_PUBLIC_KEY` / `VAPID_PRIVATE_KEY` | unset | Web Push keys (`python tools/vapid_keys.py`). Unset: no device can subscribe and nothing is pushed |
| `VAPID_SUBJECT` | `FOUNDER_OS_API_URL`, else a noreply address | The contact a push service may use (`mailto:` or `https:`) |
| `QUIET_HOURS` | unset | e.g. `22:00-05:30`. When set it replaces the quiet window in Settings and nothing at all is sent inside it |
| `EMAIL_AUTHSERV_ID` | `mx.google.com` for Gmail, else unset | The name the mail server signs `Authentication-Results` with. Only a message that header vouches for can move a lead; unset on a non-Gmail host means every reply becomes a suggestion |

Tests (OpenAI is always mocked; the suite must pass with no key set):
```
cd backend
python -m pytest -q
```
`TestClient(app)` without a context manager never fires startup, so migrations are exercised
by `test_startup_handler_runs_with_no_key`, which calls `main.startup()` directly. After any
migration change, also run `python -c "import asyncio, main; asyncio.run(main.startup())"`.

The same suite runs on Postgres with `TEST_DATABASE_URL=postgresql://…` (throwaway database;
every test drops and recreates the schema). `.github/workflows/tests.yml` runs the suite and
the startup chain (new database, second run, upgrade of a database built by `main`) on SQLite
and on PostgreSQL 16 for every pull request and every push to `main` or a `phase-*` branch. Browser smoke tests (login, brief item complete +
undo, syllabus tap-to-advance): `node tests/e2e/smoke.js` from the repo root. Layout checks
and a contact sheet of every page at four sizes: `node tests/e2e/screens.js` (writes
`tests/e2e/out/contact-sheet.jpg`; both accept `PW_CHANNEL=msedge` to use an installed
browser). Deployment steps and rollback: `docs/DEPLOY.md`.

## Architecture

### Frontend
One self-contained file, `frontend/index.html` (inline CSS and vanilla JS, no build step), plus
`frontend/assets/` (`orb.png`, `scene.png`), `frontend/icons/` (app icon, favicon,
apple-touch-icon; `icon.svg` is the source) and `frontend/manifest.json` (standalone web app).
Pages: Command Centre (home, built on `GET /briefing/today`), Timetable, Health, Syllabus,
Conversations (the server-side thread from `GET /conversation/history`, grouped by local day,
newest day first, searchable), Agents (scheduler strip, registry, one agent's run log with
Undo), Business (tabs: Pipeline, Clients, Portfolio, Brand), War Room, Annual Targets,
Applications, Budget (bucket balances, the month's money in and out, spending by category,
transactions), Design Guide, Settings (Integrations, Notifications and Models cards first). The home
screen's six tiles open Business, Academics, Projects, Content, Applications and Agents.
(Dashboard and Academic Roadmap were removed from the frontend; their backend tables and
endpoints remain.)

**Design system.** All tokens live in one `:root` block: a fluid `clamp()` type scale
(`--fs-2xs` … `--fs-display`; body is `--fs-base`), a 4px spacing scale (`--sp-1` … `--sp-10`),
radii, control and row heights, and the shell geometry (`--header-h`, `--rail-w`,
`--page-pad`, `--content-max`, `--dock-h`, `--dock-clear`). Pages are built only from the shared
components in the command centre's glass style — `.page-head`, `.card`/`.card-head`, `.row`
(list row), `.check`, `.field`, `.input`/`.select`/`.textarea`, `.btn`, `.toggle`, `.seg`,
`.badge`, `.bar`/`.meter`, `.kpi`, `.chip`, `.table`, `.modal`, `.toast`. The Design Guide page
renders the live tokens and every component; add a component there before using it on a page.
No inline styles except values set at runtime (bar widths).

**Shell.** The same header height, icon rail width, page padding and content max-width on every
page; nothing is scaled with a transform. `#content` is the one scroll container. The rail is
collapsed by default; the menu button (the hamburger on phones) opens it over the content with
a scrim, and it closes after navigating, on Esc or on a scrim tap. Every page pads its bottom by
`--dock-clear`, so nothing sits under the talk bar. Below 768px the rail is a drawer and every
page is one column.

**Home.** A CSS grid after `docs/design/command-centre.png`: greeting and the Brief/Progress
cards on the left, the orb on the right, the talk bar centred, six tiles in a row. The scene is
anchored top-right and sized to the height under the header (`--scene-h`); the orb overlay is
placed at the scene's own coordinates, so it lands on the scene's orb at any size, and the rows
are spaced in the same unit, which keeps the mock-up's proportions at 1280×720 and 1920×1080
without scrolling. A blurred cover copy of the scene fills the page. Below 1024px (or in
portrait windows) the home stacks.

The global command dock is the talk bar (a glowing pill): mic on the left starts live voice
(WebRTC), typed input in the middle, send on the right, and a suggestions chip above it.
`placeDock()` puts it in the home grid (`#home-dock`) on the desktop home and fixes it to the
bottom of the viewport everywhere else. Every backend call goes through a `fetch` wrapper that
attaches the session token; a 401 opens the login gate. The API base is the page's own origin.
The orb is the assistant's presence (states idle / listening / thinking / speaking / acting
as CSS overlays on the orb image). `show_view` directives (`{"type":"ui"}` SSE events, or
`ui_directive` from the voice tool bridge) open a full-screen stage with a whitelisted view
(syllabus, brief, deadlines, note, changes, progress, history) laid out as KPI cards, list, next best
actions; an `open_screen` directive (`{screen, tab, filter, record}`) opens a real page instead; the panel always ends above the dock. Live voice with no view open is the centred
full-screen orb with the transcript beneath it; a view opened during voice sits beside it.
The frontend sends the assistant only the typed text: no client-side state rides along (the
server ignores a `context` field from older clients). All user text is escaped with `escHtml`
before it reaches `innerHTML`; `mdHtml` escapes raw HTML
before markdown runs.

### Backend (FastAPI, `backend/`)

| File | Role |
|---|---|
| `main.py` | App, startup (migrations → schema check → seeds), legacy endpoints, `apply_parse_updates` |
| `llm.py` | The model gateway: `complete(task, …)` and `stream(task, …)` look up the task's route, retry once on the other provider, apply the monthly cap, log usage with provider and task. No model id, price or key in it |
| `llm_adapters/` | The only code that imports a provider SDK: `openai_adapter` (chat, embeddings, audio, the real-time secret) and `anthropic_adapter` (Claude: message and tool conversion, `cache_control`, thinking from the route's params) |
| `model_routes.py` | `set_route` (the tool, Settings and undo all go through it), `GET /models/routes`, `PATCH /models/routes/{task}` |
| `openai_client.py` | Prompts: parser schema, orchestrator loop (`get_orchestrator_response`). Provider-neutral despite the name |
| `orchestrator.py` | `POST /orchestrator` SSE bridge: history budget, memory, persistence of tool calls |
| `orchestrator_tools.py` | The tool registry (69 tools, incl. `show_view` and `open_screen` UI directives; newer ones are added with `_register`), `run_tool` (never raises) and `for_model` (plain-language tool output) |
| `conversation.py` | One default thread, verbatim window + rolling summary, replay of tool results, `GET /conversation/history` |
| `assistant_state.py` | Everything the assistant knows about Bandile's state, from the current sources only (see below) |
| `memory_service.py` | Long-term memory (`remember` tool, recall) |
| `change_log.py` | Every write recorded with before/after snapshots; undo; batches live on `db.info`. Changes written inside `irreversible(db)` (a sent email or WhatsApp message) are logged but never undone. Undo gives back only the columns a change set, and only where its value is still there, so undoing an old batch never overwrites later edits |
| `actions.py` | Pending deletes needing confirmation; suggestions accepted with one tap |
| `notes.py` | Notes (book / bible / journal / inbox / general), search, endpoints |
| `retrieval.py` | Shared `embeddings` table, cosine in Python, keyword fallback |
| `syllabus.py` | `syllabus_points` four-state tracker, CSV import, exam dates, weakest topics |
| `briefing.py` | `GET /briefing/today`: deterministic ranked items, progress, alerts, cached summary |
| `auth.py` | Password login, HMAC session tokens, route protection, CORS origins |
| `voice_realtime.py` | Client secret for WebRTC voice, the voice tool set (`VOICE_TOOLS`, 28 tools plus `delegate`), server-side tool bridge, transcript save, voice metering and the daily limit (`/voice/settings`) |
| `screens.py` | The screen registry: every page, tab, record type and filter the assistant may open (`GET /screens`), the `open_screen` tool, and `validate_ui_state` (what the browser says is on screen, checked against the registry and the database) |
| `usage.py` | `GET /usage/summary` from `llm_usage` |
| `vault_sync.py` | Obsidian vault clone/index (full, or only the files a push changed); semantic search when embedded; which files each sync found added, changed or removed (`vault_changes`, read by `vault_recent`) |
| `vault_webhook.py` / `vault_export.py` | `POST /vault/webhook` (GitHub push, HMAC-checked); the daily export of the assistant's notes into the vault folder `Founder OS/` |
| `finance.py` | The personal ledger: buckets, transactions in whole ngwee, allocation rules, `log_transactions` / `set_allocation_rules` / `get_finance`, `/finance/*` |
| `push.py` | Web Push: device subscriptions, VAPID, `send` (called only by `notify.dispatch`) |
| `user_clock.py` | The user's clock: `today()` and `now()` in `FOUNDER_OS_TZ`. No app code calls `date.today()` or `datetime.now()` |
| `models.py` / `schemas.py` / `database.py` | ORM, Pydantic, engine (SQLite locally, Postgres on Supabase) |
| `migrations/` | Hand-written, re-runnable, wired into startup (`m010`–`m013` are the rebuild, `m014`–`m022` Phases 5 and 6, `m023` the review round, `m025` milestone triggers on payments and recurring revenue, `m026` model routes and prices, `m027` the ledger, `m028` vault exports, `m029` Web Push, `m030` vault changes, `m031` voice sessions, the daily voice limit and audio prices, `m032` the lead pipeline's stage and card columns, `m033` Today snoozes and the import's thread keys). A data backfill that must run once uses `_helpers.claim_once` (`migration_marks`) |
| `market_intel/` | Research agent: roles, weighted scoring (`scoring.py`), standing objectives (`objectives.py`) |
| `business_common.py` | Shared helpers: fuzzy matching, money, `parse_day`, `parse_when` |
| `pipeline.py` | The sales pipeline on top of leads: the twelve stages (`set_stage`), the Sent tap (`record_contact`), replies, the quiet-lead rule, the Today list (`GET /leads/today`), snoozes, referral asks |
| `lead_import.py` | The lead import: CSV files and `lead.json` files in one run, a preview that writes nothing, hand-edit protection, one batch with one Undo (`/leads/import/*`) |
| `leads.py` / `outreach.py` / `outreach_channels.py` | Leads, qualification, drafted messages, the approval gate, the channels (WhatsApp link, email, manual) |
| `crm.py` | Clients, contacts, deals, payments, recurring revenue, communications, client health |
| `portfolio.py` | Projects: recommendations, blockers, updates, the weekly review |
| `brand/` | Personal-brand analytics: adapters (YouTube API, LinkedIn export), sync, performance, ideas, calendar |
| `applications.py` | Applications, requirements import, gap review |
| `agents/` | The registry, schedule, runner (tick, permission audit, cost attribution), the API, and one module per agent |
| `integrations.py` | The `integrations` table, `redact()`, `GET /integrations` |
| `integrations_telegram.py` / `integrations_google.py` / `integrations_email.py` | Telegram pairing and webhook registration; Google Calendar OAuth, sync and events; IMAP fetch and SMTP send |
| `notify.py` | The notification queue, dispatch (quiet hours, `QUIET_HOURS`, daily cap, retries), the channel choice (Web Push first, Telegram when paired), the briefing as a push and as text |
| `telegram_inbound.py` | The Telegram webhook: pairing, commands, and a full assistant turn per message |

### How a message flows
`POST /orchestrator` → `orchestrator.orchestrator_stream` builds history (last N turns verbatim +
summary) and recalls memories → `get_orchestrator_response` streams the model, executes tool
calls through `run_tool` inside one change-log batch → every message of the turn (user,
assistant tool calls, tool results, final) is saved to the default thread → the final SSE
event carries `changes`, which the UI shows with Undo.

A message sent to the Telegram bot takes the same path without a stream:
`telegram_inbound` → `orchestrator.run_turn` (the same `_turn_events` the SSE stream uses) →
the reply is queued as a notification and dispatched.

`route_brain_dump` → parser (`get_parse_response`, told the active non-negotiables) →
`apply_parse_updates` (atomic, one commit, everything logged). Commitments become tasks, ideas go to the Inbox note, discussion
writes nothing, low-confidence items become suggestions.

### What the assistant reads (current sources only)
`assistant_state.py` is the single place the assistant's view of the world comes from:
academics from `syllabus_points`, the daily routine from `non_negotiables` (a day's ticks live
in `habits`, keyed by the non-negotiable; only `assistant_state` reads them, always through the
active list), targets from `annual_targets`, revenue from `revenue` in Kwacha with USD converted
at `ZMW_PER_USD`. The legacy tables (`subjects`/`topics`/`subtopics` mastery, `roadmap_tasks`,
`kpi_snapshots`, the $10K scoreboard, trading) are never read by a tool, the context or the
briefing; `tests/test_assistant_current_data.py` fails if one is. Every tool result passes through
`orchestrator_tools.for_model` before the model sees it (typed and voice): labels instead of keys,
words instead of booleans and status codes, no nulls.

### Data
SQLite at `backend/founder_os.db` locally; Postgres on Supabase in production with RLS enabled
on every table. Never rely on `create_all` for a new column: add a migration following
`migrations/m010_assistant_core.py` and the helpers in `migrations/_helpers.py`, and enable RLS
on new tables. No destructive migrations.

## Critical components — treat with care
- `apply_parse_updates` (atomicity, change logging, intent handling) and the parser schema in
  `openai_client.get_parse_response`.
- `change_log` snapshot/undo and the batch-on-session mechanism (SSE generator steps run on
  separate threads, so context variables do not survive between them).
- The orchestrator prompt in `context/core/orchestrator_prompt.md` and the tool schemas: keep
  them byte-stable where possible so prompt caching applies; dynamic context goes in the second
  system message.
- `briefing.build_briefing` ranking and `syllabus.weakest_topics` scoring — the home screen and
  the assistant's study advice depend on them.
- `auth.AuthMiddleware` exemptions. Four routes take no session and check something else:
  `/jobs/tick` (the `X-Jobs-Token` header), `/integrations/telegram/webhook` (Telegram's secret
  header), `/integrations/google/callback` (the signed, single-use OAuth state) and
  `/vault/webhook` (GitHub's `X-Hub-Signature-256` under `GITHUB_WEBHOOK_SECRET`).
- The money path in `finance.py`: whole minor units, `Decimal` at the edge, no stored balance,
  the remainder rule in `split`, and the one-record rule (`on_payment_paid`, called by
  `crm.mark_paid`; `on_revenue_logged`). The model never does money arithmetic.
- `llm._plan` (route, cap, fallback) and the adapters' message conversion. Model ids and
  prices live in `model_routes` / `model_prices` (seeded by m026), never in code;
  `tests/test_openai_request_params.py` fails if an SDK is imported outside `llm_adapters`.
- `voice_realtime.spoken_refusal`: a spoken yes cannot approve what its own turn proposed.
- `agents/runner.py` (the permission audit that undoes a batch touching a table outside an
  agent's `tables_write`) and `notify.dispatch` (nothing sends except through it).
- `integrations.redact` — every stored error and log line from an integration goes through it;
  `secret_json` is never serialised.
- The outreach approval gate (`outreach.execute_send`, `actions._NEEDS_LATER_MESSAGE`): a
  message leaves only after a tap or a later message from Bandile.

## Key domain concepts
- **Syllabus states**: `not_started` (red) → `learned` (yellow) → `revised` (blue) →
  `bulletproof` (green). One tap or `update_syllabus` advances; `last_revised` is automatic.
- **Exam dates** per `(subject_code, paper)` in `exam_dates`, falling back to `subjects.exam_date`.
- **Currency**: revenue rows carry `USD` or `ZMW`; conversions use `ZMW_PER_USD`.
- **Non-negotiables**: the active rows of `non_negotiables` (seeded with `scripture_prayer`,
  `ironing`, `python_session`, `sprint_training`, `academics`). The parser is given the active
  keys and labels; a tick creates the day's `habits` row when it is missing.
- **Business progress** on the home screen is the revenue annual target's progress (a numeric
  target named "revenue" or measured in ZMW/USD), or empty when there is none.
- **KPI keys** (`maths_syllabus` …) and `roadmap_tasks` are legacy: the parser no longer emits
  them and the assistant never reads them.
- **Agents**: plain modules in `backend/agents/`, registered at import, run one after another
  on a tick (in-process every 15 minutes, or `POST /jobs/tick`). Each declares its schedule, the
  tools and tables it may touch, whether it may notify, and a cap on model calls. Couriers run
  last. Times are read in `FOUNDER_OS_TZ`; stored times are naive UTC.
- **Notifications**: a row in `notifications` first (`notify.queue`), then `notify.dispatch`
  decides: suppressed when Telegram is not paired, held through quiet hours, suppressed past
  the daily cap, else sent. Replies, test messages and reminders are not held.
- **Integrations**: one row per provider (`google_calendar`, `email`, `telegram`, `youtube`).
  Calendar events and email snippets are caches and are not change-logged; an event Founder OS
  creates is, and undoing it deletes it on Google. Only mail from a known lead or contact is
  ever stored.
- **Dates the assistant may state**: application deadlines only from Bandile or text he pasted;
  content numbers only from what a platform reported.
- **Trading** tables and `/trading/*` endpoints still exist but nothing in the UI or the
  assistant reads them.
- **Model routes**: every model call names a task (`llm.TASKS`), and `model_routes` says which
  provider and model serve it. "Use Claude for chat" takes the counterpart of the current
  model. Claude routes start with thinking off (the route's `params`). Embeddings, voice and
  transcription are OpenAI only.
- **Ledger**: Bandile's own money, apart from the CRM. Buckets hold it; income is split by the
  allocation rules for its type (else the default rules, else it waits in Unallocated);
  spending comes out of the bucket he names or the default one. A client payment that becomes
  paid is one ledger entry, linked by `payment_id`. A split income is several rows sharing
  `entry_id`.
- **Screens the assistant opens**: `open_screen` names a screen, a tab, a filter and a record
  from `screens.py`; the result carries a directive of names and ids only, never markup. The
  browser plays directives in order with a short dwell, scrolls to the record's row
  (`data-rec="type:id"`) and marks it `.is-focus`. Report views (brief, deadlines, note,
  changes, progress) still open on the stage. An ambiguous name opens nothing and asks which.
- **Live changes**: the orchestrator stream sends a `change` event after each tool result
  that wrote something. The page shows Undo at once, re-reads quietly and animates the new
  row; undoing a create removes the row in place.
- **What is on screen**: the browser sends `ui_state` (`{page, tab, record:{type,id}}`) with
  each typed turn and each voice tool call. `screens.validate_ui_state` keeps only what the
  registry and the database confirm; the model gets one `[On screen] …` line at the end of
  the user turn (never stored, so the cached prefix is untouched). It resolves "this one";
  it never authorises anything.
- **Voice**: live voice carries 28 tools plus `delegate`, which runs one ordinary typed turn
  (`orchestrator.run_turn`) that cannot call `confirm_action`; what it proposes waits for a
  later spoken yes. On the home screen the orb is full-screen; on any other page it docks in
  a corner (`.companion`) and the page stays usable. Every session is a `voice_sessions`
  row; past the daily limit (`voice_settings`, set in Settings) the mint endpoint answers
  429 and the talk bar offers typing. A session nobody ended closes itself after 90 seconds
  of silence from the browser.
- **Proactive delivery**: GitHub Actions calls `POST /jobs/tick` about every five minutes
  from 05:00 to 23:00 Lusaka time (ADR-0005); the briefing and the midday and evening
  checks keep their own times. Web Push is the first channel; Telegram is paused (built, not extended). The briefing
  shows when the schedule last ran and raises an alert past 26 hours.
- **Pipeline stages**: a lead's `stage` is New, Qualified, Contacted, Followed up, In
  conversation, Demo, Offer sent, Deposit paid, Live, Retainer, Later or Lost. The old
  `status` stays underneath and the two move together (`pipeline.set_stage`, and a listener
  on `Lead.status`). Deposit paid, Live and Retainer are never set by hand: they follow the
  client's payments and recurring revenue (`pipeline.refresh_for_client`, which never fails
  a payment). Later carries a date to try again; Lost carries a reason.
- **Today**: the first card on Business › Pipeline, from `GET /leads/today`: replies
  waiting, follow-ups due, demos to build, payments to chase, referrals to ask for, ready
  to contact. Each item has one-tap actions (Sent, Replied, Stage, Snooze two days), all
  undoable. Sent records that Bandile sent the message himself and sets the follow-up two
  days out; nothing is sent by Founder OS. The WhatsApp button only opens the chat with
  the prepared text typed in. The briefing carries one "Pipeline today" line, not one
  item per lead.
- **Follow-ups at volume** live on the lead (`next_follow_up_at`), not as tasks. A reply
  moves the lead to In conversation and cancels them; a followed-up lead that stays quiet
  for `LEAD_QUIET_DAYS` moves to Later with the reason "No reply" (the follow-up sentinel,
  shown in its run log with Undo). A follow-up Bandile asks for himself is still a task.
- **Lead import**: an imported first message becomes a draft only for a lead nobody has
  contacted; for a contacted lead it is thread history. An imported message from them
  triggers nothing. A field Bandile changed by hand is never overwritten by a later import
  (`import_snapshot_json` holds what the import last wrote). The demo site address is given
  in the dialog and remembered in `lead_imports`, never in code.
- **Live vault**: a push to the vault repository re-reads only the changed files; once a day
  the assistant's notes are written to the vault folder `Founder OS/`, which is never indexed.
  A vault search (`query_cold_archive`) drops meaning matches under `VAULT_MIN_SCORE`, says
  nothing relevant was found when none is left, and otherwise hands the model the best
  match's whole text. Every sync records the files whose text changed; `vault_recent` lists
  them for the last N days.
