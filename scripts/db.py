"""SQLite relational database layer for OpsGuard (n8n + SQL) with ACID constraints & DLQ."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DEFAULT_DB_PATH = DATA_DIR / "opsguard.db"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    slug TEXT NOT NULL,
    primary_email TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leads (
    lead_id TEXT PRIMARY KEY,
    client_id INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    client_name TEXT NOT NULL,
    company TEXT NOT NULL,
    email TEXT NOT NULL,
    service_needed TEXT NOT NULL,
    budget_range TEXT NOT NULL,
    budget_min_usd REAL,
    budget_max_usd REAL,
    priority TEXT NOT NULL DEFAULT 'Warm',
    status TEXT NOT NULL DEFAULT 'ONBOARDED',
    requires_approval INTEGER NOT NULL DEFAULT 0,
    replied INTEGER NOT NULL DEFAULT 0,
    replied_at TEXT,
    turnaround_ms REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    created_epoch REAL NOT NULL,
    UNIQUE(email, service_needed),
    FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id TEXT NOT NULL UNIQUE,
    welcome_subject TEXT NOT NULL,
    welcome_body TEXT NOT NULL,
    scope_bullets_json TEXT NOT NULL,
    estimated_timeline TEXT NOT NULL,
    raw_ai_quote TEXT,
    quoted_usd REAL NOT NULL,
    quote_clamped INTEGER NOT NULL DEFAULT 0,
    quote_reason TEXT NOT NULL DEFAULT '',
    llm_source TEXT NOT NULL,
    pdf_rel_path TEXT NOT NULL,
    pdf_sha256 TEXT NOT NULL,
    email_sent INTEGER NOT NULL DEFAULT 0,
    email_status TEXT NOT NULL DEFAULT 'pending',
    approved_by TEXT,
    approved_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (lead_id) REFERENCES leads(lead_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id TEXT NOT NULL,
    followup_no INTEGER NOT NULL DEFAULT 1,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    email_sent INTEGER NOT NULL DEFAULT 0,
    email_status TEXT NOT NULL DEFAULT 'pending',
    sent_at TEXT NOT NULL,
    UNIQUE(lead_id, followup_no),
    FOREIGN KEY (lead_id) REFERENCES leads(lead_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    lead_id TEXT,
    source TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 200,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS failed_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type TEXT NOT NULL,
    lead_id TEXT,
    payload_json TEXT NOT NULL,
    error_message TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_retry_epoch REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_epoch ON leads(created_epoch DESC);
CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
CREATE INDEX IF NOT EXISTS idx_failed_jobs_status_retry ON failed_jobs(status, next_retry_epoch);
CREATE INDEX IF NOT EXISTS idx_webhook_events_type_time ON webhook_events(event_type, created_at DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db_path() -> Path:
    custom = os.environ.get("OPSGUARD_DB_PATH", "").strip()
    if custom:
        return Path(custom)
    return DEFAULT_DB_PATH


def connect_db(db_path: Path | None = None) -> sqlite3.Connection:
    target = db_path or get_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    # Cross-OS WSL2/Windows DrvFS defaults safely to DELETE unless WAL explicitly requested
    jmode = os.environ.get("OPSGUARD_SQLITE_MODE", "DELETE").strip().upper()
    if jmode not in ("WAL", "DELETE", "TRUNCATE", "PERSIST"):
        jmode = "DELETE"
    conn.execute(f"PRAGMA journal_mode = {jmode};")
    conn.execute("PRAGMA synchronous = NORMAL;")
    return conn


@contextmanager
def db_tx(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect_db(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> Path:
    target = db_path or get_db_path()
    with db_tx(target) as conn:
        conn.executescript(SCHEMA_SQL)
    return target


def log_event(
    event_type: str,
    detail: str,
    source: str = "opsguard",
    http_status: int = 200,
    lead_id: str | None = None,
    db_path: Path | None = None,
) -> None:
    init_db(db_path)
    with db_tx(db_path) as conn:
        conn.execute(
            """
            INSERT INTO webhook_events (event_type, lead_id, source, http_status, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (event_type, lead_id, source, int(http_status), str(detail)[:600], utc_now_iso()),
        )


