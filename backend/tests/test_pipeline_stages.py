"""
CRM pipeline, pull request 1 — the lead record, the stages and the follow-up rules.

  1. the lead card holds its own fields; nothing structured needs notes
  2. the twelve stages, the status each sits on, and the old status rules still moving them
  3. Sent: a first contact schedules the day-2 follow-up; a follow-up starts the quiet wait
  4. a reply moves the lead to In conversation and cancels the automatic follow-up
  5. the sentinel moves a followed-up lead to Later ("No reply") with a retry date, with Undo
  6. Deposit paid, Live and Retainer follow the client's money and cannot be set by hand
  7. a stage refresh that throws never fails the payment
  8. the two Later numbers are settings

No network and no OpenAI. Synthetic names only.
"""

import importlib
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import agents
import crm
import leads
import llm
import models
import pipeline
from agents import runner
from tests.conftest import TestSessionLocal, client

TODAY = date.today()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LEAD_QUIET_DAYS", raising=False)
    monkeypatch.delenv("LEAD_RETRY_DAYS", raising=False)
    llm.reset_client()
    yield
    llm.reset_client()


def _db():
    return TestSessionLocal()


def _lead(name="Maple Thread Boutique", **fields):
    r = client.post("/leads", json={"name": name, "whatsapp": "0977000111", **fields})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _get(lead_id):
    return client.get(f"/leads/{lead_id}").json()


# ── 1. The lead record ────────────────────────────────────────

def test_the_lead_card_has_its_own_fields_and_notes_stays_free_text():
    lead_id = _lead()
    r = client.patch(f"/leads/{lead_id}", json={
        "shop_code": "MTB", "owner_name": "Thandi", "handle": "@MapleThread", "platform": "tiktok",
        "tiktok_url": "https://www.tiktok.com/@maplethread", "instagram_url": "https://instagram.com/maplethread",
        "facebook_url": "https://facebook.com/maplethread", "followers": 12500, "found_at": "2030-01-12",
        "origin": "warm", "message_format": "demo_first", "evidence_problem": "Prices asked in every comment",
        "evidence_link": "https://social.example/p/1", "evidence_stated_by": "Customers",
        "demo_url": "https://demo.example/mtb/", "offer_url": "https://demo.example/mtb/offer.html"})
    assert r.status_code == 200, r.text
    body = _get(lead_id)
    assert (body["shop_code"], body["owner_name"], body["handle"]) == ("mtb", "Thandi", "maplethread")
    assert body["followers"] == 12500 and body["found_at"] == "2030-01-12" and body["origin"] == "warm"
    assert body["message_format"] == "demo_first" and body["demo_url"].endswith("/mtb/")
    assert body["stage"] == "new" and body["stage_label"] == "New" and body["notes"] is None
    assert body["whatsapp_url"] == "https://wa.me/260977000111"
    # A blank never wipes a field, and an unknown source is not stored.
    client.patch(f"/leads/{lead_id}", json={"owner_name": "", "origin": "somewhere"})
    again = _get(lead_id)
    assert again["owner_name"] == "Thandi" and again["origin"] == "warm"
    # The change is one undoable update.
    undo = client.post(f"/changes/{r.json()['change']['id']}/undo")
    assert undo.status_code == 200 and _get(lead_id)["shop_code"] is None


def test_a_referred_lead_links_back_to_its_client():
    db = _db()
    referrer = models.Client(name="Sable Shoe House", status="active")
    db.add(referrer)
    db.commit()
    lead_id = _lead("Lumen Phone Fix")
    client.patch(f"/leads/{lead_id}", json={"referred_by_client_id": referrer.id})
    body = _get(lead_id)
    assert body["origin"] == "referral" and body["referred_by"] == {"id": referrer.id, "name": "Sable Shoe House"}
    db.close()


# ── 2. Stages and the status underneath ───────────────────────

def test_every_stage_sits_on_a_status_and_money_stages_are_not_set_by_hand():
    assert [label for _key, label in pipeline.STAGES] == [
        "New", "Qualified", "Contacted", "Followed up", "In conversation", "Demo", "Offer sent",
        "Deposit paid", "Live", "Retainer", "Later", "Lost"]
    lead_id = _lead()
    expected = {"qualified": "qualified", "contacted": "contacted", "followed_up": "contacted",
                "in_conversation": "replied", "demo": "replied", "offer_sent": "replied"}
    for stage, status in expected.items():
        r = client.post(f"/leads/{lead_id}/stage", json={"stage": stage})
        assert r.status_code == 200, r.text
        assert (r.json()["stage"], r.json()["status"]) == (stage, status)
    for stage in ("deposit_paid", "Live", "retainer"):
        refused = client.post(f"/leads/{lead_id}/stage", json={"stage": stage})
        assert refused.status_code == 400 and "payments" in refused.json()["detail"]
    assert client.post(f"/leads/{lead_id}/stage", json={"stage": "won"}).status_code == 400


