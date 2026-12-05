"""
Phase 6 — Orchestrator tools.

The tools the orchestrator can call. Every tool takes a live SQLAlchemy ``Session``
plus keyword args and returns ``(result_dict, summary_str)`` where ``summary_str`` is the
short human line surfaced in the SSE ``tool_result`` event.

These tools reuse the existing, audited application logic (``apply_parse_updates``,
``_compute_gate``, ``/subjects/weakest``, ``/context/search``) rather than duplicating it.
``main`` is imported lazily inside each tool to avoid a circular import
(main -> orchestrator -> orchestrator_tools -> main).
"""

import os
import json
from datetime import date, datetime, timedelta

from sqlalchemy import func

import models
import user_clock

_RULES_PATH = os.path.join(
    os.path.dirname(__file__), "..", "context", "core", "off_track_rules.json"
)

# ════════════════════════════════════════════════════════════════
# Tool 1 — route_brain_dump
# ════════════════════════════════════════════════════════════════

def route_brain_dump(db, text: str):
    """Route a logging statement through the existing parse pipeline.

    This is the ONLY tool that writes to the system, and it does so exclusively via
    ``main.apply_parse_updates`` — the same audited path used by /parse and /input.
    """
    import main
    import assistant_state as st

    context = {
        "today": str(user_clock.today()),
        "non_negotiables": [(n.key, n.label) for n in st.active_non_negotiables(db)],
    }
    parsed = main.get_parse_response(text, context)
    updates = main.apply_parse_updates(db, parsed, user_clock.today())

    summary = parsed.get("summary") or "Entry logged."
    result = {"summary": summary}
    changed = [c.get("summary") for c in updates.get("changes", []) if c.get("summary")]
    result["changed"] = changed or ["Nothing was written."]
    if updates.get("ideas_inboxed"):
        result["ideas sent to the Inbox note"] = updates["ideas_inboxed"]
    if updates.get("suggestions"):
        n = len(updates["suggestions"])
        result["waiting for one tap"] = f"{n} low-confidence item{'s' if n != 1 else ''} saved as suggestions"
    if parsed.get("advisory"):
        result["advisory"] = parsed["advisory"]
    return result, summary


# ════════════════════════════════════════════════════════════════
# Tool 2 — get_dashboard_state
# ════════════════════════════════════════════════════════════════

def get_dashboard_state(db):
    """Live snapshot in plain language, from the current sources only: syllabus progress,
    today's non-negotiables, annual targets, revenue in Kwacha, tasks, exams, the weakest
    topic and any off-track alerts."""
    import syllabus
    import assistant_state as st

    today = user_clock.today()
    open_todos = db.query(models.Todo).filter(models.Todo.done == False).all()  # noqa: E712
    overdue = sum(1 for t in open_todos if t.due_date and t.due_date < today)
    due_today = sum(1 for t in open_todos if t.due_date == today)

    academics = st.academics_lines(db, today) or ["No syllabus imported yet."]
    weakest = syllabus.weakest_topics(db, limit=1, today=today)
    if weakest:
        academics.append("Weakest topic right now: " + st.topic_line(weakest[0]))

    targets = [st.target_line(t) for t in st.targets(db)] or ["No annual targets set."]

    tasks = f"{st.plural(len(open_todos), 'open task')}: {overdue} overdue, {due_today} due today."

    exams = [e for e in syllabus.upcoming_exams(db, today) if e["days_away"] >= 0][:4]
    exam_lines = [f"{e['subject']}{' ' + e['paper'] if e['paper'] else ''} on "
                  f"{st.day_label(date.fromisoformat(e['exam_date']), today)} "
                  f"({st.plural(e['days_away'], 'day')} away)" for e in exams] or ["No exam dates set."]

    alerts, _ = detect_off_track(db)
    alert_lines = [a["message"] for a in alerts] or ["No alerts."]

    state = {
        "as of": today.isoformat(),
        "academics": academics,
        "non-negotiables today": st.routine_text(db, today),
        "annual targets": targets,
        "revenue": st.revenue_text(db, today),
        "tasks": tasks,
        "upcoming exams": exam_lines,
        "alerts": alert_lines,
    }
    r = st.routine_day(db, today)
    summary = (f"non-negotiables {r['done']} of {r['total']}, {st.plural(len(open_todos), 'open task')} "
               f"({overdue} overdue), revenue this year {st.fmt_zmw(st.revenue(db, today)['year_zmw'])}")
    return state, summary


# ════════════════════════════════════════════════════════════════
# Tool 3 — detect_off_track  (data-driven rules)
# ════════════════════════════════════════════════════════════════

def _load_rules() -> list:
    with open(_RULES_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh).get("rules", [])


def _check_no_revenue_since(db, params) -> bool:
    """True (fires) when no revenue exists in the trailing window, but only once we are
    past ``after_date`` (so the alert can't fire before the first-revenue phase opens)."""
    today = user_clock.today()
    after = date.fromisoformat(params.get("after_date", "2026-06-01"))
    if today < after:
        return False
    window = int(params.get("window_days", 30))
    floor = max(after, today - timedelta(days=window))
    count = db.query(models.Revenue).filter(models.Revenue.date >= floor).count()
    return count == 0


def _check_non_negotiable_completion_below(db, params) -> bool:
    """Completion of the ACTIVE non-negotiables over the window. Days with no habit row
    for an active key count as not done, so skipping the app does not hide drift."""
    import assistant_state as st
    threshold = float(params.get("threshold_pct", 60))
    window = int(params.get("window_days", 7))
    today = user_clock.today()
    floor = today - timedelta(days=window - 1)
    c = st.routine_completion(db, floor, today, only_days_with_data=True)
    if not c["has_data"] or not c["possible"]:
        return False   # nothing logged in the window at all — no signal rather than a false alarm
    return (c["done"] / c["possible"]) * 100 < threshold


# Legacy name kept so older rule files still evaluate.
_check_habit_completion_below = _check_non_negotiable_completion_below


def _check_annual_target_status(db, params) -> bool:
    import main
    target_status = params.get("status", "critical")
    year_pct = main._year_pct()
    targets = db.query(models.AnnualTarget).filter(
        models.AnnualTarget.is_active == True
    ).all()
    for t in targets:
        ser = main._serialize_annual_target(t, year_pct)
        if ser.get("status") == target_status:
            return True
    return False


def _check_syllabus_weak_before_exam(db, params) -> bool:
    """Red/yellow syllabus topics whose exam is within ``days``."""
    import syllabus
    days = int(params.get("days", 60))
    min_topics = int(params.get("min_topics", 1))
    today = user_clock.today()
    weak = 0
    for p in db.query(models.SyllabusPoint).filter(
            models.SyllabusPoint.status.in_(["not_started", "learned"])).all():
        exam = syllabus.get_exam_date(db, p.subject_code, p.paper)
        if exam and 0 <= (exam - today).days <= days:
            weak += 1
            if weak >= min_topics:
                return True
    return False


_RULE_CHECKS = {
    "no_revenue_since": _check_no_revenue_since,
    "non_negotiable_completion_below": _check_non_negotiable_completion_below,
    "habit_completion_below": _check_habit_completion_below,   # legacy alias
    "annual_target_status": _check_annual_target_status,
    "syllabus_weak_before_exam": _check_syllabus_weak_before_exam,
}


def detect_off_track(db):
    """Evaluate every enabled rule from off_track_rules.json. Returns a list of alerts.

    Adding a rule that reuses an existing ``check`` type requires NO code change.
    """
    alerts = []
    for rule in _load_rules():
        if not rule.get("enabled", True):
            continue
        check = _RULE_CHECKS.get(rule.get("check"))
        if check is None:
            continue
        if check(db, rule.get("params", {})):
            alerts.append({
                "rule_id": rule["id"],
                "check": rule["check"],
                "severity": rule.get("severity", "info"),
                "message": rule.get("message", rule["id"]),
            })
    summary = f"{len(alerts)} alert(s)" if alerts else "no alerts"
    return alerts, summary


def off_track_report(db):
    """The detect_off_track tool: the same rules, as plain sentences."""
    alerts, summary = detect_off_track(db)
    words = {"critical": "Critical", "warn": "Warning", "info": "Note"}
    lines = [f"{words.get(a['severity'], 'Note')}: {a['message']}" for a in alerts]
    return {"alerts": lines or ["Nothing is off track."]}, summary


# ════════════════════════════════════════════════════════════════
# Tool 4 — synthesize_weekly_review
# ════════════════════════════════════════════════════════════════

def synthesize_weekly_review(db, week_start: str | None = None):
    """Four-section weekly review computed from live DB data, in plain language:
    SHIPPED (tasks completed, syllabus topics revised, non-negotiable completion),
    REVENUE (in Kwacha), NEGOTIATED (clients touched), NEXT."""
    import syllabus
    import assistant_state as st

    if week_start:
        start = date.fromisoformat(week_start)
    else:
        today = user_clock.today()
        start = today - timedelta(days=today.weekday())   # Monday of current week
    end = start + timedelta(days=6)
    start_dt = datetime_min(start)
    end_dt = datetime_max(end)
    last_day = min(end, user_clock.today()) if start <= user_clock.today() else end

    # SHIPPED — tasks completed, syllabus topics revised, non-negotiables kept this week
    shipped = [f"Completed: {t.text}" for t in db.query(models.Todo).filter(
        models.Todo.done == True, models.Todo.completed_at >= start, models.Todo.completed_at <= end,  # noqa: E712
    ).order_by(models.Todo.completed_at.asc()).all()]
    for p in db.query(models.SyllabusPoint).filter(
            models.SyllabusPoint.last_revised >= start, models.SyllabusPoint.last_revised <= end).all():
        shipped.append(f"Syllabus: {p.subject_name}{' ' + p.paper if p.paper else ''} {p.topic_code} "
                       f"{p.title} is now {st.STATUS_WORDS.get(p.status, p.status)}")
    routine = st.routine_completion(db, start, last_day)
    if routine["possible"]:
        shipped.append(f"Non-negotiables: {routine['done']} of {routine['possible']} kept "
                       f"({routine['pct']}%) over {st.plural(routine['days'], 'day')}")

    # REVENUE — revenue rows dated within the week, totalled in Kwacha
    rev_rows = db.query(models.Revenue).filter(
        models.Revenue.date >= start, models.Revenue.date <= end
    ).order_by(models.Revenue.date.asc()).all()
    revenue_total = round(sum(st.to_zmw(r.amount, r.currency) for r in rev_rows), 2)
    revenue = [f"{st.fmt_amount(r.amount, r.currency)}{' from ' + r.source if r.source else ''} "
               f"on {st.day_label(r.date)}" for r in rev_rows]
    revenue.append(f"Total this week: {st.fmt_zmw(revenue_total)}"
                   + (f" (dollars converted at K{st.fmt_number(st.zmw_per_usd())} per $1)"
                      if any((r.currency or 'USD').upper() == 'USD' for r in rev_rows) else ""))

    # NEGOTIATED — clients created or updated this week
    clients = db.query(models.Client).filter(
        models.Client.updated_at >= start_dt, models.Client.updated_at <= end_dt
    ).all()
    negotiated = [f"{c.name}: {c.status}" + (f", worth {st.fmt_number(c.value)}" if c.value else "")
                  for c in clients] or ["No client activity."]

    # NEXT — top active todos + weakest syllabus topic
    next_items = [t.text for t in db.query(models.Todo).filter(
        models.Todo.done == False  # noqa: E712
    ).order_by(models.Todo.priority.asc()).limit(5).all()]
    weakest = syllabus.weakest_topics(db, limit=1)
    if weakest:
        next_items.append("Weakest topic: " + st.topic_line(weakest[0]))

    result = {
        "week": f"{st.day_label(start)} to {st.day_label(end)}",
        "SHIPPED": shipped or ["Nothing recorded as shipped."],
        "REVENUE": revenue,
        "NEGOTIATED": negotiated,
        "NEXT": next_items or ["No open tasks."],
    }
    summary = (
        f"week {start}: {len(shipped)} shipped, {st.fmt_zmw(revenue_total)} revenue, "
        f"{len(clients)} negotiated, {len(next_items)} next"
    )
    return result, summary


def datetime_min(d: date):
    from datetime import datetime
    return datetime(d.year, d.month, d.day, 0, 0, 0)


def datetime_max(d: date):
    from datetime import datetime
    return datetime(d.year, d.month, d.day, 23, 59, 59)


# ════════════════════════════════════════════════════════════════
# Tool 5 — surface_weakest_topics  (syllabus_points: status, staleness, notes, exam proximity)
# ════════════════════════════════════════════════════════════════

def surface_weakest_topics(db, limit: int = 5, subject: str | None = None):
    import syllabus
    import assistant_state as st
    rows = syllabus.weakest_topics(db, limit=10_000 if subject else limit)
    if subject:
        code = syllabus.resolve_subject_code(db, subject)
        rows = [r for r in rows if r["subject_code"] == code][:limit]
    result = {"topics": [st.topic_line(r) for r in rows] or ["No syllabus topics imported yet."]}
    if rows:
        top = rows[0]
        summary = (f"weakest: {top['subject_name']} {top['paper'] or ''} {top['topic_code']} {top['title']} "
                   f"({top['reason']})").replace("  ", " ")
    else:
        summary = "no syllabus topics imported yet"
    return result, summary


def surface_weakest_subtopic(db, limit: int = 1):
    """Legacy wrapper — the assistant no longer reads the old subtopic tables."""
    return surface_weakest_topics(db, limit=limit)


# ════════════════════════════════════════════════════════════════
# Tool 6 — query_war_room  (wraps /context/search)
# ════════════════════════════════════════════════════════════════

def query_war_room(db, q: str):
    import main
    if not q or len(q) < 2:
        return {"query": q, "results": []}, "query too short"
    out = main.search_context(q=q, db=db)
    results = out.get("results", [])
    return out, f"{len(results)} match(es) for '{q}'"


# ════════════════════════════════════════════════════════════════
# Tool 7 — add_todos
# ════════════════════════════════════════════════════════════════

def add_todos(db, items: list, category: str = "personal", priority: int = 5):
    """Create Todo rows for each item. Only called when the user explicitly instructs.

    Never called for advisory or query responses. Source is always "orchestrator".
    """
    import change_log
    today = str(user_clock.today())
    created = []
    for text in items:
        todo = models.Todo(
            text=text,
            priority=priority,
            done=False,
            category=category,
            due=today,
            source="orchestrator",
            roadmap_id=None,
            completed_at=None,
        )
        db.add(todo)
        db.flush()
        change_log.record_create(db, todo, f"Added task: {str(text)[:80]}")
        created.append({"id": todo.id, "text": todo.text})
    db.commit()
    result = {"created": len(created), "todos": created}
    summary = f"added {len(created)} todo(s)"
    return result, summary


# ════════════════════════════════════════════════════════════════
# Tool 8 — query_cold_archive
# ════════════════════════════════════════════════════════════════

VAULT_BEST_MATCH_CHARS = 6000      # how much of the best-matching note the model is handed


def query_cold_archive(db, query: str, limit: int = 5):
    """Search Bandile's Obsidian vault (cold archive) by meaning, then by exact words.

    A meaning match weaker than ``vault_sync.min_score()`` is not a match: when nothing is
    strong enough and the words appear nowhere, the result says nothing relevant was found
    and carries no note at all. Otherwise the best match comes back as its whole text, so
    the question is answered from the note in the same turn."""
    import vault_sync

    if not query or len(query) < 2:
        return {"query": query, "results": []}, "query too short"

    floor = vault_sync.min_score()
    semantic = [r for r in (vault_sync.search_vault_semantic(query, db, limit) or [])
                if (r.get("score") or 0) >= floor]
    raw = semantic or vault_sync.search_vault_keyword(query, db, limit)
    mode = "semantic" if semantic else "keyword"
    if not raw:
        return ({"query": query, "mode": mode, "results": [],
                 "found": f"Nothing relevant to '{query}' was found in the vault.",
                 "next_step": "Tell Bandile nothing relevant was found. Do not present other notes as an answer."},
                f"nothing relevant in the vault for '{query}'")

    results = []
    for r in raw:
        results.append({
            "file_title": r["file_title"],
            "file_path": r["file_path"],
            "excerpt": r["content"][:400] + ("…" if len(r["content"]) > 400 else ""),
            "chunk_index": r["chunk_index"],
            "score": r.get("score"),
        })
    text = vault_sync.note_text(db, raw[0]["file_path"])
    best = {"file_title": raw[0]["file_title"], "file_path": raw[0]["file_path"],
            "text": text[:VAULT_BEST_MATCH_CHARS], "truncated": len(text) > VAULT_BEST_MATCH_CHARS}
    summary = f"{len(results)} vault match(es) for '{query}' ({mode})"
    return ({"query": query, "mode": mode, "best_match": best, "results": results,
             "next_step": "You have the best match's text: answer from it now. Do not offer to read it."},
            summary)


# ════════════════════════════════════════════════════════════════
# Tool 9 — run_market_research_agent
# ═══════════════════════════════════════════════════════════════

def run_market_research_agent(db, objective: str, max_opportunities: int = 3):
    """Run the Market Intelligence Agent on a research objective.

    SURFACES findings only (status='surfaced'). Never writes to the opportunity
    pipeline — promotion is a separate explicit action (promote_research_opportunity).
    Slow tool: multiple LLM calls + source searches (~30-90s).
    """
    from market_intel.agent import run_market_research

    result = run_market_research(db, objective, max_opportunities)
    if result.get("error"):
        return result, result["error"]
    n = len(result.get("opportunities", []))
    repeated = len(result.get("repeated") or [])
    summary = (
        f"{n} opportunit{'y' if n == 1 else 'ies'} surfaced "
        f"({result.get('rejected_count', 0)} rejected by verifier"
        + (f", {repeated} seen before" if repeated else "")
        + f") — project #{result.get('project_id')}"
    )
    return result, summary


# ═══════════════════════════════════════════════════════════════
# Tool 10 — promote_research_opportunity
# ═══════════════════════════════════════════════════════════════

