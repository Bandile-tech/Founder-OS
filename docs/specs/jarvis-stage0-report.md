# Jarvis build — Stage 0 report

Written 4 Dec 2026 against `main` at `d2d3d34`. No code changed, no branch created.
Paths are from the repo root; `index.html` means `frontend/index.html`.

## Bandile's notes (4 Dec 2026)

1. **Voice tools:** approved, cut to the recommended set. Until Stage 3, `delegate` runs one ordinary typed turn through `orchestrator.run_turn`. A delegated turn must not be able to call `confirm_action`, so the spoken-yes rule stays the only way voice confirms anything.
2. **Tick:** approved, every five minutes 05:00–23:00 Lusaka. Write the ADR that reverses ADR-0001.
3. **Supabase:** write out the four steps for me to do myself. First verify on Supabase's own docs that `pg_cron` and `pg_net` are on the free plan; if not, use the five-minute GitHub schedule and tell me.
4. **Wake word:** space bar only, no sherpa-onnx spike.

---

**Decisions I need from you before Goal 2** (details in the numbered items; answered in the notes above):

1. **Voice tools before missions exist (item 1).** Cutting voice from 67 tools to about 25 removes abilities until `delegate` is wired in Stage 3. I recommend `delegate` runs one ordinary typed turn (`orchestrator.run_turn`) in the meantime, instead of answering "not built" as the brief says.
2. **The tick keeps Render awake (item 7).** A five-minute tick all day uses 744 of the 750 free hours in a 31-day month. I recommend ticking only 05:00–23:00 Lusaka (about 558 hours). ADR-0001 rejected a 15-minute tick for this reason, so this reverses that decision.
3. **Supabase (item 7).** The recommended tick needs four steps in the Supabase dashboard, which is on the "Ask me first" list.
4. **Wake word (item 9).** No engine is both ready-made and small. I recommend shipping the space bar and treating the wake word as a measured spike.

## 1. Voice at runtime

- **Instructions:** the whole orchestrator prompt plus `VOICE_ADDENDUM` (`backend/voice_realtime.py:170-172`, addendum `:51-60`).
- **Tools:** every tool in the registry, reshaped (`voice_realtime.py:156-167`, sent at `:181`). The bridge runs any tool name it is given (`:278`).
- **Size, measured today:** 67 tools, 46,506 characters of JSON, about 11,600 tokens. Instructions are 20,209 characters, about 5,050 tokens. So about 16,700 tokens ride in every response. This is characters ÷ 4; `tiktoken` is not installed, so treat it as ±15 percent. Largest schemas: `log_transactions` (~520), `update_project` (~400), `set_allocation_rules` (~380), `show_view` (~370).
- **Live check with a real key:** not recorded. `ROADMAP.md:26` lists it as remaining; `docs/phases/PROGRESS.md:1563` says nothing was run against a live provider; the 20 Nov live check left the real-time events out (`PROGRESS.md:1611-1614`).
- **Metering:** none. One `llm_usage` row per mint with no tokens (`voice_realtime.py:229-230`); `PROGRESS.md:1454` says sessions are not metered. `model_prices` holds only the text rates; the audio rates sit in a note (`backend/migrations/m026_model_router.py:96-97`).
- **Model status (OpenAI docs, read 4 Dec 2026):** `gpt-realtime-2.1-mini` is current, not deprecated, and is the named replacement for the older mini models, which shut down 20 Jan 2027 (developers.openai.com/api/docs/deprecations). **No model change in this build.**
- **OpenAI's guidance:** no numeric tool limit; keep the list small, stable and relevant. `tools` can be replaced mid-session with `session.update`, at the cost of the cache for later turns.

**Recommended voice tool set (about 25, roughly 4,000 tokens):**

| Group | Tools |
|---|---|
| Screen | `open_screen` (new; also opens the eight stage views) |
| Read | `get_dashboard_state`, `get_deadlines`, `crm_lookup`, `find_leads`, `get_finance`, `calendar_today`, `notes_search`, `notes_read`, `agent_status` |
| Quick writes | `route_brain_dump`, `add_todos`, `complete_task`, `notes_append`, `update_syllabus`, `add_lead`, `create_client`, `log_communication`, `set_follow_up`, `log_transactions`, `set_reminder`, `calendar_add_event`, `remember` |
| Approval | `confirm_action`, `cancel_action` |
| Hand-off | `delegate` |

