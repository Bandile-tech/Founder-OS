"""
Real-time voice (Rebuild Stage 5).

  POST /voice/realtime/session     mint a short-lived client secret for the browser.
                                   The server's API key never leaves the server.
  POST /voice/realtime/tool        run one tool call made by the realtime model, through
                                   the same tool registry, change log and confirmation
                                   rules as the typed assistant. Persists the call and
                                   result into the default conversation thread.
  POST /voice/realtime/transcript  save a user or assistant transcript line into the
                                   default conversation thread.
  POST /voice/realtime/heartbeat   the browser says the session is still open (and what
                                   it has used); the answer says how much of today is left
  POST /voice/realtime/end         the session is over
  POST /voice/realtime/screen      what is on screen, checked, as the one line the voice
                                   model is told
  GET, PATCH /voice/settings       today's use and the daily limit

The voice model carries a short tool set (``VOICE_TOOLS``), not the whole registry: talk,
screens and quick tools. Anything else it hands over with ``delegate``, which runs one
ordinary typed turn. The bridge refuses a tool outside the set, so the list is enforced
here and not only by leaving tools out of the session. Every session is metered
(``voice_sessions``) and a new one is refused once today's limit is used.

Real-time voice stays on OpenAI. The model is the ``realtime`` route, the output voice is
that route's ``voice`` parameter, and the input transcription model is the
``realtime_transcribe`` route (all seeded by m026 from ``REALTIME_MODEL``, ``REALTIME_VOICE``
and ``REALTIME_TRANSCRIBE_MODEL``). The tool calls the voice model makes run on this
server, through the same registry as the typed assistant.

The upstream request shapes follow OpenAI's Realtime WebRTC guide (checked 2026-11-05):
``POST /v1/realtime/client_secrets`` with ``{"session": {"type": "realtime", "model", "audio":
{"output": {"voice"}}, ...}}``, then the browser posts its SDP offer to
``/v1/realtime/calls`` with the ephemeral key; data channel ``oai-events``. If OpenAI rejects
the session request, the 502 body carries its own error message.
"""

import json
import time
import uuid
from datetime import timedelta
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

import llm
import models
import change_log
import conversation
import orchestrator_tools
import user_clock
from database import get_db

router = APIRouter()

from llm_adapters import openai_adapter

OPENAI_REALTIME_BASE = openai_adapter.REALTIME_BASE
CLIENT_SECRET_TTL_SECONDS = 600
SILENCE_TIMEOUT_SECONDS = 120   # the browser ends the session after this much silence
HEARTBEAT_SECONDS = 20          # how often the browser says the session is still open
STALE_AFTER_SECONDS = 90        # no word for this long: the session is counted as over
MAX_LIMIT_MINUTES = 240

# What the voice model may call. Talk, screens and quick tools; the rest goes to delegate.
# propose_delete and request_send are here because the spoken-yes rule is built on them:
# the proposal has to be made in a spoken turn for a later spoken yes to answer it.
VOICE_TOOLS = (
    "open_screen",
    "get_dashboard_state", "get_deadlines", "crm_lookup", "find_leads", "get_finance",
    "calendar_today", "notes_search", "notes_read", "agent_status",
    "route_brain_dump", "add_todos", "complete_task", "notes_append", "update_syllabus",
    "add_lead", "update_lead", "create_client", "log_communication", "set_follow_up", "log_transactions",
    "set_reminder", "calendar_add_event", "remember",
    "propose_delete", "request_send", "confirm_action", "cancel_action",
)
DELEGATE = "delegate"
DELEGATE_TOOL = {
    "type": "function",
    "name": DELEGATE,
    "description": (
        "Hand a job to the full assistant when it needs a tool you do not have or more than a "
        "couple of steps (research, drafting outreach, projects, deals, payments, applications, "
        "agents, model settings, the vault). Say in plain words what Bandile wants, with every "
        "name and figure he gave. You get back what was done and what is waiting for him. It can "
        "prepare and propose; it can never confirm a send or a delete."),
    "parameters": {"type": "object", "properties": {
        "task": {"type": "string", "description": "What he wants done, in full, in his words."}},
        "required": ["task"]},
}

