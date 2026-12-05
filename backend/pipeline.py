"""
Pipeline — the stages a lead moves through, the follow-up rules and the Today list.

Primitives: set_stage, record_contact, on_reply, money_stage, refresh_for_client,
            move_quiet_to_later, today, stage_counts, snooze, referral_asked, thread,
            apply_fields, card
Endpoints:  GET /leads/today, GET /leads/stages, GET /leads/{id}/thread,
            POST /leads/{id}/sent, POST /leads/{id}/stage, POST /today/snooze,
            POST /clients/{id}/referral-asked

``stage`` is what Bandile sees; ``status`` (leads.STATUSES) stays underneath, and every
rule written against it keeps working. The two are kept together in two places only:
``set_stage`` (a stage chosen by hand writes the status it implies) and the listener at
the bottom of this file (code that sets a status, such as an approved send, a reply or a
conversion, moves the stage to match).

    New → Qualified → Contacted → Followed up → In conversation → Demo → Offer sent
        → Deposit paid → Live → Retainer          Later (a date to try again) · Lost (a reason)

Deposit paid, Live and Retainer are never set by hand: they are read from the payments and
recurring revenue of the lead's client (``money_stage``) each time one of them changes.

Nothing here sends anything. "Sent" records that Bandile sent a message himself.
"""

import json
import os
from datetime import date, datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import event
from sqlalchemy.orm import Session

import business_common
import change_log
import models
import outreach_channels
import user_clock
from database import get_db

router = APIRouter()

STAGES = (
    ("new", "New"), ("qualified", "Qualified"), ("contacted", "Contacted"),
    ("followed_up", "Followed up"), ("in_conversation", "In conversation"), ("demo", "Demo"),
    ("offer_sent", "Offer sent"), ("deposit_paid", "Deposit paid"), ("live", "Live"),
    ("retainer", "Retainer"), ("later", "Later"), ("lost", "Lost"),
)
STAGE_KEYS = tuple(k for k, _ in STAGES)
STAGE_LABELS = dict(STAGES)
MONEY_STAGES = ("deposit_paid", "live", "retainer")
CLOSED_STAGES = ("lost",) + MONEY_STAGES

# status → the stages it may sit under. The first is the one a bare status change gives.
STATUS_STAGES = {
    "new": ("new", "later"),
    "qualified": ("qualified", "later"),
    "contacted": ("contacted", "followed_up", "later"),
    "replied": ("in_conversation", "demo", "offer_sent", "later"),
    "converted": ("offer_sent",) + MONEY_STAGES,
    "lost": ("lost",),
    "disqualified": ("lost",),
}
# A stage chosen by hand → the status it implies (Later keeps whatever the lead had).
_STATUS_OF_STAGE = {
    "new": "new", "qualified": "qualified", "contacted": "contacted", "followed_up": "contacted",
    "in_conversation": "replied", "demo": "replied", "offer_sent": "replied", "lost": "lost",
}

ORIGINS = ("cold", "warm", "referral")
MESSAGE_FORMATS = ("demo_first", "demo_on_reply")
LOST_REASONS = ("No reply", "Not interested", "Too expensive", "Has a site", "Other")
NO_REPLY = "No reply"
READY_LIMIT = 30

# The lead card: fields beyond leads.FIELDS, and how each is cleaned.
CARD_FIELDS = (
    "shop_code", "owner_name", "handle", "platform", "facebook_url", "tiktok_url", "instagram_url",
    "followers", "found_at", "origin", "message_format", "evidence_problem", "evidence_link",
    "evidence_stated_by", "fit_score", "score_pain", "score_reach", "score_online", "score_pay",
    "demo_url", "offer_url", "next_action",
)
_INT_FIELDS = ("followers", "fit_score", "score_pain", "score_reach", "score_online", "score_pay")


# ── Settings ─────────────────────────────────────────────────

def _env_days(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name) or default))
    except ValueError:
        return default