The bridge must refuse a name outside this set, so the list is enforced in code and not only by omission.

## 2. Stage and pages

**Today they are two separate systems.**

- `show_view` validates a name against `SHOW_VIEWS` (eight views plus `close`, `backend/orchestrator_tools.py:712-722`) and returns `{"ui_directive": {view, params}}` (`:790-791`). The typed loop turns it into a `ui` event (`backend/openai_client.py:509-511`); the voice bridge returns it (`voice_realtime.py:308`).
- The browser checks its own whitelist (`index.html:3827-3829`) and opens a full-screen overlay (`handleUiDirective` `:4043-4048`, `openStage` `:3844-3857`).
- `nav(page)` (`:2217-2229`) and `renderPage` (`:2241-2255`) switch the real pages. `nav` never reads or closes the stage, and the stage never changes the page. The rail sits above the stage, so navigating with the stage open changes the page hidden underneath.
- The current page lives only in the DOM (`getActivePageName`, `:1749-1752`). The Business tab is `BIZ.tab` (`:4254-4272`).
- A deep-link parser already exists: `#go=<page>[:<tab>]` (`goTarget` `:3325-3336`). `open_screen` should drive the same function.

**Proposed registry: `backend/screens.py`, the one source of truth.** The browser fetches it (`GET /screens`) rather than keeping its own list.

| Screen | Tabs | Records it can focus | Filters | Frontend gap |
|---|---|---|---|---|
| `home` | – | task | – | none |
| `business` (alias "crm" → `clients`) | pipeline, clients, portfolio, brand | lead, client, deal, payment, project, content_idea, outreach_draft | segment, show_closed, show_paused | rows for lead, client, deal, payment, project have no id (`:4416-4429`, `:4683-4691`); only a client has a detail (`openClient` `:4699`) |
| `agents` | – | agent, agent_run | – | run rows have no id; `openAgentDetail` `:4875` |
| `applications` | – | application | – | cards have `app-<id>` (`:5045`) |
| `budget` | – | transaction | period | rows have `data-entry` (`:3403`); the page is fixed to this month |
| `syllabus` | – | syllabus_point | subject, paper | rows have `sy-<id>` (`:1833`); the page has no filter |
| `history` | – | – | q | search state is a closure (`:4005`) |
| `annual` | – | annual_target | – | no row id |
| `settings` | integrations, notifications, models | – | – | needs section anchors |
| `timetable`, `health`, `warroom`, `guide` | – | – | – | none |
| `team` (Stage 4) | – | staff, mission | status | new page |
| Stage views: `brief`, `deadlines`, `note`, `changes`, `progress` | – | note | days, limit | none; opened through the existing stage |

**`open_screen` is a new tool, not a wider `show_view`.** Reasons:

- They do different things: one opens a report overlay, the other moves the real app and focuses a record, which needs database lookups and a "which one?" answer.
- `show_view` sits inside the original schema list (`orchestrator_tools.py:1430-1464`), which a comment asks to keep byte-stable (`:1471-1472`). A new tool is appended with `_register` (`:1475`).
- `tests/test_stage8_show_view.py` and old threads that replay `show_view` calls keep working.
- `open_screen` accepts the stage views too and calls `show_view` for them, so voice needs only the one tool.

**Cache cost of the one-time edit** (one prompt line, new tools, in one commit): the cached prefix of about 16,500 tokens is rewritten once per provider. On `claude-haiku-5-5` that is about $0.002; on OpenAI the next call simply misses its automatic cache.

## 3. Changes

**Typed.** Changes reach the browser only once, in the `final` event (`openai_client.py:425-426`, `backend/orchestrator.py:117-119`). A `tool_result` event carries a summary and no changes (`openai_client.py:508`). The browser keeps them (`index.html:3180-3182`), draws the Undo strip in the dock (`:3232`, `renderChangesStrip` `:2975-2992`), then calls `syncFromBackend` (`:3245`), which refetches nine endpoints and rebuilds the whole active page (`:1745`).