VOICE_ADDENDUM = """
VOICE MODE
You are speaking aloud. Keep replies short — two or three sentences unless asked for more.
Say what you did after a tool runs ("Done — marked the Business essay complete"). Ask one
question at a time. Never read out ids or JSON. While a screen opens or a tool runs, say in a
few words what you are doing ("Opening your clients"). Never say something is added, changed
or sent until the tool result says it was. You carry only some of the tools named above: for
anything you have no tool for, call delegate with what he asked, then tell him what came back. Deletes still need a spoken yes before
confirm_action. Before a send, read the message and who it goes to aloud, then wait: only a
plain spoken yes after that lets confirm_action send it. Never call confirm_action in the
same turn that proposed the action, even when he opened with "yes": that yes was said
before he heard what you are asking him to approve.
"""


VOICE_UNAVAILABLE = "Voice isn't available right now. Please try again in a moment."

# ── Spoken confirmation ──────────────────────────────────────
# A spoken yes only approves what was put to Bandile BEFORE he said it. The browser numbers
# his spoken turns and sends the number with every tool call and every transcript line. A
# pending action proposed by voice remembers the turn it was proposed in
# (``pending_actions.thread_id = "voice:<session>:<turn>"``); confirming it by voice needs a
# LATER turn, and for a send that later turn's own words must be a plain yes.
#
# Why the turn and not the order of arrival: the transcript of what he said reaches the
# server late, often after the tool call it led to. "Yes, send it" would otherwise be saved
# after the send was requested and read as the answer to it.
SAME_TURN = ("it was proposed in this same spoken turn, so nothing he has said is an answer to it yet. "
             "Read it out to him, ask, and wait for him to reply")
NO_TURN = ("this voice session cannot show when he answered. Ask him to tap Confirm on the screen")
NOT_HEARD = ("his answer has not come through as words yet. Ask him to say yes again, or to tap Confirm on the screen")
NOT_A_YES = ("what he said was not a plain yes. Ask him plainly; he can also tap Confirm on the screen")
YES_WAIT_SECONDS = 3.0          # a transcript usually lands within a second of the tool call
_MAX_SESSIONS = 50
_SPOKEN: dict[str, dict[int, int]] = {}     # voice session → {spoken turn → chat_messages.id of what he said}


def _remember_spoken(session: str | None, turn: int | None, message_id: int) -> None:
    if not session or turn is None:
        return
    _SPOKEN.setdefault(session, {})[int(turn)] = message_id
    while len(_SPOKEN) > _MAX_SESSIONS:
        _SPOKEN.pop(next(iter(_SPOKEN)))


def _proposed_in(pending) -> tuple[str | None, int | None]:
    """(voice session, spoken turn) a pending action was proposed in, when it was by voice."""
    parts = str(pending.thread_id or "").split(":")
    if len(parts) != 3 or parts[0] != "voice":
        return None, None
    try:
        return parts[1], int(parts[2])
    except ValueError:
        return parts[1], None


def spoken_refusal(db: Session, pending, *, needs_yes: bool) -> str | None:
    """Why a confirmation arriving by voice must NOT go ahead, or None when it may.

    Every kind of action: not in the spoken turn that proposed it. A send (``needs_yes``)
    also needs the words of a later turn to be a plain yes."""
    import outreach
    voice = db.info.get("voice") or {}
    session, turn = voice.get("session"), voice.get("user_turn")
    proposed_session, proposed_turn = _proposed_in(pending)
    same_session = proposed_session is not None and proposed_session == session
    if same_session and turn is not None and proposed_turn is not None and turn <= proposed_turn:
        return SAME_TURN
    if not needs_yes:
        return None
    if turn is None or (same_session and proposed_turn is None):
        return NO_TURN
    waited = 0.0
    while True:
        message_id = (_SPOKEN.get(session) or {}).get(int(turn))
        if message_id is not None or waited >= YES_WAIT_SECONDS:
            break
        time.sleep(0.2)
        waited += 0.2
    if message_id is None:
        return NOT_HEARD
    db.expire_all()
    said = db.query(models.ChatMessage).filter(models.ChatMessage.id == message_id).first()
    if said is None or said.role != "user" or not outreach.reads_as_yes(said.content):
        return NOT_A_YES
    # And it must have been said after the request existed: a yes from before it (in this
    # voice session or any other) is an answer to something else.
    try:
        after = int(json.loads(pending.payload_json or "{}").get("after_message_id") or 0)
    except (ValueError, TypeError):
        after = 0
    if said.id <= after or (said.created_at and pending.created_at and said.created_at < pending.created_at):
        return NOT_A_YES
    return None


