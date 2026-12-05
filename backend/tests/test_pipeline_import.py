"""
CRM pipeline, pull request 1 — the import: CSV files and demo-build bundles.

  1. a CSV fills real fields; unmapped columns are kept as extra details, never in notes
  2. phone_maps is a phone column
  3. preview first: it shows what would happen and keeps nothing
  4. a bundle: stage, thread, links from the demo site address, a draft only for a lead
     nobody has contacted
  5. one batch, one Undo
  6. keyed by shop code, then handle, then number: a re-import updates and never duplicates
  7. a re-import never overwrites a field or a stage changed by hand
  8. re-importing a contacted lead never creates a draft
  9. an imported message from them triggers no automation
 10. the demo site address is remembered

Every name, number and message here is invented.
"""

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import llm
import models
from tests.conftest import TestSessionLocal, client

FIXTURES = Path(__file__).parent / "fixtures"
BUNDLE = sorted((FIXTURES / "pipeline_bundle").glob("*.json"))
BASE = "https://demo.example"
TODAY = date.today()


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    llm.reset_client()
    yield
    llm.reset_client()


def _db():
    return TestSessionLocal()


def _post(path, names, **form):
    files = [("files", (p.name if p.suffix == ".csv" else f"{p.stem}/lead.json", p.read_bytes(),
                        "text/csv" if p.suffix == ".csv" else "application/json")) for p in names]
    return client.post(path, files=files, data=form)


def _run(names, **form):
    r = _post("/leads/import/run", names, **form)
    assert r.status_code == 200, r.text
    return r.json()


def _by_name():
    return {l["name"]: l for l in client.get("/leads?limit=300").json()}


CSV = [FIXTURES / "pipeline_leads.csv"]
MAPS = [FIXTURES / "pipeline_maps.csv"]


# ── 1. CSV ────────────────────────────────────────────────────

def test_a_csv_fills_real_fields_and_nothing_structured_goes_to_notes():
    out = _run(CSV)
    assert (out["created"], out["updated"], out["skipped"]) == (3, 0, 0)
    assert out["unmapped_columns"] == ["whatsapp_source", "last_post"]
    lead = _by_name()["Maple Thread Boutique"]
    assert (lead["handle"], lead["segment"], lead["location"]) == ("maplethread", "fashion", "Lusaka")
    assert lead["evidence_problem"].startswith("Customers ask") and lead["evidence_stated_by"] == "Customers"
    assert (lead["score_pain"], lead["score_reach"], lead["score_online"], lead["score_pay"], lead["fit_score"]) == (2, 2, 2, 1, 7)
    assert lead["followers"] == 12500 and lead["found_at"] == "2030-01-12" and lead["origin"] == "cold"
    assert lead["notes"] == "Sells from a stall and delivers"            # the notes column, and only that
    assert lead["extra"] == {"whatsapp source": "Shop bio", "last post": "2030-01-10"}
    # status "sent" with a date: Contacted, first contact dated, follow-up two days on.
    assert (lead["stage"], lead["status"]) == ("contacted", "contacted")
    assert lead["first_contact_at"].startswith("2030-01-13") and lead["next_follow_up_at"] == "2030-01-15"
    warm = _by_name()["Copper Kettle Cakes"]
    assert warm["origin"] == "warm" and warm["stage"] == "new"            # "Bandile" is warm


def test_phone_maps_is_a_phone_column_and_social_links_are_split():
    _run(MAPS)
    lead = _by_name()["Sable Shoe House"]
    assert lead["phone"] == "0955000333" and lead["whatsapp"] == "0955000333"
    assert lead["whatsapp_url"] == "https://wa.me/260955000333"
    assert lead["facebook_url"].startswith("https://facebook.com/") and lead["instagram_url"].startswith("https://instagram.com/")
    assert lead["segment"] == "shoe store" and lead["evidence_problem"].startswith("Busy shop")
    assert lead["extra"]["rating"] == "4.4" and lead["notes"] is None
    # The old one-file import recognises the column too.
    with open(MAPS[0], "rb") as fh:
        old = client.post("/leads/import", files={"file": ("maps.csv", fh, "text/csv")}).json()
    assert old["columns_mapped"]["phone_maps"] == "phone"


def test_a_mapping_can_point_a_column_at_any_field():
    out = _run(CSV, mapping=json.dumps({"last_post": "", "whatsapp_source": "next_action"}))
    assert out["unmapped_columns"] == [] and out["columns_mapped"]["whatsapp_source"] == "next_action"
    assert _by_name()["Maple Thread Boutique"]["extra"] == {}


# ── 3. Preview ────────────────────────────────────────────────