def follow_up_days() -> int:
    """Days from a first contact to its follow-up (outreach.FOLLOW_UP_DAYS)."""
    import outreach
    return outreach.FOLLOW_UP_DAYS


def quiet_days() -> int:
    """LEAD_QUIET_DAYS: silent days after the follow-up before a lead moves to Later."""
    return _env_days("LEAD_QUIET_DAYS", 5)


def retry_days() -> int:
    """LEAD_RETRY_DAYS: how far ahead the retry date of a lead moved to Later is set."""
    return _env_days("LEAD_RETRY_DAYS", 30)


# ── The lead card ────────────────────────────────────────────

def clean_handle(value) -> str | None:
    v = str(value or "").strip().lstrip("@").strip().lower()
    return v or None


def clean_int(value) -> int | None:
    """'1,250' → 1250, '12.5K' → 12500, '' → None."""
    raw = str(value if value is not None else "").strip().lower().replace(",", "").replace(" ", "")
    if not raw:
        return None
    factor = 1
    if raw.endswith("k"):
        raw, factor = raw[:-1], 1000
    elif raw.endswith("m"):
        raw, factor = raw[:-1], 1000000
    try:
        return int(round(float(raw) * factor))
    except ValueError:
        return None


def clean_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return business_common.parse_day(raw, past=True)


def clean_card_value(key: str, value):
    """One card field, cleaned. None means "nothing usable was given"."""
    if value is None:
        return None
    if key in _INT_FIELDS:
        return clean_int(value)
    if key == "found_at":
        return clean_date(value)
    text = str(value).strip()
    if not text:
        return None
    if key == "handle":
        return clean_handle(text)
    if key == "shop_code":
        return text.lower()
    if key == "origin":
        low = text.lower()
        return low if low in ORIGINS else None
    if key == "message_format":
        low = text.lower().replace(" ", "_").replace("-", "_")
        return low if low in MESSAGE_FORMATS else None
    if key == "platform":
        return text.lower()
    return text


def apply_fields(lead: models.Lead, fields: dict) -> list:
    """Set the card fields present in ``fields``. Returns the names that changed. A value
    that cleans to nothing is ignored, so a blank never wipes what is stored."""
    changed = []
    for key in CARD_FIELDS:
        if key not in fields:
            continue
        value = clean_card_value(key, fields[key])
        if value is None or getattr(lead, key) == value:
            continue
        setattr(lead, key, value)
        changed.append(key)
    if lead.fit_score is None and any(getattr(lead, p) is not None for p in _INT_FIELDS[2:]):
        lead.fit_score = sum(getattr(lead, p) or 0 for p in _INT_FIELDS[2:])
        changed.append("fit_score")
    return changed


def _extra(lead: models.Lead) -> dict:
    try:
        data = json.loads(lead.extra_json) if lead.extra_json else {}
    except (ValueError, TypeError):
        data = {}
    return data if isinstance(data, dict) else {}


def whatsapp_url(lead: models.Lead, text: str | None = None) -> str | None:
    """A wa.me link to the lead's chat, with ``text`` already typed in when given. It is
    only ever opened by a tap in the browser; pressing send in WhatsApp is Bandile's."""
    digits = outreach_channels.whatsapp_digits(lead.whatsapp or lead.phone or "")
    if not digits:
        return None
    return f"https://wa.me/{digits}" + (f"?text={quote(text)}" if text else "")


def card(db: Session, lead: models.Lead) -> dict:
    """The pipeline part of a serialised lead."""
    referrer = None
    if lead.referred_by_client_id:
        client = db.query(models.Client).filter(models.Client.id == lead.referred_by_client_id).first()
        referrer = {"id": client.id, "name": client.name} if client else None
    out = {key: getattr(lead, key) for key in CARD_FIELDS}
    out.update({
        "stage": lead.stage or "new", "stage_label": STAGE_LABELS.get(lead.stage or "new", "New"),
        "stage_reason": lead.stage_reason, "needs_reply": bool(lead.needs_reply),
        "first_contact_at": lead.first_contact_at, "first_reply_at": lead.first_reply_at,
        "last_follow_up_at": lead.last_follow_up_at, "referred_by": referrer,
        "whatsapp_url": whatsapp_url(lead),
        "extra": {k: v for k, v in _extra(lead).items() if k != "followups"},
    })
    return out