def realtime_model() -> str:
    return llm.model_for("realtime")


def realtime_voice() -> str:
    return llm.route("realtime").params.get("voice") or "alloy"


def transcribe_model() -> str:
    return llm.model_for("realtime_transcribe")


def realtime_tools() -> list[dict]:
    """The voice tool set in the realtime API's flat tool shape: the tools named in
    ``VOICE_TOOLS`` from the orchestrator's registry, in the registry's order, then delegate."""
    out = []
    for t in orchestrator_tools.TOOL_SCHEMAS:
        fn = t.get("function", {})
        if fn.get("name") not in VOICE_TOOLS:
            continue
        out.append({
            "type": "function",
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
        })
    out.append(DELEGATE_TOOL)
    return out


# ── Metering and the daily limit ─────────────────────────────

def voice_settings(db: Session) -> models.VoiceSettings:
    row = db.query(models.VoiceSettings).filter(models.VoiceSettings.id == 1).first()
    if row is None:
        row = models.VoiceSettings(id=1, daily_limit_minutes=30, updated_at=user_clock.utcnow())
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _length(row: models.VoiceSession, now) -> int:
    """How long a session has run. An open one that has gone quiet stopped when it was last
    heard from; a live one is counted up to now."""
    if row.ended_at is not None:
        return int(row.seconds or 0)
    until = now if (now - row.last_seen_at).total_seconds() <= STALE_AFTER_SECONDS else row.last_seen_at
    return max(0, int((until - row.started_at).total_seconds()))


def _close_stale(db: Session, now) -> None:
    """Sessions the browser never ended (a closed tab, a dead connection) close themselves."""
    cutoff = now - timedelta(seconds=STALE_AFTER_SECONDS)
    stale = db.query(models.VoiceSession).filter(
        models.VoiceSession.ended_at.is_(None), models.VoiceSession.last_seen_at < cutoff).all()
    for row in stale:
        row.seconds = max(0, int((row.last_seen_at - row.started_at).total_seconds()))
        row.ended_at, row.end_reason = row.last_seen_at, "idle"
    if stale:
        db.commit()


def usage_today(db: Session, now=None) -> dict:
    """Seconds of live voice used today (the user's day) against the limit."""
    from agents import schedule
    now = now or user_clock.utcnow()
    _close_stale(db, now)
    today = user_clock.today()
    start = schedule.to_utc(user_clock.now().replace(year=today.year, month=today.month, day=today.day,
                                                     hour=0, minute=0, second=0, microsecond=0))
    rows = db.query(models.VoiceSession).filter(models.VoiceSession.started_at >= start).all()
    used = sum(_length(r, now) for r in rows)
    limit = int(voice_settings(db).daily_limit_minutes or 0) * 60
    return {"used_seconds": used, "limit_seconds": limit, "remaining_seconds": max(0, limit - used),
            "sessions": len(rows), "cost_usd": round(sum(r.estimated_cost_usd or 0.0 for r in rows), 4),
            "over": used >= limit}


def limit_message(db: Session) -> str:
    minutes = int(voice_settings(db).daily_limit_minutes or 0)
    return (f"Today's {minutes} minutes of live voice are used. Type instead, or raise the limit "
            "in Settings.")


