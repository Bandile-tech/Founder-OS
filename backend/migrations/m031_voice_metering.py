"""
Migration 031 — voice metering and the daily voice limit (Jarvis Stage 2).

New tables:
  voice_sessions  — one row per live voice session: when it started, when it was last
                    heard from, when it ended and why, its length in seconds, and the
                    tokens the browser reported with the cost estimated from them
  voice_settings  — exactly one row (id=1): the daily limit in minutes

Columns added:
  model_prices.audio_input_per_mtok, audio_cached_input_per_mtok, audio_output_per_mtok
      — what a real-time model charges for audio. m026 held these only in a note, so a
        voice session could not be costed. Filled here, once, for the seeded real-time
        model (read from developers.openai.com/api/docs/pricing on 2026-12-04). Like m026
        this is a seed: a value already there is never touched.

SQLite + Postgres. Idempotent. No drops. RLS enabled on both tables (Postgres).
"""

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import text

from database import engine
from migrations._helpers import (dialect, add_column_if_missing, create_table_if_missing,
                                 create_index, enable_rls)

TAG = "m031"
DEFAULT_DAILY_LIMIT_MINUTES = 30

_TABLES = {
    "voice_sessions": """
CREATE TABLE IF NOT EXISTS voice_sessions (
    id                 INTEGER PRIMARY KEY {autoincrement},
    session_key        VARCHAR NOT NULL UNIQUE,
    model              VARCHAR,
    started_at         DATETIME NOT NULL,
    last_seen_at       DATETIME NOT NULL,
    ended_at           DATETIME,
    end_reason         VARCHAR,
    seconds            INTEGER DEFAULT 0,
    audio_in_tokens    INTEGER DEFAULT 0,
    audio_out_tokens   INTEGER DEFAULT 0,
    text_in_tokens     INTEGER DEFAULT 0,
    text_out_tokens    INTEGER DEFAULT 0,
    cached_tokens      INTEGER DEFAULT 0,
    estimated_cost_usd FLOAT DEFAULT 0
)""",
    "voice_settings": """
CREATE TABLE IF NOT EXISTS voice_settings (
    id                  INTEGER PRIMARY KEY,
    daily_limit_minutes INTEGER NOT NULL DEFAULT 30,
    updated_at          DATETIME
)""",
}

# model → (audio in, cached audio in, audio out), USD per million tokens.
SEED_AUDIO_PRICES = {
    "gpt-realtime-2.1-mini": (10.00, 0.30, 20.00),
}


def run(db=None):
    conn = engine.connect()
    try:
        d = dialect(conn, TAG)
        with conn.begin():
            for table, sql in _TABLES.items():
                create_table_if_missing(conn, d, table, sql, TAG)
            create_index(conn, "ix_voice_sessions_started_at", "voice_sessions", "started_at")
            for column in ("audio_input_per_mtok", "audio_cached_input_per_mtok", "audio_output_per_mtok"):
                add_column_if_missing(conn, d, "model_prices", column, "FLOAT", TAG)
            for model, (audio_in, cached, audio_out) in SEED_AUDIO_PRICES.items():
                conn.execute(text(
                    "UPDATE model_prices SET audio_input_per_mtok = :a, audio_cached_input_per_mtok = :c, "
                    "audio_output_per_mtok = :o WHERE model = :m AND audio_input_per_mtok IS NULL "
                    "AND audio_output_per_mtok IS NULL"),
                    {"a": audio_in, "c": cached, "o": audio_out, "m": model})
            if conn.execute(text("SELECT COUNT(*) FROM voice_settings")).scalar() == 0:
                conn.execute(text(
                    "INSERT INTO voice_settings (id, daily_limit_minutes, updated_at) VALUES (1, :m, :now)"),
                    {"m": DEFAULT_DAILY_LIMIT_MINUTES, "now": datetime.utcnow()})
            enable_rls(conn, d, list(_TABLES), TAG)
        print(f"[{TAG}] Voice metering ready on {d}.")
    finally:
        conn.close()


if __name__ == "__main__":
    run()