**Voice.** The bridge already returns the changes of each tool call (`voice_realtime.py:292`, `:306`). The browser stores them only to send back with the transcript (`index.html:4132`, `:4169`) and never draws them: no strip and no Undo by voice. The page is rebuilt on `response.done` (`:4176`).

**Each change entry** already has `table`, `action`, `record_id`, `batch_id`, `undoable` (`backend/change_log.py:190-196`), which is enough to address one row.

**What is needed:**

- Server: a `change` event after each tool result (new entries of `change_log.current_batch_changes`, `change_log.py:91-93`), and one read endpoint returning a single record in the shape its page draws.
- Browser: one patch table mapping a database table to its container, row id, row builder and fetch. A table without an entry falls back to today's full rebuild.
- The 30-second `setInterval(syncFromBackend)` (`index.html:5154`) rebuilds the active page and would wipe a highlight; it must skip when nothing changed.
- Nothing exists yet for scroll-to or highlight, and toasts cannot carry Undo (`showToast` `:1765-1773`). Reduced motion is already honoured (`:849-851`).

| Page | Has a row builder | Has stable row ids | Work |
|---|---|---|---|
| Business › Pipeline | `_leadRow` `:4416` | drafts only | add ids, patch entry |
| Business › Clients | inline `:4683-4691` | no | extract builder, add ids; detail cards (deals, payments) too |
| Business › Portfolio | `_projectRow` `:4480` | no | add ids |
| Business › Brand | inline `ideaRow` | `idea-<id>` | patch entry |
| Applications | `_applicationCard` `:5035` | `app-<id>` | patch entry |
| Budget | `_budEntry` `:3382` | `data-entry` | patch entry, balances refetch |
| Syllabus | `_syRow` `:1830` | `sy-<id>` | patch entry (already patches in place, `:1881-1900`) |
| Home brief | – | `data-id` `:2008` | refetch briefing (cheap, deterministic) |
| Agents | `_agentRow` `:4836` | `data-key` | patch entry; run rows need ids |
| Others | no | no | full rebuild is acceptable |

## 4. Screen awareness

- Today the browser sends `{text, session_id}` and nothing else (`index.html:3191-3192`; `backend/schemas.py:98-99`). The server ignores an old `context` field on purpose (`orchestrator.py:36-41`).
- **Contract:** `ui_state: {"page": str, "tab": str|null, "record": {"type": str, "id": int}|null}`. Nothing else.
- **Validation:** page and tab against the screen registry; the record type must be allowed on that page and the row must exist. Anything that fails is dropped silently. It is a hint for resolving "this one"; it never authorises anything.
- **Where it enters the prompt:** as one line appended to the new user turn, the way today's activity log already is (`orchestrator.py:42-53`), for example `[On screen] Business › Clients · client 12 "Bel Baby Shop"`. The name is read from the database, not from the browser.
  - This is the last thing in the request, so the cached prefix (prompt, tools, history) is untouched.
  - The second system message (`backend/conversation.py:245-255`) is the wrong place: it sits before the history and would invalidate it.
  - The stored user message stays the raw text (`orchestrator.py:82`).
- **Voice:** the browser adds `ui_state` to each tool-bridge call (`ToolCallRequest`, `voice_realtime.py:244-249`); the server validates it and places it on `db.info` beside the voice turn (`:268`), so a tool given "the open record" resolves it server-side.

## 5. Agents

Thirteen are registered, in `_MODULES` order with couriers moved last (`backend/agents/__init__.py:28-32`, `:45-48`). None declares any tools; none pauses or asks (`backend/agents/base.py:6`). Every run writes an `agent_runs` row and a change-log batch.