def _estimate_cost(db: Session, model: str | None, usage: dict) -> float:
    """USD for a session's reported tokens, from ``model_prices``. 0 when a rate is missing."""
    price = db.query(models.ModelPrice).filter(models.ModelPrice.model == model).first()
    if price is None:
        return 0.0
    cached = int(usage.get("cached_tokens") or 0)
    text_in = max(0, int(usage.get("text_in_tokens") or 0) - cached)
    cost = (text_in * float(price.input_per_mtok or 0)
            + cached * float(price.cached_input_per_mtok if price.cached_input_per_mtok is not None
                             else (price.input_per_mtok or 0))
            + int(usage.get("text_out_tokens") or 0) * float(price.output_per_mtok or 0)
            + int(usage.get("audio_in_tokens") or 0) * float(price.audio_input_per_mtok or 0)
            + int(usage.get("audio_out_tokens") or 0) * float(price.audio_output_per_mtok or 0))
    return round(cost / 1_000_000, 6)


_USAGE_FIELDS = ("audio_in_tokens", "audio_out_tokens", "text_in_tokens", "text_out_tokens", "cached_tokens")


def _touch(db: Session, session_key: str | None, usage: dict | None = None, *, end: str | None = None):
    """Note that a session is alive (or over), with the running totals the browser reports."""
    if not session_key:
        return None
    row = db.query(models.VoiceSession).filter(models.VoiceSession.session_key == session_key).first()
    if row is None or row.ended_at is not None:
        return row
    now = user_clock.utcnow()
    row.last_seen_at = now
    if isinstance(usage, dict):
        for name in _USAGE_FIELDS:
            try:
                # Totals only ever grow: a smaller number is a late or confused report.
                setattr(row, name, max(int(getattr(row, name) or 0), int(usage.get(name) or 0)))
            except (TypeError, ValueError):
                continue
        row.estimated_cost_usd = _estimate_cost(db, row.model, {n: getattr(row, n) for n in _USAGE_FIELDS})
    if end:
        row.ended_at, row.end_reason = now, str(end)[:20]
        row.seconds = max(0, int((now - row.started_at).total_seconds()))
    db.commit()
    return row


def instructions() -> str:
    from openai_client import _load_orchestrator_prompt
    return _load_orchestrator_prompt().rstrip() + "\n" + VOICE_ADDENDUM


def session_config() -> dict:
    """The session object sent when minting the client secret."""
    return {
        "type": "realtime",
        "model": realtime_model(),
        "instructions": instructions(),
        "tools": realtime_tools(),
        "tool_choice": "auto",
        "audio": {
            "input": {
                "transcription": {"model": transcribe_model()},
                "turn_detection": {
                    "type": "server_vad",
                    "create_response": True,
                    "interrupt_response": True,
                    "silence_duration_ms": 600,
                },
            },
            "output": {"voice": realtime_voice()},
        },
    }


# ── Session ──────────────────────────────────────────────────