# ── Stages ───────────────────────────────────────────────────

def stage_key(value) -> str | None:
    """A stage from its key or its label ('Followed up', 'followed-up', 'followed_up')."""
    slug = str(value or "").strip().lower().replace("-", " ").replace("_", " ")
    for key, label in STAGES:
        if slug in (key.replace("_", " "), label.lower()):
            return key
    return None


def money_stage(db: Session, lead: models.Lead) -> str | None:
    """The stage the client's money shows, or None when the lead is not a client yet:
    Retainer once a monthly payment is paid, Live once recurring revenue has started,
    Deposit paid once any payment is paid, else Offer sent (accepted, nothing paid yet)."""
    if lead.client_id is None:
        return None
    paid = db.query(models.Payment).filter(
        models.Payment.client_id == lead.client_id, models.Payment.status == "paid").all()
    if any(p.recurring_id is not None for p in paid):
        return "retainer"
    started = db.query(models.RecurringRevenue).filter(
        models.RecurringRevenue.client_id == lead.client_id,
        models.RecurringRevenue.active == True,                      # noqa: E712
        models.RecurringRevenue.start_trigger.is_(None)).first()
    if started is not None:
        return "live"
    return "deposit_paid" if paid else "offer_sent"


def refresh_for_client(db: Session, client_id) -> list:
    """Move the stage of the lead behind this client to what its money now shows. Called
    after a payment is paid and after a milestone is marked, inside their batch, so one
    Undo reverts both.

    It never fails the caller: the stage is worked out first, and anything that goes wrong
    is logged and swallowed. A payment completes whether or not the pipeline keeps up."""
    try:
        if client_id is None:
            return []
        moves = []
        for lead in db.query(models.Lead).filter(models.Lead.client_id == client_id).all():
            if lead.status != "converted":
                continue
            stage = money_stage(db, lead)
            if stage and stage != lead.stage:
                moves.append((lead, stage))
    except Exception as exc:                # noqa: BLE001 — the payment matters more than the stage
        print(f"[pipeline] stage refresh failed for client {client_id}: {type(exc).__name__}: {exc}")
        return []
    changes = []
    for lead, stage in moves:
        try:
            before = change_log.snapshot(lead)
            lead.stage, lead.updated_at = stage, datetime.utcnow()
            changes.append(change_log.record_update(db, lead, before, f"{lead.name[:50]} → {STAGE_LABELS[stage]}"))
        except Exception as exc:            # noqa: BLE001
            print(f"[pipeline] stage refresh failed for lead {lead.id}: {type(exc).__name__}: {exc}")
    return [c for c in changes if c]


