"""SQL-backed 48-hour follow-up watchdog for OpsGuard with DLQ fallback & approval-gate protection."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import db_tx, enqueue_failed_job, init_db, log_event, utc_now_iso
from proposal_common import ROOT_DIR, load_env_file, send_gmail_smtp


def run_watchdog(
    min_age_seconds: float | None = None,
    dry_run: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Find unreplied ONBOARDED leads past delay_s without any prior follow-up row."""
    load_env_file()
    init_db(db_path)

    delay_s = (
        float(min_age_seconds)
        if min_age_seconds is not None
        else float(os.environ.get("FOLLOWUP_MIN_AGE_SECONDS", "172800"))
    )
    now_epoch = time.time()
    cutoff_epoch = now_epoch - delay_s

    with db_tx(db_path) as conn:
        rows = conn.execute(
            """
            SELECT l.lead_id, l.client_name, l.company, l.email, l.service_needed, l.created_epoch
            FROM leads l
            WHERE l.replied = 0
              AND l.status = 'ONBOARDED'
              AND l.requires_approval = 0
              AND l.created_epoch <= ?
              AND NOT EXISTS (SELECT 1 FROM followups f WHERE f.lead_id = l.lead_id)
            ORDER BY l.created_epoch ASC
            """,
            (cutoff_epoch,),
        ).fetchall()

    dispatched: list[dict[str, Any]] = []
    for row in rows:
        rec = dict(row)
        age_s = round(now_epoch - float(rec["created_epoch"]), 1)
        subj = f"Quick Follow-Up: {rec['company']} Proposal ({rec['lead_id']})"
        body = (
            f"Hi {rec['client_name']}, quick follow-up on the proposal PDF we prepared for "
            f"{rec['company']} ({rec['service_needed']}). Reply directly to this email if you'd like a 15-min walkthrough."
        )
        entry: dict[str, Any] = {
            "lead_id": rec["lead_id"],
            "company": rec["company"],
            "email": rec["email"],
            "age_seconds": age_s,
            "followup_subject": subj,
            "mode": "dry-run" if dry_run else "dispatched",
        }

        if not dry_run:
            email_ok, email_status = send_gmail_smtp(
                to_email=rec["email"],
                subject=subj,
                body=body,
            )
            dlq_id: int | None = None
            if not email_ok and email_status.startswith("smtp-error"):
                dlq_id = enqueue_failed_job(
                    job_type="WATCHDOG_EMAIL",
                    lead_id=rec["lead_id"],
                    payload={"to_email": rec["email"], "subject": subj, "body": body},
                    error_message=email_status,
                    db_path=db_path,
                )
            now_iso = utc_now_iso()
            with db_tx(db_path) as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO followups
                    (lead_id, followup_no, subject, body, email_sent, email_status, sent_at)
                    VALUES (?, 1, ?, ?, ?, ?, ?)
                    """,
                    (rec["lead_id"], subj, body, 1 if email_ok else 0, email_status, now_iso),
                )
                conn.execute(
                    "UPDATE leads SET status = 'FOLLOWUP_SENT' WHERE lead_id = ?",
                    (rec["lead_id"],),
                )
            entry["email_sent"] = email_ok
            entry["email_status"] = email_status
            entry["dlq_job_id"] = dlq_id
            log_event(
                "WATCHDOG",
                f"Follow-up #1 triggered for {rec['lead_id']} -> {email_status}",
                source="watchdog",
                http_status=200,
                lead_id=rec["lead_id"],
                db_path=db_path,
            )

        dispatched.append(entry)

    return {
        "ok": True,
        "min_age_seconds": delay_s,
        "followups_triggered": len(dispatched),
        "items": dispatched,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OpsGuard SQL follow-up watchdog.")
    parser.add_argument("--min-age-seconds", type=float, default=None, help="Override delay seconds.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect due leads without writing.")
    args = parser.parse_args()
    print(json.dumps(run_watchdog(min_age_seconds=args.min_age_seconds, dry_run=args.dry_run), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
