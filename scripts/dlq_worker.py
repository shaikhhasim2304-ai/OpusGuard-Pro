"""Dead-Letter Queue (DLQ) retry worker with exponential backoff and 1-click replay."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import db_tx, init_db, log_event, utc_now_iso
from proposal_common import ROOT_DIR, load_env_file, send_gmail_smtp


def _execute_dlq_payload(job_type: str, payload: dict[str, Any]) -> tuple[bool, str]:
    if job_type in ("EMAIL_SEND", "WATCHDOG_EMAIL"):
        att = payload.get("attachment_rel_path")
        att_path = (ROOT_DIR / att) if att else None
        ok, status = send_gmail_smtp(
            to_email=str(payload.get("to_email", "")),
            subject=str(payload.get("subject", "")),
            body=str(payload.get("body", "")),
            attachment_path=att_path,
        )
        # Treat explicit demo skips as clean non-failures during dry verification
        if ok or status in ("skipped-demo-domain", "skipped-disabled"):
            return True, status
        return False, status

    if job_type == "ONBOARDING":
        from generate_proposal import process_onboarding

        res = process_onboarding(payload)
        if res.get("ok"):
            return True, str(res.get("message", "replayed"))
        return False, str(res.get("error", "onboarding-failed"))

    return False, f"unknown-job-type: {job_type}"


def replay_failed_job(job_id: int, force: bool = True, db_path: Path | None = None) -> dict[str, Any]:
    """Retry a single DLQ row with exponential backoff tracking."""
    load_env_file()
    init_db(db_path)

    with db_tx(db_path) as conn:
        row = conn.execute("SELECT * FROM failed_jobs WHERE id = ?", (int(job_id),)).fetchone()
    if not row:
        return {"ok": False, "error": f"DLQ job {job_id} not found."}

    job = dict(row)
    if job["status"] == "RESOLVED":
        return {"ok": True, "already_resolved": True, "job_id": job_id, "status": "RESOLVED"}
    if not force and float(job["next_retry_epoch"]) > time.time():
        return {"ok": True, "skipped": True, "reason": "backoff-not-elapsed", "job_id": job_id}

    try:
        payload = json.loads(job["payload_json"])
    except json.JSONDecodeError:
        payload = {}

    ok, detail = _execute_dlq_payload(str(job["job_type"]), payload)
    attempts = int(job["attempts"]) + 1
    max_attempts = int(job["max_attempts"])
    now_iso = utc_now_iso()

    if ok:
        new_status = "RESOLVED"
        next_retry = time.time()
        err_msg = ""
        with db_tx(db_path) as conn:
            conn.execute(
                "UPDATE failed_jobs SET status=?, attempts=?, error_message=?, next_retry_epoch=?, updated_at=? WHERE id=?",
                (new_status, attempts, err_msg, next_retry, now_iso, int(job_id)),
            )
            if job.get("lead_id") and job["job_type"] == "EMAIL_SEND":
                sent_flag = 1 if detail == "sent-via-gmail-smtp" else 0
                conn.execute(
                    "UPDATE proposals SET email_sent=?, email_status=? WHERE lead_id=?",
                    (sent_flag, detail, job["lead_id"]),
                )
    else:
        if attempts >= max_attempts:
            new_status = "EXHAUSTED"
            next_retry = time.time()
        else:
            new_status = "PENDING"
            next_retry = time.time() + (15.0 * (2 ** min(attempts, 6)))
        err_msg = detail
        with db_tx(db_path) as conn:
            conn.execute(
                "UPDATE failed_jobs SET status=?, attempts=?, error_message=?, next_retry_epoch=?, updated_at=? WHERE id=?",
                (new_status, attempts, err_msg, next_retry, now_iso, int(job_id)),
            )

    log_event(
        "DLQ_REPLAY",
        f"Job #{job_id} ({job['job_type']}) -> {new_status}: {detail}",
        source="dlq-worker",
        http_status=200 if ok else 502,
        lead_id=job.get("lead_id"),
        db_path=db_path,
    )
    return {
        "ok": ok,
        "job_id": int(job_id),
        "job_type": job["job_type"],
        "status": new_status,
        "attempts": attempts,
        "detail": detail,
    }


def process_due_dlq(force: bool = False, db_path: Path | None = None) -> dict[str, Any]:
    """Process all eligible PENDING jobs in failed_jobs."""
    init_db(db_path)
    now_ep = time.time()
    with db_tx(db_path) as conn:
        if force:
            rows = conn.execute("SELECT id FROM failed_jobs WHERE status='PENDING' ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM failed_jobs WHERE status='PENDING' AND next_retry_epoch <= ? ORDER BY id ASC",
                (now_ep,),
            ).fetchall()

    results = [replay_failed_job(int(r["id"]), force=force, db_path=db_path) for r in rows]
    resolved = sum(1 for r in results if r.get("status") == "RESOLVED")
    return {
        "ok": True,
        "checked": len(results),
        "resolved": resolved,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OpsGuard DLQ retry worker.")
    parser.add_argument("--job-id", type=int, default=None, help="Replay a specific DLQ job ID.")
    parser.add_argument("--force", action="store_true", help="Ignore exponential backoff timer.")
    args = parser.parse_args()

    if args.job_id is not None:
        res = replay_failed_job(args.job_id, force=True)
    else:
        res = process_due_dlq(force=args.force)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
