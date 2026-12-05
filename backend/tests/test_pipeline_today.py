"""
CRM pipeline, pull request 1 — the Today list, its one-tap actions, the briefing line and
the assistant.

  1. Today: six sections in urgency order, each item with its taps
  2. the WhatsApp link opens the chat with the prepared text; the assistant never sees it
  3. Snooze hides an item for two days; every tap undoes
  4. a referral ask appears when a client is Live and goes when asked
  5. the briefing carries one line however many leads there are
  6. the assistant: update_lead, "who do I follow up today", "Donz replied", open the screen
  7. voice carries update_lead; the tool ceiling is 70

No network and no OpenAI. Synthetic names only.
"""

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import briefing
import change_log
import crm
import llm
import models
import orchestrator_tools as ot
import pipeline
import screens
import voice_realtime as vr
from tests.conftest import TestSessionLocal, client

TODAY = date.today()


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    llm.reset_client()
    yield
    llm.reset_client()


def _db():
    return TestSessionLocal()


def _lead(name, number, **fields):
    r = client.post("/leads", json={"name": name, "whatsapp": number, **fields})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _due(lead_id, days_ago=0):
    """Contacted, with the follow-up due ``days_ago`` days ago."""
    client.post(f"/leads/{lead_id}/sent")
    db = _db()
    db.query(models.Lead).filter(models.Lead.id == lead_id).one().next_follow_up_at = TODAY - timedelta(days=days_ago)
    db.commit()
    db.close()


def _sections():
    data = client.get("/leads/today").json()
    return data, {s["key"]: s for s in data["sections"]}


def _scene():
    """One lead in each lead section, a payment to chase and a client that is Live."""
    waiting = _lead("Copper Kettle Cakes", "0966000222")
    client.post(f"/leads/{waiting}/sent")
    client.post(f"/leads/{waiting}/replied", json={"summary": "How much is it?"})
    due = _lead("Maple Thread Boutique", "0977000111")
    _due(due, days_ago=1)
    demo = _lead("Lumen Phone Fix", "0955000333")
    client.post(f"/leads/{demo}/stage", json={"stage": "demo"})
    ready = _lead("Sable Shoe House", "0955000444")
    db = _db()
    db.add(models.OutreachMessage(lead_id=ready, channel="whatsapp", direction="out",
                                  body="Hello Sable & co, 50% faster orders?", status="draft", created_by="import"))
    live = models.Client(name="Juniper Gifts", status="active")
    db.add(live)
    db.flush()
    with change_log.batch_scope(db, "ui"):
        payment = crm.record_payment(db, live, 2250, "ZMW", status="due", title="Balance",
                                     due_date=TODAY - timedelta(days=3))
        crm.add_recurring(db, live, "Monthly care", 800, "ZMW", start=TODAY)
        db.commit()
    ids = {"waiting": waiting, "due": due, "demo": demo, "ready": ready, "client": live.id,
           "payment": payment["id"]}
    db.close()
    return ids


# ── 1. The list ───────────────────────────────────────────────

def test_today_lists_six_sections_in_urgency_order_with_their_taps():
    ids = _scene()
    data, by = _sections()
    assert [s["key"] for s in data["sections"]] == ["replies", "follow_ups", "demos", "payments", "referrals", "ready"]
    assert data["counts"] == {"replies": 1, "follow_ups": 1, "demos": 1, "payments": 1, "referrals": 1, "ready": 1}
    assert data["total"] == 6
    assert by["replies"]["items"][0]["id"] == ids["waiting"] and by["replies"]["items"][0]["actions"] == ["sent", "stage", "snooze"]
    follow = by["follow_ups"]["items"][0]
    assert follow["id"] == ids["due"] and follow["actions"] == ["sent", "replied", "stage", "snooze"]
    assert "1d overdue" in follow["sub"]
    assert by["demos"]["items"][0]["id"] == ids["demo"]
    pay = by["payments"]["items"][0]
    assert (pay["id"], pay["title"], pay["actions"]) == (ids["payment"], "Juniper Gifts", ["paid", "snooze"])
    assert "K2,250" in pay["sub"] and "3d overdue" in pay["sub"]
    assert by["referrals"]["items"][0]["actions"] == ["asked", "snooze"]
    assert by["ready"]["items"][0]["id"] == ids["ready"]
    # A lost lead, a snoozed one and a lead already replied to are not on it.
    client.post(f"/leads/{ids['demo']}/stage", json={"stage": "lost", "reason": "Has a site"})
    client.post(f"/leads/{ids['waiting']}/sent", json={"text": "K4,000"})
    assert client.get("/leads/today").json()["counts"]["demos"] == 0
    assert client.get("/leads/today").json()["counts"]["replies"] == 0


def test_a_demo_is_no_longer_to_build_once_it_has_a_link():
    lead_id = _lead("Lumen Phone Fix", "0955000333")
    client.post(f"/leads/{lead_id}/stage", json={"stage": "demo"})
    assert _sections()[0]["counts"]["demos"] == 1
    client.patch(f"/leads/{lead_id}", json={"demo_url": "https://demo.example/lpf/"})
    assert _sections()[0]["counts"]["demos"] == 0