def test_preview_shows_what_would_happen_and_keeps_nothing():
    r = _post("/leads/import/preview", CSV + BUNDLE, demo_base_url=BASE)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["preview"] is True and out["import_id"] is None
    # The CSV says Maple Thread was already sent a message, so its prepared message is no draft.
    assert (out["created"], out["updated"], out["drafts"], out["messages"]) == (4, 0, 0, 2)
    rows = {row["name"]: row for row in out["rows"]}
    assert rows["Copper Kettle Cakes"]["stage"] == "In conversation" and rows["Copper Kettle Cakes"]["messages"] == 2
    assert rows["Maple Thread Boutique"]["action"] == "created"
    db = _db()
    for model in (models.Lead, models.Communication, models.OutreachMessage, models.LeadImport, models.ChangeLog):
        assert db.query(model).count() == 0
    db.close()
    assert client.get("/leads/import/last").json()["demo_base_url"] is None


# ── 4. Bundle ─────────────────────────────────────────────────

def test_a_bundle_brings_stage_thread_links_and_a_draft_only_for_an_uncontacted_lead():
    out = _run(BUNDLE, demo_base_url=BASE)
    assert (out["created"], out["drafts"], out["messages"], out["links_without_base"]) == (3, 1, 2, 0)
    leads_ = _by_name()
    new = leads_["Maple Thread Boutique"]
    assert (new["shop_code"], new["stage"], new["platform"]) == ("mtb", "new", "tiktok")
    assert new["demo_url"] == "https://demo.example/demo/mtb/index.html"
    assert new["offer_url"] == "https://demo.example/demo/mtb/offer.html"
    assert new["tiktok_url"] == "https://www.tiktok.com/@maplethread" and new["found_at"] == "2030-01-12"
    assert new["last_message"]["status"] == "draft"

    spoken = client.get(f"/leads/{leads_['Copper Kettle Cakes']['id']}").json()
    assert (spoken["stage"], spoken["status"], spoken["needs_reply"]) == ("in_conversation", "replied", True)
    assert spoken["first_contact_at"].startswith("2030-01-13T09:00") and spoken["first_reply_at"].startswith("2030-01-14")
    assert [(m["from"], m["source"]) for m in spoken["thread"]] == [("me", "import"), ("them", "import")]
    assert spoken["thread"][1]["text"] == "Yes please, how much is it?"
    assert spoken["messages"] == [] and spoken["last_message"] is None       # contacted: history, no draft

    skipped = leads_["Quiet Corner Page"]
    assert (skipped["stage"], skipped["status"], skipped["stage_reason"]) == ("lost", "disqualified", "Not a shop: a personal page")
    db = _db()
    assert db.query(models.OutreachMessage).count() == 1
    db.close()


def test_without_a_demo_site_address_links_are_left_out_and_counted():
    out = _run(BUNDLE)
    assert out["links_without_base"] == 4 and _by_name()["Maple Thread Boutique"]["demo_url"] is None
    assert client.post("/leads/import/preview", files=[("files", ("a/lead.json", b"{}", "application/json"))],
                       data={"demo_base_url": "demo.example"}).status_code == 400


# ── 5. One Undo ───────────────────────────────────────────────

def test_an_import_is_one_batch_and_one_undo_takes_it_all_back():
    out = _run(CSV + BUNDLE, demo_base_url=BASE)
    assert (out["created"], out["updated"]) == (4, 0) and out["batch_id"]
    db = _db()
    assert db.query(models.Lead).count() == 4 and db.query(models.Communication).count() == 2
    assert db.query(models.LeadImport).one().batch_id == out["batch_id"]
    assert {c.batch_id for c in db.query(models.ChangeLog).all()} == {out["batch_id"]}
    assert client.post(f"/changes/batch/{out['batch_id']}/undo").status_code == 200
    db.expire_all()
    assert db.query(models.Lead).count() == 0 and db.query(models.Communication).count() == 0
    assert db.query(models.OutreachMessage).count() == 0
    db.close()


# ── 6. Keys ───────────────────────────────────────────────────

def test_a_reimport_updates_and_never_duplicates_whichever_key_matches():
    _run(CSV)                                   # no shop codes yet: matched later by handle
    first = _run(BUNDLE, demo_base_url=BASE)
    assert (first["created"], first["updated"]) == (1, 2)          # only the skipped page is new
    rows = {r["name"]: r for r in first["rows"]}
    assert rows["Maple Thread Boutique"]["matched_by"] == "handle"
    again = _run(BUNDLE, demo_base_url=BASE)
    assert (again["created"], again["updated"], again["unchanged"], again["messages"], again["drafts"]) == (0, 0, 3, 0, 0)
    assert {r["matched_by"] for r in again["rows"]} == {"shop code"}
    # By number alone: a row with neither code nor handle, the number written another way.
    by_number = client.post("/leads/import/run", files=[("files", ("n.csv", (
        "business,whatsapp,town\nMaple Thread (new name),+260 977 000 111,Kabwe\n").encode(), "text/csv"))]).json()
    assert (by_number["created"], by_number["updated"]) == (0, 1) and by_number["rows"][0]["matched_by"] == "number"
    db = _db()
    assert db.query(models.Lead).count() == 4 and db.query(models.Communication).count() == 2
    db.close()


# ── 7. Hand edits survive ─────────────────────────────────────