def set_stage(db: Session, lead: models.Lead, stage: str, *, reason: str | None = None,
              retry_on: date | None = None) -> dict:
    """Move a lead to a stage by hand. Later takes a date to try again (default
    ``retry_days`` ahead); Lost takes a reason. The caller commits."""
    import leads
    key = stage_key(stage)
    if key is None:
        raise ValueError(f"unknown stage '{stage}'. Stages: {', '.join(STAGE_LABELS.values())}")
    if key in MONEY_STAGES:
        raise ValueError(f"{STAGE_LABELS[key]} is set by payments, not by hand: record the payment "
                         "or the go-live and the stage follows")
    today = user_clock.today()
    changes = []
    before = change_log.snapshot(lead)                  # before the follow-ups close: they clear the date
    if key in ("lost", "in_conversation"):
        changes += leads.close_follow_ups(db, lead)
    lead.stage = key                                    # the stage first, so the status listener keeps it
    status = _STATUS_OF_STAGE.get(key)
    if status == "replied" and lead.status == "converted":
        status = None
    if status == "lost" and lead.status == "disqualified":
        status = None
    if status and lead.status != status:
        lead.status = status
    reason = (reason or "").strip() or None
    if key == "later":
        lead.next_follow_up_at = retry_on or (today + timedelta(days=retry_days()))
        lead.stage_reason, lead.next_action, lead.needs_reply = reason, "Try again", False
    elif key == "lost":
        lead.stage_reason, lead.next_follow_up_at, lead.next_action, lead.needs_reply = reason, None, None, False
    else:
        lead.stage_reason = None
        if key == "contacted" and lead.next_follow_up_at is None:
            lead.next_follow_up_at, lead.next_action = today + timedelta(days=follow_up_days()), "Follow up"
        elif key in ("new", "qualified", "followed_up", "in_conversation", "demo", "offer_sent"):
            lead.next_follow_up_at, lead.next_action = None, None
    lead.updated_at = datetime.utcnow()
    label = STAGE_LABELS[key]
    if key == "later":
        label += f" (try again {lead.next_follow_up_at.isoformat()})"
    elif key == "lost" and reason:
        label += f" ({reason[:40]})"
    changes.append(change_log.record_update(db, lead, before, f"{lead.name[:50]} → {label}"))
    return {**leads.serialize(db, lead), "changes": [c for c in changes if c]}


# ── Contact and reply ────────────────────────────────────────

def open_draft(db: Session, lead_id: int):
    """The lead's newest draft that Bandile could send by hand, or None."""
    return db.query(models.OutreachMessage).filter(
        models.OutreachMessage.lead_id == lead_id, models.OutreachMessage.direction == "out",
        models.OutreachMessage.status == "draft",
    ).order_by(models.OutreachMessage.id.desc()).first()


def prepared_text(db: Session, lead: models.Lead) -> tuple:
    """``(text, draft_id)``: what Bandile would send next. A draft when there is one, else
    the next follow-up text an import brought with the lead, else nothing."""
    draft = open_draft(db, lead.id)
    if draft is not None and draft.channel != "email":
        return draft.body, draft.id
    texts = [t for t in (_extra(lead).get("followups") or []) if isinstance(t, str) and t.strip()]
    if texts and lead.stage in ("contacted", "followed_up", "later"):
        index = 0 if lead.stage == "contacted" else 1
        return texts[min(index, len(texts) - 1)], None
    return None, None


def record_contact(db: Session, lead: models.Lead, *, text: str | None = None,
                   channel: str = "whatsapp", when: datetime | None = None,
                   source: str = "manual") -> dict:
    """Bandile sent this lead a message himself. Nothing is sent here.

    What it means depends on where the lead is: an answer to their message clears "waiting
    for me"; a first contact (or a retry after Later) makes the lead Contacted and sets the
    follow-up ``follow_up_days`` ahead; a follow-up makes it Followed up and starts the
    quiet wait. The text that went out is kept in the thread, and a draft it came from is
    dismissed. The caller commits."""
    import crm
    import leads
    now = when or datetime.utcnow()
    today = user_clock.today()
    changes = []
    draft_text, draft_id = prepared_text(db, lead)
    body = (text or "").strip() or draft_text
    stage = lead.stage or "new"
    answering = bool(lead.needs_reply)
    first = not answering and stage in ("new", "qualified", "later")
    follow_up = not answering and stage == "contacted"

    if draft_id is not None and (first or follow_up or not (text or "").strip()):
        import outreach
        draft = db.query(models.OutreachMessage).filter(models.OutreachMessage.id == draft_id).first()
        if draft is not None and draft.status == "draft":
            changes.append(outreach.cancel(db, draft)["change"])     # it went by hand, not through the gate
    before = change_log.snapshot(lead)
    if first or follow_up:
        changes += leads.close_follow_ups(db, lead)

    lead.last_contact_at = now
    if answering:
        lead.needs_reply = False
        summary = body or "Replied to them"
        verb = "Answered"
    elif first:
        if lead.message_format is None:
            lead.message_format = "demo_first" if lead.demo_url else "demo_on_reply"
        lead.stage = "contacted"
        if lead.status != "contacted":
            lead.status = "contacted"
        if lead.first_contact_at is None:
            lead.first_contact_at = now
        lead.stage_reason = None
        lead.next_follow_up_at = today + timedelta(days=follow_up_days())
        lead.next_action = "Follow up"
        summary = body or "First message sent"
        verb = "Contacted"
    elif follow_up or stage == "followed_up":
        lead.stage = "followed_up"
        lead.last_follow_up_at = now
        lead.next_follow_up_at, lead.next_action = None, None
        summary = body or "Follow-up sent"
        verb = "Followed up with"
    else:
        summary = body or "Message sent"
        verb = "Messaged"
    lead.updated_at = datetime.utcnow()
    changes.append(change_log.record_update(db, lead, before, f"{verb} {lead.name[:50]}"))
    client = (db.query(models.Client).filter(models.Client.id == lead.client_id).first()
              if lead.client_id else None)
    logged = crm.log_communication(
        db, client=client, lead=lead, channel=channel if channel in crm.CHANNELS else "other",
        direction="out", summary=summary, occurred_at=now, source=source)
    changes.append(logged["change"])
    return {**leads.serialize(db, lead), "changes": [c for c in changes if c]}