| Agent (file in `backend/agents/`) | Model calls | Trigger | Writes | Output |
|---|---|---|---|---|
| `crm_housekeeper.py:69` | none | every 60 min | payments, recurring_revenue, clients, projects, ledger | records; `payment.overdue` event |
| `lead_qualifier.py:41` | loop, one per lead, cap 20 (`backend/leads.py:530`) | every 180 min | leads | lead scores |
| `follow_up_sentinel.py:50` | none | 05:30; `lead.replied` | todos, leads | follow-up tasks |
| `portfolio_reviewer.py:34` | none | 05:40 | projects, suggestions | suggestions |
| `brand_sync.py:43` | none | 04:00 | social and content metrics | records; `brand.sync_failed` |
| `market_intel.py:46` | loop of roles, cap 12 (`backend/market_intel/agent.py:87-95`) | every 60 min, one objective | research tables, embeddings | findings, shown in the briefing |
| `application_watch.py:113` | up to 2 (`backend/applications.py:462-465`) | 05:45 | application_gaps, applications | gap reviews; deadline event |
| `calendar_sync.py:30` | none | every 30 min | calendar_events | cache |
| `email_sync.py:34` | none | every 30 min | email, communications, leads, todos, suggestions | records; `lead.replied` |
| `vault_export.py:30` | none | 19:30 | nothing change-logged | vault folder |
| `briefing_courier.py:61` | at most 1, cached daily (`backend/briefing.py:600-618`) | every 15 min, sends at set times | notifications | push |
| `alert_courier.py:178` | none | every 15 min; four events | notifications | push |
| `reminder_courier.py:22` | none | every 15 min | – | dispatch only |

**All thirteen stay jobs.** How the staff layer sits above them:

- New tables and a mission runner beside `agents/runner.py`, called from the same tick after the jobs and before the couriers, so a finished mission's push goes out in the same tick.
- Reused unchanged: the permission audit (`runner.py:153-159`, `:218-226`), the claim that stops overlap (`:117-128`), `notify.dispatch`, pending actions.
- A staff member can read a job's output (leads scored, findings) as its starting records. Jobs never call staff.
- Two limits to fix for missions: the model-call cap is one process-wide counter (`backend/llm.py:102-127`), so mission caps must live in the database; and nothing sweeps a run left `running` by a restart (`runner.py:268-274`), which missions replace with "load the steps and continue".
- ADRs: `0005` amends 0003 (missions may ask; jobs still never ask), `0006` amends 0001 (the tick).
- Found in passing: `ROADMAP.md:70` says twelve agents, and `docs/adr/0003-agent-architecture.md:47` says market_intel is registered first (it is sixth).

## 6. Adapters

**Both handle multi-turn tool calls and tool results.** This is not a blocker for Stage 3.

- OpenAI: passes `tool_calls` and `tool_call_id` through (`backend/llm_adapters/openai_adapter.py:23`, `:56-59`) and returns tool calls from `complete` (`:99-102`).
- Claude: converts to `tool_use` and `tool_result` blocks and merges results into one user turn (`backend/llm_adapters/anthropic_adapter.py:80-123`); `complete` returns tool calls (`:189-190`).
- Tests: a full tool-calling turn on each provider and history written by one provider read by the other (`backend/tests/test_phase7_model_router.py:233`, `:262`, `:328`).

**Four gaps to close at the start of Stage 3:**

1. The tested path is the streamed one. `llm.complete` with tools over several turns has no test; write it first.
2. Cache breakpoints sit only on the first system block and the last tool (`anthropic_adapter.py:76`, `:122`). A mission's growing history is billed fresh on every step. A breakpoint on the last message would fix it.
3. Thinking blocks are kept in memory for one turn only (`:172-176`). A mission resumed from the database has none. Fine on `claude-haiku-5-5` (thinking off, `m026:81-82`); unverified on `claude-sonnet-5-5`, whose seed is `between_tools` (`m026:84-86`).
4. A fallback mid-mission moves to the other provider (`llm.py:504-516`). The history is provider-neutral, so it works, but the Reviewer's "other provider" rule must read the provider that actually answered.

## 7. The tick

