"""
Follow-up sentinel — no contacted lead goes quiet without a reminder (deterministic).

Daily at 05:30, two jobs:

- A lead that was followed up ``LEAD_QUIET_DAYS`` (5) days ago and has not answered moves to
  Later, reason "No reply", with a date to try again ``LEAD_RETRY_DAYS`` (30) days ahead
  (``pipeline.move_quiet_to_later``). It is in the run log with Undo, like any other run.
- A lead contacted more than seven days ago that has not replied and has nothing scheduled
  (no follow-up date on it, no follow-up task) gets a task, due today, and a ``lead.stale``
  event. Leads the pipeline already has in hand (a follow-up date, Followed up, Later) are
  left to it.

A ``lead.replied`` event only wakes it to note the reply in its log: the reply itself
already closed the follow-up.
"""

import json
from datetime import timedelta

import agents
from agents.base import AgentResult, AgentSpec, Permissions, Schedule

QUIET_DAYS = 7


def run(ctx) -> AgentResult:
    try:
        import leads
        import models
    except ImportError:
        return AgentResult(status="skipped", summary="leads not built")
    for event in ctx.events:
        try:
            ctx.log(f"lead {json.loads(event.payload_json or '{}').get('lead_id')} replied; nothing to chase")
        except (ValueError, TypeError):
            ctx.log("a lead replied; nothing to chase")
    import pipeline
    parked = pipeline.move_quiet_to_later(ctx.db, ctx.now, ctx.today)
    for lead in parked:
        ctx.log(f"{lead.name}: no reply to the follow-up, moved to Later until {lead.next_follow_up_at}")
    cutoff = ctx.now - timedelta(days=QUIET_DAYS)
    quiet = ctx.db.query(models.Lead).filter(
        models.Lead.status == "contacted", models.Lead.last_contact_at.isnot(None),
        models.Lead.last_contact_at < cutoff).order_by(models.Lead.last_contact_at).all()
    created = 0
    for lead in quiet:
        if pipeline.manages_follow_up(ctx.db, lead):
            continue                      # the pipeline's own rules have this one
        if leads.open_follow_up(ctx.db, lead.id) is not None:
            continue
        days = (ctx.now - lead.last_contact_at).days
        leads.set_follow_up(ctx.db, lead, ctx.today, reason=f"no reply in {days} days")
        ctx.emit("lead.stale", {"lead_id": lead.id, "days": days})
        created += 1
    ctx.db.commit()
    if not created and not parked:
        return AgentResult(status="skipped", summary="every quiet lead already has a follow-up",
                           result={"quiet": len(quiet), "created": 0})
    parts = []
    if parked:
        parts.append(f"{len(parked)} lead(s) moved to Later after no reply to the follow-up")
    if created:
        parts.append(f"{created} follow-up(s) added for leads with no reply")
    result = {"quiet": len(quiet), "created": created}
    if parked:
        result["moved_to_later"] = len(parked)
    return AgentResult(summary="; ".join(parts), result=result)


SPEC = agents.register(AgentSpec(
    key="follow_up_sentinel", name="Follow-up sentinel",
    description="Moves a lead to Later when the follow-up got no reply, and adds a follow-up "
                "task for any lead contacted more than a week ago with nothing scheduled.",
    schedule=Schedule(at_time="05:30"), events=["lead.replied"],
    permissions=Permissions(tools=[], tables_write=["todos", "leads"], may_emit=["lead.stale"],
                            max_llm_calls=0),
    run=run, phase="5",
))