@router.post("/voice/realtime/session")
def create_realtime_session(db: Session = Depends(get_db)):
    key = llm.api_key()
    if not key:
        raise HTTPException(503, "OPENAI_API_KEY is not set — real-time voice is disabled.")
    today = usage_today(db)
    if today["over"]:
        # Checked in code before a session is ever minted: past the limit there is no session.
        raise HTTPException(429, limit_message(db))
    body = {
        "expires_after": {"anchor": "created_at", "seconds": CLIENT_SECRET_TTL_SECONDS},
        "session": session_config(),
    }
    started = time.monotonic()
    try:
        resp = openai_adapter.realtime_client_secret(body)
    except httpx.HTTPError as exc:
        print(f"[voice] could not reach OpenAI realtime: {exc}")
        raise HTTPException(502, VOICE_UNAVAILABLE)
    if resp.status_code >= 400:
        detail = resp.text[:600]
        try:
            detail = resp.json().get("error", {}).get("message", detail)
        except Exception:  # noqa: BLE001
            pass
        print(f"[voice] OpenAI rejected the realtime session ({resp.status_code}): {detail}")
        raise HTTPException(502, VOICE_UNAVAILABLE)
    data = resp.json()
    secret = data.get("value") or (data.get("client_secret") or {}).get("value")
    expires_at = data.get("expires_at") or (data.get("client_secret") or {}).get("expires_at")
    if not secret:
        print("[voice] OpenAI returned no client secret.")
        raise HTTPException(502, VOICE_UNAVAILABLE)
    llm.log_usage(db, model=realtime_model(), purpose="realtime_session",
                  duration_ms=int((time.monotonic() - started) * 1000))
    session_key = uuid.uuid4().hex
    now = user_clock.utcnow()
    db.add(models.VoiceSession(session_key=session_key, model=realtime_model(), started_at=now, last_seen_at=now))
    db.commit()
    return {
        "client_secret": {"value": secret, "expires_at": expires_at},
        "model": realtime_model(),
        "voice": realtime_voice(),
        "voice_session_id": session_key,
        "remaining_seconds": today["remaining_seconds"],
        "heartbeat_seconds": HEARTBEAT_SECONDS,
        "calls_url": f"{OPENAI_REALTIME_BASE}/calls",
        "silence_timeout_seconds": SILENCE_TIMEOUT_SECONDS,
        "thread_id": conversation.DEFAULT_THREAD_ID,
    }


# ── Tool bridge ──────────────────────────────────────────────

class ToolCallRequest(BaseModel):
    name: str
    arguments: Any = None          # JSON string or object
    call_id: Optional[str] = None
    voice_session_id: Optional[str] = None
    user_turn: Optional[int] = None        # which spoken turn of his this call follows
    ui_state: Optional[dict] = None        # what is on screen (checked before anything reads it)


def _delegate(db: Session, payload: "ToolCallRequest", args: dict, call_id: str) -> dict:
    """Hand a job to the full assistant: one ordinary typed turn, saved as its own turn in
    the thread. It runs with ``db.info["delegated"]`` set, which is what stops
    ``confirm_action`` inside it. Whatever it proposes remembers the spoken turn it was
    proposed in, so only a LATER spoken yes can approve it."""
    import orchestrator
    task = str(args.get("task") or "").strip()
    if not task:
        result = {"error": "say what to hand over"}
        return {"call_id": call_id, "name": DELEGATE, "result": result, "summary": "nothing to hand over",
                "error": True, "changes": [], "output": orchestrator_tools.for_model(DELEGATE, result),
                "ui_directive": None, "ui_directives": []}
    newest_pending = db.query(models.PendingAction.id).order_by(models.PendingAction.id.desc()).first()
    db.info["voice"] = {"session": payload.voice_session_id, "user_turn": payload.user_turn}
    db.info["delegated"] = True
    try:
        outcome = orchestrator.run_turn(
            task, db, session_id=f"voice:{payload.voice_session_id or 'none'}:delegate",
            ui_state=payload.ui_state, saved_text=f"[Handed over by voice] {task}")
        proposed = db.query(models.PendingAction).filter(
            models.PendingAction.id > (newest_pending[0] if newest_pending else 0),
            models.PendingAction.status == "pending").all()
        for pending in proposed:
            pending.thread_id = f"voice:{payload.voice_session_id or 'none'}:" \
                                f"{payload.user_turn if payload.user_turn is not None else 'unknown'}"
        db.commit()
    finally:
        db.info.pop("delegated", None)
        db.info.pop("voice", None)
    result = {"answer": outcome["final"],
              "waiting for his yes": [{"pending_id": p["id"], "what": p["summary"]} for p in outcome["pending"]],
              "suggestions waiting": len(outcome["suggestions"])}
    directives = outcome.get("ui_directives") or []
    return {"call_id": call_id, "name": DELEGATE, "result": result,
            "summary": f"handed over: {len(outcome['changes'])} change(s)", "error": False,
            "changes": outcome["changes"], "output": orchestrator_tools.for_model(DELEGATE, result),
            "ui_directive": directives[-1] if directives else None, "ui_directives": directives}