def test_later_carries_a_date_and_lost_carries_a_reason_and_both_undo():
    lead_id = _lead()
    client.post(f"/leads/{lead_id}/stage", json={"stage": "contacted"})
    later = client.post(f"/leads/{lead_id}/stage", json={"stage": "Later", "reason": "Asked me to come back"}).json()
    assert later["stage"] == "later" and later["status"] == "contacted"            # the status is left alone
    assert later["next_follow_up_at"] == (TODAY + timedelta(days=30)).isoformat()
    assert later["stage_reason"] == "Asked me to come back"
    dated = client.post(f"/leads/{lead_id}/stage", json={"stage": "later", "retry_on": "2031-02-01"}).json()
    assert dated["next_follow_up_at"] == "2031-02-01"
    lost = client.post(f"/leads/{lead_id}/stage", json={"stage": "lost", "reason": "Too expensive"}).json()
    assert (lost["stage"], lost["status"], lost["stage_reason"], lost["next_follow_up_at"]) == (
        "lost", "lost", "Too expensive", None)
    undone = client.post(f"/changes/{lost['changes'][-1]['id']}/undo")
    assert undone.status_code == 200
    back = _get(lead_id)
    assert (back["stage"], back["status"], back["next_follow_up_at"]) == ("later", "contacted", "2031-02-01")


def test_the_old_status_rules_still_work_and_move_the_stage():
    lead_id = _lead()
    # PATCH with a status, as the page and older code do.
    assert client.patch(f"/leads/{lead_id}", json={"status": "qualified"}).json()["stage"] == "qualified"
    assert client.patch(f"/leads/{lead_id}", json={"status": "contacted"}).json()["stage"] == "contacted"
    replied = client.post(f"/leads/{lead_id}/replied", json={"summary": "Send me the link"}).json()
    assert (replied["status"], replied["stage"], replied["needs_reply"]) == ("replied", "in_conversation", True)
    converted = client.post(f"/leads/{lead_id}/convert").json()
    assert converted["lead"]["status"] == "converted" and converted["lead"]["stage"] == "offer_sent"
    other = _lead("Lumen Phone Fix", whatsapp="0955000999")
    out = client.patch(f"/leads/{other}", json={"status": "disqualified"}).json()
    assert (out["stage"], out["stage_reason"]) == ("lost", "Not a fit")
    assert client.get("/leads?stage=lost").json()[0]["id"] == other
    counts = {s["key"]: s["count"] for s in client.get("/leads/stages").json()}
    assert counts["offer_sent"] == 1 and counts["lost"] == 1 and sum(counts.values()) == 2


# ── 3. Sent ───────────────────────────────────────────────────

def test_sent_on_a_new_lead_records_the_contact_and_schedules_day_two():
    lead_id = _lead(demo_url=None)
    sent = client.post(f"/leads/{lead_id}/sent", json={"text": "Hello, I built you a shop page."})
    assert sent.status_code == 200, sent.text
    body = sent.json()
    assert (body["stage"], body["status"]) == ("contacted", "contacted")
    assert body["next_follow_up_at"] == (TODAY + timedelta(days=2)).isoformat()
    assert body["first_contact_at"] and body["message_format"] == "demo_on_reply"
    thread = client.get(f"/leads/{lead_id}/thread").json()
    assert [(m["from"], m["text"]) for m in thread] == [("me", "Hello, I built you a shop page.")]
    db = _db()
    assert db.query(models.Todo).count() == 0                     # the follow-up lives on the lead, not as a task
    db.close()
    # One Undo takes the whole tap back.
    batch = body["changes"][0]["batch_id"]
    assert client.post(f"/changes/batch/{batch}/undo").status_code == 200
    back = _get(lead_id)
    assert (back["stage"], back["status"], back["next_follow_up_at"], back["thread"]) == ("new", "new", None, [])


def test_sent_on_a_due_follow_up_makes_it_followed_up_and_starts_the_wait():
    lead_id = _lead()
    client.post(f"/leads/{lead_id}/sent")
    second = client.post(f"/leads/{lead_id}/sent").json()
    assert (second["stage"], second["status"], second["next_follow_up_at"]) == ("followed_up", "contacted", None)
    assert second["last_follow_up_at"]
    thread = client.get(f"/leads/{lead_id}/thread").json()
    assert [m["text"] for m in thread] == ["First message sent", "Follow-up sent"]