# ── 2. The WhatsApp link ──────────────────────────────────────

def test_the_whatsapp_link_carries_the_prepared_text_and_only_the_page_gets_it():
    ids = _scene()
    _data, by = _sections()
    ready = by["ready"]["items"][0]
    assert ready["text"] == "Hello Sable & co, 50% faster orders?"
    assert ready["whatsapp_url"] == "https://wa.me/260955000444?text=Hello%20Sable%20%26%20co%2C%2050%25%20faster%20orders%3F"
    # A reply waiting has no prepared text: the chat opens empty.
    assert by["replies"]["items"][0]["whatsapp_url"] == "https://wa.me/260966000222"
    # The assistant's view of Today holds names and dates, never a link or a message text.
    result, _summary = ot.run_tool("find_leads", {"view": "today"}, _db())
    blob = ot.for_model("find_leads", result)
    assert "wa.me" not in blob and "faster orders" not in blob and "Sable Shoe House" in blob
    # Opening the link records nothing: only the Sent tap does.
    db = _db()
    assert db.query(models.Lead).filter(models.Lead.id == ids["ready"]).one().stage == "new"
    db.close()


def test_a_follow_up_uses_the_text_an_import_brought():
    lead_id = _lead("Maple Thread Boutique", "0977000111")
    db = _db()
    db.query(models.Lead).filter(models.Lead.id == lead_id).one().extra_json = json.dumps(
        {"followups": ["Hello again, the page is still up.", "Last note from me."]})
    db.commit()
    db.close()
    _due(lead_id)
    item = _sections()[1]["follow_ups"]["items"][0]
    assert item["text"] == "Hello again, the page is still up." and "text=Hello%20again" in item["whatsapp_url"]
    assert "followups" not in client.get(f"/leads/{lead_id}").json()["extra"]


# ── 3. Snooze and undo ────────────────────────────────────────

def test_snooze_hides_an_item_for_two_days_and_undoes():
    ids = _scene()
    r = client.post("/today/snooze", json={"kind": "lead", "id": ids["due"]})
    assert r.status_code == 200 and r.json()["until"] == (TODAY + timedelta(days=2)).isoformat()
    assert _sections()[0]["counts"]["follow_ups"] == 0
    assert pipeline.today(_db(), TODAY + timedelta(days=2))["counts"]["follow_ups"] == 1     # back in two days
    assert client.post(f"/changes/{r.json()['changes'][0]['id']}/undo").status_code == 200
    assert _sections()[0]["counts"]["follow_ups"] == 1
    client.post("/today/snooze", json={"kind": "payment", "id": ids["payment"]})
    assert _sections()[0]["counts"]["payments"] == 0
    assert client.post("/today/snooze", json={"kind": "task", "id": 1}).status_code == 400


def test_paid_on_today_clears_the_payment():
    ids = _scene()
    assert client.post(f"/payments/{ids['payment']}/paid").status_code == 200
    assert _sections()[0]["counts"]["payments"] == 0


# ── 4. Referrals ──────────────────────────────────────────────

def test_a_live_client_is_asked_for_referrals_once():
    ids = _scene()
    asked = client.post(f"/clients/{ids['client']}/referral-asked")
    assert asked.status_code == 200 and "Asked Juniper Gifts" in asked.json()["changes"][0]["summary"]
    assert _sections()[0]["counts"]["referrals"] == 0
    client.post(f"/changes/{asked.json()['changes'][0]['id']}/undo")
    assert _sections()[0]["counts"]["referrals"] == 1
    # A client whose retainer still waits for go-live is not Live yet.
    db = _db()
    waiting = models.Client(name="Harbour Books", status="active")
    db.add(waiting)
    db.flush()
    with change_log.batch_scope(db, "ui"):
        crm.add_recurring(db, waiting, "Monthly care", 800, "ZMW", start_trigger="go-live")
        db.commit()
    db.close()
    assert [i["title"] for i in _sections()[1]["referrals"]["items"]] == ["Juniper Gifts"]


# ── 5. The briefing ───────────────────────────────────────────

def test_the_briefing_has_one_pipeline_line_however_many_leads():
    for n in range(12):
        _due(_lead(f"Shop {n}", f"09770001{n:02d}"))
    for n in range(7):
        _lead(f"New shop {n}", f"09660002{n:02d}")
    db = _db()
    brief = briefing.build_briefing(db, with_summary=False)
    lines = [i for i in brief["items"] if i["target_type"] == "pipeline"]
    assert len(lines) == 1
    assert lines[0]["title"] == "Pipeline today" and lines[0]["reason"] == "12 follow-ups due, 7 ready to contact"
    assert lines[0]["pipeline_counts"]["follow_ups"] == 12
    assert not [i for i in brief["items"] if i["target_type"] == "todo" and "Follow up" in i["title"]]
    assert not [i for i in brief["items"] if "has not replied" in i["title"]]
    db.close()