def promote_research_opportunity(db, finding_id: int, notes: str = None):
    """Promote a surfaced finding into the opportunity pipeline (stage 'discovered').

    ONLY called when the user explicitly instructs a save/promote. This is the
    single write path into the pipeline. Idempotent: promoting an already-promoted
    finding is reported, not duplicated.
    """
    finding = db.query(models.ResearchFinding).filter(
        models.ResearchFinding.id == finding_id
    ).first()
    if finding is None:
        return {"error": f"finding {finding_id} not found"}, f"finding {finding_id} not found"

    existing = db.query(models.OpportunityPipeline).filter(
        models.OpportunityPipeline.finding_id == finding.id
    ).first()
    if existing is not None:
        summary = f"finding {finding.id} already in pipeline (stage {existing.stage})"
        return {
            "finding_id": finding.id,
            "pipeline_id": existing.id,
            "stage": existing.stage,
            "already_promoted": True,
        }, summary

    import change_log
    with change_log.batch_scope(db, "assistant"):
        before = change_log.snapshot(finding)
        entry = models.OpportunityPipeline(finding_id=finding.id, stage="discovered", notes=notes)
        finding.status = "promoted"
        finding.reviewed_at = datetime.utcnow()
        db.add(entry)
        changes = [
            change_log.record_update(db, finding, before, f"Promoted: {finding.problem[:70]}"),
            change_log.record_create(db, entry, f"Added to the pipeline: {finding.problem[:60]}"),
        ]
        db.commit()
    db.refresh(entry)

    summary = f"finding {finding.id} promoted to pipeline (discovered)"
    result = {
        "finding_id": finding.id,
        "pipeline_id": entry.id,
        "stage": entry.stage,
        "problem": finding.problem,
        "already_promoted": False,
        "changes": [c for c in changes if c],
    }
    return result, summary


# ═══════════════════════════════════════════════════════════════
# Tool 11 — remember  (long-term memory)
# ═══════════════════════════════════════════════════════════════

def remember(db, text: str, kind: str = "fact", tags: list | None = None):
    """Store a durable fact, decision or preference in long-term memory."""
    import memory_service
    row = memory_service.remember(db, text, kind=kind, tags=tags)
    result = {"id": row.id, "kind": row.kind, "text": row.context_data, "tags": row.tags}
    return result, f"remembered ({row.kind}): {row.context_data[:80]}"


# ═══════════════════════════════════════════════════════════════
# Tools 12-14 — deletes need confirmation
# ═══════════════════════════════════════════════════════════════

def propose_delete(db, table: str, record_id: int, reason: str | None = None):
    """Record a delete the user asked for as a pending action. Deletes NOTHING.
    The assistant must ask for an explicit yes, then call confirm_action."""
    import actions
    pending = actions.propose_delete(db, table, int(record_id), reason)
    return pending, f"awaiting confirmation: {pending['summary']}"


def confirm_action(db, pending_id: int):
    """Execute a pending action after the user has explicitly confirmed it."""
    import actions
    if db.info.get("delegated"):
        # A turn handed over by the voice model is not Bandile speaking: it can prepare and
        # propose, never approve. Voice confirms only through the spoken-yes rule.
        refusal = ("a handed-over turn cannot confirm anything. Tell Bandile what is waiting; "
                   "he confirms by saying yes to you or by tapping Confirm")
        return {"executed": False, "error": refusal, "id": int(pending_id)}, f"not executed: {refusal}"
    result = actions.confirm_action(db, int(pending_id))
    if result.get("executed"):
        return result, f"done: {result['summary']}"
    return result, f"not executed: {result.get('reason') or result.get('error') or 'unknown'}"


def cancel_action(db, pending_id: int):
    import actions
    result = actions.cancel_action(db, int(pending_id))
    return result, f"cancelled: {result['summary']}"


# ═══════════════════════════════════════════════════════════════
# Tools 15-21 — tasks, notes, deadlines, exam dates
# ═══════════════════════════════════════════════════════════════

def complete_task(db, query: str | None = None, todo_id: int | None = None):
    """Complete an open task by id or by fuzzy text. Ambiguity becomes suggestions."""
    import main
    import actions
    import change_log

    if todo_id:
        todo = db.query(models.Todo).filter(models.Todo.id == int(todo_id)).first()
        if todo is None:
            return {"error": f"task {todo_id} not found"}, f"task {todo_id} not found"
        candidates = []
    else:
        todo, candidates = main.resolve_todo_completion(db, query or "")

    if todo is not None:
        if todo.done:
            return {"id": todo.id, "text": todo.text, "already_done": True}, f"'{todo.text}' was already done"
        before = change_log.snapshot(todo)
        todo.done = True
        todo.completed_at = user_clock.today()
        change = change_log.record_update(db, todo, before, f"Completed task: {todo.text[:80]}")
        db.commit()
        return {"id": todo.id, "text": todo.text, "completed": True, "change": change}, f"completed '{todo.text}'"

    if candidates:
        suggestions = [actions.add_suggestion(
            db, "todo_complete", {"todo_id": c.id, "text": c.text, "fragment": query, "score": score},
            confidence=score, reason=f"'{query}' could mean this task — tap to complete it",
            source_text=query, source="assistant",
        ) for score, c in candidates]
        db.commit()
        return ({"completed": False, "ambiguous": True,
                 "candidates": [{"id": c.id, "text": c.text, "score": sc} for sc, c in candidates],
                 "suggestions": suggestions},
                f"{len(candidates)} tasks could match '{query}' — suggestions created")
    return {"completed": False, "matched": False}, f"no open task matches '{query}'"


def notes_search(db, query: str, kind: str | None = None, limit: int = 5):
    import notes
    results = notes.search_notes(db, query, kind=kind, limit=limit)
    return {"query": query, "results": results}, f"{len(results)} note(s) for '{query}'"


def notes_read(db, title: str | None = None, note_id: int | None = None):
    import notes
    note = None
    if note_id:
        note = db.query(models.Note).filter(models.Note.id == int(note_id)).first()
    elif title:
        note = notes.find_note_fuzzy(db, title)
    if note is None:
        return {"error": f"note not found: {title or note_id}"}, "note not found"
    return notes.serialize(note), f"read note '{note.title}' ({len(note.body)} chars)"


def notes_append(db, title: str, text: str, kind: str = "general", date_str: str | None = None):
    import notes
    on = None
    if date_str:
        try:
            on = date.fromisoformat(date_str)
        except ValueError:
            on = None
    note = notes.append_entry(db, title, kind, text, on=on, fuzzy=True)
    db.commit()
    return notes.serialize(note, body=False), f"appended to note '{note.title}'"


def notes_create(db, title: str, kind: str = "general", body: str = "", tags: list | None = None):
    import notes
    existing = notes.find_note(db, title, kind)
    if existing:
        return {**notes.serialize(existing, body=False), "already_exists": True}, f"note '{title}' already exists"
    note = notes.create_note(db, title, kind, body, tags)
    db.commit()
    return notes.serialize(note, body=False), f"created note '{note.title}'"


def deadlines_report(db, days: int = 14):
    """The get_deadlines tool: the same data as sentences."""
    import assistant_state as st
    data, summary = get_deadlines(db, days)

    def line(t):
        due = date.fromisoformat(t["due"]) if t["due"] else None
        when = ""
        if due is not None:
            when = (f" — {abs(t['days'])} day{'s' if abs(t['days']) != 1 else ''} overdue" if t["days"] < 0
                    else f" — due {st.day_label(due)}")
        return f"{t['text']}{when} (task {t['id']}, priority {t['priority']})"

    exams = [f"{e['subject']}{' ' + e['paper'] if e['paper'] else ''} exam on "
             f"{st.day_label(date.fromisoformat(e['exam_date']))} ({st.plural(e['days_away'], 'day')} away)"
             for e in data["exams"]]
    result = {
        "window": f"the next {st.plural(data['window_days'], 'day')}",
        "overdue": [line(t) for t in data["overdue"]] or ["Nothing overdue."],
        "due today": [line(t) for t in data["due_today"]] or ["Nothing due today."],
        "coming up": [line(t) for t in data["upcoming"]] or ["Nothing else due in the window."],
        "exams": exams or ["No exams in the window."],
    }
    if data["undated_count"]:
        result["undated"] = f"{st.plural(data['undated_count'], 'open task')} without a due date"
    return result, summary


def get_deadlines(db, days: int = 14):
    """Overdue and upcoming tasks (by real due date) plus exams within the window."""
    import syllabus
    today = user_clock.today()
    horizon = today + timedelta(days=int(days))
    open_todos = db.query(models.Todo).filter(models.Todo.done == False).all()

    def _t(t):
        return {"id": t.id, "text": t.text, "due": t.due_date.isoformat() if t.due_date else None,
                "days": (t.due_date - today).days if t.due_date else None,
                "priority": t.priority, "category": t.category}

    overdue = sorted([_t(t) for t in open_todos if t.due_date and t.due_date < today], key=lambda x: x["due"])
    due_today = [_t(t) for t in open_todos if t.due_date == today]
    upcoming = sorted([_t(t) for t in open_todos if t.due_date and today < t.due_date <= horizon], key=lambda x: x["due"])
    undated = [_t(t) for t in open_todos if not t.due_date]
    exams = [e for e in syllabus.upcoming_exams(db, today) if 0 <= e["days_away"] <= max(int(days), 60)]
    result = {"today": today.isoformat(), "window_days": int(days), "overdue": overdue,
              "due_today": due_today, "upcoming": upcoming, "undated_count": len(undated), "exams": exams}
    summary = f"{len(overdue)} overdue, {len(due_today)} due today, {len(upcoming)} upcoming, {len(exams)} exam(s) soon"
    return result, summary


def update_syllabus(db, topic: str, status: str | None = None, weakness_note: str | None = None,
                    subject: str | None = None, paper: str | None = None, past_paper_score: float | None = None):
    """'Revised S1 probability today, still shaky on conditional probability' →
    status revised, last_revised today, weakness note appended."""
    import syllabus
    result = syllabus.update_syllabus(db, topic, status=status, weakness_note=weakness_note,
                                      subject=subject, paper=paper, past_paper_score=past_paper_score)
    if result.get("matched"):
        db.commit()
        label = f"{result['subject_name']} {result['paper'] or ''} {result['topic_code']} {result['title']}".replace("  ", " ")
        return result, f"{label} → {result['status']}" + (" (note added)" if weakness_note else "")
    if result.get("ambiguous"):
        return result, f"{len(result['candidates'])} topics could match '{topic}' — ask which"
    return result, f"no syllabus topic matches '{topic}'"


def set_exam_date(db, subject: str, date_text: str, paper: str | None = None):
    import syllabus
    d = syllabus.parse_date_text(date_text)
    if d is None:
        return {"error": f"could not read a date from '{date_text}'"}, "bad date"
    result = syllabus.set_exam_date(db, subject, d, paper)
    db.commit()
    label = f"{result['subject']}{' ' + result['paper'] if result['paper'] else ''}"
    return result, f"{label} exam set to {result['exam_date']}"


# ═══════════════════════════════════════════════════════════════
# Tool 23 — show_view  (UI directive: the orb opens a view on the stage)
# ═══════════════════════════════════════════════════════════════

# Fixed whitelist. The model only ever sends a view name and parameters — never HTML.
SHOW_VIEWS = {
    "syllabus":  {"subject", "paper"},
    "brief":     set(),
    "deadlines": {"days"},
    "note":      {"title"},
    "changes":   {"limit"},
    "progress":  set(),
    "history":   {"q"},
    "budget":    {"period"},
    "close":     set(),
}
_VIEW_ALIASES = {"home": "close", "todays_brief": "brief", "today": "brief", "tasks": "brief",
                 "notes": "note", "recent_changes": "changes", "undo": "changes", "exams": "deadlines",
                 "conversations": "history", "conversation": "history", "chat_history": "history",
                 "past_conversations": "history", "chats": "history", "money": "budget", "finance": "budget",
                 "finances": "budget", "buckets": "budget", "balances": "budget", "spending": "budget"}


def show_view(db, view: str, params: dict | None = None):
    """Validate a view request and return a UI directive for the frontend stage."""
    import syllabus as syl
    import notes as notes_mod

    import re as _re
    name = _re.sub(r"[^a-z0-9]+", "_", (view or "").strip().lower().replace("'", "")).strip("_")
    name = _VIEW_ALIASES.get(name, name)
    if name not in SHOW_VIEWS:
        return ({"error": f"unknown view '{view}'. Allowed: {', '.join(sorted(SHOW_VIEWS))}"},
                f"unknown view '{view}'")
    raw = params or {}
    allowed = SHOW_VIEWS[name]
    clean: dict = {}
    for k, v in raw.items():
        if k in allowed and v not in (None, ""):
            clean[k] = v if isinstance(v, (int, float, bool)) else str(v)[:120]

    label = name
    if name == "syllabus":
        if clean.get("subject"):
            code = syl.resolve_subject_code(db, clean["subject"])
            if code is None:
                return ({"error": f"unknown subject '{clean['subject']}'"}, f"unknown subject '{clean['subject']}'")
            clean["subject"] = code
            clean["subject_name"] = syl.subject_name(db, code)
        if clean.get("paper"):
            clean["paper"] = syl.normalise_paper(clean["paper"])
        label = "syllabus" + (f" {clean['subject_name']}" if clean.get("subject_name") else "") + (f" {clean['paper']}" if clean.get("paper") else "")
    elif name == "note":
        title = clean.get("title", "")
        note = notes_mod.find_note_fuzzy(db, title) if title else None
        if note is None:
            hits = notes_mod.search_notes(db, title, limit=1) if title else []
            if hits:
                note = db.query(models.Note).filter(models.Note.id == hits[0]["id"]).first()
        if note is None:
            return ({"error": f"no note matches '{title}'"}, f"no note matches '{title}'")
        clean = {"note_id": note.id, "title": note.title}
        label = f"note '{note.title}'"
    elif name == "deadlines":
        try:
            clean["days"] = max(1, min(90, int(clean.get("days", 14))))
        except (TypeError, ValueError):
            clean["days"] = 14
    elif name == "changes":
        try:
            clean["limit"] = max(1, min(100, int(clean.get("limit", 30))))
        except (TypeError, ValueError):
            clean["limit"] = 30
    elif name == "history":
        label = "past conversations" + (f" matching '{clean['q']}'" if clean.get("q") else "")
    elif name == "budget":
        import finance
        try:
            clean["period"] = str(clean.get("period") or "this_month")
            label = f"the budget for {finance.period_range(clean['period'])[2]}"
        except ValueError:
            clean["period"], label = "this_month", "the budget for this month"

    directive = {"view": name, "params": clean}
    result = {"ui_directive": directive, "view": name, "params": clean,
              "shown": name != "close", "message": ("Closed the stage" if name == "close" else f"Showing {label}")}
    return result, ("closing the stage" if name == "close" else f"showing {label}")


# ═══════════════════════════════════════════════════════════════

# Dispatch + JSON tool schemas for the model
# ════════════════════════════════════════════════════════════════

_TOOL_DISPATCH = {
    "route_brain_dump": lambda db, a: route_brain_dump(db, a.get("text", "")),
    "get_dashboard_state": lambda db, a: get_dashboard_state(db),
    "detect_off_track": lambda db, a: off_track_report(db),
    "synthesize_weekly_review": lambda db, a: synthesize_weekly_review(db, a.get("week_start")),
    "surface_weakest_topics": lambda db, a: surface_weakest_topics(db, int(a.get("limit", 5)), a.get("subject")),
    "surface_weakest_subtopic": lambda db, a: surface_weakest_topics(db, int(a.get("limit", 1))),   # legacy name
    "query_war_room": lambda db, a: query_war_room(db, a.get("q", "")),
    "add_todos": lambda db, a: add_todos(
        db,
        items=a.get("items", []),
        category=a.get("category", "personal"),
        priority=int(a.get("priority", 5)),
    ),
    "query_cold_archive": lambda db, a: query_cold_archive(
        db,
        query=a.get("query", ""),
        limit=int(a.get("limit", 5)),
    ),
    "run_market_research_agent": lambda db, a: run_market_research_agent(
        db,
        objective=a.get("objective", ""),
        max_opportunities=int(a.get("max_opportunities", 3)),
    ),
    "promote_research_opportunity": lambda db, a: promote_research_opportunity(
        db,
        finding_id=int(a.get("finding_id", 0)),
        notes=a.get("notes"),
    ),
    "remember": lambda db, a: remember(
        db,
        text=a.get("text", ""),
        kind=a.get("kind", "fact"),
        tags=a.get("tags"),
    ),
    "propose_delete": lambda db, a: propose_delete(
        db, table=a.get("table", ""), record_id=int(a.get("record_id", 0)), reason=a.get("reason"),
    ),
    "confirm_action": lambda db, a: confirm_action(db, int(a.get("pending_id", 0))),
    "cancel_action": lambda db, a: cancel_action(db, int(a.get("pending_id", 0))),
    "complete_task": lambda db, a: complete_task(db, query=a.get("query"), todo_id=a.get("todo_id")),
    "notes_search": lambda db, a: notes_search(db, a.get("query", ""), a.get("kind"), int(a.get("limit", 5))),
    "notes_read": lambda db, a: notes_read(db, title=a.get("title"), note_id=a.get("note_id")),
    "notes_append": lambda db, a: notes_append(
        db, title=a.get("title", ""), text=a.get("text", ""), kind=a.get("kind", "general"), date_str=a.get("date"),
    ),
    "notes_create": lambda db, a: notes_create(
        db, title=a.get("title", ""), kind=a.get("kind", "general"), body=a.get("body", ""), tags=a.get("tags"),
    ),
    "get_deadlines": lambda db, a: deadlines_report(db, int(a.get("days", 14))),
    "show_view": lambda db, a: show_view(db, view=a.get("view", ""), params=a.get("params") or {k: v for k, v in a.items() if k != "view"}),
    "update_syllabus": lambda db, a: update_syllabus(
        db, topic=a.get("topic", ""), status=a.get("status"), weakness_note=a.get("weakness_note"),
        subject=a.get("subject"), paper=a.get("paper"), past_paper_score=a.get("past_paper_score"),
    ),
    "set_exam_date": lambda db, a: set_exam_date(
        db, subject=a.get("subject", ""), date_text=a.get("date", ""), paper=a.get("paper"),
    ),
}


def run_tool(name: str, args: dict, db):
    """Execute a tool by name. Returns ``(result_dict, summary_str)``.

    Never raises. Unknown tools and tools that throw both return a structured
    ``{"error": ...}`` payload so the model can recover and the reply still completes
    and is saved. A failed tool's partial writes are rolled back.
    """
    fn = _TOOL_DISPATCH.get(name)
    if fn is None:
        return {"error": f"unknown tool: {name}"}, f"unknown tool: {name}"
    try:
        return fn(db, args or {})
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        msg = f"{type(exc).__name__}: {exc}"
        print(f"[orchestrator] tool {name} failed: {msg}")
        return {"error": msg, "tool": name, "args": args or {}}, f"{name} failed — {msg}"


