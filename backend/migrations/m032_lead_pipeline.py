"""
Migration 032 — the sales pipeline on a lead (CRM pipeline, pull request 1).

Columns added:
  leads    — stage and what belongs to it (stage_reason, next_action, needs_reply,
             first_contact_at, first_reply_at, last_follow_up_at), the lead card
             (shop_code, owner_name, handle, platform, the three social links, followers,
             found_at, origin, referred_by_client_id, message_format, the evidence, the
             fit score and its four parts, demo_url, offer_url) and what an import needs
             (extra_json, import_snapshot_json)
  clients  — special_terms, referral_asked_at

Backfill, once per database: every existing lead gets its stage from its status. A
converted lead takes the stage its client's money already shows (a paid monthly payment,
recurring revenue that has started, any paid payment).

SQLite + Postgres. Idempotent. No drops.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import text

from database import engine
from migrations._helpers import dialect, add_column_if_missing, create_index, claim_once, table_exists

TAG = "m032"

LEAD_COLUMNS = (
    ("stage", "VARCHAR NOT NULL DEFAULT 'new'"),
    ("stage_reason", "TEXT"),
    ("next_action", "TEXT"),
    ("needs_reply", "BOOLEAN DEFAULT FALSE"),
    ("first_contact_at", "TIMESTAMP"),
    ("first_reply_at", "TIMESTAMP"),
    ("last_follow_up_at", "TIMESTAMP"),
    ("shop_code", "VARCHAR"),
    ("owner_name", "VARCHAR"),
    ("handle", "VARCHAR"),
    ("platform", "VARCHAR"),
    ("facebook_url", "VARCHAR"),
    ("tiktok_url", "VARCHAR"),
    ("instagram_url", "VARCHAR"),
    ("followers", "INTEGER"),
    ("found_at", "DATE"),
    ("origin", "VARCHAR"),
    ("referred_by_client_id", "INTEGER"),
    ("message_format", "VARCHAR"),
    ("evidence_problem", "TEXT"),
    ("evidence_link", "VARCHAR"),
    ("evidence_stated_by", "VARCHAR"),
    ("fit_score", "INTEGER"),
    ("score_pain", "INTEGER"),
    ("score_reach", "INTEGER"),
    ("score_online", "INTEGER"),
    ("score_pay", "INTEGER"),
    ("demo_url", "VARCHAR"),
    ("offer_url", "VARCHAR"),
    ("extra_json", "TEXT"),
    ("import_snapshot_json", "TEXT"),
)

CLIENT_COLUMNS = (("special_terms", "TEXT"), ("referral_asked_at", "TIMESTAMP"))

# status → stage, for leads that existed before the column did.
_STAGE_OF_STATUS = (("qualified", "qualified"), ("contacted", "contacted"), ("replied", "in_conversation"),
                    ("converted", "offer_sent"), ("lost", "lost"), ("disqualified", "lost"))


def _backfill(conn) -> None:
    for status, stage in _STAGE_OF_STATUS:
        conn.execute(text("UPDATE leads SET stage = :stage WHERE status = :status"),
                     {"stage": stage, "status": status})
    conn.execute(text("UPDATE leads SET stage_reason = 'Not a fit' "
                      "WHERE status = 'disqualified' AND stage_reason IS NULL"))
    conn.execute(text("UPDATE leads SET first_contact_at = last_contact_at "
                      "WHERE first_contact_at IS NULL AND last_contact_at IS NOT NULL "
                      "AND status IN ('contacted', 'replied', 'converted')"))
    # A converted lead: what its client's money already shows, weakest first so the
    # strongest is what stays.
    conn.execute(text(
        "UPDATE leads SET stage = 'deposit_paid' WHERE status = 'converted' AND client_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM payments p WHERE p.client_id = leads.client_id AND p.status = 'paid')"))
    conn.execute(text(
        "UPDATE leads SET stage = 'live' WHERE status = 'converted' AND client_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM recurring_revenue r WHERE r.client_id = leads.client_id "
        "AND r.active = :yes AND r.start_trigger IS NULL)"), {"yes": True})
    conn.execute(text(
        "UPDATE leads SET stage = 'retainer' WHERE status = 'converted' AND client_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM payments p WHERE p.client_id = leads.client_id AND p.status = 'paid' "
        "AND p.recurring_id IS NOT NULL)"))


def run(db=None):
    conn = engine.connect()
    try:
        d = dialect(conn, TAG)
        with conn.begin():
            for column, type_sql in LEAD_COLUMNS:
                add_column_if_missing(conn, d, "leads", column, type_sql, TAG)
            for column, type_sql in CLIENT_COLUMNS:
                add_column_if_missing(conn, d, "clients", column, type_sql, TAG)
            if table_exists(conn, d, "leads"):
                create_index(conn, "ix_leads_stage", "leads", "stage")
                create_index(conn, "ix_leads_shop_code", "leads", "shop_code")
                create_index(conn, "ix_leads_handle", "leads", "handle")
                if (table_exists(conn, d, "payments") and table_exists(conn, d, "recurring_revenue")
                        and claim_once(conn, d, "m032_stage_backfill", TAG)):
                    _backfill(conn)
                    print(f"[{TAG}] Existing leads given a stage from their status.")
        print(f"[{TAG}] complete on {d}.")
    finally:
        conn.close()


if __name__ == "__main__":
    run()
