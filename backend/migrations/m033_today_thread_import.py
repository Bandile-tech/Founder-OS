"""
Migration 033 — the Today list, the thread and the import (CRM pipeline, pull request 1).

New table:
  today_snoozes — a Today item (a lead, a payment, a referral ask) hidden until a date

Columns added:
  communications.import_key  — set by an import, so importing the same file again adds no
                               message twice
  lead_imports.kind, demo_base_url, batch_id — what was imported (csv or bundle), the demo
                               site address that was used (remembered for the next import)
                               and the change-log batch, for one Undo

SQLite + Postgres. Idempotent. No drops. RLS enabled on the new table (Postgres).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from database import engine
from migrations._helpers import (dialect, add_column_if_missing, create_table_if_missing,
                                 create_index, enable_rls, table_exists)

TAG = "m033"

_TABLES = {
    "today_snoozes": """
CREATE TABLE IF NOT EXISTS today_snoozes (
    id         INTEGER PRIMARY KEY {autoincrement},
    kind       VARCHAR NOT NULL,
    record_id  INTEGER NOT NULL,
    until      DATE NOT NULL,
    created_at DATETIME
)""",
}


def run(db=None):
    conn = engine.connect()
    try:
        d = dialect(conn, TAG)
        with conn.begin():
            for table, sql in _TABLES.items():
                create_table_if_missing(conn, d, table, sql, TAG)
            create_index(conn, "ix_today_snoozes_kind_record", "today_snoozes", "kind, record_id")
            add_column_if_missing(conn, d, "communications", "import_key", "VARCHAR", TAG)
            if table_exists(conn, d, "communications"):
                create_index(conn, "ix_communications_lead_id", "communications", "lead_id")
            for column in ("kind", "demo_base_url", "batch_id"):
                add_column_if_missing(conn, d, "lead_imports", column, "VARCHAR", TAG)
            enable_rls(conn, d, list(_TABLES), TAG)
        print(f"[{TAG}] complete on {d}.")
    finally:
        conn.close()


if __name__ == "__main__":
    run()