def on_reply(lead: models.Lead, now: datetime) -> None:
    """The lead answered (called by leads.log_reply before it sets the status): it is
    waiting for Bandile, and a lead parked in Later is back in conversation."""
    lead.needs_reply = True
    if lead.first_reply_at is None:
        lead.first_reply_at = now
    lead.next_action = None
    if lead.stage in ("later", "new", "qualified", "contacted", "followed_up"):
        lead.stage, lead.stage_reason = "in_conversation", None


def manages_follow_up(db: Session, lead: models.Lead) -> bool:
    """True when this lead's next step is in the pipeline's hands: it is Followed up or in
    Later, or its follow-up date was set on the lead with no task behind it. The older
    reminders (the sentinel's task, the briefing's "has not replied") leave such a lead alone."""
    if lead.stage in ("followed_up", "later"):
        return True
    if lead.next_follow_up_at is None:
        return False
    return db.query(models.Todo).filter(
        models.Todo.lead_id == lead.id, models.Todo.category == "outreach").first() is None


def move_quiet_to_later(db: Session, now: datetime | None = None, today: date | None = None) -> list:
    """Every lead that was followed up ``quiet_days`` ago and has not answered moves to
    Later, reason "No reply", with a retry date ``retry_days`` ahead. Returns the leads
    moved. The caller commits."""
    now = now or datetime.utcnow()
    today = today or user_clock.today()
    cutoff = now - timedelta(days=quiet_days())
    moved = []
    for lead in db.query(models.Lead).filter(
            models.Lead.stage == "followed_up", models.Lead.last_follow_up_at.isnot(None),
            models.Lead.last_follow_up_at <= cutoff).order_by(models.Lead.last_follow_up_at).all():
        set_stage(db, lead, "later", reason=NO_REPLY, retry_on=today + timedelta(days=retry_days()))
        moved.append(lead)
    return moved


# ── The thread ───────────────────────────────────────────────

def thread(db: Session, lead: models.Lead) -> list:
    """Dated messages with this lead, oldest first: from Bandile (out) and from them (in)."""
    rows = db.query(models.Communication).filter(models.Communication.lead_id == lead.id).all()
    rows.sort(key=lambda c: (c.occurred_at or c.created_at or datetime.min, c.id))
    return [{"id": c.id, "at": c.occurred_at, "from": "them" if c.direction == "in" else "me",
             "channel": c.channel, "text": c.summary, "source": c.source} for c in rows]


# ── Today ────────────────────────────────────────────────────

