# ADR-0005 — A five-minute tick, 05:00 to 23:00 Lusaka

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
- The clock is **the GitHub Actions schedule** in `.github/workflows/jobs-tick.yml`, which
  replaces the three daily wakes. It takes effect when this reaches `main`.
- Supabase `pg_cron` calling `POST /jobs/tick` through `pg_net` would be the more punctual
  clock and was the Stage 0 recommendation. It is **not** used, because the condition set
  for it was not met: Bandile asked that it be verified on Supabase's own documentation
  that both extensions are on the Free plan, and that could not be established (below).
- The four Supabase steps are still written out in `docs/DEPLOY.md` for Bandile to do
  himself if he finds the extensions switch on in his project. Nothing in the code or in
  this repository touches Supabase. If he does them, the workflow should go back to the
  three daily wakes so the two clocks do not both tick every five minutes.
- `POST /jobs/tick`, its token check and the runner are unchanged. Each agent keeps its own
  schedule and minimum gap, so a tick every five minutes does not run anything more often
  than it asks to be run; it only means a due job starts soon after it falls due.
- No tick between 23:00 and 05:00. A job that falls due overnight runs at 05:00.

## What was verified, and what was not
Checked on Supabase's own documentation on 2026-12-04 (the `pg_cron` and `pg_net` pages,
the Cron install page, the extensions page, the pricing page):

- They say the hosted platform supports both extensions and name **no plan restriction**.
  `pg_cron` is switched on at Integrations → Cron and `pg_net` at Database → Extensions.
- **No page says either extension is included on the Free plan.** Likely, not confirmed.
- `net.http_post` waits 2 seconds by default (`timeout_milliseconds` sets it per call); the
  largest value it accepts is not documented.
- No official example reads a header value from Vault inside a scheduled job; the SQL in
  `docs/DEPLOY.md` joins three documented pieces.

## Consequences
- Render is awake about 18 hours a day: roughly 558 of the 750 free hours a month. This
  holds only while the backend is the one free web service in the Render workspace.
- GitHub starts scheduled runs 5 to 20 minutes late under load and drops some, so a due
  job starts within about five to twenty minutes, not five. Reminders are that approximate.
- About 216 workflow runs a day. They are free on a public repository.
- GitHub switches a schedule off after 60 days without repository activity; the briefing's
  26-hour alert notices.
- If the Supabase route is taken later: a request waiting in `pg_net`'s queue, header
  included, can be read by anyone with database access.

## Verify before relying on it
- After a day on `main`: the Actions tab shows runs through the day and the Agents page
  shows a last tick a few minutes old.
- After a month: Render's usage page shows instance hours under the free allowance.