@router.post("/voice/realtime/tool")
def run_realtime_tool(payload: ToolCallRequest, db: Session = Depends(get_db)):
    """Execute one function call from the realtime model. Same registry, same change
    log, same confirmation rules as the typed assistant; never raises on a tool error."""
    args = payload.arguments
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            args = {}
    args = args if isinstance(args, dict) else {}
    call_id = payload.call_id or f"voice_{uuid.uuid4().hex[:12]}"
    session_tag = f"voice:{payload.voice_session_id}" if payload.voice_session_id else "voice"
    _touch(db, payload.voice_session_id)
    if payload.name == DELEGATE:
        return _delegate(db, payload, args, call_id)
    if payload.name not in VOICE_TOOLS:
        # Enforced here, not only by what the session was given: a name outside the set is refused.
        known = payload.name in orchestrator_tools._TOOL_DISPATCH
        result = {"error": (f"'{payload.name}' is not a voice tool. Call delegate with what he asked."
                            if known else f"unknown tool: {payload.name}")}
        return {"call_id": call_id, "name": payload.name, "result": result, "summary": result["error"],
                "error": True, "changes": [], "output": orchestrator_tools.for_model(payload.name, result),
                "ui_directive": None, "ui_directives": []}

    change_log.begin_batch(db, "assistant")
    # For the length of this call the tools can see that it came by voice, and in which turn.
    db.info["voice"] = {"session": payload.voice_session_id, "user_turn": payload.user_turn}
    try:
        import screens
        db.info["ui"] = screens.validate_ui_state(db, payload.ui_state)
    except Exception:  # noqa: BLE001 — a bad screen hint is no hint
        db.info["ui"] = None
    newest_pending = db.query(models.PendingAction.id).order_by(models.PendingAction.id.desc()).first()
    closed = False
    try:
        conversation.save_message(
            db, "assistant", "", session_id=session_tag,
            tool_calls=[{"id": call_id, "type": "function",
                         "function": {"name": payload.name, "arguments": json.dumps(args)}}],
        )
        try:
            result, summary = orchestrator_tools.run_tool(payload.name, args, db)
        except Exception as exc:  # noqa: BLE001 — run_tool should never raise
            print(f"[voice] tool {payload.name} crashed: {type(exc).__name__}: {exc}")
            result, summary = {"error": "The tool failed."}, "The tool failed."
        output = orchestrator_tools.for_model(payload.name, result)
        # Anything this call proposed remembers the spoken turn it was proposed in.
        proposed = db.query(models.PendingAction).filter(
            models.PendingAction.id > (newest_pending[0] if newest_pending else 0),
            models.PendingAction.status == "pending").all()
        for pending in proposed:
            pending.thread_id = f"voice:{payload.voice_session_id or 'none'}:" \
                                f"{payload.user_turn if payload.user_turn is not None else 'unknown'}"
        conversation.save_message(db, "tool", output, session_id=session_tag, tool_call_id=call_id)
        closed = True
        changes = change_log.current_batch_changes(db)
    finally:
        db.info.pop("voice", None)
        db.info.pop("ui", None)
        if not closed:
            # Cancelled between saving the call and saving its result: close it so the
            # shared thread never holds an unanswered tool call.
            try:
                conversation.save_message(db, "tool", conversation.INTERRUPTED_RESULT,
                                          session_id=session_tag, tool_call_id=call_id)
            except Exception as exc:  # noqa: BLE001
                print(f"[voice] could not close tool call {call_id}: {exc}")
        change_log.end_batch(db)
    return {
        "call_id": call_id, "name": payload.name, "result": result, "summary": summary,
        "error": isinstance(result, dict) and "error" in result, "changes": changes,
        "output": output,
        "ui_directive": result.get("ui_directive") if isinstance(result, dict) else None,
        "ui_directives": [result["ui_directive"]] if isinstance(result, dict) and result.get("ui_directive") else [],
    }


# ── Transcript ───────────────────────────────────────────────