def _snoozed(db: Session, today: date) -> set:
    return {(s.kind, s.record_id) for s in db.query(models.TodaySnooze).filter(
        models.TodaySnooze.until > today).all()}


def snooze(db: Session, kind: str, record_id: int, days: int = 2) -> dict:
    """Hide one Today item for ``days``. The caller commits."""
    if kind not in ("lead", "payment", "referral"):
        raise ValueError("kind must be lead, payment or referral")
    until = user_clock.today() + timedelta(days=max(1, int(days)))
    row = db.query(models.TodaySnooze).filter(
        models.TodaySnooze.kind == kind, models.TodaySnooze.record_id == int(record_id)).first()
    if row is None:
        row = models.TodaySnooze(kind=kind, record_id=int(record_id), until=until, created_at=datetime.utcnow())
        db.add(row)
        change = change_log.record_create(db, row, f"Snoozed until {until.isoformat()}")
    else:
        before = change_log.snapshot(row)
        row.until = until
        change = change_log.record_update(db, row, before, f"Snoozed until {until.isoformat()}")
    return {"kind": kind, "id": int(record_id), "until": until, "changes": [c for c in [change] if c]}


def referral_asked(db: Session, client: models.Client) -> dict:
    """Bandile asked this client for referrals. The caller commits."""
    before = change_log.snapshot(client)
    client.referral_asked_at = datetime.utcnow()
    change = change_log.record_update(db, client, before, f"Asked {client.name[:50]} for referrals")
    return {"client_id": client.id, "client_name": client.name, "changes": [c for c in [change] if c]}


def _lead_item(db: Session, lead: models.Lead, section: str, today: date, *, with_text: bool) -> dict:
    text, draft_id = prepared_text(db, lead) if with_text else (None, None)
    due = lead.next_follow_up_at if section == "follow_ups" else None
    bits = [STAGE_LABELS.get(lead.stage or "new", "New")]
    if lead.segment:
        bits.append(lead.segment.capitalize())
    if lead.location:
        bits.append(lead.location)
    if due is not None and due < today:
        bits.append(f"{(today - due).days}d overdue")
    actions = {"replies": ["sent", "stage", "snooze"],
               "follow_ups": ["sent", "replied", "stage", "snooze"],
               "demos": ["stage", "snooze"],
               "ready": ["sent", "stage", "snooze"]}[section]
    return {"key": f"lead:{lead.id}", "kind": "lead", "id": lead.id, "section": section,
            "title": lead.name, "sub": " · ".join(bits), "stage": lead.stage or "new", "due": due,
            "text": text, "draft_id": draft_id, "whatsapp_url": whatsapp_url(lead, text),
            "demo_url": lead.demo_url, "fit_score": lead.fit_score, "actions": actions}