**Today:** GitHub Actions at 05:45, 12:30 and 19:45 Lusaka (`.github/workflows/jobs-tick.yml:22-24`), four tries with a 150-second limit each (`:43-49`); an in-process tick every 15 minutes while awake (`backend/main.py:373-376`); a stale alert after 26 hours (`backend/briefing.py:243-265`). A cron-triggered run has never been observed in production (`PROGRESS.md:1612`).

**A fact that shapes every option:** Render sleeps after 15 minutes without traffic, so a five-minute tick keeps it awake all the time: 744 hours in a 31-day month against 750 free hours, and only if this is the sole free service in the workspace. ADR-0001 turned down a 15-minute tick for this reason (`docs/adr/0001-background-jobs-on-render-free-tier.md:52-73`).

| Option | Free limits | Timeout | Weakness | By hand |
|---|---|---|---|---|
| Supabase `pg_cron` + `pg_net` | no plan limit stated in the docs; "included on Free" not verified | 2 s default, set per call; maximum not verified | fire-and-forget; responses kept 6 hours; the token is readable in the request queue while waiting | 4 dashboard steps |
| GitHub schedule `*/5` | free on a public repo | ours (150 s) | delays of 5–20 minutes, dropped runs, disabled after 60 quiet days | none |
| cron-job.org | free | 30 s | third party holds the token; disabled after 25 failures | account, one job |
| Cloudflare Worker cron | 5 triggers, 100k requests a day | 15 min wall time | new account and deploy | account, deploy |
| Upstash QStash | 1,000 messages a day | 15 min | new account | account, schedule |
| Render cron, Google Scheduler | paid, or needs billing | – | – | – |

**Recommendation: Supabase `pg_cron` + `pg_net`, every five minutes from 05:00 to 23:00 Lusaka** (`*/5 3-20 * * *` UTC), with the three GitHub wakes kept as an independent backstop.

- About 558 awake hours a month, leaving room for deploys and a second service.
- No new vendor; the database is already there.
- The short timeout does not matter once the server is awake. The first call after a restart is lost and the next lands five minutes later. The tick endpoint is synchronous, so it finishes even when the caller has hung up.
- **Watchdog:** each tick compares itself with the previous one and queues an alert when the gap inside the active window exceeds 30 minutes. The home screen shows the same. The GitHub wakes are what get the server up to send it when Supabase has stopped.
- **Your steps** (the build will write these out, not do them): enable `pg_cron`; enable `pg_net`; store the token with `vault.create_secret`; run one `cron.schedule` statement.

## 8. Shortcut endpoint

The fifth route with no session. Today's four are in `backend/auth.py:32-35`, each checking its own secret; `/jobs/tick` is the pattern to copy (`main.py:2636-2643`).

- **Route:** `POST /shortcut/turn`, body `{"text": "..."}` up to 2,000 characters, answer `text/plain`, short enough to be spoken.
- **Token:** 32 random bytes, generated in Settings, shown once, stored only as a SHA-256 hash in the `integrations` table, revocable there. Sent in the `X-Shortcut-Token` header, never in the URL; compared with `hmac.compare_digest`. No token set means 503. This avoids a Render variable, and losing the phone does not mean changing the app password.
- **Limits:** the login limiter's shape (`auth.py:146-182`) for bad tokens, plus a cap on turns per hour and the daily cost cap.
- **The turn:** `orchestrator.run_turn(text, db, source="shortcut")` (`orchestrator.py:184`), the path Telegram uses.
- **Cannot confirm:** the channel is put on `db.info` as voice does (`voice_realtime.py:268`). `confirm_action` already branches on the channel (`backend/actions.py:184-191` for voice, `:192-201` for sends that need a later message); one more branch there refuses everything on this channel unless `human=True`, so a send or delete can be proposed but only a tap in the app approves it. The reply says so.

## 9. Desk mode