def test_sent_with_a_draft_keeps_its_text_and_dismisses_it_without_the_gate():
    lead_id = _lead()
    db = _db()
    draft = models.OutreachMessage(lead_id=lead_id, channel="whatsapp", direction="out",
                                   body="Hello from the draft", status="draft", created_by="import")
    db.add(draft)
    db.commit()
    draft_id = draft.id
    with patch("outreach.execute_send") as gate:
        body = client.post(f"/leads/{lead_id}/sent").json()
    assert gate.call_count == 0                                   # recorded by hand; the gate is not used
    assert body["stage"] == "contacted"
    db.expire_all()
    assert db.query(models.OutreachMessage).filter(models.OutreachMessage.id == draft_id).one().status == "cancelled"
    assert client.get(f"/leads/{lead_id}/thread").json()[0]["text"] == "Hello from the draft"
    db.close()


def test_an_in_app_send_now_follows_up_after_two_days():
    import outreach
    assert outreach.FOLLOW_UP_DAYS == 2 and pipeline.follow_up_days() == 2


# ── 4. A reply ────────────────────────────────────────────────

def test_a_reply_moves_to_in_conversation_and_cancels_the_follow_up():
    lead_id = _lead()
    client.post(f"/leads/{lead_id}/sent")
    replied = client.post(f"/leads/{lead_id}/replied", json={"summary": "How much is it?"}).json()
    assert (replied["stage"], replied["needs_reply"], replied["next_follow_up_at"]) == ("in_conversation", True, None)
    assert replied["first_reply_at"]
    # Answering clears "waiting for me" and schedules nothing.
    answered = client.post(f"/leads/{lead_id}/sent", json={"text": "K4,000 to set up."}).json()
    assert (answered["stage"], answered["needs_reply"], answered["next_follow_up_at"]) == ("in_conversation", False, None)
    thread = client.get(f"/leads/{lead_id}/thread").json()
    assert [m["from"] for m in thread] == ["me", "them", "me"]


def test_undoing_a_reply_gives_the_follow_up_date_back():
    """The date is cleared when the follow-ups close, so the undo snapshot is taken first."""
    lead_id = _lead()
    due = client.post(f"/leads/{lead_id}/sent").json()["next_follow_up_at"]
    assert due
    replied = client.post(f"/leads/{lead_id}/replied", json={"summary": "Tell me more"}).json()
    assert replied["next_follow_up_at"] is None
    batch = replied["change"]["batch_id"]
    assert client.post(f"/changes/batch/{batch}/undo").status_code == 200
    back = client.get(f"/leads/{lead_id}").json()
    assert (back["stage"], back["needs_reply"], back["next_follow_up_at"]) == ("contacted", False, due)
    assert any(i["id"] == lead_id for s in client.get("/leads/today").json()["sections"]
               if s["key"] == "follow_ups" for i in s["items"]) is (date.fromisoformat(due) <= pipeline.user_clock.today())


def test_a_reply_brings_a_lead_back_from_later():
    lead_id = _lead()
    client.post(f"/leads/{lead_id}/sent")
    client.post(f"/leads/{lead_id}/stage", json={"stage": "later", "reason": "No reply"})
    replied = client.post(f"/leads/{lead_id}/replied", json={"summary": "Sorry, I was away"}).json()
    assert (replied["stage"], replied["stage_reason"], replied["next_follow_up_at"]) == ("in_conversation", None, None)


# ── 5. The sentinel ───────────────────────────────────────────

def _run_sentinel():
    with patch.object(runner, "SessionLocal", TestSessionLocal), patch.dict(agents.REGISTRY, {}, clear=True):
        agents.register(importlib.import_module("agents.follow_up_sentinel").SPEC)
        return runner.run_agent(agents.REGISTRY["follow_up_sentinel"], "manual")


def test_no_reply_after_the_follow_up_moves_the_lead_to_later_with_undo():
    quiet, fresh = _lead(), _lead("Copper Kettle Cakes", whatsapp="0966000222")
    for lead_id in (quiet, fresh):
        client.post(f"/leads/{lead_id}/sent")
        client.post(f"/leads/{lead_id}/sent")
    db = _db()
    row = db.query(models.Lead).filter(models.Lead.id == quiet).one()
    row.last_follow_up_at = datetime.utcnow() - timedelta(days=5, hours=1)
    db.commit()

    out = _run_sentinel()
    assert out["status"] == "completed" and out["result"]["moved_to_later"] == 1
    assert "1 lead(s) moved to Later" in out["summary"]
    moved, left = _get(quiet), _get(fresh)
    assert (moved["stage"], moved["stage_reason"], moved["status"]) == ("later", "No reply", "contacted")
    assert moved["next_follow_up_at"] == (TODAY + timedelta(days=30)).isoformat()
    assert left["stage"] == "followed_up"                          # four days short: left alone
    assert db.query(models.Todo).count() == 0                      # and no reminder task on top

    run = db.query(models.AgentRun).order_by(models.AgentRun.id.desc()).first()
    assert "moved to Later" in (run.log_text or "") and run.batch_id
    assert client.post(f"/changes/batch/{run.batch_id}/undo").status_code == 200
    assert _get(quiet)["stage"] == "followed_up"
    db.close()