class TranscriptLine(BaseModel):
    role: str                      # user | assistant
    text: str
    voice_session_id: Optional[str] = None
    changes: Optional[list] = None
    user_turn: Optional[int] = None        # for a user line: which spoken turn these words are


@router.post("/voice/realtime/transcript")
def save_transcript(payload: TranscriptLine, db: Session = Depends(get_db)):
    role = payload.role if payload.role in ("user", "assistant") else None
    text = (payload.text or "").strip()
    if role is None:
        raise HTTPException(400, "role must be user or assistant")
    if not text:
        return {"saved": False}
    session_tag = f"voice:{payload.voice_session_id}" if payload.voice_session_id else "voice"
    _touch(db, payload.voice_session_id)
    row = conversation.save_message(db, role, text, session_id=session_tag, changes=payload.changes or None)
    if role == "user":
        _remember_spoken(payload.voice_session_id, payload.user_turn, row.id)
    return {"saved": True, "id": row.id, "thread_id": row.thread_id}


# ── Heartbeat, end, screen ───────────────────────────────────

class SessionBeat(BaseModel):
    voice_session_id: str
    usage: Optional[dict] = None           # running token totals from the real-time API's usage events
    reason: Optional[str] = None           # for /end: user | silence | limit | error


@router.post("/voice/realtime/heartbeat")
def heartbeat(payload: SessionBeat, db: Session = Depends(get_db)):
    """The session is still open. The answer tells the browser when to stop: past the limit
    it closes the session itself and says why."""
    row = _touch(db, payload.voice_session_id, payload.usage)
    today = usage_today(db)
    return {"known": row is not None, "ended": bool(row is not None and row.ended_at is not None),
            "remaining_seconds": today["remaining_seconds"], "over": today["over"],
            "message": limit_message(db) if today["over"] else None}


@router.post("/voice/realtime/end")
def end_session(payload: SessionBeat, db: Session = Depends(get_db)):
    row = _touch(db, payload.voice_session_id, payload.usage, end=payload.reason or "user")
    return {"ended": row is not None, "seconds": int(row.seconds or 0) if row is not None else 0,
            "cost_usd": float(row.estimated_cost_usd or 0.0) if row is not None else 0.0}


class ScreenState(BaseModel):
    ui_state: Optional[dict] = None


@router.post("/voice/realtime/screen")
def screen_line(payload: ScreenState, db: Session = Depends(get_db)):
    """What is on screen, checked against the registry and the database, as the one line the
    voice model is told. The browser passes the line on; it never writes it."""
    import screens
    state = screens.validate_ui_state(db, payload.ui_state)
    return {"line": screens.describe_ui_state(state), "state": state}


# ── Settings ─────────────────────────────────────────────────

def serialize_settings(db: Session) -> dict:
    today = usage_today(db)
    return {"daily_limit_minutes": int(voice_settings(db).daily_limit_minutes or 0),
            "used_seconds_today": today["used_seconds"], "remaining_seconds": today["remaining_seconds"],
            "sessions_today": today["sessions"], "cost_usd_today": today["cost_usd"], "over": today["over"],
            "choices": [15, 30, 60, 120]}


@router.get("/voice/settings")
def get_voice_settings(db: Session = Depends(get_db)):
    return serialize_settings(db)


@router.patch("/voice/settings")
def patch_voice_settings(payload: dict, db: Session = Depends(get_db)):
    try:
        minutes = int(payload.get("daily_limit_minutes"))
    except (TypeError, ValueError):
        raise HTTPException(400, "daily_limit_minutes must be a number")
    if not 0 <= minutes <= MAX_LIMIT_MINUTES:
        raise HTTPException(400, f"daily_limit_minutes must be between 0 and {MAX_LIMIT_MINUTES}")
    row = voice_settings(db)
    with change_log.batch_scope(db, "ui"):
        before = change_log.snapshot(row)
        row.daily_limit_minutes, row.updated_at = minutes, user_clock.utcnow()
        change = change_log.record_update(db, row, before, f"Daily voice limit set to {minutes} minutes")
    db.commit()
    return {**serialize_settings(db), "changes": [change] if change else []}