| Engine | In the browser, offline | Custom phrase | Licence | Verdict |
|---|---|---|---|---|
| Picovoice Porcupine | yes, but checks a key online | console | proprietary; free tier ended 30 Jun 2026 (reported; pricing page not readable) | out |
| openWakeWord | community ports only | train your own | code Apache-2.0; pretrained models (incl. "hey jarvis") CC BY-NC-SA 4.0 | out for a public repo |
| sherpa-onnx keyword spotting | yes; build with Emscripten | a line of text, no training | code Apache-2.0; model licence not verified | best fit |
| Hey Buddy | yes (onnxruntime-web) | training on Linux | code and models Apache-2.0; last update Oct 2024 | second |
| livekit-wakeword | yes, ~7 MB model | training needs a GPU and LiveKit Cloud | Apache-2.0 | heavy to train |
| vosk-browser | yes, 40 MB model | grammar | Apache-2.0; stale | too heavy |
| TensorFlow.js speech-commands | yes | record examples in the browser | Apache-2.0 | fixed vocabulary, weak |
| Web Speech API | no; audio goes to a server by default | – | – | out |

**Recommendation:** build Desk mode on the space bar. Run sherpa-onnx as a spike that reports download size, false wakes per hour and the model's licence, and add it only if it passes. The download will exceed "a few megabytes", which is an "Ask me first" item.

## 10. Cost

From `model_prices` as seeded (`m026:77-97`). Mission and voice figures are estimates from stated assumptions.

**A typical mission on `claude-haiku-5-5`** ($0.10 in, $0.01 cached, $0.125 cache write, $0.50 out per million):

- Assumed: 12 steps, a 6,000-token stable prefix, history averaging 6,000 tokens, 400 output tokens a step.
- Per step: about $0.0009. Whole mission: **about $0.01**.
- One review on the other provider (`gpt-5.4-mini`, $0.75 in, $4.50 out; two calls of 8,000 in and 500 out): about $0.017.
- **Mission with one review: about $0.03. The Stage 4 pipeline with two rounds: about $0.05.**
- On `claude-sonnet-5-5` ($2.00 / $10.00) the same mission is about $0.20.
- Keep a mission under 100,000 tokens: past that the Haiku rate is five times higher (`m026:83`).
- Suggested caps: 25 steps and $0.25 per mission, $1.00 a day.

**A voice minute on `gpt-realtime-2.1-mini`** (audio $10 in, $20 out per million, from the note at `m026:96-97`; text $0.60, cached $0.06):

- OpenAI's rates: speech in is about 600 tokens a minute ($0.006), speech out about 1,200 ($0.024).
- The 16,700-token prefix is re-sent with every response: $0.001 cached, $0.010 when the cache misses.
- **A normal back-and-forth minute: about $0.02–$0.05**, rising in long sessions because earlier audio is billed again at the cached rate. Twenty minutes a day is about $15–$25 a month.
- The trimmed tool set cuts the uncached prefix cost roughly in half.
- Metering needs the audio rates in `model_prices` as columns, since no price may live in code.

## 11. Gaps and the build plan

| | Behaviour | Exists today | Missing |
|---|---|---|---|
| A1 | "open my CRM" | `nav`, `goTarget`, stage directives | registry, `open_screen`, prompt line |
| A2 | open a named client | `openClient`, fuzzy matching in `business_common.py` | record resolve, row ids, scroll and highlight |
| A3 | row appears, Undo removes it | changes in `final`, Undo strip | `change` events, patch table, in-place undo |
| A4 | "this one" | nothing | `ui_state`, validation, forged-id test |
| A5 | three visible steps by voice | directives returned by the bridge | directive queue with dwell, companion layout |
| A6 | voice seconds and cap | silence timeout only | `voice_sessions`, cap in Settings, refusal |
| A7 | resume after a kill | – | missions, steps, idempotency keys |
| A8 | loop cap, kill switch | per-run call cap | repeat guard, kill switch |
| A9 | `@research …` | market research tool, push | staff, addressing, team view |
| A10 | ask, wait, resume | pending actions | `ask_bandile`, waiting state |
| A11 | review loop | – | handoffs, rubrics, round cap |
| A12 | no send without approval | approval gate, permission audit | wire missions to both |
| A13 | ticks with the app closed | three a day | five-minute tick, watchdog |
| A14 | speaks first | deterministic briefing | one-line opener, change check |
| A15 | keeps its word | reminders | promises with due times |
| A16 | pushback by rule | quiet hours, bucket balances | rule set |
| A17 | Shortcut endpoint | `run_turn` | route, token, no-confirm rule |
| A18 | autonomy dial | undo records | dial, counters, promotion |

