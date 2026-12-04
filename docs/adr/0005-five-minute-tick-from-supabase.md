# ADR-0005 — A five-minute tick, 05:00 to 23:00 Lusaka, from Supabase

Date: 2026-12-04 · Status: accepted · Reverses: ADR-0001's amendment of 2026-11-11 (the
external schedule shipped switched off, later three wakes a day) · Applies to: the Jarvis
build, Stage 3 onward

## Context
ADR-0001 chose GitHub Actions as the clock and then, in its amendment, turned a 15-minute
schedule down: a request every 15 minutes never lets a free Render instance sleep, and a
month of that uses up the free instance hours. Since Phase 7 the workflow wakes the backend
three times a day (05:45, 12:30, 19:45 Lusaka).

The Jarvis build needs more than that. Staff that work while the app is closed, reminders
that arrive near the minute they were set for, and a watchdog that notices a stuck job all
need a tick measured in minutes, not hours. Stage 0 measured the cost
(`docs/specs/jarvis-stage0-report.md`, item 7):

- A five-minute tick around the clock keeps Render awake for 744 hours in a 31-day month,
  against 750 free hours. That is no margin at all.
- The same tick from 05:00 to 23:00 Lusaka keeps it awake for about 558 hours and lets it
  sleep through the night, when nothing is due.
- GitHub's scheduler starts runs 5 to 20 minutes late and drops some, so `*/5` there is not
  a five-minute tick in practice.

## Decision
- The tick runs **every five minutes from 05:00 to 23:00 Lusaka** (`*/5 3-20 * * *` in UTC;
  the last call of the day is at 22:55).
- The clock is **Supabase `pg_cron`, calling `POST /jobs/tick` through `pg_net`** with the
  `X-Jobs-Token` header. The token is kept in Supabase Vault, not in the job's text.
- Bandile sets it up himself: four steps in the Supabase dashboard, written out in
  `docs/DEPLOY.md` ("The five-minute tick"). Nothing in the code or in this repository
  does it for him, and nothing here touches Supabase.
- The three GitHub wakes stay exactly as they are. They are an independent backstop: if the
  Supabase job stops, the briefing still goes out and the 26-hour alert still works.
- `POST /jobs/tick`, its token check and the runner are unchanged. Each agent keeps its own
  schedule and minimum gap, so a tick every five minutes does not run anything more often
  than it asks to be run; it only means a due job starts within five minutes.
- No tick between 23:00 and 05:00. A job that falls due overnight runs at 05:00.

## What was verified, and what was not
Checked on Supabase's own documentation on 2026-12-04:

- The `pg_cron` and `pg_net` pages name **no plan restriction**. `pg_cron` is switched on
  at Integrations → Cron and `pg_net` at Database → Extensions.
- The pricing page does not list either extension as a paid feature.
- `net.http_post` waits 2 seconds by default (`timeout_milliseconds` sets it per call) and
  does not wait for the answer at all in the sense that matters here: the request is queued
  and the tick endpoint finishes its work even if the caller has stopped listening.

Not found in writing: a sentence that says "included on the Free plan" for either
extension, the largest timeout `pg_net` accepts, and an official example that reads a
header value from Vault inside a scheduled job (the SQL in `docs/DEPLOY.md` joins three
documented pieces). **Step 1 of the setup is therefore the real test**: if either extension
cannot be switched on in the project, stop there and use the fallback.

## Fallback
If `pg_cron` or `pg_net` is not available on the project: replace the three `cron` lines in
`.github/workflows/jobs-tick.yml` with one line, `- cron: "*/5 3-20 * * *"`. No code
changes. It costs the same Render hours and is less punctual (GitHub's delays), which is
why it is the fallback and not the choice.

## Consequences
- Render is awake about 18 hours a day: roughly 558 of the 750 free hours a month. This
  holds only while the backend is the one free web service in the Render workspace.
- The first call after a restart or a deploy may be lost (the instance is still waking and
  `pg_net` has stopped waiting); the next one lands five minutes later.
- While a call waits in `pg_net`'s queue the request, header included, can be read by
  anyone with database access. Database access already means access to everything, so this
  adds no new exposure, but the token must still be rotated if the database password leaks.
- Supabase keeps `pg_net` responses for six hours and `cron.job_run_details` until cleared:
  that table is the record of whether the clock ran.
- A paused Supabase project (seven days without activity on the free plan) stops the clock.
  Whether the job's own activity prevents the pause is not documented; the GitHub backstop
  and the 26-hour alert cover it.

## Verify before relying on it
- That both extensions switch on in the project (step 1).
- After a day: `cron.job_run_details` shows a run every five minutes between 03:00 and
  20:55 UTC, and the Agents page shows a last tick a few minutes old.
- After a month: Render's usage page shows instance hours under the free allowance.