# ════════════════════════════════════════════════════════════════
# What the model sees — plain language, never raw booleans or codes
# ════════════════════════════════════════════════════════════════

_HIDDEN_KEYS = {"ui_directive", "change", "changes", "batch_id", "colour", "score", "created_at",
                "updated_at", "expires_at", "requires_confirmation", "kind_code"}


def _words(value):
    import assistant_state as st
    if isinstance(value, str):
        if value in st.STATUS_WORDS:
            return st.STATUS_WORDS[value]
        if "_" in value and value in st.TARGET_STATUS_WORDS:
            return st.TARGET_STATUS_WORDS[value]
    return value


def _plain(value):
    """Recursively turn a tool result into plain language: yes/no for booleans, words for
    status codes, spaces for underscores in keys, no empty values, no internal plumbing."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in _HIDDEN_KEYS or v is None or v == [] or v == {}:
                continue
            out[str(k).replace("_", " ")] = _plain(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (date,)):
        return value.isoformat()
    return _words(value)


def _topic_label(r: dict) -> str:
    return (f"{r.get('subject_name') or r.get('subject') or ''} {r.get('paper') or ''} "
            f"{r.get('topic_code') or ''} {r.get('title') or ''}").replace("  ", " ").strip()


def _readable(name: str, result):
    """Per-tool phrasing for results whose internal shape is structured."""
    import assistant_state as st
    if not isinstance(result, dict) or "error" in result:
        return result
    if name == "update_syllabus":
        if result.get("matched"):
            text = f"{_topic_label(result)} is now {st.STATUS_WORDS.get(result['status'], result['status'])}."
            if result.get("last_revised") == user_clock.today().isoformat():
                text += " Marked as revised today."
            return {"updated": text}
        if result.get("ambiguous"):
            return {"not updated": f"Several topics could match '{result.get('topic')}'.",
                    "candidates": [f"{_topic_label(c)} (topic id {c['id']})" for c in result["candidates"]],
                    "next step": "Ask Bandile which one he means."}
        return {"not updated": f"No syllabus topic matches '{result.get('topic')}'."}
    if name == "complete_task":
        if result.get("completed") is True:
            return {"completed": f"{result['text']} (task {result['id']})"}
        if result.get("already_done"):
            return {"no change": f"'{result['text']}' was already done."}
        if result.get("ambiguous"):
            return {"not completed": "Several open tasks could match.",
                    "candidates": [f"{c['text']} (task {c['id']})" for c in result["candidates"]],
                    "next step": "Each is now a one-tap suggestion; tell Bandile they are waiting."}
        return {"not completed": "No open task matches."}
    if name == "propose_delete":
        return {"pending action id": result["id"], "would delete": result["summary"],
                "next step": "Ask Bandile to confirm in plain words. Call confirm_action only after he says yes."}
    if name == "confirm_action":
        if result.get("executed"):
            shaped = {"done": result["summary"]}
            if result.get("open_url"):
                shaped["open link"] = result["open_url"]
                shaped["next step"] = "Tell Bandile to tap the link to open WhatsApp and send it."
            if result.get("undoable") is False:
                shaped["undo"] = "A sent message cannot be undone. Say so; do not offer to undo it."
            return shaped
        return {"not done": f"{result['summary']} — {result.get('reason', 'not executed')}"}
    if name == "cancel_action":
        return {"cancelled": result["summary"]}
    if name == "show_view":
        return {"on screen": result.get("message")}
    if name == "open_screen":
        if result.get("ambiguous"):
            return {"not opened": f"Several records could be '{result.get('asked_for')}'.",
                    "candidates": [f"{c['name']} ({c['type'].replace('_', ' ')} {c['id']})" for c in result["candidates"]],
                    "next step": "Ask Bandile which one he means, then call open_screen with its record_type and record_id."}
        return {"on screen": result.get("message")}
    if name == "add_todos":
        return {"added": [f"{t['text']} (task {t['id']})" for t in result.get("todos", [])]}
    if name == "set_exam_date":
        d = date.fromisoformat(result["exam_date"])
        return {"set": f"{result['subject']}{' ' + result['paper'] if result.get('paper') else ''} exam on "
                       f"{st.day_label(d)} ({st.plural(result['days_away'], 'day')} away)."}
    return result


def for_model(name: str, result) -> str:
    """The JSON string a tool result becomes in the model's context (typed and voice)."""
    try:
        shaped = _plain(_readable(name, result))
    except Exception:  # noqa: BLE001 — phrasing must never lose a result
        shaped = _plain(result)
    return json.dumps(shaped, default=str, ensure_ascii=False)


TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "route_brain_dump",
            "description": (
                "Log a statement of something that happened (habit done, workout, revenue, "
                "task completed, progress). Routes through the audited parse pipeline. This is "
                "the only way to write to the system. Use only when the user is logging."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The raw log text."}
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_dashboard_state",
            "description": (
                "Get what is true right now, in plain language: syllabus progress per subject "
                "(from the syllabus tracker), today's non-negotiables by name, annual targets "
                "with pace, revenue in Kwacha, open and overdue tasks, upcoming exams, the "
                "weakest topic and any off-track alerts. Call it for status, 'what do you know' "
                "and 'how am I doing' questions; never quote numbers from memory instead."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "detect_off_track",
            "description": "Evaluate off-track rules and return any active alerts.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "synthesize_weekly_review",
            "description": "Produce a weekly review with SHIPPED (tasks completed, syllabus topics revised, non-negotiables kept), REVENUE (in Kwacha), NEGOTIATED and NEXT sections.",
            "parameters": {
                "type": "object",
                "properties": {
                    "week_start": {
                        "type": "string",
                        "description": "ISO date (YYYY-MM-DD) for the Monday of the week. Optional.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "surface_weakest_topics",
            "description": (
                "Return the weakest syllabus topics, ranked by status (red/yellow first), how long "
                "since they were revised, weakness notes and how close the exam is. Use for 'what "
                "should I study' questions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "How many to return. Default 5."},
                    "subject": {"type": "string", "description": "Optional subject name or code to filter by."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_war_room",
            "description": "Keyword search across War Room context documents.",
            "parameters": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "Search query."}
                },
                "required": ["q"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_todos",
            "description": (
                "Add tasks explicitly named by the user to today's execution stack. "
                "ONLY call this when the user has used explicit add/log/stack/save language "
                "(e.g. 'add these to my stack', 'put these in my todos', 'log these as tasks'). "
                "Do NOT call when the user is asking a question, brainstorming, or asking for advice."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Exact task texts the user named. Do not add, invent, or round out.",
                    },
                    "category": {
                        "type": "string",
                        "description": "Category for all items. Default 'personal'.",
                    },
                    "priority": {
                        "type": "integer",
                        "description": "Priority for all items (1=high, 9=low). Default 5.",
                    },
                },
                "required": ["items"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_cold_archive",
            "description": (
                "Search Bandile's Obsidian vault (Apple Notes exports, journal entries, past "
                "project documents, personal archives) by meaning. Use it whenever past notes "
                "could sharpen the answer: when he asks about something he wrote, planned or "
                "researched before, when a question touches a project or person he has history "
                "with, or when he asks what he thinks about a topic. Not needed for plain logging."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The keyword(s) to search for in the vault.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results to return. Default 5.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_market_research_agent",
            "description": (
                "Run the Market Intelligence Agent: a multi-role research pipeline "
                "(planner, parallel researchers, analyst, founder advisor, verifier) that "
                "investigates a business research objective across web, War Room, and vault "
                "sources and returns structured, evidence-backed opportunities with scores. "
                "ONLY call when the user explicitly commands research (e.g. 'research X', "
                "'find painful problems in Y', 'run market research on Z'). It SURFACES "
                "findings only — it never saves them to the opportunity pipeline. Slow tool "
                "(30-90s); never call it speculatively or during normal conversation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "objective": {
                        "type": "string",
                        "description": "The research objective, e.g. 'find painful problems in Zambian SMEs where AI automation could create a valuable business'.",
                    },
                    "max_opportunities": {
                        "type": "integer",
                        "description": "Maximum opportunities to surface (1-5). Default 3.",
                    },
                },
                "required": ["objective"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "promote_research_opportunity",
            "description": (
                "Save a surfaced research finding into the opportunity pipeline (stage "
                "'discovered'). ONLY call when the user explicitly instructs a save/promote "
                "with clear language ('save opportunity 12', 'promote that finding', 'add it "
                "to the pipeline'). NEVER call as a side effect of research, and never on "
                "your own initiative. Requires the finding id from a prior research result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "finding_id": {
                        "type": "integer",
                        "description": "The id of the research finding to promote.",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Optional note to attach to the pipeline entry.",
                    },
                },
                "required": ["finding_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": (
                "Store something durable in long-term memory: a fact about Bandile or his "
                "world, a decision he has made, or a preference about how he wants things "
                "done. Use it when he states something that should still be true next week "
                "(e.g. 'my Further Maths exam is 12 May', 'I prefer evening study blocks', "
                "'decided to drop the newsletter idea'). Do not store transient chatter or "
                "things already tracked as tasks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The memory, as one self-contained sentence."},
                    "kind": {
                        "type": "string",
                        "enum": ["fact", "decision", "preference"],
                        "description": "What kind of memory this is. Default 'fact'.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional short tags, e.g. ['exams', 'further-maths'].",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_delete",
            "description": (
                "Propose deleting one record. This deletes NOTHING — it registers a pending "
                "action and returns its id and a summary. You must then ask Bandile to confirm "
                "in plain words and only call confirm_action after he explicitly says yes. "
                "Use it whenever he asks to remove, delete or clear something."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "table": {
                        "type": "string",
                        "enum": ["todos", "notes", "revenue", "ai_memory", "books",
                                 "daily_bible_log", "clients", "lift_logs", "daily_logs",
                                 "leads", "outreach_messages", "contacts", "deals", "projects",
                                 "payments", "recurring_revenue", "communications",
                                 "project_updates", "applications", "application_requirements",
                                 "content_ideas"],
                        "description": "Which table the record lives in.",
                    },
                    "record_id": {"type": "integer", "description": "The record's id."},
                    "reason": {"type": "string", "description": "Why, in Bandile's words. Optional."},
                },
                "required": ["table", "record_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confirm_action",
            "description": (
                "Execute a pending action (a delete) AFTER Bandile has explicitly confirmed it "
                "in this conversation ('yes', 'do it', 'confirm'). Never call it without that "
                "explicit yes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pending_id": {"type": "integer", "description": "The pending action id from propose_delete."},
                },
                "required": ["pending_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_action",
            "description": "Cancel a pending action when Bandile says no or changes his mind.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pending_id": {"type": "integer"},
                },
                "required": ["pending_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_task",
            "description": (
                "Mark an existing task done. Pass the distinguishing words of the task "
                "('Business essay') or its id. One clear match is completed immediately; "
                "several plausible matches become one-tap suggestions instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Words identifying the task."},
                    "todo_id": {"type": "integer", "description": "Exact task id, if known."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notes_search",
            "description": (
                "Search Bandile's notes (books, Bible, journal, Inbox ideas, general) by meaning. "
                "Use when he asks about something he noted, read or jotted down."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "kind": {"type": "string", "enum": ["book", "bible", "journal", "inbox", "general"]},
                    "limit": {"type": "integer", "description": "Default 5."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notes_read",
            "description": "Read one note in full, by title (fuzzy) or id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "note_id": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notes_append",
            "description": (
                "Append a dated entry to a note, creating the note if it does not exist. Use for "
                "reflections, reading progress ('finished chapter 6'), journal lines and ideas. "
                "Title is the book name for kind 'book', 'Bible' for kind 'bible', 'Inbox' for ideas."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "text": {"type": "string"},
                    "kind": {"type": "string", "enum": ["book", "bible", "journal", "inbox", "general"]},
                    "date": {"type": "string", "description": "YYYY-MM-DD; defaults to today."},
                },
                "required": ["title", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notes_create",
            "description": "Create a new note with an optional body and tags.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "kind": {"type": "string", "enum": ["book", "bible", "journal", "inbox", "general"]},
                    "body": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_deadlines",
            "description": "Overdue tasks, tasks due today, tasks due within N days, and upcoming exams.",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "Look-ahead window in days. Default 14."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_exam_date",
            "description": (
                "Set or correct an exam date from conversation, e.g. 'Further Maths P1 is on 12 May' → "
                "subject 'Further Maths', paper 'P1', date '12 May'. Omit paper for the whole subject."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string", "description": "Subject name or code (9709, Further Maths, Business…)."},
                    "date": {"type": "string", "description": "The date as said: '12 May', '2026-05-12'."},
                    "paper": {"type": "string", "description": "Paper such as P1, S1, P3. Optional."},
                },
                "required": ["subject", "date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_syllabus",
            "description": (
                "Update one syllabus topic from conversation. 'Revised S1 probability today, still "
                "shaky on conditional probability' → topic 'probability', paper 'S1', status 'revised', "
                "weakness_note 'still shaky on conditional probability'. last_revised is set "
                "automatically. Statuses: not_started, learned (learned but weak), revised (not yet "
                "100%), bulletproof. Topics match by code ('1.3') or title, fuzzily."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "Topic code or distinguishing title words."},
                    "status": {"type": "string", "enum": ["not_started", "learned", "revised", "bulletproof"]},
                    "weakness_note": {"type": "string", "description": "What is still weak, in Bandile's words."},
                    "subject": {"type": "string", "description": "Subject name or code, if said."},
                    "paper": {"type": "string", "description": "Paper such as P1, S1, if said."},
                    "past_paper_score": {"type": "number", "description": "Past-paper score %, if said."},
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_view",
            "description": (
                "Open a view on the screen next to you (the orb steps aside and the view "
                "renders full-screen while the conversation continues). Use it whenever Bandile "
                "asks to see, show, open or look at something. Views: 'syllabus' (optional "
                "subject and paper, e.g. 'Show me my S1 topics' → view syllabus, paper S1), "
                "'brief' (today's brief), 'deadlines' (optional days), 'note' (by title), "
                "'changes' (recent changes with undo), 'progress', 'history' (past conversations, "
                "optional search q), 'budget' (his buckets, money in and out, spending). Use view 'close' when he says "
                "close, go back or home. Send only the view name and parameters — never HTML."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "view": {"type": "string", "enum": ["syllabus", "brief", "deadlines", "note", "changes", "progress", "history", "budget", "close"]},
                    "params": {
                        "type": "object",
                        "properties": {
                            "subject": {"type": "string", "description": "Subject name or code (syllabus)."},
                            "paper": {"type": "string", "description": "Paper such as S1, P1 (syllabus)."},
                            "days": {"type": "integer", "description": "Look-ahead days (deadlines)."},
                            "title": {"type": "string", "description": "Note title (note)."},
                            "limit": {"type": "integer", "description": "How many changes (changes)."},
                            "q": {"type": "string", "description": "Search words (history)."},
                            "period": {"type": "string", "description": "this_month, last_month or a month like 2026-11 (budget)."},
                        },
                    },
                },
                "required": ["view"],
            },
        },
    },
]


# ════════════════════════════════════════════════════════════════
# Phase 5 and 6 tools
#
# Registered here, after the rebuild's tools, so the earlier schema list stays
# byte-stable. Each tool is a thin wrapper over its module's primitives.
# ════════════════════════════════════════════════════════════════

def _register(name: str, fn, description: str, properties: dict | None = None,
              required: list | None = None) -> None:
    """Add a tool to the dispatch table and the schema list in one place."""
    _TOOL_DISPATCH[name] = fn
    parameters = {"type": "object", "properties": properties or {}}
    if required:
        parameters["required"] = required
    TOOL_SCHEMAS.append({"type": "function", "function": {
        "name": name, "description": description, "parameters": parameters}})


def _str(description: str, enum: list | None = None) -> dict:
    out = {"type": "string", "description": description}
    if enum:
        out["enum"] = enum
    return out


def _int(description: str) -> dict:
    return {"type": "integer", "description": description}


def _num(description: str) -> dict:
    return {"type": "number", "description": description}


def _candidates(scored, label) -> list:
    return [{"id": row.id, "name": label(row)} for _score, row in scored[:3]]


# ── 5B: prospecting ──────────────────────────────────────────

_LEAD_FIELDS = ("name", "company", "role", "email", "phone", "whatsapp", "linkedin_url",
                "website", "location", "segment", "notes")


def _lead_brief(lead) -> dict:
    import pipeline
    return {"id": lead.id, "name": lead.name, "company": lead.company, "segment": lead.segment,
            "stage": pipeline.STAGE_LABELS.get(lead.stage or "new", "New"),
            "status": lead.status, "qualification_score": lead.qualification_score,
            "email": lead.email, "whatsapp": lead.whatsapp or lead.phone,
            "location": lead.location, "next_follow_up": lead.next_follow_up_at}


def add_lead(db, **fields):
    """Create a lead, or update the one the details already describe."""
    import change_log
    import leads
    with change_log.batch_scope(db, "assistant"):
        try:
            lead, deduped, change = leads.create_lead(
                db, {k: v for k, v in fields.items() if k in _LEAD_FIELDS}, source="conversation")
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    result = {**_lead_brief(lead), "deduped": deduped, "change": change}
    return result, (f"updated lead {lead.name}" if deduped else f"added lead {lead.name}")


def find_leads(db, query: str | None = None, segment: str | None = None,
               status: str | None = None, limit: int = 10, stage: str | None = None,
               view: str | None = None):
    """Read-only list of leads for the model. ``view="today"`` is the Today list: who is
    waiting for a reply, who is due a follow-up, and the rest of what needs him."""
    import leads
    import pipeline
    if view == "today":
        data = pipeline.today(db, ready_limit=limit)
        sections = [{"section": s["title"], "count": s["count"],
                     "items": [{"id": i["id"], "name": i["title"], "detail": i["sub"], "due": i.get("due")}
                               for i in s["items"][:max(1, int(limit))]]}
                    for s in data["sections"] if s["count"]]
        line = pipeline.today_line(data["counts"]) or "nothing needs you in the pipeline today"
        return {"today": sections, "summary": line, "total": data["total"]}, line
    if stage and pipeline.stage_key(stage) is None:
        msg = f"unknown stage '{stage}'. Stages: {', '.join(pipeline.STAGE_LABELS.values())}"
        return {"error": msg}, msg
    rows = leads.find_leads(db, query=query, segment=segment, status=status, limit=limit, stage=stage)
    return ({"leads": [_lead_brief(l) for l in rows], "count": len(rows)},
            f"{len(rows)} lead(s) found")


_UPDATE_LEAD_FIELDS = ("owner_name", "handle", "platform", "facebook_url", "tiktok_url", "instagram_url",
                       "followers", "origin", "message_format", "evidence_problem", "evidence_link",
                       "demo_url", "offer_url", "next_action")


def update_lead(db, lead, stage: str | None = None, reason: str | None = None,
                retry_on: str | None = None, referred_by: str | None = None, town: str | None = None,
                sector: str | None = None, whatsapp: str | None = None, **fields):
    """Move a lead to a stage, or fill in its card. Never sends anything."""
    import business_common
    import change_log
    import crm
    import leads
    import pipeline
    target, problem = _pick_lead(db, lead)
    if target is None:
        return problem
    retry = None
    if retry_on:
        retry = business_common.parse_day(retry_on)
        if retry is None:
            msg = f"could not read the date '{retry_on}'"
            return {"error": msg}, msg
    referrer = None
    if referred_by:
        referrer, scored = crm.find_client(db, referred_by)
        if referrer is None:
            if scored:
                return _ambiguous("client", referred_by, scored, _client_label)
            msg = f"no client matches '{referred_by}'"
            return {"error": msg}, msg
    changes = []
    with change_log.batch_scope(db, "assistant"):
        before = change_log.snapshot(target)
        card = {k: v for k, v in fields.items() if k in _UPDATE_LEAD_FIELDS and v not in (None, "")}
        pipeline.apply_fields(target, card)
        plain = leads._clean({"location": town, "segment": sector, "whatsapp": whatsapp})
        for key, value in plain.items():
            setattr(target, key, value)
        if referrer is not None:
            target.referred_by_client_id, target.origin = referrer.id, "referral"
        if change_log.snapshot(target) != before:
            target.updated_at = datetime.utcnow()
            changes.append(change_log.record_update(db, target, before, f"Updated lead: {target.name[:70]}"))
        if stage:
            try:
                changes += pipeline.set_stage(db, target, stage, reason=reason, retry_on=retry)["changes"]
            except ValueError as exc:
                db.rollback()
                return {"error": str(exc)}, str(exc)
        elif retry is not None or reason:
            again = change_log.snapshot(target)
            if retry is not None:
                target.next_follow_up_at = retry
            if reason and target.stage in ("later", "lost"):
                target.stage_reason = reason.strip()
            changes.append(change_log.record_update(db, target, again, f"Updated lead: {target.name[:70]}"))
        db.commit()
    changes = [c for c in changes if c]
    if not changes:
        return {**_lead_brief(target), "note": "nothing changed"}, f"nothing to change on {target.name}"
    result = {**_lead_brief(target), "stage_reason": target.stage_reason, "changes": changes}
    return result, f"{target.name} → {result['stage']}" if stage else f"updated lead {target.name}"


_register(
    "add_lead", lambda db, a: add_lead(db, **{k: a.get(k) for k in _LEAD_FIELDS if a.get(k)}),
    "Add a prospect to the lead database, or update the lead the details already describe. "
    "ONLY when Bandile names a person or business he intends to approach.",
    {
        "name": _str("The person's or business's name."),
        "company": _str("Business name, if the lead is a person."),
        "role": _str("Their role, e.g. owner."),
        "email": _str("Email address."),
        "phone": _str("Phone number as given."),
        "whatsapp": _str("WhatsApp number if different from the phone."),
        "linkedin_url": _str("LinkedIn profile URL."),
        "website": _str("Website."),
        "location": _str("Town or area."),
        "segment": _str("Free-text segment, e.g. 'lusaka pharmacies'."),
        "notes": _str("Anything else Bandile said about them."),
    },
    ["name"],
)

_register(
    "find_leads",
    lambda db, a: find_leads(db, query=a.get("query"), segment=a.get("segment"),
                             status=a.get("status"), limit=int(a.get("limit", 10)),
                             stage=a.get("stage"), view=a.get("view")),
    "List leads from the prospect database, or the pipeline's Today list. Read-only.",
    {
        "view": _str("'today' for who needs him today: replies waiting, follow-ups due, first contacts.",
                     ["today"]),
        "stage": _str("Pipeline stage, e.g. 'Contacted', 'In conversation', 'Later'."),
        "query": _str("Part of a name or company."),
        "segment": _str("Segment to filter by."),
        "status": _str("Lead status.", ["new", "qualified", "disqualified", "contacted",
                                         "replied", "converted", "lost"]),
        "limit": _int("How many to return (default 10)."),
    },
)


# ── 5C: clients, deals, communications ───────────────────────

def _ambiguous(kind: str, fragment: str, scored, label):
    return ({"ambiguous": True, "candidates": _candidates(scored, label)},
            f"{len(scored)} {kind}s could match '{fragment}' — ask which")


def _client_label(c) -> str:
    return f"{c.name} ({c.company})" if c.company and c.company != c.name else c.name


def crm_lookup(db, query: str, kind: str = "any"):
    """Read-only lookup of a client, contact, deal or project by name."""
    import crm
    kind = kind if kind in ("client", "contact", "deal", "project", "any") else "any"
    candidates = []
    if kind in ("client", "any"):
        client, scored = crm.find_client(db, query)
        if client is not None:
            return {"kind": "client", "client": crm.client_detail(db, client)}, f"client {client.name}"
        candidates += [{"kind": "client", "id": c.id, "name": _client_label(c)} for _s, c in scored[:3]]
    if kind in ("deal", "any"):
        deal, scored = crm.find_deal(db, query)
        if deal is not None:
            return {"kind": "deal", "deal": crm.serialize_deal(db, deal)}, f"deal {deal.title}"
        candidates += [{"kind": "deal", "id": d.id, "name": d.title} for _s, d in scored[:3]]
    if kind in ("project", "any"):
        project, scored = crm.find_project(db, query)
        if project is not None:
            return {"kind": "project", "project": crm.serialize_project(db, project)}, f"project {project.title}"
        candidates += [{"kind": "project", "id": p.id, "name": p.title} for _s, p in scored[:3]]
    if kind in ("contact", "any"):
        contact, scored = crm.find_contact(db, query)
        if contact is not None:
            client = db.query(models.Client).filter(models.Client.id == contact.client_id).first()
            return ({"kind": "contact", "contact": crm.serialize_contact(contact),
                     "client_name": client.name if client else None}, f"contact {contact.name}")
        candidates += [{"kind": "contact", "id": c.id, "name": c.name} for _s, c in scored[:3]]
    if candidates:
        return {"ambiguous": True, "candidates": candidates}, f"{len(candidates)} records could match '{query}'"
    return {"found": False, "query": query}, f"nothing in the CRM matches '{query}'"


def log_communication(db, who: str, summary: str, channel: str = "whatsapp",
                      direction: str = "out", when: str | None = None):
    """Log a conversation with a client, or with a lead when no client matches."""
    import business_common
    import change_log
    import crm
    import leads
    occurred = None
    if when:
        day = business_common.parse_day(when, past=True)
        if day is None:
            return {"error": f"could not read the date '{when}'"}, f"could not read the date '{when}'"
        if day != user_clock.today():
            occurred = datetime(day.year, day.month, day.day, 12, 0, 0)
    client, client_scored = crm.find_client(db, who)
    lead = None
    if client is None:
        if client_scored:
            return _ambiguous("client", who, client_scored, _client_label)
        lead, lead_scored = leads.pick_lead(db, who)
        if lead is None:
            if lead_scored:
                return _ambiguous("lead", who, lead_scored, lambda l: l.name)
            return {"error": f"no client or lead matches '{who}'"}, f"no client or lead matches '{who}'"
    if lead is not None and (summary or "").strip():
        # A lead's thread drives its stage: their message is a reply, his is a contact.
        import pipeline
        with change_log.batch_scope(db, "assistant"):
            if direction == "in":
                moved = leads.log_reply(db, lead, summary, channel)
            else:
                moved = pipeline.record_contact(db, lead, text=summary, channel=channel, when=occurred,
                                                source="conversation")
            db.commit()
        result = {"with": lead.name, "channel": channel if channel in crm.CHANNELS else "other",
                  "direction": "in" if direction == "in" else "out", "summary": summary.strip(),
                  "lead_id": lead.id, "stage": moved["stage_label"], "changes": moved["changes"]}
        return result, f"logged {result['channel']} with {lead.name} ({moved['stage_label']})"
    with change_log.batch_scope(db, "assistant"):
        try:
            result = crm.log_communication(db, client=client, lead=lead, channel=channel,
                                           direction=direction, summary=summary,
                                           occurred_at=occurred, source="conversation")
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    return result, f"logged {result['channel']} with {result['with']}"


def update_deal(db, deal: str | None = None, client: str | None = None, stage: str | None = None,
                amount: float | None = None, currency: str | None = None,
                expected_close: str | None = None, lost_reason: str | None = None,
                create: bool = False):
    """Update a deal, or create it when ``create`` is true and nothing matches."""
    import business_common
    import change_log
    import crm
    close = None
    if expected_close:
        close = business_common.parse_day(expected_close)
        if close is None:
            msg = f"could not read the date '{expected_close}'"
            return {"error": msg}, msg
    owner = None
    if client:
        owner, scored = crm.find_client(db, client)
        if owner is None:
            if scored:
                return _ambiguous("client", client, scored, _client_label)
            return {"error": f"no client matches '{client}'"}, f"no client matches '{client}'"
    found, scored = crm.find_deal(db, deal, owner) if deal else (None, [])
    if found is None and owner is not None and not deal and not create:
        open_deals = db.query(models.Deal).filter(
            models.Deal.client_id == owner.id, models.Deal.stage.notin_(("won", "lost"))).all()
        if len(open_deals) == 1:
            found = open_deals[0]
        elif open_deals:
            scored = [(1.0, d) for d in open_deals]
    with change_log.batch_scope(db, "assistant"):
        try:
            if found is not None:
                result = crm.update_deal(db, found, stage=stage, amount=amount, currency=currency,
                                         expected_close=close, lost_reason=lost_reason)
                verb = "updated"
            elif scored and not create:
                return _ambiguous("deal", deal or client or "", scored, lambda d: d.title)
            elif create:
                if owner is None:
                    msg = "a new deal needs a client that is already on file"
                    return {"error": msg}, msg
                result = crm.create_deal(db, owner, deal or f"{owner.name} deal", amount, currency,
                                         stage=stage or "lead", expected_close=close)
                verb = "created"
            else:
                msg = f"no deal matches '{deal or client or ''}'"
                return {"error": msg}, msg
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    summary = f"deal '{result['title']}' {verb} — {result['stage']}"
    if result.get("project"):
        summary += f"; project '{result['project']['title']}' created"
    return result, summary


def add_contact(db, client: str, name: str, role: str | None = None, email: str | None = None,
                phone: str | None = None, whatsapp: str | None = None, is_primary: bool = False):
    import change_log
    import crm
    owner, scored = crm.find_client(db, client)
    if owner is None:
        if scored:
            return _ambiguous("client", client, scored, _client_label)
        return {"error": f"no client matches '{client}'"}, f"no client matches '{client}'"
    with change_log.batch_scope(db, "assistant"):
        try:
            result = crm.add_contact(db, owner, name=name, role=role, email=email, phone=phone,
                                     whatsapp=whatsapp, is_primary=bool(is_primary))
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    return result, f"added contact {result['name']} at {owner.name}"


_register(
    "crm_lookup", lambda db, a: crm_lookup(db, query=a.get("query", ""), kind=a.get("kind", "any")),
    "Look up a client, contact, deal or project by name. Read-only. Returns the full record "
    "for one clear match and candidates otherwise.",
    {"query": _str("Name or part of it."),
     "kind": _str("What to look for (default any).", ["client", "contact", "deal", "project", "any"])},
    ["query"],
)

_register(
    "log_communication",
    lambda db, a: log_communication(db, who=a.get("who", ""), summary=a.get("summary", ""),
                                    channel=a.get("channel", "whatsapp"),
                                    direction=a.get("direction", "out"), when=a.get("when")),
    "Record a conversation Bandile had with a client (or a lead): a call, meeting, message. "
    "ONLY when he states that it happened.",
    {"who": _str("Client or lead name, or part of it."),
     "summary": _str("One or two lines on what was said."),
     "channel": _str("How (default whatsapp).", ["whatsapp", "email", "call", "meeting", "linkedin", "other"]),
     "direction": _str("out when Bandile reached out, in when they did (default out).", ["out", "in"]),
     "when": _str("When it happened, e.g. 'yesterday', '12 May'. Default now.")},
    ["who", "summary"],
)

_register(
    "update_deal",
    lambda db, a: update_deal(db, deal=a.get("deal"), client=a.get("client"), stage=a.get("stage"),
                              amount=a.get("amount"), currency=a.get("currency"),
                              expected_close=a.get("expected_close"), lost_reason=a.get("lost_reason"),
                              create=bool(a.get("create", False))),
    "Change a deal's stage, amount or expected close date. ONLY when Bandile states the "
    "change; never move a stage on your own assessment. Set create true only when he "
    "explicitly describes a new deal (the client must already exist).",
    {"deal": _str("Deal title, part of it, or its id."),
     "client": _str("The client the deal belongs to."),
     "stage": _str("New stage.", ["lead", "proposal", "negotiation", "won", "lost"]),
     "amount": _num("Deal amount."),
     "currency": _str("ZMW or USD (default ZMW)."),
     "expected_close": _str("Expected close date as he said it."),
     "lost_reason": _str("Why it was lost."),
     "create": {"type": "boolean", "description": "Create the deal when none matches."}},
)

_register(
    "add_contact",
    lambda db, a: add_contact(db, client=a.get("client", ""), name=a.get("name", ""), role=a.get("role"),
                              email=a.get("email"), phone=a.get("phone"), whatsapp=a.get("whatsapp"),
                              is_primary=bool(a.get("is_primary", False))),
    "Add a person at a client. ONLY when Bandile names a new contact for a client on file.",
    {"client": _str("Client name or part of it."), "name": _str("The contact's name."),
     "role": _str("Their role."), "email": _str("Email."), "phone": _str("Phone as given."),
     "whatsapp": _str("WhatsApp number if different."),
     "is_primary": {"type": "boolean", "description": "True if this is now the main contact."}},
    ["client", "name"],
)


# ── 5C: payments and the CRM summary ─────────────────────────

def _resolve_deal(db, owner, deal):
    """The deal a payment belongs to: the one named, or the client's only deal."""
    import crm
    if deal:
        found, _scored = crm.find_deal(db, deal, owner)
        return found
    rows = db.query(models.Deal).filter(
        models.Deal.client_id == owner.id, models.Deal.stage != "lost").all()
    return rows[0] if len(rows) == 1 else None


def record_payment(db, client: str, amount: float, currency: str | None = None, status: str = "paid",
                   due_date: str | None = None, title: str | None = None,
                   due_trigger: str | None = None, deal: str | None = None):
    """Record money received from (paid) or owed by (due) a client. A due payment has a
    date, or a milestone it waits for (``due_trigger``), or neither; never an invented date."""
    import business_common
    import change_log
    import crm
    owner, scored = crm.find_client(db, client)
    if owner is None:
        if scored:
            return _ambiguous("client", client, scored, _client_label)
        return {"error": f"no client matches '{client}'"}, f"no client matches '{client}'"
    status = "due" if str(status or "paid").lower() == "due" else "paid"
    due = None
    if due_date:
        due = business_common.parse_day(due_date)
        if due is None:
            if status == "due" and not due_trigger and crm.milestone_key(due_date):
                due_trigger = due_date          # "on go-live" given as the date: it is a milestone
            else:
                msg = f"could not read the date '{due_date}'"
                return {"error": msg}, msg
    import main
    cur = main._normalise_currency(currency) if currency else (owner.currency or models.default_currency())
    with change_log.batch_scope(db, "assistant"):
        try:
            if status == "paid":
                # The same money said twice in one turn (once here, once to the ledger) is
                # one payment: hand back the one already written.
                import finance
                minor = finance.float_to_minor(amount or 0)
                same = finance._same_batch_payment(db, owner.id, minor, cur) if minor > 0 else None
                if same is not None:
                    result = {**crm.serialize_payment(db, same), "already_recorded": True, "client_name": owner.name}
                    return result, f"{crm.money_label(same.amount, same.currency)} from {owner.name} was already recorded this turn"
            # A payment recorded earlier in this same turn is a separate statement, not an
            # invoice this one settles.
            this_turn = {c["record_id"] for c in change_log.current_batch_changes(db)
                         if c["table"] == "payments" and c["action"] == "create"}
            existing = (crm.find_open_payment(db, owner.id, float(amount or 0), cur, exclude_ids=this_turn)
                        if status == "paid" else None)
            if existing is not None:
                # He was already invoiced for this: settle that payment, do not add a second.
                result = crm.mark_paid(db, existing)
                result["settled_existing"] = True
            else:
                result = crm.record_payment(db, owner, amount, cur, status=status, title=title,
                                            due_date=due, due_trigger=due_trigger,
                                            deal=_resolve_deal(db, owner, deal))
        except (ValueError, TypeError) as exc:
            return {"error": str(exc)}, str(exc)
        crm.refresh_statuses(db)
        db.commit()
    label = crm.money_label(result["amount"], result["currency"])
    result["client_name"] = owner.name
    if status == "paid":
        return result, f"{label} received from {owner.name}"
    when = f" on {due.isoformat()}" if due else (f" on {result['due_trigger']}" if result.get("due_trigger") else "")
    return result, f"{label} due from {owner.name}{when}"


def crm_summary(db):
    import crm
    crm.housekeeping(db)
    result = crm.summary(db)
    p = result["payments"]
    return result, (f"{result['clients']['active']} active client(s), "
                    f"${p['overdue_usd']:,.0f} overdue, ${result['mrr']['total_usd']:,.0f} MRR")


_register(
    "record_payment",
    lambda db, a: record_payment(db, client=a.get("client", ""), amount=a.get("amount"),
                                 currency=a.get("currency"), status=a.get("status", "paid"),
                                 due_date=a.get("due_date"), title=a.get("title"),
                                 due_trigger=a.get("due_trigger"), deal=a.get("deal")),
    "Record money a client has paid (status paid, which also logs the revenue) or owes "
    "(status due). ONLY when Bandile states a payment or an amount owed for a named client. "
    "A due payment takes a due_date, or a due_trigger when it is due at an event rather "
    "than on a date ('on go-live'). Never invent a date.",
    {"client": _str("Client name or part of it."), "amount": _num("The amount."),
     "currency": _str("ZMW or USD (default: the client's currency)."),
     "status": _str("paid when the money arrived, due when it is owed (default paid).", ["paid", "due"]),
     "due_date": _str("When it is due, as he said it (for status due)."),
     "due_trigger": _str("The event it is due at when there is no date, e.g. 'go-live'."),
     "title": _str("What it is for, e.g. 'Deposit'."),
     "deal": _str("The deal it belongs to, if the client has more than one.")},
    ["client", "amount"],
)

_register(
    "crm_summary", lambda db, a: crm_summary(db),
    "Clients, deals by stage, what is due and overdue, monthly recurring revenue and client "
    "health, in one picture. Read-only.",
)


def _check_payment_overdue(db, params):
    """True when any open client payment is more than ``days`` days past its due date."""
    days = int(params.get("days", 14))
    cutoff = user_clock.today() - timedelta(days=days)
    return db.query(models.Payment).filter(
        models.Payment.status.in_(("due", "overdue")), models.Payment.due_date.isnot(None),
        models.Payment.due_date < cutoff).first() is not None


_RULE_CHECKS["payment_overdue"] = _check_payment_overdue


# ── 5B: qualification, drafts, the approval gate, follow-ups ─

def _pick_lead(db, ref):
    """(lead, error_result). Resolves an id or a name fragment; never guesses."""
    import leads
    lead, scored = leads.pick_lead(db, ref)
    if lead is not None:
        return lead, None
    if scored:
        return None, _ambiguous("lead", str(ref), scored, lambda l: f"{l.name} ({l.company})" if l.company else l.name)
    return None, ({"error": f"no lead matches '{ref}'"}, f"no lead matches '{ref}'")


def qualify_leads(db, lead_ids: list | None = None, segment: str | None = None):
    """Score leads against the ideal customer profile (at most 20 per call)."""
    import change_log
    import leads
    if lead_ids:
        ids = [int(i) for i in lead_ids]
    elif segment:
        ids = [l.id for l in db.query(models.Lead).filter(
            models.Lead.segment == leads.normalise_segment(segment), models.Lead.status == "new",
        ).order_by(models.Lead.id).limit(leads.QUALIFY_MAX).all()]
    else:
        return {"error": "give lead_ids or a segment"}, "give lead_ids or a segment"
    with change_log.batch_scope(db, "assistant"):
        try:
            results = leads.qualify(db, ids)
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    qualified = sum(1 for r in results if r.get("outcome") == "qualified")
    disqualified = sum(1 for r in results if r.get("outcome") == "disqualified")
    shaped = [{"lead_id": r["lead_id"], "name": r.get("name"), "qualification_score": r.get("score"),
               "status": r.get("status"), "fit": r.get("fit"), "reasons": r.get("reasons"),
               "disqualifiers": r.get("disqualifiers"), "suggested_angle": r.get("suggested_angle"),
               "error": r.get("error"), "skipped_llm": r.get("skipped_llm")} for r in results]
    result = {"results": shaped, "qualified": qualified, "disqualified": disqualified,
              "changes": [r["change"] for r in results if r.get("change")]}
    if results and all(r.get("skipped_llm") for r in results):
        result["note"] = "No AI key is configured, so only the basic score was computed and nothing changed."
        return result, f"scored {len(results)} lead(s) without AI — nothing changed"
    return result, f"qualified {qualified} of {len(results)} ({disqualified} disqualified)"


def draft_outreach(db, lead, channel: str, brief: str | None = None, message_id: int | None = None):
    """Draft (or revise) a message to a lead. Never sends."""
    import change_log
    import llm as _llm
    import outreach
    target, problem = _pick_lead(db, lead)
    if target is None:
        return problem
    with change_log.batch_scope(db, "assistant"):
        try:
            result = outreach.draft(db, target, channel, brief,
                                    message_id=int(message_id) if message_id else None)
        except _llm.AIUnavailable:
            msg = "drafting needs the AI key, which is not configured"
            return {"error": msg}, msg
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    out = {"message_id": result["id"], "lead": target.name, "channel": result["channel"],
           "subject": result["subject"], "body": result["body"], "version": result["version"],
           "status": "draft — not sent", "changes": result["changes"],
           "next_step": "Show Bandile the draft. It is sent only when he taps Approve & send or says to send it."}
    return out, f"drafted {result['channel']} to {target.name} (v{result['version']})"


def request_send(db, message_id: int):
    """Ask for approval to send a draft. Sends nothing: it registers a pending action."""
    import outreach
    message = db.query(models.OutreachMessage).filter(
        models.OutreachMessage.id == int(message_id or 0)).first()
    if message is None:
        return {"error": f"message {message_id} not found"}, f"message {message_id} not found"
    try:
        pending = outreach.request_send(db, message)
    except ValueError as exc:
        return {"error": str(exc)}, str(exc)
    pending["next_step"] = ("Nothing has been sent. Ask Bandile for a plain yes. Call confirm_action "
                            "only after he answers, in a later turn — never in this one.")
    return pending, f"awaiting your yes: {pending['summary']}"


def set_follow_up(db, lead, date_text: str, reason: str | None = None):
    """Create or move the follow-up task for a lead."""
    import business_common
    import change_log
    import leads
    target, problem = _pick_lead(db, lead)
    if target is None:
        return problem
    due = business_common.parse_day(date_text)
    if due is None:
        msg = f"could not read the date '{date_text}'"
        return {"error": msg}, msg
    with change_log.batch_scope(db, "assistant"):
        todo, change = leads.set_follow_up(db, target, due, reason)
        db.commit()
    return ({"lead": target.name, "todo_id": todo.id, "follow_up_on": due, "change": change},
            f"follow-up with {target.name} on {due.isoformat()}")


_register(
    "qualify_leads",
    lambda db, a: qualify_leads(db, lead_ids=a.get("lead_ids"), segment=a.get("segment")),
    "Score leads against the ideal customer profile (at most 20 per call). ONLY when Bandile "
    "asks to qualify leads or asks which leads are worth pursuing.",
    {"lead_ids": {"type": "array", "items": {"type": "integer"}, "description": "Lead ids (at most 20)."},
     "segment": _str("Or a segment: its first 20 unqualified leads.")},
)

_register(
    "draft_outreach",
    lambda db, a: draft_outreach(db, lead=a.get("lead", ""), channel=a.get("channel", "whatsapp"),
                                 brief=a.get("brief"), message_id=a.get("message_id")),
    "Draft a message to a lead, or revise a draft when given its message_id. It only ever "
    "creates a draft; it never sends.",
    {"lead": _str("Lead name, part of it, or the lead id."),
     "channel": _str("Where it will be sent.", ["whatsapp", "email", "linkedin", "call", "other"]),
     "brief": _str("What Bandile asked for, e.g. 'intro, mention the bakery site' or 'shorter'."),
     "message_id": _int("The draft to revise. Omit for a new draft.")},
    ["lead", "channel"],
)

_register(
    "request_send",
    lambda db, a: request_send(db, message_id=a.get("message_id")),
    "Register a request to send a drafted message. This sends NOTHING: it creates a pending "
    "action. Ask Bandile for a plain yes and call confirm_action only after he gives it, in "
    "a later turn.",
    {"message_id": _int("The draft's message id.")},
    ["message_id"],
)

_register(
    "set_follow_up",
    lambda db, a: set_follow_up(db, lead=a.get("lead", ""), date_text=a.get("date", ""), reason=a.get("reason")),
    "Set or move the follow-up reminder for a lead. ONLY when Bandile says when to chase them.",
    {"lead": _str("Lead name, part of it, or the lead id."),
     "date": _str("When, as he said it: 'Friday', '12 May', 'in 3 days'."),
     "reason": _str("What the follow-up is about. Optional.")},
    ["lead", "date"],
)


# ── 5B: replies, conversion, the stalled-outreach alert ──────

def log_lead_reply(db, lead, summary: str, channel: str | None = None):
    """Record that a lead answered."""
    import change_log
    import leads
    target, problem = _pick_lead(db, lead)
    if target is None:
        return problem
    with change_log.batch_scope(db, "assistant"):
        result = leads.log_reply(db, target, summary, channel)
        db.commit()
    return ({"lead": target.name, "status": result["status"], "reply": (summary or "").strip(),
             "changes": result["changes"]}, f"{target.name} replied — follow-up closed")


def convert_lead(db, lead):
    """Turn a lead into a client."""
    import change_log
    import leads
    target, problem = _pick_lead(db, lead)
    if target is None:
        return problem
    with change_log.batch_scope(db, "assistant"):
        result = leads.convert(db, target)
        db.commit()
    out = {"lead": target.name, "client_id": result["client"]["id"], "client": result["client"]["name"],
           "already_converted": bool(result.get("already_converted")), "changes": result["changes"]}
    if out["already_converted"]:
        return out, f"{target.name} is already a client"
    return out, f"{target.name} is now a client"


_register(
    "log_lead_reply",
    lambda db, a: log_lead_reply(db, lead=a.get("lead", ""), summary=a.get("summary", ""), channel=a.get("channel")),
    "Record that a lead replied. ONLY when Bandile reports the reply.",
    {"lead": _str("Lead name, part of it, or the lead id."),
     "summary": _str("What they said, in a line."),
     "channel": _str("Where they replied.", ["whatsapp", "email", "linkedin", "call", "other"])},
    ["lead", "summary"],
)

_register(
    "convert_lead",
    lambda db, a: convert_lead(db, lead=a.get("lead", "")),
    "Turn a lead into a client. ONLY on an explicit statement that they are now a client, "
    "have signed or have paid.",
    {"lead": _str("Lead name, part of it, or the lead id.")},
    ["lead"],
)


def _check_no_outreach_sent(db, params):
    """True when at least ``min_qualified`` leads are qualified and nothing has been sent
    in the last ``window_days`` days."""
    window = int(params.get("window_days", 7))
    minimum = int(params.get("min_qualified", 3))
    qualified = db.query(models.Lead).filter(models.Lead.status == "qualified").count()
    if qualified < minimum:
        return False
    since = datetime.utcnow() - timedelta(days=window)
    return db.query(models.OutreachMessage).filter(
        models.OutreachMessage.direction == "out", models.OutreachMessage.status == "sent",
        models.OutreachMessage.sent_at >= since).first() is None


_RULE_CHECKS["no_outreach_sent"] = _check_no_outreach_sent


# ── 5E: project portfolio ────────────────────────────────────

def _pick_project(db, ref):
    import crm
    project, scored = crm.find_project(db, ref)
    if project is not None:
        return project, None
    if scored:
        return None, _ambiguous("project", str(ref), scored, lambda p: p.title)
    return None, ({"error": f"no project matches '{ref}'"}, f"no project matches '{ref}'")


def portfolio_review(db, include_paused: bool = True):
    """The ranked portfolio. Read-only, except that it files pause suggestions."""
    import change_log
    import portfolio
    with change_log.batch_scope(db, "assistant"):
        result = portfolio.full_review(db, include_paused=bool(include_paused))

    def line(e):
        p = e["project"]
        return {"project_id": p["id"], "title": p["title"], "client": p["client_name"],
                "status": p["status"], "rank": e["rank"], "recommendation": e["recommendation"],
                "attention_score": e["attention"]["score"], "bottleneck": e["bottleneck"],
                "due_date": p["due_date"], "next_action": p["next_action"]}

    shaped = {
        "ranked": [line(e) for e in result["ranked"]],
        "paused": [line(e) for e in result["paused"]],
        "pause_suggestions_waiting": [s["payload"].get("title") for s in result["pause_suggestions"]],
        "totals": result["totals"],
        "note": "Recommendations are advice. Nothing is paused until Bandile taps or says so.",
    }
    focus_n = sum(1 for e in result["ranked"] if e["recommendation"] == "focus")
    return shaped, (f"{focus_n} focus, {result['totals']['blocked']} blocked, "
                    f"{len(result['pause_suggestions'])} pause suggestion(s) waiting")


def update_project(db, project=None, create: bool = False, title: str | None = None,
                   kind: str | None = None, client: str | None = None, status: str | None = None,
                   priority: int | None = None, expected_value: float | None = None,
                   currency: str | None = None, due_date: str | None = None,
                   effort_hours_week: float | None = None, next_action: str | None = None,
                   blocked_reason: str | None = None, explicit: bool = False):
    """Create or change a project. Pausing needs ``explicit`` (Bandile literally said pause)."""
    import business_common
    import change_log
    import crm
    import portfolio
    if status == "paused" and not explicit:
        msg = "pausing needs a tap or an explicit 'pause X'"
        return {"error": msg}, msg
    due = None
    if due_date:
        due = business_common.parse_day(due_date)
        if due is None:
            msg = f"could not read the date '{due_date}'"
            return {"error": msg}, msg
    owner = None
    if client:
        owner, scored = crm.find_client(db, client)
        if owner is None:
            if scored:
                return _ambiguous("client", client, scored, _client_label)
            return {"error": f"no client matches '{client}'"}, f"no client matches '{client}'"
    fields = dict(kind=kind, priority=priority, expected_value=expected_value, currency=currency,
                  due_date=due, effort_hours_week=effort_hours_week, next_action=next_action)
    with change_log.batch_scope(db, "assistant"):
        try:
            if create:
                name = (title or (project if isinstance(project, str) else "") or "").strip()
                result = portfolio.create_project(
                    db, title=name, client=owner, status=status or "active",
                    **{**fields, "kind": kind or ("client" if owner else "internal")})
                verb = "created"
            else:
                target, problem = _pick_project(db, project or "")
                if target is None:
                    return problem
                result = portfolio.update_project(db, target, title=title, client=owner, status=status,
                                                  blocked_reason=blocked_reason, **fields)
                verb = "updated"
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    return result, f"project '{result['title']}' {verb} — {result['status']}"


def log_project_update(db, project, text: str, kind: str = "note"):
    import change_log
    import portfolio
    target, problem = _pick_project(db, project)
    if target is None:
        return problem
    with change_log.batch_scope(db, "assistant"):
        try:
            result = portfolio.log_update(db, target, text, kind or "note")
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    return result, f"logged {result['kind']} on {target.title}"


_register(
    "portfolio_review",
    lambda db, a: portfolio_review(db, include_paused=bool(a.get("include_paused", True))),
    "Rank every live project by how much attention it deserves, with the bottleneck on each "
    "and which to focus on, maintain, pause or close. Use it for 'what should I work on this "
    "week' and 'what should I pause'.",
    {"include_paused": {"type": "boolean", "description": "Also list paused projects (default true)."}},
)

_register(
    "update_project",
    lambda db, a: update_project(
        db, project=a.get("project"), create=bool(a.get("create", False)), title=a.get("title"),
        kind=a.get("kind"), client=a.get("client"), status=a.get("status"), priority=a.get("priority"),
        expected_value=a.get("expected_value"), currency=a.get("currency"), due_date=a.get("due_date"),
        effort_hours_week=a.get("effort_hours_week"), next_action=a.get("next_action"),
        blocked_reason=a.get("blocked_reason"), explicit=bool(a.get("explicit", False))),
    "Change a project, or create one when create is true. ONLY when Bandile states the "
    "change or announces a new project. Status 'paused' is refused unless explicit is true, "
    "and explicit may be true only when he literally said to pause that project.",
    {"project": _str("Project title, part of it, or its id."),
     "create": {"type": "boolean", "description": "Create a new project (give title)."},
     "title": _str("Title (for a new project, or to rename)."),
     "kind": _str("client or internal.", ["client", "internal"]),
     "client": _str("Client the project is for."),
     "status": _str("New status.", ["planned", "active", "paused", "delivered", "closed", "cancelled"]),
     "priority": _int("1 (highest) to 5."),
     "expected_value": _num("What it is worth."),
     "currency": _str("ZMW or USD (default ZMW)."),
     "due_date": _str("Due date as he said it."),
     "effort_hours_week": _num("Hours a week it takes."),
     "next_action": _str("The next concrete step."),
     "blocked_reason": _str("What it is blocked on. An empty string clears the block."),
     "explicit": {"type": "boolean", "description": "True only if he literally said to pause it."}},
)

_register(
    "log_project_update",
    lambda db, a: log_project_update(db, project=a.get("project", ""), text=a.get("text", ""), kind=a.get("kind", "note")),
    "Log progress on a project: what shipped, a milestone, a blocker or that it is unblocked. "
    "ONLY when Bandile reports it.",
    {"project": _str("Project title, part of it, or its id."),
     "text": _str("What happened, in a line."),
     "kind": _str("note (default), milestone, blocker or unblocked.", ["note", "milestone", "blocker", "unblocked"])},
    ["project", "text"],
)


def _check_projects_blocked(db, params):
    """True when at least ``min`` active projects have a blocked reason."""
    minimum = int(params.get("min", 2))
    rows = db.query(models.Project).filter(models.Project.status == "active").all()
    return sum(1 for p in rows if (p.blocked_reason or "").strip()) >= minimum


_RULE_CHECKS["projects_blocked"] = _check_projects_blocked


# ── 5A: standing research objectives and dismissing findings ─

def schedule_research(db, objective: str, cadence_days: int = 14, max_opportunities: int = 3):
    """Make research on an objective recur (or change how often it does)."""
    import change_log
    from market_intel import objectives
    with change_log.batch_scope(db, "assistant"):
        try:
            result = objectives.schedule(db, objective, cadence_days, max_opportunities)
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    return result, f"research scheduled every {result['cadence_days']} days"


def dismiss_research_finding(db, finding_id: int, reason: str | None = None):
    """Mark a surfaced finding as not worth pursuing."""
    import change_log
    from market_intel.agent import dismiss_finding
    with change_log.batch_scope(db, "assistant"):
        result = dismiss_finding(db, int(finding_id or 0), reason)
        if result.get("error"):
            return result, result["error"]
        db.commit()
    out = {"finding_id": result["id"], "problem": result["problem"], "status": result["status"],
           "reason": result.get("dismissed_reason"), "change": result.get("change")}
    if result.get("already_dismissed"):
        return out, f"finding {result['id']} was already dismissed"
    return out, f"finding {result['id']} dismissed"


_register(
    "schedule_research",
    lambda db, a: schedule_research(db, objective=a.get("objective", ""),
                                    cadence_days=int(a.get("cadence_days", 14) or 14),
                                    max_opportunities=int(a.get("max_opportunities", 3) or 3)),
    "Make research on an objective recur every cadence_days. ONLY when Bandile explicitly "
    "asks for research to repeat (e.g. 'keep researching X every two weeks'). NEVER on your "
    "own initiative and never as a side effect of a one-off research run.",
    {"objective": _str("The research objective, as a full question."),
     "cadence_days": _int("How often, in days (default 14)."),
     "max_opportunities": _int("How many opportunities to surface per run (default 3).")},
    ["objective"],
)

_register(
    "dismiss_research_finding",
    lambda db, a: dismiss_research_finding(db, finding_id=a.get("finding_id"), reason=a.get("reason")),
    "Mark a surfaced research finding as not worth pursuing. ONLY when Bandile explicitly "
    "says a specific finding is not worth it (e.g. 'drop finding 12', 'that one is not for "
    "me'). NEVER on your own judgement of the finding.",
    {"finding_id": _int("The id of the finding to dismiss."),
     "reason": _str("Why, in his words. Optional.")},
    ["finding_id"],
)


# ── 6B: agents ───────────────────────────────────────────────

def _agent_spec(key: str):
    import agents
    agents.load_all()
    key = (key or "").strip().lower().replace(" ", "_").replace("-", "_")
    if key in agents.REGISTRY:
        return agents.REGISTRY[key], None
    names = {s.name.lower(): s for s in agents.REGISTRY.values()}
    if key.replace("_", " ") in names:
        return names[key.replace("_", " ")], None
    known = ", ".join(sorted(agents.REGISTRY))
    return None, ({"error": f"no agent called '{key}'", "agents": sorted(agents.REGISTRY)},
                  f"no agent called '{key}' (known: {known})")


def _agent_line(a: dict) -> dict:
    last = a.get("last_run") or {}
    return {"key": a["key"], "name": a["name"], "enabled": a["enabled"],
            "schedule": a["schedule"]["effective"], "last_run_at": last.get("at"),
            "last_status": last.get("status"), "last_summary": last.get("summary"),
            "runs": a["runs_count"], "cost_usd_this_month": a["cost_usd_month"]}


def agent_status(db, key: str | None = None):
    """What the agents are and what they last did. Read-only."""
    import agents
    from agents import api
    agents.load_all()
    if key:
        spec, problem = _agent_spec(key)
        if spec is None:
            return problem
        detail = api.serialize_agent(db, spec)
        runs = [{"started_at": r["started_at"], "status": r["status"], "summary": r["summary"],
                 "changes": r["changes_count"], "error": r["error"]} for r in api._runs(db, key=spec.key, limit=5)]
        return {**_agent_line(detail), "description": detail["description"], "recent_runs": runs}, \
            f"{spec.name}: {detail['last_run']['status'] if detail['last_run'] else 'never run'}"
    listed = [_agent_line(a) for a in api.list_agents(db)]
    last_tick = db.query(models.JobTick).order_by(models.JobTick.id.desc()).first()
    return ({"agents": listed, "last_tick_at": last_tick.started_at if last_tick else None},
            f"{len(listed)} agent(s), {sum(1 for a in listed if a['enabled'])} enabled")


def run_agent(db, key: str):
    """Run one agent now."""
    from agents import runner
    spec, problem = _agent_spec(key)
    if spec is None:
        return problem
    db.commit()                      # the agent works in its own session: let it see this turn's writes
    outcome = runner.run_agent(spec, "manual")
    result = {"agent": spec.name, "status": outcome.get("status"), "summary": outcome.get("summary"),
              "changes_made": outcome.get("changes_count"), "error": outcome.get("error")}
    return result, f"{spec.name}: {outcome.get('summary') or outcome.get('status')}"


def set_agent_schedule(db, key: str, enabled: bool | None = None, interval_minutes: int | None = None,
                       at_time: str | None = None, weekdays: list | None = None):
    """Enable or disable an agent, or change when it runs."""
    import change_log
    from agents import api, runner
    spec, problem = _agent_spec(key)
    if spec is None:
        return problem
    fields = {k: v for k, v in {"enabled": enabled, "interval_minutes": interval_minutes,
                                "at_time": at_time, "weekdays": weekdays}.items() if v is not None}
    if not fields:
        return {"error": "nothing to change"}, "nothing to change"
    with change_log.batch_scope(db, "assistant"):
        try:
            out = runner.update_agent(db, spec, **fields)
        except (ValueError, TypeError) as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    detail = api.serialize_agent(db, spec, out["row"])
    return ({**_agent_line(detail), "change": out["change"]},
            f"{spec.name}: {'on' if detail['enabled'] else 'off'}, {detail['schedule']['effective']}")


_register(
    "agent_status", lambda db, a: agent_status(db, key=a.get("key")),
    "What the agents are, when they run and what each last did. Read-only. Use it to answer "
    "'did the research run?' or 'what did the agents do overnight?'.",
    {"key": _str("One agent's key, e.g. market_intel. Omit for all of them.")},
)

_register(
    "run_agent", lambda db, a: run_agent(db, key=a.get("key", "")),
    "Run one agent now. ONLY when Bandile explicitly asks for that agent to run. NEVER on "
    "your own initiative.",
    {"key": _str("The agent's key, e.g. portfolio_reviewer.")},
    ["key"],
)

_register(
    "set_agent_schedule",
    lambda db, a: set_agent_schedule(db, key=a.get("key", ""), enabled=a.get("enabled"),
                                     interval_minutes=a.get("interval_minutes"), at_time=a.get("at_time"),
                                     weekdays=a.get("weekdays")),
    "Enable or disable an agent, or change when it runs. ONLY on Bandile's explicit "
    "instruction. NEVER enable, disable or reschedule an agent on your own judgement.",
    {"key": _str("The agent's key."),
     "enabled": {"type": "boolean", "description": "Turn the agent on or off."},
     "interval_minutes": _int("Run every this many minutes (0 clears the override)."),
     "at_time": _str("Run once a day at this local time, HH:MM (empty clears the override)."),
     "weekdays": {"type": "array", "items": {"type": "integer"},
                  "description": "Days it may run: 0 Monday … 6 Sunday (empty list clears)."}},
    ["key"],
)


# ── 6A: applications ─────────────────────────────────────────

def _pick_application(db, ref):
    import applications
    app, scored = applications.find_application(db, ref)
    if app is not None:
        return app, None
    if scored:
        return None, _ambiguous("application", str(ref), scored, lambda a: a.name)
    return None, ({"error": f"no application matches '{ref}'"}, f"no application matches '{ref}'")


def _deadline_note(app) -> str:
    if app.deadline is None:
        return ("unknown — neither Bandile nor a pasted document has given one. Do not state a "
                "date from general knowledge; ask him for it.")
    source = {"user": "Bandile stated it", "document": "read from text he pasted"}.get(app.deadline_source, "source unknown")
    return f"{app.deadline.isoformat()} ({source})"


def add_application(db, name: str, institution: str | None = None, programme: str | None = None,
                    kind: str | None = None, deadline: str | None = None, priority: int | None = None,
                    portal_url: str | None = None):
    """Start tracking an application, or update the one the name already describes."""
    import applications
    import business_common
    import change_log
    due = None
    if deadline:
        due = business_common.parse_day(deadline)
        if due is None:
            msg = f"could not read the date '{deadline}'"
            return {"error": msg}, msg
    existing, _scored = applications.find_application(db, name or "")
    with change_log.batch_scope(db, "assistant"):
        try:
            if existing is not None:
                before = change_log.snapshot(existing)
                if institution:
                    existing.institution = institution.strip()
                if programme:
                    existing.programme = programme.strip()
                if kind in applications.KINDS:
                    existing.kind = kind
                if due is not None:
                    existing.deadline, existing.deadline_source = due, "user"
                if priority is not None:
                    existing.priority = max(1, min(3, int(priority)))
                if portal_url:
                    existing.portal_url = portal_url.strip()
                existing.updated_at = datetime.utcnow()
                change = change_log.record_update(db, existing, before, f"Updated application: {existing.name[:60]}")
                app, verb = existing, "updated"
            else:
                made = applications.create(db, name, institution=institution, programme=programme,
                                           kind=kind or "university", deadline=due,
                                           priority=priority or 2, portal_url=portal_url)
                app = db.query(models.Application).filter(models.Application.id == made["id"]).first()
                change, verb = made["change"], "added"
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    result = {"application_id": app.id, "name": app.name, "status": app.status, "deadline": app.deadline,
              "deadline_source": app.deadline_source or "unknown", "deadline_note": _deadline_note(app),
              "change": change}
    return result, f"application '{app.name}' {verb}" + (f", deadline {app.deadline.isoformat()}" if app.deadline else "")


def import_requirements(db, application, text: str):
    """Turn pasted requirements text into the application's checklist."""
    import applications
    import change_log
    import llm as _llm
    app, problem = _pick_application(db, application)
    if app is None:
        return problem
    with change_log.batch_scope(db, "assistant"):
        try:
            result = applications.import_requirements(db, app, text)
        except _llm.AIUnavailable:
            db.rollback()
            msg = "reading requirements needs the AI key, which is not configured"
            return {"error": msg}, msg
        except ValueError as exc:
            db.rollback()
            return {"error": str(exc)}, str(exc)
        db.commit()
    result["deadline_note"] = _deadline_note(app)
    summary = f"{result['created']} requirement(s) added"
    if result["updated"]:
        summary += f", {result['updated']} updated"
    if result["deadline_set"]:
        summary += f", deadline {app.deadline.strftime('%d %b %Y')} from the text"
    if result["dates_dropped"]:
        summary += f", {result['dates_dropped']} date(s) left out (not found in the text)"
    return result, summary


def update_requirement(db, application, requirement: str, status: str | None = None,
                       due_date: str | None = None, details: str | None = None, make_todo: bool = False):
    """Change one requirement of an application, optionally turning it into a task."""
    import applications
    import business_common
    import change_log
    app, problem = _pick_application(db, application)
    if app is None:
        return problem
    reqs = applications.requirements_of(db, app)
    target, scored = business_common.fuzzy_pick(reqs, lambda r: r.title, requirement or "")
    if target is None:
        if scored:
            return _ambiguous("requirement", requirement, scored, lambda r: r.title)
        msg = f"no requirement of {app.name} matches '{requirement}'"
        return {"error": msg, "requirements": [r.title for r in reqs]}, msg
    due = None
    if due_date:
        due = business_common.parse_day(due_date)
        if due is None:
            msg = f"could not read the date '{due_date}'"
            return {"error": msg}, msg
    with change_log.batch_scope(db, "assistant"):
        try:
            result = applications.update_requirement(db, target, status=status, due_date=due, details=details)
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        changes = [result["change"]] if result.get("change") else []
        if make_todo:
            todo = applications.make_todo(db, target)
            result["todo"] = todo["todo"]
            changes += todo.get("changes") or []
        db.commit()
    result["application"] = app.name
    result["changes"] = changes
    return result, f"{app.name}: {target.title} — {target.status.replace('_', ' ')}" + (" (task added)" if make_todo else "")


def _application_view(db, app) -> dict:
    import applications
    t = applications.timeline(db, app)
    reqs = applications.requirements_of(db, app)
    return {
        "application_id": app.id, "name": app.name, "status": app.status,
        "deadline": app.deadline, "deadline_source": app.deadline_source or "unknown",
        "deadline_note": _deadline_note(app), "days_to_deadline": t["days_to_deadline"],
        "at_risk": t["at_risk"], "requirement_counts": t["requirements"],
        "missing": [r.title for r in reqs if r.status == "missing"],
        "in_progress": [r.title for r in reqs if r.status == "in_progress"],
        "next_due": t["next_due"],
        "open_gaps": [{"gap": g.gap, "severity": g.severity} for g in applications.open_gaps(db, app)],
        "gaps_reviewed_at": app.gaps_reviewed_at,
    }


def application_status(db, application: str | None = None):
    """Where an application stands (or all of them). Read-only."""
    if application:
        app, problem = _pick_application(db, application)
        if app is None:
            return problem
        view = _application_view(db, app)
        missing = len(view["missing"])
        when = f"{view['days_to_deadline']} days to the deadline" if app.deadline else "deadline unknown"
        return view, f"{app.name}: {missing} missing, {when}"
    rows = db.query(models.Application).all()
    rows.sort(key=lambda a: (a.deadline is None, a.deadline or date.max, a.id))
    return ({"applications": [_application_view(db, a) for a in rows]},
            f"{len(rows)} application(s)")


_register(
    "add_application",
    lambda db, a: add_application(db, name=a.get("name", ""), institution=a.get("institution"),
                                  programme=a.get("programme"), kind=a.get("kind"), deadline=a.get("deadline"),
                                  priority=a.get("priority"), portal_url=a.get("portal_url")),
    "Start tracking an application (a university, scholarship, competition, programme or "
    "job), or update the one the name already describes. Pass a deadline ONLY when Bandile "
    "stated it; never supply one from your own knowledge.",
    {"name": _str("What to call it, e.g. 'Wharton'."),
     "institution": _str("The institution."), "programme": _str("The programme."),
     "kind": _str("What kind of application.", ["university", "scholarship", "competition", "programme", "job", "other"]),
     "deadline": _str("The deadline exactly as Bandile said it, e.g. '1 January'."),
     "priority": _int("1 (high) to 3 (low)."), "portal_url": _str("The application portal.")},
    ["name"],
)

_register(
    "import_requirements",
    lambda db, a: import_requirements(db, application=a.get("application", ""), text=a.get("text", "")),
    "Turn requirements text into an application's checklist. ONLY when Bandile pastes or "
    "dictates the requirements; pass his text unchanged. Never write requirements or dates "
    "from your own knowledge.",
    {"application": _str("Application name, part of it, or its id."),
     "text": _str("The pasted requirements text, verbatim.")},
    ["application", "text"],
)

_register(
    "update_requirement",
    lambda db, a: update_requirement(db, application=a.get("application", ""), requirement=a.get("requirement", ""),
                                     status=a.get("status"), due_date=a.get("due_date"), details=a.get("details"),
                                     make_todo=bool(a.get("make_todo", False))),
    "Change one requirement of an application when Bandile reports progress on it, gives "
    "it a date or asks for it to become a task.",
    {"application": _str("Application name, part of it, or its id."),
     "requirement": _str("The requirement's title or part of it."),
     "status": _str("New status.", ["missing", "in_progress", "ready", "submitted", "not_required"]),
     "due_date": _str("Its due date as Bandile said it."),
     "details": _str("Details to store (word limit, prompt, who writes it)."),
     "make_todo": {"type": "boolean", "description": "Also create a dated task for it."}},
    ["application", "requirement"],
)

_register(
    "application_status",
    lambda db, a: application_status(db, application=a.get("application")),
    "Where an application stands: deadline and where it came from, what is missing, the "
    "next thing due and open gaps. Read-only. Omit application for all of them.",
    {"application": _str("Application name, part of it, or its id.")},
)


def application_gaps(db, application, refresh: bool = False):
    """Where the profile is weak relative to an application (a cached review)."""
    import applications
    import change_log
    import llm as _llm
    app, problem = _pick_application(db, application)
    if app is None:
        return problem
    with change_log.batch_scope(db, "assistant"):
        try:
            result = applications.review_gaps(db, app, refresh=bool(refresh))
        except _llm.AIUnavailable:
            db.rollback()
            msg = "the gap review needs the AI key, which is not configured"
            return {"error": msg}, msg
        except ValueError as exc:
            db.rollback()
            return {"error": str(exc)}, str(exc)
        db.commit()
    reviewed = app.gaps_reviewed_at
    shaped = {
        "application": app.name,
        "review_last_run": reviewed.strftime("%d %b %Y %H:%M UTC") if reviewed else "never",
        "from_cache": result["cached"],
        "gaps": [{"gap": g["gap"], "severity": g["severity"], "evidence": g["evidence"],
                  "suggested_action": g["suggested_action"]} for g in result["gaps"]],
        "note": "This is the system's review, not a fact about the institution. Say when it was last run.",
    }
    if result.get("stale"):
        shaped["note"] += " The requirements have changed since; the review is out of date."
    high = sum(1 for g in result["gaps"] if g["severity"] == "high")
    return shaped, f"{app.name}: {len(result['gaps'])} open gap(s), {high} high"


_register(
    "application_gaps",
    lambda db, a: application_gaps(db, application=a.get("application", ""), refresh=bool(a.get("refresh", False))),
    "Where Bandile's profile is weak relative to an application, from the system's cached "
    "review. Relay it as the system's view and say when the review was last run. Set refresh "
    "true only when he asks for a fresh review.",
    {"application": _str("Application name, part of it, or its id."),
     "refresh": {"type": "boolean", "description": "Run the review again now."}},
    ["application"],
)


def _check_application_at_risk(db, params):
    """True when an application still being prepared has its deadline inside ``days`` days
    and requirements that are not ready."""
    days = int(params.get("days", 14))
    today = user_clock.today()
    for app in db.query(models.Application).filter(
            models.Application.status.in_(("researching", "preparing")),
            models.Application.deadline.isnot(None)).all():
        left = (app.deadline - today).days
        if left > days:
            continue
        outstanding = db.query(models.ApplicationRequirement).filter(
            models.ApplicationRequirement.application_id == app.id,
            models.ApplicationRequirement.status.in_(("missing", "in_progress"))).count()
        if outstanding:
            return True
    return False


_RULE_CHECKS["application_at_risk"] = _check_application_at_risk


# ── 5D: personal brand ───────────────────────────────────────

def brand_performance(db, platform: str | None = None, days: int = 90):
    """What the connected platforms report. Read-only; never an estimate."""
    from brand import analytics
    data = analytics.performance(db, (platform or "").strip().lower() or None, days)
    if not data["connected"]:
        msg = "No social account is connected" + (f" for {platform}" if platform else "") + ", so there are no numbers."
        return ({"connected": False, "message": msg,
                 "note": "Say that nothing is connected. Do not estimate reach, followers or engagement."},
                "no social account connected")
    row = analytics.cached_insight(db, data["platform"])
    result = {
        "connected": True, "window_days": data["days"],
        "accounts": [{"platform": a["platform"], "handle": a["handle"], "followers": a["followers"],
                      "followers_change_30_days": a["followers_delta_30d"], "last_synced_at": a["last_synced_at"],
                      "status": a["status"], "problem": a["last_error"]} for a in data["accounts"]],
        "top_posts": [{"title": t["post"]["title"], "platform": t["post"]["platform"], "format": t["post"]["kind"],
                       "views": t["views"], "impressions": t["impressions"], "engagement": t["engagement"],
                       "engagement_rate": t["engagement_rate"], "posted_at": t["posted_at"]} for t in data["top_posts"]],
        "by_format": data["by_format"], "cadence": data["cadence"],
        "posts_last_30_days": analytics.posts_last_30d(db), "target_posts_30_days": analytics.TARGET_POSTS_30D,
        "weekly_insight": row.text if row else None,
        "note": "Every number here was reported by the platform. A value that is absent was not measured: "
                "say so, never estimate it.",
    }
    return result, f"{len(data['accounts'])} account(s), {data['cadence']['posts_in_window']} post(s) in {data['days']} days"


def add_content_idea(db, title: str | None = None, angle: str | None = None, platform: str | None = None,
                     format: str | None = None, scheduled_for: str | None = None, idea_id: int | None = None):
    """Add a content idea, or update one (idea_id). A date schedules it."""
    import brand
    import business_common
    import change_log
    when = None
    if scheduled_for:
        when = business_common.parse_day(scheduled_for)
        if when is None:
            msg = f"could not read the date '{scheduled_for}'"
            return {"error": msg}, msg
    with change_log.batch_scope(db, "assistant"):
        try:
            if idea_id:
                idea = db.query(models.ContentIdea).filter(models.ContentIdea.id == int(idea_id)).first()
                if idea is None:
                    return {"error": f"idea {idea_id} not found"}, f"idea {idea_id} not found"
                result = brand.update_idea(db, idea, title=title, angle=angle, platform=platform, format=format,
                                           scheduled_for=when)
                verb = "updated"
            else:
                result = brand.create_idea(db, title or "", angle=angle, platform=platform, format=format,
                                           scheduled_for=when, source="conversation")
                verb = "added"
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    out = {"idea_id": result["id"], "title": result["title"], "status": result["status"],
           "scheduled_for": result["scheduled_for"], "platform": result["platform"], "format": result["format"],
           "change": result.get("change")}
    return out, f"idea '{result['title']}' {verb}" + (f", scheduled for {when.isoformat()}" if when else "")


def mark_posted(db, idea, url: str | None = None):
    """An idea was published."""
    import brand
    import change_log
    target, scored = brand.find_idea(db, idea)
    if target is None:
        if scored:
            return _ambiguous("idea", str(idea), scored, lambda i: i.title)
        return {"error": f"no open idea matches '{idea}'"}, f"no open idea matches '{idea}'"
    with change_log.batch_scope(db, "assistant"):
        result = brand.mark_posted(db, target, url)
        db.commit()
    out = {"idea_id": result["id"], "title": result["title"], "status": result["status"],
           "linked_to_a_stored_post": result["linked_post_id"] is not None, "changes": result["changes"]}
    return out, f"'{result['title']}' marked posted" + (" and linked to its post" if result["linked_post_id"] else "")


_register(
    "brand_performance",
    lambda db, a: brand_performance(db, platform=a.get("platform"), days=int(a.get("days", 90) or 90)),
    "What the connected social platforms report: followers, top posts, formats, posting "
    "cadence. Read-only. The only source of content numbers: when nothing is connected it "
    "says so, and you must never estimate reach, followers or engagement.",
    {"platform": _str("One platform, e.g. youtube or linkedin. Omit for all."),
     "days": _int("How far back to look (default 90).")},
)

_register(
    "add_content_idea",
    lambda db, a: add_content_idea(db, title=a.get("title"), angle=a.get("angle"), platform=a.get("platform"),
                                   format=a.get("format"), scheduled_for=a.get("scheduled_for"),
                                   idea_id=a.get("idea_id")),
    "Add a content idea, or update or reschedule one (pass idea_id). ONLY when Bandile "
    "labels something an idea for content, or asks to schedule a post.",
    {"title": _str("The idea in a line."), "angle": _str("The angle or hook."),
     "platform": _str("Where it would go, e.g. youtube, linkedin."),
     "format": _str("What it is.", ["short", "video", "post", "article", "thread"]),
     "scheduled_for": _str("The day to post it, as he said it."),
     "idea_id": _int("An existing idea to update or reschedule.")},
)

_register(
    "mark_posted",
    lambda db, a: mark_posted(db, idea=a.get("idea", ""), url=a.get("url")),
    "Mark a content idea as posted. ONLY when Bandile says he has posted it.",
    {"idea": _str("The idea's title, part of it, or its id."),
     "url": _str("The post's URL, if he gave it.")},
    ["idea"],
)


# ── 6D: reminders and notification settings ──────────────────

def _when_label(send_at, now_local) -> str:
    """'17:00', 'tomorrow 09:00' or 'Fri 14 Nov 09:00' in local time."""
    from agents import schedule
    local = schedule.to_local(send_at)
    clock = local.strftime("%H:%M")
    gap = (local.date() - now_local.date()).days
    if gap == 0:
        return clock
    if gap == 1:
        return f"tomorrow {clock}"
    return f"{local.strftime('%a')} {local.day} {local.strftime('%b')} {clock}"


def set_reminder(db, text: str, when: str):
    """Queue a reminder for a moment. Sent by the reminder courier, to whichever channel is on."""
    import business_common
    import change_log
    import notify
    from agents import schedule
    text = (text or "").strip()
    if not text:
        return {"error": "a reminder needs something to say"}, "a reminder needs something to say"
    now_local = schedule.to_local(datetime.utcnow())
    send_at = business_common.parse_when(when, now_local)
    if send_at is None:
        msg = f"could not read '{when}' as a time that is still to come"
        return {"error": msg}, msg
    label = _when_label(send_at, now_local)
    with change_log.batch_scope(db, "assistant"):
        queued = notify.queue(db, kind="reminder", title="Reminder", body=text, send_at=send_at, source="assistant")
        if queued.get("error"):
            return {"error": queued["error"]}, queued["error"]
        row = db.query(models.Notification).filter(models.Notification.id == queued["id"]).first()
        change = change_log.record_create(db, row, f"Reminder set for {label}: {text}")
        db.commit()
    out = {"reminder_id": queued["id"], "text": text, "when": label, "change": change}
    if notify.active_channel(db) is None:
        out["note"] = ("No device has notifications turned on (Settings, Notifications, This device) and Telegram "
                       "is not paired, so this reminder cannot reach him until one of them is.")
    return out, f"reminder set for {label}"


def notification_settings(db, **fields):
    """Read the notification settings, or change the ones given."""
    import change_log
    import notify
    changes = {k: v for k, v in fields.items() if v is not None}
    with change_log.batch_scope(db, "assistant"):
        try:
            result = notify.update_settings(db, changes)
        except ValueError as exc:
            db.rollback()
            return {"error": str(exc)}, str(exc)
        db.commit()
    s = result["settings"]
    out = {"enabled": s["enabled"], "morning_time": s["morning_time"],
           "evening_time": s["evening_time"] or "off", "quiet_hours": f"{s['quiet_start']} to {s['quiet_end']}",
           "alert_min_severity": s["alert_min_severity"], "daily_cap": s["daily_cap"],
           "exam_and_application_reminder_days": s["deadline_days"], "task_reminder_days": s["task_deadline_days"],
           "telegram_paired": s["paired"], "change": result["change"]}
    return out, result["summary"]


_register(
    "set_reminder",
    lambda db, a: set_reminder(db, text=a.get("text", ""), when=a.get("when", "")),
    "Set a reminder for a moment; it is sent to Bandile's Telegram then. ONLY when he asks to "
    "be reminded at a time. Something to do on a day, with no time, is a task, not a reminder.",
    {"text": _str("What to remind him of, in his words."),
     "when": _str("The moment as he said it: '17:00', 'at 5', 'in 2 hours', 'tomorrow 17:00'.")},
    ["text", "when"],
)

_register(
    "notification_settings",
    lambda db, a: notification_settings(
        db, morning_time=a.get("morning_time"), evening_time=a.get("evening_time"),
        quiet_start=a.get("quiet_start"), quiet_end=a.get("quiet_end"),
        alert_min_severity=a.get("alert_min_severity"), daily_cap=a.get("daily_cap"), enabled=a.get("enabled"),
        deadline_days=a.get("deadline_days"), task_deadline_days=a.get("task_deadline_days")),
    "Read the notification settings, or change them when Bandile says to (\"send the briefing "
    "at 5:45\", \"no messages after 9pm\", \"remind me about tasks a week before too\"). With no "
    "arguments it only reads.",
    {"morning_time": _str("When the morning briefing goes out, HH:MM."),
     "evening_time": _str("When the evening review goes out, HH:MM, or 'off'."),
     "quiet_start": _str("Start of quiet hours, HH:MM."), "quiet_end": _str("End of quiet hours, HH:MM."),
     "alert_min_severity": _str("The least serious alert worth a message.", ["info", "warn", "critical"]),
     "daily_cap": _int("The most messages in a day."),
     "enabled": {"type": "boolean", "description": "Turn notifications on or off."},
     "deadline_days": _str("Days before an exam or an application deadline to remind him, e.g. '30, 14, 7, 3, 1'."),
     "task_deadline_days": _str("Days before a task is due to remind him, e.g. '3, 1'.")},
)


# ── 6C: calendar ─────────────────────────────────────────────

def _check_integration_error(db, params):
    """True when any integration is in the error state."""
    return db.query(models.Integration).filter(models.Integration.status == "error").first() is not None


_RULE_CHECKS["integration_error"] = _check_integration_error


def calendar_today(db, date: str | None = None):
    """The day's events from the calendar cache. Read-only."""
    import business_common
    import integrations_google
    from agents import schedule
    if not integrations_google.connected(db):
        return {"connected": False, "message": integrations_google.NOT_CONNECTED}, integrations_google.NOT_CONNECTED
    today = schedule.to_local(datetime.utcnow()).date()
    day = today
    if date:
        day = business_common.parse_day(date, today)
        if day is None:
            msg = f"could not read the date '{date}'"
            return {"error": msg}, msg
    events = [{"title": e["title"], "starts": e["start_local"], "ends": e["end_local"], "location": e["location"]}
              for e in integrations_google.today(db, day)]
    label = "today" if day == today else day.isoformat()
    return ({"connected": True, "date": day.isoformat(), "events": events},
            f"{len(events)} event(s) {label}" if events else f"nothing in the calendar {label}")


def calendar_add_event(db, title: str, when: str, duration_minutes: int | None = None,
                       location: str | None = None, notes: str | None = None):
    """Create a calendar event on Google. Needs a date and a clock time."""
    import business_common
    import change_log
    import integrations_google
    from agents import schedule
    if not (title or "").strip():
        return {"error": "an event needs a title"}, "an event needs a title"
    if not integrations_google.connected(db):
        return {"error": integrations_google.NOT_CONNECTED}, integrations_google.NOT_CONNECTED
    now_local = schedule.to_local(datetime.utcnow())
    start = business_common.parse_when(when, now_local, default_hour=None)
    if start is None:
        if business_common.parse_day(when, now_local.date()) is not None:
            return {"error": "need a time"}, "need a time"
        msg = f"could not read '{when}' as a date and time that is still to come"
        return {"error": msg}, msg
    start_local = schedule.to_local(start)
    with change_log.batch_scope(db, "assistant"):
        try:
            result = integrations_google.create_event(db, title, start_local, duration_minutes or 60, location, notes)
        except (ValueError, integrations_google.GoogleError) as exc:
            db.rollback()
            return {"error": str(exc)}, str(exc)
        db.commit()
    event = result["event"]
    when_label = _when_label(start, now_local)
    out = {"event_id": event["id"], "title": event["title"], "when": when_label, "ends": event["end_local"],
           "location": event["location"], "change": result["change"]}
    return out, f"'{event['title']}' added to the calendar for {when_label}"


_register(
    "calendar_today", lambda db, a: calendar_today(db, date=a.get("date")),
    "What is in the calendar for a day (today when no date is given). Read-only. When the "
    "calendar is not connected it says so; never guess what is in it.",
    {"date": _str("The day as he said it, e.g. 'tomorrow', 'friday', '12 May'. Omit for today.")},
)

_register(
    "calendar_add_event",
    lambda db, a: calendar_add_event(db, title=a.get("title", ""), when=a.get("when", ""),
                                     duration_minutes=a.get("duration_minutes"), location=a.get("location"),
                                     notes=a.get("notes")),
    "Put an event in Bandile's Google Calendar. ONLY when he schedules something at a time "
    "(\"clinic demo Friday at 2\"). It needs a clock time: if he gave only a day, ask for the time.",
    {"title": _str("What the event is."),
     "when": _str("The date and time as he said it, e.g. 'friday 14:00', 'tomorrow at 9am'."),
     "duration_minutes": _int("How long it lasts (default 60)."),
     "location": _str("Where, if he said."), "notes": _str("Anything to put in the description.")},
    ["title", "when"],
)


# ── 6C: email ────────────────────────────────────────────────

def email_lookup(db, who: str):
    """The last five stored email snippets from or to a lead, a client or a contact. Read-only."""
    import business_common
    import crm
    import integrations_email
    import leads
    who = (who or "").strip()
    if not who:
        return {"error": "say whose email to look up"}, "say whose email to look up"
    if not integrations_email.configured():
        return {"connected": False, "message": "Email is not connected"}, "Email is not connected"
    lead, lead_scored = leads.pick_lead(db, who)
    client, client_scored = crm.find_client(db, who)
    contact, contact_scored = business_common.fuzzy_pick(db.query(models.Contact).all(), lambda c: c.name, who)
    if lead is None and client is None and contact is None:
        candidates = ([{"kind": "lead", "id": l.id, "name": l.name} for _s, l in lead_scored[:3]]
                      + [{"kind": "client", "id": c.id, "name": _client_label(c)} for _s, c in client_scored[:3]]
                      + [{"kind": "contact", "id": c.id, "name": c.name} for _s, c in contact_scored[:3]])
        if candidates:
            return ({"needs_clarification": True, "candidates": candidates},
                    f"more than one person matches '{who}'")
        return {"error": f"nobody on file matches '{who}'"}, f"nobody on file matches '{who}'"
    from sqlalchemy import or_
    conditions = []
    if lead is not None:
        conditions.append(models.EmailMessage.lead_id == lead.id)
    if client is not None:
        conditions.append(models.EmailMessage.client_id == client.id)
    if contact is not None:
        conditions.append(models.EmailMessage.contact_id == contact.id)
    rows = db.query(models.EmailMessage).filter(or_(*conditions)).order_by(
        models.EmailMessage.received_at.desc(), models.EmailMessage.id.desc()).limit(5).all()
    name = lead.name if lead is not None else (_client_label(client) if client is not None else contact.name)
    messages = [{"direction": "from them" if m.direction == "in" else "to them", "subject": m.subject or "(no subject)",
                 "snippet": m.snippet or "", "when": m.received_at.date().isoformat() if m.received_at else "unknown",
                 **({"warning": "the sender of this message could not be verified"}
                    if m.direction == "in" and m.auth_result in ("fail", "none") else {})}
                for m in rows]
    if not messages:
        return ({"connected": True, "who": name, "messages": [],
                 "message": f"No email from or to {name} has been stored."}, f"no stored email for {name}")
    return {"connected": True, "who": name, "messages": messages}, f"{len(messages)} email(s) with {name}"


_register(
    "email_lookup", lambda db, a: email_lookup(db, who=a.get("who", "")),
    "The last few emails stored from or to a lead, a client or a contact (subject and the "
    "first lines only). Read-only. Use it when Bandile asks what someone wrote. Only mail "
    "from people already on file is ever stored.",
    {"who": _str("The person's or company's name, or part of it.")},
    ["who"],
)


# ── Clients, deals and money that waits for a milestone ──────

_CLIENT_FIELDS = ("owner", "owner_role", "email", "phone", "whatsapp", "company", "service",
                  "currency", "notes")


def create_client(db, name: str, owner: str | None = None, owner_role: str | None = None,
                  email: str | None = None, phone: str | None = None, whatsapp: str | None = None,
                  company: str | None = None, service: str | None = None,
                  currency: str | None = None, notes: str | None = None, unsure: bool = False):
    """Put a client on file, with the owner as its primary contact. A client already on
    file is returned, not duplicated; a matching lead is converted. ``unsure`` files a
    one-tap suggestion and writes nothing."""
    import actions
    import change_log
    import crm
    import leads
    name = (name or "").strip()
    if not name:
        return {"error": "a client needs a name"}, "a client needs a name"
    fields = {"owner": owner, "owner_role": owner_role, "email": email, "phone": phone,
              "whatsapp": whatsapp, "company": company, "service": service,
              "currency": currency, "notes": notes}
    if unsure:
        with change_log.batch_scope(db, "assistant"):
            suggestion = actions.add_suggestion(
                db, "client_add",
                {"text": f"{name} as a client", "name": name, **{k: v for k, v in fields.items() if v}},
                confidence=None, reason="It was not clear whether they are a client or a prospect",
                source="assistant")
            db.commit()
        return ({"suggested": True, "written": False, "suggestion": suggestion},
                f"suggested adding {name} as a client")
    existing, scored = crm.find_client(db, name)
    if existing is None and any(score >= 0.75 for score, _c in scored):
        return _ambiguous("client", name, scored, _client_label)
    lead = None
    if existing is None:
        lead, _lead_scored = leads.pick_lead(db, name)
        if lead is not None and lead.status == "lost":
            lead = None
    with change_log.batch_scope(db, "assistant"):
        try:
            if existing is not None:
                # Already a client: add the owner if he is new, change nothing else.
                changes, contact = [], None
                known = {(c.name or "").strip().lower() for c in db.query(models.Contact).filter(
                    models.Contact.client_id == existing.id).all()}
                if owner and owner.strip().lower() not in known:
                    added = crm.add_contact(db, existing, name=owner, role=owner_role or "owner",
                                            email=email, phone=phone, whatsapp=whatsapp, is_primary=True)
                    changes, contact = added["changes"], added["name"]
                result = {"id": existing.id, "name": existing.name, "currency": existing.currency,
                          "already_on_file": True, "contact_added": contact, "changes": changes}
            else:
                result = crm.create_client(db, name, lead=lead, **fields)
                result["created"] = True
                if lead is not None:
                    result["converted_from_lead"] = lead.name
        except ValueError as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    if result.get("already_on_file"):
        return result, f"{result['name']} is already a client"
    summary = f"added client {result['name']}"
    if result.get("contact"):
        summary += f" with contact {result['contact']['name']}"
    if lead is not None:
        summary += " (was a lead)"
    return result, summary


def create_deal(db, client: str, title: str | None = None, amount: float | None = None,
                currency: str | None = None, stage: str | None = None,
                expected_close: str | None = None):
    """A new deal for a client on file (or the same deal updated, when it is already there)."""
    if not (client or "").strip():
        return {"error": "a deal needs a client"}, "a deal needs a client"
    return update_deal(db, deal=title, client=client, stage=stage, amount=amount,
                       currency=currency, expected_close=expected_close, create=True)


_RECURRING_TITLES = {"monthly": "Monthly fee", "quarterly": "Quarterly fee", "annual": "Annual fee"}
_FREQUENCY_WORDS = {"month": "monthly", "quarter": "quarterly", "year": "annual",
                    "yearly": "annual", "annually": "annual"}


def add_recurring(db, client: str, amount: float, frequency: str = "monthly",
                  title: str | None = None, currency: str | None = None,
                  start: str | None = None, start_trigger: str | None = None):
    """A recurring amount a client pays: from a date, or pending until a milestone."""
    import business_common
    import change_log
    import crm
    owner, scored = crm.find_client(db, client)
    if owner is None:
        if scored:
            return _ambiguous("client", client, scored, _client_label)
        return {"error": f"no client matches '{client}'"}, f"no client matches '{client}'"
    frequency = str(frequency or "monthly").lower()
    frequency = _FREQUENCY_WORDS.get(frequency, frequency)
    begin = None
    if start:
        begin = business_common.parse_day(start)
        if begin is None:
            if not start_trigger and crm.milestone_key(start):
                start_trigger = start          # "from go-live" given as the date: it is a milestone
            else:
                msg = f"could not read the date '{start}'"
                return {"error": msg}, msg
    with change_log.batch_scope(db, "assistant"):
        try:
            result = crm.add_recurring(db, owner, title or _RECURRING_TITLES.get(frequency, "Recurring fee"),
                                       amount, currency, frequency, start=begin, start_trigger=start_trigger)
        except (ValueError, TypeError) as exc:
            return {"error": str(exc)}, str(exc)
        db.commit()
    label = f"{crm.money_label(result['amount'], result['currency'])} {result['interval']} from {owner.name}"
    if result["status"] == "pending":
        return result, f"{label}, pending {result['start_trigger']}"
    return result, f"{label}, next due {result['next_due']}"


def mark_milestone(db, client: str, milestone: str, date: str | None = None):
    """A client's milestone happened: date the payments and start the recurring amounts
    that were waiting for it."""
    import business_common
    import change_log
    import crm
    owner, scored = crm.find_client(db, client)
    if owner is None:
        if scored:
            return _ambiguous("client", client, scored, _client_label)
        return {"error": f"no client matches '{client}'"}, f"no client matches '{client}'"
    day = None
    if date:
        day = business_common.parse_day(date, past=True)
        if day is None:
            msg = f"could not read the date '{date}'"
            return {"error": msg}, msg
    with change_log.batch_scope(db, "assistant"):
        try:
            result = crm.mark_milestone(db, owner, milestone, day)
        except ValueError as exc:
            waiting = sorted(crm.waiting_on(db, owner))
            return ({"error": str(exc), "waiting_for": waiting,
                     "next_step": ("Ask Bandile whether he means one of these." if waiting
                                   else "Nothing at this client is waiting for a milestone.")},
                    str(exc))
        crm.refresh_statuses(db)
        db.commit()
    return result, (f"{owner.name} {result['milestone']}: {len(result['payments_now_due'])} payment(s) now due, "
                    f"{len(result['recurring_started'])} recurring started")


_register(
    "create_client",
    lambda db, a: create_client(db, name=a.get("name", ""), unsure=bool(a.get("unsure", False)),
                                **{k: a.get(k) for k in _CLIENT_FIELDS if a.get(k)}),
    "Put a client on file. ONLY when Bandile says someone is a client, pays him, or has "
    "agreed a deal. A prospect who has agreed nothing is a lead (add_lead). Set unsure "
    "true when it is not clear which they are: that files a one-tap suggestion and writes "
    "nothing.",
    {"name": _str("The business's name (or the person's, when there is no business)."),
     "owner": _str("The owner or main contact's name."),
     "owner_role": _str("Their role (default owner)."),
     "email": _str("The contact's email."), "phone": _str("The contact's phone as given."),
     "whatsapp": _str("WhatsApp number if different."),
     "company": _str("Registered or longer company name, if different from the name."),
     "service": _str("What Bandile does for them, e.g. 'Website'."),
     "currency": _str("ZMW or USD. Leave out unless he names one."),
     "notes": _str("Anything else he said about them."),
     "unsure": {"type": "boolean", "description": "True when client or prospect is unclear."}},
    ["name"],
)

_register(
    "create_deal",
    lambda db, a: create_deal(db, client=a.get("client", ""), title=a.get("title"), amount=a.get("amount"),
                              currency=a.get("currency"), stage=a.get("stage"),
                              expected_close=a.get("expected_close")),
    "Record a new deal for a client on file. ONLY when Bandile describes the deal. The "
    "amount is the one-off price; a monthly fee is add_recurring, not part of the amount.",
    {"client": _str("Client name or part of it."),
     "title": _str("What is being sold, e.g. 'Website'."),
     "amount": _num("The one-off value of the deal."),
     "currency": _str("ZMW or USD (default: the client's currency)."),
     "stage": _str("won when it is agreed or money has been paid; otherwise where it stands "
                   "(default lead).", ["lead", "proposal", "negotiation", "won", "lost"]),
     "expected_close": _str("Expected close date as he said it.")},
    ["client"],
)

_register(
    "add_recurring",
    lambda db, a: add_recurring(db, client=a.get("client", ""), amount=a.get("amount"),
                                frequency=a.get("frequency", "monthly"), title=a.get("title"),
                                currency=a.get("currency"), start=a.get("start"),
                                start_trigger=a.get("start_trigger")),
    "Record an amount a client pays every period (a retainer, hosting, a subscription). "
    "ONLY when Bandile states it. Give start when he names a date, or start_trigger when "
    "it begins at an event ('from go-live'): it then stays pending until mark_milestone.",
    {"client": _str("Client name or part of it."), "amount": _num("The amount each period."),
     "frequency": _str("How often (default monthly).", ["monthly", "quarterly", "annual"]),
     "title": _str("What it is for, e.g. 'Hosting and maintenance'."),
     "currency": _str("ZMW or USD (default: the client's currency)."),
     "start": _str("The date it starts, as he said it."),
     "start_trigger": _str("The event it starts at when there is no date, e.g. 'go-live'.")},
    ["client", "amount"],
)

_register(
    "mark_milestone",
    lambda db, a: mark_milestone(db, client=a.get("client", ""), milestone=a.get("milestone", ""),
                                 date=a.get("date")),
    "Record that a client's milestone happened ('Bel went live today'). Payments waiting "
    "for it become due that day; recurring amounts waiting for it start, with the first "
    "payment due one period later (a month after for a monthly amount). ONLY when Bandile "
    "says it happened.",
    {"client": _str("Client name or part of it."),
     "milestone": _str("The event, in the words used when the money was recorded, e.g. 'go-live'."),
     "date": _str("When it happened, as he said it (default today).")},
    ["client", "milestone"],
)


# ── Phase 7, Stage 1: model routes ───────────────────────────

def set_model_route(db, task: str = "assistant", provider: str | None = None, model: str | None = None):
    """Change which provider and model a task uses. Logged, so it shows with Undo."""
    import model_routes
    return model_routes.set_routes(db, task, provider=provider, model=model)


_register(
    "set_model_route",
    lambda db, a: set_model_route(db, task=a.get("task") or "assistant", provider=a.get("provider"),
                                  model=a.get("model")),
    "Change which AI provider or model Founder OS uses for a task. ONLY when Bandile asks "
    "('use Claude for chat', 'switch the briefing to OpenAI', 'use the bigger model for "
    "research'). Give the provider he named; give a model only when he names one. With a "
    "provider and no model, the matching model on that provider is chosen. The change takes "
    "effect on the next message and can be undone.",
    {"task": _str("What to switch. 'assistant' is the chat he is talking to (also 'chat'). "
                  "'all' switches every text task.",
                  ["assistant", "parser", "conversation_summary", "briefing_summary", "market_intel",
                   "agents", "analysis", "all"]),
     "provider": _str("The provider he named.", ["openai", "claude"]),
     "model": _str("The exact model id, only if he named one.")},
)


# ── Phase 7, Stage 2: the personal finance ledger ────────────

def log_transactions(db, items):
    import finance
    return finance.log_transactions(db, items)


def set_allocation_rules(db, rules=None, income_type=None, remainder_bucket=None, default_bucket=None,
                         split_unallocated=False):
    import finance
    return finance.set_allocation_rules(db, rules, income_type=income_type, remainder_bucket=remainder_bucket,
                                        default_bucket_name=default_bucket, split_unallocated=bool(split_unallocated))


def get_finance(db, view="balances", period=None, category=None, bucket=None):
    import finance
    return finance.get_finance(db, view=view or "balances", period=period, category=category, bucket=bucket)


_register(
    "log_transactions",
    lambda db, a: log_transactions(db, a.get("items") or a.get("transactions") or []),
    "Log money Bandile says he spent or received, in his personal ledger. Put EVERYTHING he "
    "mentioned in one call: 'spent K50 on lunch and K120 on data, got K800 from Bel' is one "
    "call with three items. Copy each amount exactly as he said it, as text ('K50', "
    "'1,250.50', '$20'): never add, subtract, convert or split amounts yourself. Income is "
    "split across his buckets by his own rules; the tool does that. For money received, put "
    "who it came from in 'from': if that is a client on file, the client payment is recorded "
    "as well, so do NOT also call record_payment or route_brain_dump for the same money. "
    "Give a bucket for spending only when he named one. If the result holds a question, ask "
    "him exactly that and write nothing else. Otherwise reply in one line with the balances "
    "the result gives.",
    {"items": {"type": "array", "description": "Every amount he mentioned, in the order he said them.", "items": {
        "type": "object",
        "properties": {
            "type": _str("spent for money out, received for money in.", ["spent", "received"]),
            "amount": _str("The amount exactly as he said it, e.g. 'K50', '1,250.50', '$20'."),
            "note": _str("What it was for or about, in a few of his words, e.g. 'lunch', 'data bundle'."),
            "category": _str("One short word for spending, e.g. food, data, transport, church, school, business."),
            "bucket": _str("The bucket it came out of, ONLY if he named one."),
            "from": _str("For money received: who it came from, as he said it."),
            "income_type": _str("For money received that is not from a client: business when the business "
                                "earned it, else gift, allowance, salary or other."),
            "date": _str("The day it happened as he said it, if not today ('yesterday', '12 May')."),
        },
        "required": ["type", "amount"]}}},
    ["items"],
)

_register(
    "set_allocation_rules",
    lambda db, a: set_allocation_rules(db, rules=a.get("rules"), income_type=a.get("income_type"),
                                       remainder_bucket=a.get("remainder_bucket"),
                                       default_bucket=a.get("default_bucket"),
                                       split_unallocated=a.get("split_unallocated")),
    "Set how Bandile's income is split across his buckets, ONLY when he states it: 'split my "
    "income 10 tithe, 40 business, 20 invest, 10 save, 20 personal'. Copy his percentages; "
    "they must add up to 100. Buckets that do not exist are created. Give income_type only "
    "when he says the split is for one kind of income ('split client money ...'). "
    "default_bucket is the bucket spending comes out of when he names none; "
    "remainder_bucket takes the ngwee a split leaves over; set either only when he says so. "
    "split_unallocated true (with no rules) splits what is waiting in Unallocated, only "
    "after he says yes to that.",
    {"rules": {"type": "array", "description": "The split, one entry per bucket.", "items": {
        "type": "object",
        "properties": {"bucket": _str("Bucket name as he said it."),
                       "pct": _str("Its percentage as he said it, e.g. '10' or '12.5'.")},
        "required": ["bucket", "pct"]}},
     "income_type": _str("Leave out for all income. Otherwise client, business, gift, allowance, salary."),
     "remainder_bucket": _str("Bucket that takes leftover ngwee, only if he names it."),
     "default_bucket": _str("Bucket spending comes out of by default, only if he names it."),
     "split_unallocated": {"type": "boolean", "description": "True to split what waits in Unallocated, after his yes."}},
)

_register(
    "get_finance",
    lambda db, a: get_finance(db, view=a.get("view"), period=a.get("period"), category=a.get("category"),
                              bucket=a.get("bucket")),
    "Read Bandile's personal ledger. view balances: what is in each bucket now. view "
    "spending: what he spent in a period, by category (give category for one). view "
    "summary: balances, money in and out and spending for a period. view transactions: the "
    "entries of a period (optionally one bucket or category). Every figure comes from here: "
    "never add up or estimate money yourself. Read-only.",
    {"view": _str("What to read (default balances).", ["balances", "spending", "summary", "transactions"]),
     "period": _str("this_month (default), last_month, today, this_week, last_7_days, last_30_days, "
                    "this_year, all, or a month like 2026-11."),
     "category": _str("One spending category, e.g. food."),
     "bucket": _str("One bucket (transactions view).")},
)


# ── Phase 7 live check: what changed in the vault ────────────

def vault_recent(db, days: int = 1):
    """The vault files that syncs found added, changed or removed in the last N days."""
    import assistant_state as st
    import vault_sync

    def when(naive_utc) -> str:
        local = user_clock.to_local(naive_utc)
        return f"{st.day_label(local.date())} at {local:%H:%M}"

    found = vault_sync.recent_changes(db, days)
    result = {"days": found["days"], "since": found["since"]}
    for kind in ("added", "changed", "removed"):
        result[kind] = [{"file_title": f["file_title"], "file_path": f["file_path"], "when": when(f["changed_at"])}
                        for f in found[kind]]
    result["count"] = sum(len(result[kind]) for kind in ("added", "changed", "removed"))
    row = db.query(models.Integration).filter(models.Integration.provider == "vault").first()
    synced = row.last_sync_at if row is not None else None
    result["vault_last_synced"] = when(synced) if synced else "never"
    period = "today" if found["days"] == 1 else f"in the last {found['days']} days"
    if not result["count"]:
        result["found"] = f"No vault files were added, changed or removed {period}."
    return result, f"{result['count']} vault file(s) changed {period}"


_register(
    "vault_recent",
    lambda db, a: vault_recent(db, days=int(a.get("days") or 1)),
    "List the files in Bandile's Obsidian vault that were added, changed or removed in the "
    "last N days, newest first, with when Founder OS saw each change. Use it for 'what did I "
    "add to my vault today', 'what have I written this week', 'what changed in my vault'. "
    "It lists files only: to say what a note contains, search for it with "
    "query_cold_archive. Read-only.",
    {"days": _int("How many days back, counting today as 1 (default 1; 7 for this week; at most 90).")},
)


# ── Jarvis Stage 1: screen control ───────────────────────────

def open_screen(db, screen=None, tab=None, record_type=None, record=None, record_id=None, filter=None):
    """Open one of the app's real screens, optionally on a tab, a record or a filter."""
    import screens
    return screens.open_screen(db, screen=screen, tab=tab, record_type=record_type, record=record,
                               record_id=record_id, filter=filter)


def _screen_names() -> str:
    import screens
    return ", ".join(screens.page_names())


def _record_types() -> list:
    import screens
    return sorted(screens.RECORDS)


_register(
    "open_screen",
    lambda db, a: open_screen(db, screen=a.get("screen"), tab=a.get("tab"), record_type=a.get("record_type"),
                              record=a.get("record"), record_id=a.get("record_id"), filter=a.get("filter")),
    "Open one of the app's screens in front of Bandile: the app goes there and he watches it. Use it "
    "whenever he says open, go to, show or take me to a page or a record ('open my CRM' is screen "
    "business with tab clients; 'open Bel Baby Shop' is record 'Bel Baby Shop' with no screen). "
    "Screens: " + _screen_names() + ". Tabs on business: pipeline, clients, portfolio, brand. "
    "To land on one record give its name in record (and record_type when you know it); it is "
    "scrolled to and highlighted. When several records match you get candidates: ask which one. "
    "Send names and ids only, never HTML.",
    {"screen": _str("The screen to open. Leave out when a record is named."),
     "tab": _str("A tab on that screen, when it has tabs."),
     "record_type": _str("The kind of record to land on.", _record_types()),
     "record": _str("The record's name, or part of it."),
     "record_id": {"type": "string", "description": "The record's id, when you already know it (with record_type)."},
     "filter": {"type": "object", "description": "Optional filter for the screen.", "properties": {
         "segment": _str("Lead segment (business, pipeline tab)."),
         "show_closed": {"type": "boolean", "description": "Show closed leads (pipeline)."},
         "show_paused": {"type": "boolean", "description": "Show paused projects (portfolio)."},
         "subject": _str("Subject name or code (syllabus)."),
         "paper": _str("Paper such as S1 (syllabus)."),
         "q": _str("Search words (history)."),
         "days": _int("Look-ahead days (deadlines)."),
         "limit": _int("How many changes (changes)."),
         "title": _str("Note title (note)."),
     }}},
)


# ── The sales pipeline (CRM pipeline, pull request 1) ────────
# Registered last, so every schema before it stays byte-stable.

_register(
    "update_lead",
    lambda db, a: update_lead(db, lead=a.get("lead", ""), **{k: a.get(k) for k in (
        ("stage", "reason", "retry_on", "referred_by", "town", "sector", "whatsapp") + _UPDATE_LEAD_FIELDS)
        if a.get(k) not in (None, "")}),
    "Move a lead to a pipeline stage, or fill in its card. ONLY on what Bandile states. Stages: "
    "New, Qualified, Contacted, Followed up, In conversation, Demo, Offer sent, Later (give "
    "retry_on), Lost (give reason). Deposit paid, Live and Retainer cannot be set: they follow "
    "the payments. For 'I messaged them' or 'they replied' use log_communication instead.",
    {
        "lead": _str("Lead name, part of it, or the lead id."),
        "stage": _str("The stage to move to."),
        "reason": _str("Why it is Lost, or why it waits in Later."),
        "retry_on": _str("For Later: when to try again, as he said it ('in January', '12 May')."),
        "referred_by": _str("The client who referred this lead."),
        "owner_name": _str("The owner's name (the lead's name is the business)."),
        "handle": _str("Social handle."),
        "platform": _str("Where the handle is: tiktok, instagram, facebook."),
        "facebook_url": _str("Facebook link."),
        "tiktok_url": _str("TikTok link."),
        "instagram_url": _str("Instagram link."),
        "followers": _int("Follower count."),
        "origin": _str("How the lead was found.", ["cold", "warm", "referral"]),
        "message_format": _str("How he opens with them.", ["demo_first", "demo_on_reply"]),
        "evidence_problem": _str("The problem he saw."),
        "evidence_link": _str("Link showing the problem."),
        "demo_url": _str("Demo link."),
        "offer_url": _str("Offer page link."),
        "next_action": _str("What he will do next with this lead."),
        "town": _str("Town."),
        "sector": _str("Sector."),
        "whatsapp": _str("WhatsApp number."),
    },
    ["lead"],
)