def test_the_two_later_numbers_are_settings(monkeypatch):
    assert (pipeline.quiet_days(), pipeline.retry_days()) == (5, 30)
    monkeypatch.setenv("LEAD_QUIET_DAYS", "3")
    monkeypatch.setenv("LEAD_RETRY_DAYS", "14")
    lead_id = _lead()
    client.post(f"/leads/{lead_id}/sent")
    client.post(f"/leads/{lead_id}/sent")
    db = _db()
    db.query(models.Lead).filter(models.Lead.id == lead_id).one().last_follow_up_at = datetime.utcnow() - timedelta(days=3, hours=1)
    db.commit()
    moved = pipeline.move_quiet_to_later(db)
    db.commit()
    assert [l.id for l in moved] == [lead_id]
    assert _get(lead_id)["next_follow_up_at"] == (TODAY + timedelta(days=14)).isoformat()
    db.close()


# ── 6. Money-driven stages ────────────────────────────────────

def _client_with_money(lead_id):
    """A converted lead whose client owes a deposit now and a balance and a retainer on go-live."""
    db = _db()
    lead = db.query(models.Lead).filter(models.Lead.id == lead_id).one()
    import change_log
    with change_log.batch_scope(db, "ui"):
        converted = leads.convert(db, lead)
        c = db.query(models.Client).filter(models.Client.id == converted["client"]["id"]).one()
        deposit = crm.record_payment(db, c, 2000, "ZMW", status="due", title="Deposit", due_date=TODAY)
        crm.record_payment(db, c, 2000, "ZMW", status="due", title="Balance", due_trigger="on go-live")
        crm.add_recurring(db, c, "Monthly care", 800, "ZMW", start_trigger="go-live")
        db.commit()
    ids = (c.id, deposit["id"])
    db.close()
    return ids


def test_deposit_paid_live_and_retainer_follow_the_money_and_undo_with_it():
    lead_id = _lead()
    client.post(f"/leads/{lead_id}/sent")
    client.post(f"/leads/{lead_id}/replied", json={"summary": "Let's do it"})
    client_id, deposit_id = _client_with_money(lead_id)
    assert _get(lead_id)["stage"] == "offer_sent"                   # accepted, nothing paid yet

    paid = client.post(f"/payments/{deposit_id}/paid")
    assert paid.status_code == 200, paid.text
    assert _get(lead_id)["stage"] == "deposit_paid"
    assert any("Deposit paid" in c["summary"] for c in paid.json()["changes"])
    batch = paid.json()["changes"][0]["batch_id"]
    assert client.post(f"/changes/batch/{batch}/undo").status_code == 200
    assert _get(lead_id)["stage"] == "offer_sent"                   # one Undo reverts the payment and the stage
    client.post(f"/payments/{deposit_id}/paid")

    db = _db()
    import change_log
    c = db.query(models.Client).filter(models.Client.id == client_id).one()
    with change_log.batch_scope(db, "ui"):
        crm.mark_milestone(db, c, "went live", TODAY)
        db.commit()
    assert _get(lead_id)["stage"] == "live"
    with change_log.batch_scope(db, "ui"):
        rec = db.query(models.RecurringRevenue).filter(models.RecurringRevenue.client_id == client_id).one()
        monthly = models.Payment(client_id=client_id, amount=800, currency="ZMW", status="due",
                                 due_date=TODAY, recurring_id=rec.id, title="Monthly care")
        db.add(monthly)
        db.flush()
        crm.mark_paid(db, monthly)
        db.commit()
    assert _get(lead_id)["stage"] == "retainer"
    db.close()


# ── 7. The refresh never fails a payment ──────────────────────

def test_a_stage_refresh_that_throws_does_not_fail_the_payment_or_the_milestone(capsys):
    lead_id = _lead()
    client.post(f"/leads/{lead_id}/sent")
    client_id, deposit_id = _client_with_money(lead_id)
    with patch("pipeline.money_stage", side_effect=RuntimeError("boom")):
        paid = client.post(f"/payments/{deposit_id}/paid")
        assert paid.status_code == 200, paid.text
        db = _db()
        import change_log
        c = db.query(models.Client).filter(models.Client.id == client_id).one()
        with change_log.batch_scope(db, "ui"):
            done = crm.mark_milestone(db, c, "go-live", TODAY)
            db.commit()
        assert len(done["payments_now_due"]) == 1 and len(done["recurring_started"]) == 1
    assert "stage refresh failed" in capsys.readouterr().out          # logged, not raised
    payment = db.query(models.Payment).filter(models.Payment.id == deposit_id).one()
    assert payment.status == "paid" and payment.revenue_id is not None
    assert _get(lead_id)["stage"] == "offer_sent"                    # the stage simply did not move
    db.close()