def today(db: Session, day: date | None = None, *, ready_limit: int = READY_LIMIT) -> dict:
    """What needs Bandile in the pipeline today, most urgent first: replies waiting for
    him, follow-ups due, demos to build, payments to chase, referrals to ask for, and the
    leads ready for a first contact. Deterministic; reads only."""
    import crm
    day = day or user_clock.today()
    hidden = _snoozed(db, day)
    leads_all = [l for l in db.query(models.Lead).filter(models.Lead.stage != "lost").all()
                 if ("lead", l.id) not in hidden]

    last_in = {}
    for c in db.query(models.Communication).filter(
            models.Communication.direction == "in", models.Communication.lead_id.isnot(None)).all():
        when = c.occurred_at or c.created_at
        if when and (c.lead_id not in last_in or when > last_in[c.lead_id]):
            last_in[c.lead_id] = when
    replies = [l for l in leads_all if l.needs_reply]
    replies.sort(key=lambda l: (last_in.get(l.id) or l.updated_at or datetime.min, l.id))

    follow = [l for l in leads_all if not l.needs_reply and l.next_follow_up_at is not None
              and l.next_follow_up_at <= day and l.stage not in MONEY_STAGES]
    follow.sort(key=lambda l: (l.next_follow_up_at, l.id))

    demos = [l for l in leads_all if l.stage == "demo" and not (l.demo_url or "").strip()]
    demos.sort(key=lambda l: (l.updated_at or datetime.min, l.id))

    drafted = {m.lead_id for m in db.query(models.OutreachMessage).filter(
        models.OutreachMessage.direction == "out", models.OutreachMessage.status == "draft").all()}
    ready = [l for l in leads_all if l.stage in ("new", "qualified") and not l.needs_reply
             and (l.next_follow_up_at is None or l.next_follow_up_at > day)]
    ready.sort(key=lambda l: (l.id not in drafted, -(l.fit_score or 0), -(l.followers or 0), l.id))

    payments = []
    clients = {c.id: c for c in db.query(models.Client).all()}
    for p in db.query(models.Payment).filter(
            models.Payment.status.in_(crm.OPEN_PAYMENT), models.Payment.due_date.isnot(None),
            models.Payment.due_date <= day).order_by(models.Payment.due_date, models.Payment.id).all():
        if ("payment", p.id) in hidden:
            continue
        client = clients.get(p.client_id)
        late = (day - p.due_date).days
        payments.append({
            "key": f"payment:{p.id}", "kind": "payment", "id": p.id, "section": "payments",
            "client_id": p.client_id, "title": client.name if client else "Client",
            "sub": " · ".join(b for b in [crm.money_label(p.amount, p.currency), p.title or "",
                                          f"{late}d overdue" if late > 0 else "due today"] if b),
            "due": p.due_date, "actions": ["paid", "snooze"]})

    referrals = []
    live_clients = {r.client_id for r in db.query(models.RecurringRevenue).filter(
        models.RecurringRevenue.active == True,                      # noqa: E712
        models.RecurringRevenue.start_trigger.is_(None)).all()}
    for client_id in sorted(live_clients):
        client = clients.get(client_id)
        if client is None or client.referral_asked_at is not None or client.status != "active":
            continue
        if ("referral", client.id) in hidden:
            continue
        referrals.append({"key": f"referral:{client.id}", "kind": "referral", "id": client.id,
                          "section": "referrals", "client_id": client.id, "title": client.name,
                          "sub": "Live · ask who else needs this", "actions": ["asked", "snooze"]})

    sections = [
        {"key": "replies", "title": "Replies waiting for you",
         "items": [_lead_item(db, l, "replies", day, with_text=False) for l in replies]},
        {"key": "follow_ups", "title": "Follow-ups due",
         "items": [_lead_item(db, l, "follow_ups", day, with_text=True) for l in follow]},
        {"key": "demos", "title": "Demos to build",
         "items": [_lead_item(db, l, "demos", day, with_text=False) for l in demos]},
        {"key": "payments", "title": "Payments to chase", "items": payments},
        {"key": "referrals", "title": "Referrals to ask for", "items": referrals},
        {"key": "ready", "title": "Ready to contact",
         "items": [_lead_item(db, l, "ready", day, with_text=True) for l in ready[:max(0, int(ready_limit))]]},
    ]
    counts = {"replies": len(replies), "follow_ups": len(follow), "demos": len(demos),
              "payments": len(payments), "referrals": len(referrals), "ready": len(ready)}
    for section in sections:
        section["count"] = counts[section["key"]]
    return {"date": day, "sections": sections, "counts": counts, "total": sum(counts.values()),
            "lost_reasons": list(LOST_REASONS),
            "stages": [{"key": k, "label": v, "by_hand": k not in MONEY_STAGES} for k, v in STAGES]}


def today_line(counts: dict) -> str:
    """'3 replies waiting, 5 follow-ups due, 8 ready to contact' ('' when nothing is)."""
    words = (("replies", "reply waiting", "replies waiting"), ("follow_ups", "follow-up due", "follow-ups due"),
             ("demos", "demo to build", "demos to build"), ("payments", "payment to chase", "payments to chase"),
             ("referrals", "referral to ask for", "referrals to ask for"),
             ("ready", "ready to contact", "ready to contact"))
    return ", ".join(f"{counts[k]} {one if counts[k] == 1 else many}" for k, one, many in words if counts.get(k))


