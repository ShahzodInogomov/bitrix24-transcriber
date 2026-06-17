"""SQLite-хранилище звонков и версий промпта для self-improving системы.

Таблицы:
  - calls: одна запись на каждый успешно обработанный звонок
  - prompt_versions: версии промпта (1 активная, остальные история)
  - analytics_reports: отчёты аналитики (что нашли, какие правила предложили)
"""
import json
import os
import sqlite3
import threading
from pathlib import Path
from datetime import datetime

_DB_PATH = Path(os.getenv("DB_PATH", str(Path(__file__).parent / "calls.db")))
_lock = threading.Lock()


def _conn():
    c = sqlite3.connect(_DB_PATH, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    call_id TEXT PRIMARY KEY,
    call_date TEXT,
    duration INTEGER,
    portal_user_id INTEGER,
    portal_number TEXT,
    crm_entity_type TEXT,
    crm_entity_id INTEGER,
    activity_id INTEGER,
    summary TEXT,
    rating_overall INTEGER,
    prompt_version INTEGER,
    transcript_text TEXT,
    processed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_calls_entity ON calls(crm_entity_type, crm_entity_id);
CREATE INDEX IF NOT EXISTS idx_calls_date ON calls(call_date);

CREATE TABLE IF NOT EXISTS prompt_versions (
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    static_part TEXT NOT NULL,
    dynamic_rules TEXT DEFAULT '',
    is_active INTEGER DEFAULT 0,
    note TEXT
);

CREATE TABLE IF NOT EXISTS analytics_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    date_from TEXT,
    date_to TEXT,
    total_calls INTEGER,
    won_calls INTEGER,
    lost_calls INTEGER,
    report_text TEXT,
    proposed_rules TEXT,
    applied_as_version INTEGER
);
"""


def init_db(static_prompt_default: str) -> None:
    """Создаёт таблицы и первую активную версию промпта если её нет."""
    with _lock, _conn() as c:
        c.executescript(SCHEMA)
        cur = c.execute("SELECT COUNT(*) FROM prompt_versions WHERE is_active=1")
        if cur.fetchone()[0] == 0:
            c.execute(
                "INSERT INTO prompt_versions(created_at, static_part, dynamic_rules, is_active, note) "
                "VALUES (?, ?, '', 1, 'initial')",
                (datetime.utcnow().isoformat(), static_prompt_default),
            )
        c.commit()


def get_active_prompt() -> tuple[int, str, str]:
    """Возвращает (version, static_part, dynamic_rules)."""
    with _conn() as c:
        row = c.execute(
            "SELECT version, static_part, dynamic_rules FROM prompt_versions WHERE is_active=1 LIMIT 1"
        ).fetchone()
    if not row:
        return 0, "", ""
    return row["version"], row["static_part"], row["dynamic_rules"]


def save_call(
    *,
    call_id: str,
    call_date: str,
    duration: int,
    portal_user_id: int,
    portal_number: str,
    crm_entity_type: str,
    crm_entity_id: int,
    activity_id: int,
    summary: str,
    rating_overall: int | None,
    prompt_version: int,
    transcript_text: str,
) -> None:
    with _lock, _conn() as c:
        c.execute(
            """INSERT OR REPLACE INTO calls
               (call_id, call_date, duration, portal_user_id, portal_number,
                crm_entity_type, crm_entity_id, activity_id, summary,
                rating_overall, prompt_version, transcript_text, processed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                call_id, call_date, duration, portal_user_id, portal_number,
                crm_entity_type, crm_entity_id, activity_id, summary,
                rating_overall, prompt_version, transcript_text,
                datetime.utcnow().isoformat(),
            ),
        )
        c.commit()


def fetch_calls(date_from: str | None = None, date_to: str | None = None, limit: int = 1000) -> list[dict]:
    with _conn() as c:
        q = "SELECT * FROM calls WHERE 1=1"
        args: list = []
        if date_from:
            q += " AND call_date >= ?"
            args.append(date_from)
        if date_to:
            q += " AND call_date <= ?"
            args.append(date_to)
        q += " ORDER BY call_date DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in c.execute(q, args).fetchall()]


def create_prompt_version(static_part: str, dynamic_rules: str, note: str = "") -> int:
    """Создаёт новую версию (НЕ активирует). Возвращает version."""
    with _lock, _conn() as c:
        cur = c.execute(
            "INSERT INTO prompt_versions(created_at, static_part, dynamic_rules, is_active, note) "
            "VALUES (?, ?, ?, 0, ?)",
            (datetime.utcnow().isoformat(), static_part, dynamic_rules, note),
        )
        c.commit()
        return cur.lastrowid


def activate_prompt_version(version: int) -> None:
    with _lock, _conn() as c:
        c.execute("UPDATE prompt_versions SET is_active=0")
        c.execute("UPDATE prompt_versions SET is_active=1 WHERE version=?", (version,))
        c.commit()


def list_prompt_versions(limit: int = 20) -> list[dict]:
    with _conn() as c:
        return [
            dict(r) for r in c.execute(
                "SELECT version, created_at, dynamic_rules, is_active, note "
                "FROM prompt_versions ORDER BY version DESC LIMIT ?", (limit,)
            ).fetchall()
        ]


def save_report(
    *,
    date_from: str,
    date_to: str,
    total_calls: int,
    won_calls: int,
    lost_calls: int,
    report_text: str,
    proposed_rules: str,
) -> int:
    with _lock, _conn() as c:
        cur = c.execute(
            """INSERT INTO analytics_reports
               (created_at, date_from, date_to, total_calls, won_calls, lost_calls,
                report_text, proposed_rules, applied_as_version)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
            (
                datetime.utcnow().isoformat(), date_from, date_to,
                total_calls, won_calls, lost_calls, report_text, proposed_rules,
            ),
        )
        c.commit()
        return cur.lastrowid


def get_latest_report() -> dict | None:
    with _conn() as c:
        row = c.execute(
            "SELECT * FROM analytics_reports ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def mark_report_applied(report_id: int, version: int) -> None:
    with _lock, _conn() as c:
        c.execute(
            "UPDATE analytics_reports SET applied_as_version=? WHERE id=?",
            (version, report_id),
        )
        c.commit()