def test_a_reimport_never_overwrites_what_was_changed_by_hand():
    _run(BUNDLE, demo_base_url=BASE)
    lead = _by_name()["Maple Thread Boutique"]
    client.patch(f"/leads/{lead['id']}", json={"location": "Kabwe", "owner_name": "Thandi"})
    client.post(f"/leads/{lead['id']}/sent")                       # moved on by hand: Contacted
    again = _run(BUNDLE, demo_base_url=BASE)
    row = {r["name"]: r for r in again["rows"]}["Maple Thread Boutique"]
    assert row["kept"] == ["location"] and again["kept_fields"] == 1
    after = _by_name()["Maple Thread Boutique"]
    assert (after["location"], after["owner_name"], after["stage"]) == ("Kabwe", "Thandi", "contacted")
    # A field he did not touch still follows the file.
    edited = json.loads(BUNDLE[1].read_text(encoding="utf-8"))
    assert edited["code"] == "mtb"
    edited["sector"] = "Fashion and shoes"
    r = client.post("/leads/import/run", files=[("files", ("mtb/lead.json", json.dumps(edited).encode(), "application/json"))],
                    data={"demo_base_url": BASE})
    assert r.json()["rows"][0]["changed"] == ["segment"]
    final = _by_name()["Maple Thread Boutique"]
    assert (final["segment"], final["location"]) == ("fashion and shoes", "Kabwe")


def test_a_lead_from_the_old_importer_is_cleaned_up_by_the_new_one():
    with open(CSV[0], "rb") as fh:
        client.post("/leads/import", files={"file": ("leads.csv", fh, "text/csv")})
    before = _by_name()["Maple Thread Boutique"]
    assert "handle: @maplethread" in before["notes"] and before["handle"] is None      # everything was text
    out = _run(CSV)
    assert (out["created"], out["updated"]) == (0, 3)
    after = _by_name()["Maple Thread Boutique"]
    assert after["notes"] == "Sells from a stall and delivers" and after["handle"] == "maplethread"
    assert after["stage"] == "contacted"


# ── 8. Never a draft for a contacted lead ─────────────────────

def test_reimporting_a_contacted_lead_never_creates_a_draft():
    _run(BUNDLE, demo_base_url=BASE)
    db = _db()
    assert [m.lead_id for m in db.query(models.OutreachMessage).all()] == [_by_name()["Maple Thread Boutique"]["id"]]
    # Contacted in the file: imported again and again, still no draft.
    for _ in range(2):
        out = _run(BUNDLE, demo_base_url=BASE)
        assert out["drafts"] == 0
    # Contacted in Founder OS since: the draft is dismissed by the Sent tap and never comes back.
    lead = _by_name()["Maple Thread Boutique"]
    client.post(f"/leads/{lead['id']}/sent")
    out = _run(BUNDLE, demo_base_url=BASE)
    db.expire_all()
    assert out["drafts"] == 0
    assert [m.status for m in db.query(models.OutreachMessage).all()] == ["cancelled"]
    spoken = _by_name()["Copper Kettle Cakes"]
    assert db.query(models.OutreachMessage).filter(models.OutreachMessage.lead_id == spoken["id"]).count() == 0
    db.close()


# ── 9. No automation ──────────────────────────────────────────

def test_an_imported_message_from_them_triggers_no_automation():
    _run(BUNDLE, demo_base_url=BASE)
    db = _db()
    assert db.query(models.AgentEvent).count() == 0            # no lead.replied event
    assert db.query(models.Notification).count() == 0
    assert db.query(models.Suggestion).count() == 0
    assert db.query(models.Todo).count() == 0
    assert db.query(models.PendingAction).count() == 0
    inbound = db.query(models.Communication).filter(models.Communication.direction == "in").one()
    assert inbound.source == "import" and inbound.import_key
    db.close()


# ── 10. The demo site address ─────────────────────────────────

def test_the_demo_site_address_is_remembered_for_the_next_import():
    _run(BUNDLE[:1], demo_base_url=BASE + "/")
    assert client.get("/leads/import/last").json()["demo_base_url"] == BASE
    _run(BUNDLE[1:2])                                           # no address given: the last one is used
    assert _by_name()["Maple Thread Boutique"]["demo_url"] == "https://demo.example/demo/mtb/index.html"


def test_the_same_files_twice_change_nothing_the_second_time():
    """A lead in the CSV and in the bundle is written once per run, so a repeat import has
    nothing to update and logs no change."""
    first = _run(CSV + BUNDLE, demo_base_url=BASE)
    assert first["created"] > 0
    db = _db()
    logged = db.query(models.ChangeLog).count()
    db.close()

    again = _run(CSV + BUNDLE, demo_base_url=BASE)
    assert (again["created"], again["updated"]) == (0, 0)
    assert again["unchanged"] == first["created"]
    assert again["messages"] == 0 and again["drafts"] == 0
    db = _db()
    assert db.query(models.ChangeLog).count() == logged
    db.close()