def enqueue_failed_job(
    job_type: str,
    payload: dict[str, Any],
    error_message: str,
    lead_id: str | None = None,
    backoff_seconds: float = 15.0,
    max_attempts: int = 3,
    db_path: Path | None = None,
) -> int:
    init_db(db_path)
    now_iso = utc_now_iso()
    retry_at = time.time() + max(0.0, backoff_seconds)
    with db_tx(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO failed_jobs
            (job_type, lead_id, payload_json, error_message, attempts, max_attempts, next_retry_epoch, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, 'PENDING', ?, ?)
            """,
            (
                job_type,
                lead_id,
                json.dumps(payload, ensure_ascii=False),
                str(error_message)[:500],
                int(max_attempts),
                retry_at,
                now_iso,
                now_iso,
            ),
        )
        return int(cur.lastrowid)


def _row_to_record(row: sqlite3.Row) -> dict[str, Any]:
    bullets = []
    raw_bullets = row["scope_bullets_json"] if "scope_bullets_json" in row.keys() else "[]"
    try:
        bullets = json.loads(raw_bullets or "[]")
    except json.JSONDecodeError:
        bullets = []
    return {
        "lead_id": row["lead_id"],
        "idempotency_key": row["idempotency_key"],
        "created_at": row["created_at"],
        "created_epoch": row["created_epoch"],
        "client_name": row["client_name"],
        "company": row["company"],
        "email": row["email"],
        "service_needed": row["service_needed"],
        "budget_range": row["budget_range"],
        "budget_min_usd": row["budget_min_usd"],
        "budget_max_usd": row["budget_max_usd"],
        "priority": row["priority"],
        "status": row["status"],
        "requires_approval": bool(row["requires_approval"]),
        "replied": bool(row["replied"]),
        "replied_at": row["replied_at"],
        "turnaround_ms": round(float(row["turnaround_ms"] or 0), 1),
        "welcome_subject": row["welcome_subject"] or "",
        "welcome_body": row["welcome_body"] or "",
        "scope_bullets": bullets,
        "estimated_timeline": row["estimated_timeline"] or "",
        "raw_ai_quote": row["raw_ai_quote"] or "",
        "estimated_quote_usd": f"${float(row['quoted_usd']):,.0f}" if row["quoted_usd"] is not None else "",
        "quoted_usd": row["quoted_usd"],
        "quote_clamped": bool(row["quote_clamped"]),
        "quote_reason": row["quote_reason"] or "",
        "llm_source": row["llm_source"] or "",
        "pdf_rel_path": row["pdf_rel_path"] or "",
        "pdf_sha256": row["pdf_sha256"] or "",
        "email_sent": bool(row["email_sent"]),
        "email_status": row["email_status"] or "pending",
        "approved_by": row["approved_by"],
        "approved_at": row["approved_at"],
        "followup_sent": bool(row["followup_count"] > 0),
        "followup_count": int(row["followup_count"] or 0),
        "followup_sent_at": row["last_followup_at"],
    }


def list_leads(limit: int = 100, db_path: Path | None = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with db_tx(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                l.*,
                p.welcome_subject, p.welcome_body, p.scope_bullets_json, p.estimated_timeline,
                p.raw_ai_quote, p.quoted_usd, p.quote_clamped, p.quote_reason,
                p.llm_source, p.pdf_rel_path, p.pdf_sha256,
                p.email_sent, p.email_status, p.approved_by, p.approved_at,
                (SELECT COUNT(*) FROM followups f WHERE f.lead_id = l.lead_id) AS followup_count,
                (SELECT MAX(f.sent_at) FROM followups f WHERE f.lead_id = l.lead_id) AS last_followup_at
            FROM leads l
            LEFT JOIN proposals p ON p.lead_id = l.lead_id
            ORDER BY l.created_epoch DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    return [_row_to_record(r) for r in rows]


def get_lead_by_id(lead_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    init_db(db_path)
    with db_tx(db_path) as conn:
        row = conn.execute(
            """
            SELECT
                l.*,
                p.welcome_subject, p.welcome_body, p.scope_bullets_json, p.estimated_timeline,
                p.raw_ai_quote, p.quoted_usd, p.quote_clamped, p.quote_reason,
                p.llm_source, p.pdf_rel_path, p.pdf_sha256,
                p.email_sent, p.email_status, p.approved_by, p.approved_at,
                (SELECT COUNT(*) FROM followups f WHERE f.lead_id = l.lead_id) AS followup_count,
                (SELECT MAX(f.sent_at) FROM followups f WHERE f.lead_id = l.lead_id) AS last_followup_at
            FROM leads l
            LEFT JOIN proposals p ON p.lead_id = l.lead_id
            WHERE l.lead_id = ?
            """,
            (lead_id,),
        ).fetchone()
    return _row_to_record(row) if row else None


def get_lead_by_idem_key(idem_key: str, db_path: Path | None = None) -> dict[str, Any] | None:
    init_db(db_path)
    with db_tx(db_path) as conn:
        row = conn.execute("SELECT lead_id FROM leads WHERE idempotency_key = ?", (idem_key,)).fetchone()
    if not row:
        return None
    return get_lead_by_id(row["lead_id"], db_path=db_path)


def list_failed_jobs(limit: int = 50, db_path: Path | None = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with db_tx(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM failed_jobs ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def list_recent_events(limit: int = 40, db_path: Path | None = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with db_tx(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM webhook_events ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_roi_metrics(db_path: Path | None = None) -> dict[str, Any]:
    """Compute live SQL-aggregated ROI, reliability, and pipeline telemetry."""
    init_db(db_path)
    with db_tx(db_path) as conn:
        totals = conn.execute(
            """
            SELECT
                COUNT(*) AS total_leads,
                SUM(CASE WHEN status = 'AWAITING_APPROVAL' THEN 1 ELSE 0 END) AS awaiting_approval,
                SUM(CASE WHEN status = 'FOLLOWUP_SENT' THEN 1 ELSE 0 END) AS followup_sent,
                SUM(CASE WHEN replied = 1 THEN 1 ELSE 0 END) AS replied,
                AVG(turnaround_ms) AS avg_turnaround_ms
            FROM leads
            """
        ).fetchone()
        prop_stats = conn.execute(
            """
            SELECT
                SUM(CASE WHEN quote_clamped = 1 THEN 1 ELSE 0 END) AS quotes_clamped,
                SUM(CASE WHEN email_sent = 1 THEN 1 ELSE 0 END) AS emails_sent,
                SUM(COALESCE(quoted_usd, 0)) AS pipeline_value_usd
            FROM proposals
            """
        ).fetchone()
        ev_rows = conn.execute(
            "SELECT event_type, COUNT(*) AS cnt FROM webhook_events GROUP BY event_type"
        ).fetchall()
        dlq_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM failed_jobs GROUP BY status"
        ).fetchall()
        prio_rows = conn.execute(
            "SELECT priority, COUNT(*) AS cnt FROM leads GROUP BY priority"
        ).fetchall()
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM leads GROUP BY status"
        ).fetchall()

    ev_map = {r["event_type"]: int(r["cnt"]) for r in ev_rows}
    dlq_map = {r["status"]: int(r["cnt"]) for r in dlq_rows}
    total_leads = int(totals["total_leads"] or 0)
    replied = int(totals["replied"] or 0)
    followup_sent = int(totals["followup_sent"] or 0)
    return {
        "total_leads": total_leads,
        "awaiting_approval": int(totals["awaiting_approval"] or 0),
        "followup_sent": followup_sent,
        "replied": replied,
        "avg_turnaround_ms": round(float(totals["avg_turnaround_ms"] or 0), 1),
        "quotes_clamped": int(prop_stats["quotes_clamped"] or 0),
        "emails_sent": int(prop_stats["emails_sent"] or 0),
        "pipeline_value_usd": round(float(prop_stats["pipeline_value_usd"] or 0), 2),
        "blocked_tampered_401": ev_map.get("TAMPERED_401", 0),
        "blocked_duplicates": ev_map.get("DUPLICATE_BLOCKED", 0),
        "dlq_pending": dlq_map.get("PENDING", 0),
        "dlq_resolved": dlq_map.get("RESOLVED", 0) + dlq_map.get("REPLAYED", 0),
        "dlq_exhausted": dlq_map.get("EXHAUSTED", 0),
        "estimated_hours_saved": round(total_leads * 0.45, 1),
        "reply_rate_pct": round((replied / total_leads) * 100, 1) if total_leads else 0.0,
        "priority_breakdown": {r["priority"]: int(r["cnt"]) for r in prio_rows},
        "status_breakdown": {r["status"]: int(r["cnt"]) for r in status_rows},
    }