**Build plan.** Migrations start at `m031` (highest today is `m030`), each re-runnable with row-level security.

| Stage | Files | Migration | Tests (new files in `backend/tests/`) |
|---|---|---|---|
| 1 Screen control | new `backend/screens.py`; `orchestrator_tools.py` (`open_screen`); `openai_client.py` (`change` events); `orchestrator.py`, `schemas.py` (`ui_state`); `context/core/orchestrator_prompt.md` (one line); `index.html` (registry fetch, patch table, row ids, highlight, directive queue) | none | `test_jarvis_screens.py` (A1, A2), `test_jarvis_live_changes.py` (A3), `test_jarvis_ui_state.py` (A4); e2e additions in `tests/e2e/smoke.js` |
| 2 Voice | `voice_realtime.py` (tool set, refusal outside it, metering, cap, `ui_state`); `index.html` (companion orb, cap message); Settings card; Design Guide entry | `m031`: `voice_sessions`, audio price columns, daily cap setting | `test_jarvis_voice.py` (A5 order of directives, A6); live check for A5 audio written as steps |
| 3 Missions | new `backend/missions.py`, `backend/staff.py`; scripted adapter in `llm_adapters/`; `llm.py` (`mission`, `review` tasks); `agents/runner.py` (tick hook); `anthropic_adapter.py` (message breakpoint) | `m032`: `staff`, `missions`, `mission_steps`, `staff_memory`, two routes | `test_jarvis_missions.py` (A7, A8, A10, A12), adapter multi-turn `complete` test |
| 4 Staff | `staff.py` (four briefs as data), new `backend/handoffs.py`; `orchestrator.py` (`@name`); `index.html` (Team page) | `m033`: `handoffs`, rubrics | `test_jarvis_staff.py` (A9, A11, pipeline end to end) |
| 5 Presence | new `backend/promises.py`, `backend/pushback.py`; `briefing.py` (opener, watchdog); `main.py` (tick gap); `docs/adr/0005`, `0006`; `docs/DEPLOY.md` (your steps) | `m034`: `promises`, autonomy columns and counters | `test_jarvis_presence.py` (A14, A15, A16, A18); A13 as a live check |
| 6 Reach | new `backend/shortcut.py`; `auth.py` (one exemption); `index.html` (Desk page) | `m035`: shortcut token hash | `test_jarvis_shortcut.py` (A17); phone check as steps |

## What is missing from this report

- The tool-schema token count is an estimate (characters ÷ 4), not a tokenizer count.
- Not verified on a primary page: `pg_cron` and `pg_net` on the Supabase free plan, `pg_net`'s maximum timeout, whether cron activity prevents the seven-day pause, Picovoice's current pricing, the sherpa-onnx model licence and download size.
- Not checked: whether `claude-sonnet-5-5` accepts a resumed history without its thinking blocks; the smallest prompt Claude will cache.
- How the evidence was gathered: `index.html` and the agent modules were first read by a read-only research pass. I then checked these citations against the files myself and all matched: `agents/runner.py:28-290` (claim, audit, run record, stuck-run handling), `actions.py:20-215`, all thirteen registration lines, `agents/__init__.py:28-32` and `:45-48`, `agents/base.py:6`, the workflow crons and retry loop, `briefing.py:243`, and 26 line ranges in `index.html` (items 2, 3 and 4).
- Still resting on the research pass alone: the per-agent details inside each agent module beyond its registration line (model call sites in `leads.py`, `applications.py`, `market_intel/agent.py`, `briefing.py:600-618`), `runner.py` after line 290 (the tick loop and budget), the ADR line numbers, and the `index.html` lines not in the list above. `notify.py` is cited only by name; I read its function list, not its body.
- `git status` shows two untracked files, not one: this report and `docs/specs/jarvis-build-brief.md`, which was already untracked when I started.
