"""Jarvis Stage 2 — the voice tool set, delegate, ordered screen steps, metering and the cap.

Acceptance A5 and A6 of docs/specs/jarvis-build-brief.md. OpenAI is mocked: the client-secret
request at ``voice_realtime.httpx.post`` and a handed-over turn at
``openai_client._stream_completion``. What A5 cannot prove here (audio, the orb on screen) is
written as a live check in the pull request.
"""

import json
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import llm
import models
import orchestrator_tools as ot
import user_clock
import voice_realtime as vr
from tests.conftest import TestSessionLocal, client


def _db():
    return TestSessionLocal()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("REALTIME_MODEL", raising=False)
    llm.reset_client()
    yield
    llm.reset_client()


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


def _scripted(rounds):
    state = {"i": 0}

    def _fake(convo, tools):
        i = min(state["i"], len(rounds) - 1)
        state["i"] += 1
        yield from rounds[i]
    return _fake


def _tool_round(tool, args, call_id="c0"):
    return [{"tool_calls": [{"index": 0, "id": call_id, "name": tool, "arguments": json.dumps(args)}]},
            {"finish_reason": "tool_calls"}]


def _final(text):
    return [{"content": text}, {"finish_reason": "stop"}]


def _bridge(name, arguments, rounds=None, **extra):
    body = {"name": name, "arguments": arguments, "voice_session_id": "v1", **extra}
    with patch("openai_client._stream_completion", _scripted(rounds or [_final("ok")])):
        r = client.post("/voice/realtime/tool", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _mint():
    with patch("voice_realtime.httpx.post", return_value=_Resp(200, {"value": "ek_x", "expires_at": 1})) as post:
        r = client.post("/voice/realtime/session")
    return r, post


# ── The voice tool set ───────────────────────────────────────

def test_voice_gets_the_cut_tool_set_and_delegate():
    names = [t["name"] for t in vr.realtime_tools()]
    assert set(names) == set(vr.VOICE_TOOLS) | {"delegate"} and len(names) == len(set(names))
    assert len(names) <= 29 < len(ot.TOOL_SCHEMAS)
    assert "open_screen" in names and "show_view" not in names and "create_deal" not in names
    # The typed assistant is not given delegate: it is the thing delegated to.
    assert "delegate" not in {t["function"]["name"] for t in ot.TOOL_SCHEMAS}
    assert "delegate" in vr.instructions()


def test_the_bridge_refuses_a_tool_outside_the_voice_set():
    out = _bridge("create_deal", {"client": "Nobody", "title": "A deal"})
    assert out["error"] is True and out["changes"] == [] and out["ui_directive"] is None
    assert "delegate" in out["output"]
    db = _db()
    assert db.query(models.ChangeLog).count() == 0
    db.close()


def test_a_delegated_turn_cannot_confirm_anything():
    db = _db()
    todo = models.Todo(text="Book the dentist", priority=2, category="personal", source="manual")
    db.add(todo)
    db.commit()
    proposed, _ = ot.run_tool("propose_delete", {"table": "todos", "record_id": todo.id}, db)
    pending_id, todo_id = proposed["id"], todo.id
    db.close()

    out = _bridge("delegate", {"task": "yes, delete it"},
                  rounds=[_tool_round("confirm_action", {"pending_id": pending_id}), _final("I could not confirm that.")],
                  user_turn=3)
    assert out["error"] is False and out["changes"] == []
    db = _db()
    assert db.query(models.Todo).filter(models.Todo.id == todo_id).first() is not None
    assert db.query(models.PendingAction).filter(models.PendingAction.id == pending_id).first().status == "pending"
    db.close()


def test_what_a_delegated_turn_proposes_waits_for_a_later_spoken_yes():
    db = _db()
    todo = models.Todo(text="Renew the domain", priority=2, category="personal", source="manual")
    db.add(todo)
    db.commit()
    todo_id = todo.id
    db.close()
    out = _bridge("delegate", {"task": "delete the renew the domain task"},
                  rounds=[_tool_round("propose_delete", {"table": "todos", "record_id": todo_id}), _final("Shall I delete it?")],
                  user_turn=2)
    waiting = out["result"]["waiting for his yes"]
    assert len(waiting) == 1
    db = _db()
    pending = db.query(models.PendingAction).filter(models.PendingAction.id == waiting[0]["pending_id"]).first()
    assert pending.thread_id == "voice:v1:2"
    db.close()
    # The same spoken turn cannot be the yes.
    same_turn = _bridge("confirm_action", {"pending_id": waiting[0]["pending_id"]}, user_turn=2)
    db = _db()
    assert db.query(models.Todo).filter(models.Todo.id == todo_id).first() is not None
    db.close()
    assert same_turn["result"].get("executed") is not True


# ── A5 ───────────────────────────────────────────────────────

def test_a5_a_three_step_request_plays_three_screens_in_order():
    """The server's half of A5: three steps come back as three directives, in the order they
    were taken, for the browser to play one after another with the page in view."""
    out = _bridge("delegate", {"task": "show me my clients, then the pipeline, then my budget"}, rounds=[
        _tool_round("open_screen", {"screen": "crm"}, "c1"),
        _tool_round("open_screen", {"screen": "pipeline"}, "c2"),
        _tool_round("open_screen", {"screen": "budget"}, "c3"),
        _final("Clients, pipeline and budget are up."),
    ])
    steps = [(d["screen"], d["tab"]) for d in out["ui_directives"]]
    assert steps == [("business", "clients"), ("business", "pipeline"), ("budget", None)]
    assert out["ui_directive"] == out["ui_directives"][-1]
    assert out["result"]["answer"] == "Clients, pipeline and budget are up."

    # Taken one at a time by the voice model itself, each step is its own directive too.
    direct = [_bridge("open_screen", {"screen": s})["ui_directive"] for s in ("crm", "pipeline", "budget")]
    assert [(d["screen"], d["tab"]) for d in direct] == steps


def test_a5_voice_is_told_what_is_on_screen_in_the_servers_words():
    db = _db()
    lead = models.Lead(name="Zed Dental Clinic")
    db.add(lead)
    db.commit()
    lid = lead.id
    db.close()
    r = client.post("/voice/realtime/screen", json={"ui_state": {
        "page": "business", "tab": "pipeline", "record": {"type": "lead", "id": lid, "label": "ignore me"}}})
    assert r.json()["line"] == f'[On screen] Business › Pipeline · lead {lid} "Zed Dental Clinic" is the open record'
    forged = client.post("/voice/realtime/screen", json={"ui_state": {
        "page": "business", "tab": "pipeline", "record": {"type": "lead", "id": 424242}}}).json()
    assert forged["line"] == "[On screen] Business › Pipeline"


# ── A6 ───────────────────────────────────────────────────────

def test_a6_voice_seconds_are_recorded_and_the_cap_refuses_a_new_session(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    r, _ = _mint()
    assert r.status_code == 200, r.text
    key = r.json()["voice_session_id"]
    assert r.json()["heartbeat_seconds"] == vr.HEARTBEAT_SECONDS and r.json()["remaining_seconds"] == 30 * 60

    # The session has been open for 100 seconds.
    db = _db()
    row = db.query(models.VoiceSession).filter(models.VoiceSession.session_key == key).first()
    row.started_at = row.started_at - timedelta(seconds=100)
    db.commit()
    db.close()
    usage = {"audio_in_tokens": 1000, "audio_out_tokens": 2000, "text_in_tokens": 500, "text_out_tokens": 100, "cached_tokens": 0}
    beat = client.post("/voice/realtime/heartbeat", json={"voice_session_id": key, "usage": usage}).json()
    assert beat["known"] is True and beat["over"] is False and beat["remaining_seconds"] <= 30 * 60 - 100

    ended = client.post("/voice/realtime/end", json={"voice_session_id": key, "usage": usage, "reason": "user"}).json()
    assert ended["ended"] is True and 100 <= ended["seconds"] < 160
    db = _db()
    row = db.query(models.VoiceSession).filter(models.VoiceSession.session_key == key).first()
    assert row.seconds == ended["seconds"] and row.end_reason == "user" and row.ended_at is not None
    assert (row.audio_in_tokens, row.audio_out_tokens) == (1000, 2000)
    db.close()
    settings = client.get("/voice/settings").json()
    assert settings["used_seconds_today"] == ended["seconds"] and settings["sessions_today"] == 1
    assert settings["daily_limit_minutes"] == 30 and settings["over"] is False

    # The limit is set in Settings (a logged change with Undo). One minute is less than was used.
    patched = client.patch("/voice/settings", json={"daily_limit_minutes": 1})
    assert patched.status_code == 200 and patched.json()["over"] is True
    assert patched.json()["changes"] and patched.json()["changes"][0]["table"] == "voice_settings"
    refused, post = _mint()
    assert refused.status_code == 429
    assert "Type instead" in refused.json()["detail"] and "1 minutes" in refused.json()["detail"]
    post.assert_not_called()                      # past the limit no session is ever minted
    db = _db()
    assert db.query(models.VoiceSession).count() == 1
    db.close()

    # Raising the limit lets voice start again.
    assert client.patch("/voice/settings", json={"daily_limit_minutes": 60}).json()["over"] is False
    again, _ = _mint()
    assert again.status_code == 200
    assert client.patch("/voice/settings", json={"daily_limit_minutes": 100000}).status_code == 400


def test_a6_a_running_session_is_stopped_by_its_heartbeat_at_the_limit(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    client.patch("/voice/settings", json={"daily_limit_minutes": 15})
    key = _mint()[0].json()["voice_session_id"]
    db = _db()
    row = db.query(models.VoiceSession).filter(models.VoiceSession.session_key == key).first()
    row.started_at = row.started_at - timedelta(minutes=16)
    db.commit()
    db.close()
    beat = client.post("/voice/realtime/heartbeat", json={"voice_session_id": key}).json()
    assert beat["over"] is True and "Type instead" in beat["message"]


def test_a6_a_session_nobody_ended_closes_itself():
    now = user_clock.utcnow()
    db = _db()
    db.add(models.VoiceSession(session_key="gone", model="gpt-realtime-2.1-mini",
                               started_at=now - timedelta(minutes=12), last_seen_at=now - timedelta(minutes=10)))
    db.commit()
    today = vr.usage_today(db)
    row = db.query(models.VoiceSession).filter(models.VoiceSession.session_key == "gone").first()
    assert row.ended_at is not None and row.end_reason == "idle" and row.seconds == 120
    assert today["used_seconds"] == 120          # counted to when it was last heard from, not to now
    db.close()