def test_no_pipeline_line_when_nothing_needs_him():
    db = _db()
    assert not [i for i in briefing.build_briefing(db, with_summary=False)["items"] if i["target_type"] == "pipeline"]
    db.close()


# ── 6. The assistant ──────────────────────────────────────────

def test_update_lead_moves_a_stage_fills_the_card_and_refuses_money_stages():
    lead_id = _lead("Elm Street Tailors", "0977000555")
    db = _db()
    db.add(models.Client(name="Juniper Gifts", status="active"))
    db.commit()
    result, summary = ot.run_tool("update_lead", {
        "lead": "Elm Street", "stage": "Later", "reason": "Asked to wait", "retry_on": "in 10 days",
        "owner_name": "Mr Tembo", "referred_by": "Juniper"}, db)
    assert "error" not in result, result
    assert summary == "Elm Street Tailors → Later"
    body = client.get(f"/leads/{lead_id}").json()
    assert (body["stage"], body["stage_reason"], body["owner_name"]) == ("later", "Asked to wait", "Mr Tembo")
    assert body["next_follow_up_at"] == (TODAY + timedelta(days=10)).isoformat()
    assert body["origin"] == "referral" and body["referred_by"]["name"] == "Juniper Gifts"
    refused, _ = ot.run_tool("update_lead", {"lead": "Elm Street", "stage": "Live"}, db)
    assert "payments" in refused["error"]
    lost, _ = ot.run_tool("update_lead", {"lead": lead_id, "stage": "lost", "reason": "Too expensive"}, db)
    assert lost["stage"] == "Lost" and lost["stage_reason"] == "Too expensive"
    missing, _ = ot.run_tool("update_lead", {"lead": "Nobody Ltd", "stage": "Demo"}, db)
    assert "no lead matches" in missing["error"]
    db.close()


def test_who_do_i_follow_up_today_and_a_stage_filter():
    _due(_lead("Maple Thread Boutique", "0977000111"))
    _lead("Sable Shoe House", "0955000444")
    db = _db()
    result, summary = ot.run_tool("find_leads", {"view": "today"}, db)
    assert summary == "1 follow-up due, 1 ready to contact"
    assert [s["section"] for s in result["today"]] == ["Follow-ups due", "Ready to contact"]
    assert result["today"][0]["items"][0]["name"] == "Maple Thread Boutique"
    listed, _ = ot.run_tool("find_leads", {"stage": "Contacted"}, db)
    assert [l["name"] for l in listed["leads"]] == ["Maple Thread Boutique"] and listed["leads"][0]["stage"] == "Contacted"
    assert "unknown stage" in ot.run_tool("find_leads", {"stage": "won"}, db)[0]["error"]
    db.close()


def test_saying_a_lead_replied_or_was_messaged_writes_the_thread_and_moves_the_stage():
    lead_id = _lead("The Donz Fashions", "0977000666")
    db = _db()
    out, summary = ot.run_tool("log_communication", {"who": "Donz", "summary": "Sent him the shop link"}, db)
    assert out["stage"] == "Contacted" and "Contacted" in summary
    back, _ = ot.run_tool("log_communication", {
        "who": "Donz", "summary": "The owner called, he is interested and asked about maintenance",
        "channel": "call", "direction": "in"}, db)
    assert back["stage"] == "In conversation"
    body = client.get(f"/leads/{lead_id}").json()
    assert body["needs_reply"] is True and body["next_follow_up_at"] is None
    assert [(m["from"], m["channel"]) for m in body["thread"]] == [("me", "whatsapp"), ("them", "call")]
    assert "asked about maintenance" in body["thread"][1]["text"]
    db.close()


def test_the_assistant_can_open_the_pipeline_and_a_lead():
    lead_id = _lead("Maple Thread Boutique", "0977000111", )
    db = _db()
    for name in ("pipeline", "pipeline today", "follow ups"):
        result, _ = screens.open_screen(db, screen=name)
        assert (result["ui_directive"]["screen"], result["ui_directive"]["tab"]) == ("business", "pipeline")
    filtered, _ = screens.open_screen(db, screen="pipeline", filter={"stage": "Contacted", "nonsense": "x"})
    assert filtered["ui_directive"]["filter"] == {"stage": "Contacted"}
    opened, _ = screens.open_screen(db, record_type="lead", record="Maple Thread")
    assert opened["ui_directive"]["record"] == {"type": "lead", "id": lead_id, "label": "Maple Thread Boutique"}
    db.close()


# ── 7. Tool counts ────────────────────────────────────────────

def test_update_lead_is_in_the_voice_set_and_the_registry_stays_under_seventy():
    names = [t["function"]["name"] for t in ot.TOOL_SCHEMAS]
    assert "update_lead" in names and len(names) == len(set(names)) and len(names) <= 70
    assert "update_lead" in vr.VOICE_TOOLS and "quote_lead" not in vr.VOICE_TOOLS
    assert names[-1] == "update_lead"                       # added last: the schemas before it are unchanged