def stage_counts(db: Session) -> list:
    tally = {}
    for (stage,) in db.query(models.Lead.stage).all():
        tally[stage or "new"] = tally.get(stage or "new", 0) + 1
    return [{"key": k, "label": v, "count": tally.get(k, 0)} for k, v in STAGES]


# ── Endpoints ────────────────────────────────────────────────

def _lead_or_404(db: Session, lead_id: int) -> models.Lead:
    lead = db.query(models.Lead).filter(models.Lead.id == lead_id).first()
    if lead is None:
        raise HTTPException(404, "Lead not found")
    return lead


@router.get("/leads/today")
def get_today(db: Session = Depends(get_db)):
    return today(db)


@router.get("/leads/stages")
def get_stage_counts(db: Session = Depends(get_db)):
    return stage_counts(db)


@router.get("/leads/{lead_id}/thread")
def get_thread(lead_id: int, db: Session = Depends(get_db)):
    return thread(db, _lead_or_404(db, lead_id))


class SentBody(BaseModel):
    text: str | None = None
    channel: str | None = None


@router.post("/leads/{lead_id}/sent")
def post_sent(lead_id: int, payload: SentBody | None = None, db: Session = Depends(get_db)):
    """The Sent tap: Bandile sent it himself. Records the contact and sets what comes next."""
    lead = _lead_or_404(db, lead_id)
    with change_log.batch_scope(db, "ui"):
        result = record_contact(db, lead, text=payload.text if payload else None,
                                channel=(payload.channel if payload and payload.channel else "whatsapp"))
        db.commit()
    return result


class StageBody(BaseModel):
    stage: str
    reason: str | None = None
    retry_on: str | None = None
    ids: list[int] | None = None


@router.post("/leads/{lead_id}/stage")
def post_stage(lead_id: int, payload: StageBody, db: Session = Depends(get_db)):
    lead = _lead_or_404(db, lead_id)
    retry = clean_date(payload.retry_on) if payload.retry_on else None
    with change_log.batch_scope(db, "ui"):
        try:
            result = set_stage(db, lead, payload.stage, reason=payload.reason, retry_on=retry)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        db.commit()
    return result


class SnoozeBody(BaseModel):
    kind: str
    id: int
    days: int = 2


@router.post("/today/snooze")
def post_snooze(payload: SnoozeBody, db: Session = Depends(get_db)):
    with change_log.batch_scope(db, "ui"):
        try:
            result = snooze(db, payload.kind, payload.id, payload.days)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        db.commit()
    return result


@router.post("/clients/{client_id}/referral-asked")
def post_referral_asked(client_id: int, db: Session = Depends(get_db)):
    client = db.query(models.Client).filter(models.Client.id == client_id).first()
    if client is None:
        raise HTTPException(404, "Client not found")
    with change_log.batch_scope(db, "ui"):
        result = referral_asked(db, client)
        db.commit()
    return result


# ── Keeping stage and status together ────────────────────────

def _status_set(lead, value, oldvalue, initiator):
    """Code that sets a status (an approved send, a reply, a conversion, the scorer) moves
    the stage to match, unless the stage the lead is in already sits under that status."""
    if value == oldvalue or value not in STATUS_STAGES:
        return
    allowed = STATUS_STAGES[value]
    if lead.stage not in allowed:
        lead.stage = allowed[0]
    if value == "contacted" and lead.first_contact_at is None:
        lead.first_contact_at = datetime.utcnow()
    if value == "replied" and lead.first_reply_at is None:
        lead.first_reply_at = datetime.utcnow()
    if value == "disqualified" and not lead.stage_reason:
        lead.stage_reason = "Not a fit"


event.listen(models.Lead.status, "set", _status_set)
