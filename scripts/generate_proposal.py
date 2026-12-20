"""OpsGuard (n8n + SQL) onboarding engine with ACID idempotency, quote guardrails, approval gate, and DLQ."""

from __future__ import annotations

import argparse
import base64
import json
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import (
    db_tx,
    enqueue_failed_job,
    get_lead_by_id,
    get_lead_by_idem_key,
    init_db,
    log_event,
    utc_now_iso,
)
from pdf_engine import render_proposal_pdf
from pricing_guard import evaluate_quote
from proposal_common import (
    CLIENTS_DIR,
    ROOT_DIR,
    build_idempotency_key,
    generate_ai_onboarding_plan,
    send_gmail_smtp,
    send_telegram_alert,
    sha256_file,
    slugify,
)


def process_onboarding(
    payload: dict[str, Any],
    source: str = "n8n-webhook",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Validate lead, enforce SQL UNIQUE idempotency, clamp AI quote, gate high-value deals, and generate PDF."""
    t0 = time.monotonic()
    init_db(db_path)

    client_name = str(payload.get("client_name", "")).strip()
    company = str(payload.get("company", "")).strip()
    email = str(payload.get("email", "")).strip().lower()
    service_needed = str(payload.get("service_needed", "")).strip()
    budget_range = str(payload.get("budget_range", "$350 - $600")).strip()

    if not client_name or not company or "@" not in email or not service_needed:
        log_event("INTAKE", "Missing required lead fields", source=source, http_status=400, db_path=db_path)
        return {
            "ok": False,
            "error": "Missing required fields: client_name, company, valid email, service_needed.",
        }

    idem_key = build_idempotency_key(email, service_needed)
    existing = get_lead_by_idem_key(idem_key, db_path=db_path)
    if existing is not None:
        log_event(
            "DUPLICATE_BLOCKED",
            f"Blocked duplicate for {email} ({service_needed})",
            source=source,
            http_status=200,
            lead_id=existing["lead_id"],
            db_path=db_path,
        )
        return {
            "ok": True,
            "duplicate": True,
            "message": f"Duplicate blocked by SQL UNIQUE guard: {email} ({existing['lead_id']}).",
            "record": existing,
        }

    # Allow deterministic unit tests to inject a mock AI plan safely
    injected_ai = payload.get("_mock_ai_plan")
    if isinstance(injected_ai, dict):
        ai_plan = injected_ai
        llm_source = "mock-ai"
    else:
        ai_plan, llm_source = generate_ai_onboarding_plan(payload)

    qinfo = evaluate_quote(budget_range, ai_plan.get("estimated_quote_usd"))
    requires_approval = bool(qinfo["requires_approval"])
    initial_status = "AWAITING_APPROVAL" if requires_approval else "ONBOARDED"
    priority = "Hot" if qinfo["quoted_usd"] >= 1000 else str(ai_plan.get("priority", "Warm"))

    slug = slugify(company)
    date_stamp = datetime.now().strftime("%Y%m%d")
    lead_id = f"LEAD-{uuid.uuid4().hex[:6].upper()}"
    client_dir = CLIENTS_DIR / f"{slug}_{date_stamp}_{idem_key[:6]}"
    client_dir.mkdir(parents=True, exist_ok=True)

    pdf_name = f"proposal_{slug}.pdf"
    pdf_path = client_dir / pdf_name
    brief_path = client_dir / "intake_brief.json"
    manifest_path = client_dir / "sha256_manifest.txt"
    pdf_rel_path = f"{client_dir.relative_to(ROOT_DIR).as_posix()}/{pdf_name}"

    welcome_subject = str(ai_plan.get("welcome_subject", f"{company} Onboarding Proposal"))
    welcome_body = str(
        ai_plan.get("welcome_body")
        or f"Hi {client_name}, your OpsGuard proposal PDF for {company} is attached."
    )
    scope_bullets = list(ai_plan.get("scope_bullets", []))[:3]
    estimated_timeline = str(ai_plan.get("estimated_timeline", "5 Working Days"))

    render_record = {
        "lead_id": lead_id,
        "idempotency_key": idem_key,
        "client_name": client_name,
        "company": company,
        "email": email,
        "service_needed": service_needed,
        "budget_range": budget_range,
        "priority": priority,
        "welcome_subject": welcome_subject,
        "welcome_body": welcome_body,
        "scope_bullets": scope_bullets,
        "estimated_timeline": estimated_timeline,
        "estimated_quote_usd": qinfo["formatted_quote"],
        "llm_source": llm_source,
        "status": initial_status,
        "created_at": utc_now_iso(),
    }
    render_proposal_pdf(pdf_path, render_record)
    pdf_hash = sha256_file(pdf_path)

    # Approval gate: hold high-value proposals until human clicks Approve & Send
    email_sent = False
    email_status = "held-awaiting-approval" if requires_approval else "pending"
    dlq_job_id: int | None = None

    if not requires_approval:
        if payload.get("_simulate_smtp_error"):
            email_ok, email_status = False, "smtp-error: SimulatedFailure"
        else:
            email_ok, email_status = send_gmail_smtp(
                to_email=email,
                subject=welcome_subject,
                body=welcome_body,
                attachment_path=pdf_path,
            )
        email_sent = bool(email_ok)
        if not email_ok and email_status.startswith("smtp-error"):
            dlq_job_id = enqueue_failed_job(
                job_type="EMAIL_SEND",
                lead_id=lead_id,
                payload={
                    "to_email": email,
                    "subject": welcome_subject,
                    "body": welcome_body,
                    "attachment_rel_path": pdf_rel_path,
                },
                error_message=email_status,
                db_path=db_path,
            )
            send_telegram_alert(f"[OpsGuard DLQ] SMTP failed for {lead_id} ({company}): {email_status} (job #{dlq_job_id})")
    else:
        send_telegram_alert(
            f"[OpsGuard Approval Needed] {lead_id} - {company} | Quote: {qinfo['formatted_quote']} | Approve in dashboard."
        )

    now_iso = utc_now_iso()
    created_epoch = time.time()
    turnaround_ms = round((time.monotonic() - t0) * 1000.0, 1)

    try:
        with db_tx(db_path) as conn:
            conn.execute(
                """
                INSERT INTO clients (company, slug, primary_email, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(primary_email) DO NOTHING
                """,
                (company, slug, email, now_iso),
            )
            client_row = conn.execute("SELECT id FROM clients WHERE primary_email = ?", (email,)).fetchone()
            client_id = int(client_row["id"])

            conn.execute(
                """
                INSERT INTO leads (
                    lead_id, client_id, idempotency_key, client_name, company, email,
                    service_needed, budget_range, budget_min_usd, budget_max_usd,
                    priority, status, requires_approval, replied, turnaround_ms,
                    created_at, created_epoch
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    lead_id,
                    client_id,
                    idem_key,
                    client_name,
                    company,
                    email,
                    service_needed,
                    budget_range,
                    qinfo["budget_min_usd"],
                    qinfo["budget_max_usd"],
                    priority,
                    initial_status,
                    1 if requires_approval else 0,
                    turnaround_ms,
                    now_iso,
                    created_epoch,
                ),
            )

            conn.execute(
                """
                INSERT INTO proposals (
                    lead_id, welcome_subject, welcome_body, scope_bullets_json,
                    estimated_timeline, raw_ai_quote, quoted_usd, quote_clamped,
                    quote_reason, llm_source, pdf_rel_path, pdf_sha256,
                    email_sent, email_status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lead_id,
                    welcome_subject,
                    welcome_body,
                    json.dumps(scope_bullets, ensure_ascii=False),
                    estimated_timeline,
                    qinfo["raw_ai_quote"],
                    qinfo["quoted_usd"],
                    1 if qinfo["quote_clamped"] else 0,
                    qinfo["quote_reason"],
                    llm_source,
                    pdf_rel_path,
                    pdf_hash,
                    1 if email_sent else 0,
                    email_status,
                    now_iso,
                ),
            )
    except sqlite3.IntegrityError:
        existing_race = get_lead_by_idem_key(idem_key, db_path=db_path)
        log_event(
            "DUPLICATE_BLOCKED",
            f"SQL UNIQUE race blocked for {email} ({service_needed})",
            source=source,
            http_status=200,
            lead_id=existing_race["lead_id"] if existing_race else None,
            db_path=db_path,
        )
        return {
            "ok": True,
            "duplicate": True,
            "message": f"Duplicate blocked by SQL UNIQUE constraint: {email}.",
            "record": existing_race,
        }

    saved = get_lead_by_id(lead_id, db_path=db_path)
    brief_path.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    brief_hash = sha256_file(brief_path)
    manifest_path.write_text(
        f"{pdf_hash}  {pdf_name}\n{brief_hash}  intake_brief.json\n",
        encoding="utf-8",
    )

    detail = (
        f"Onboarded {company} | status={initial_status} | quote={qinfo['formatted_quote']} "
        f"({qinfo['quote_reason']}) | email={email_status}"
    )
    if dlq_job_id is not None:
        detail += f" | dlq_job={dlq_job_id}"
    log_event("INTAKE", detail, source=source, http_status=200, lead_id=lead_id, db_path=db_path)

    msg = f"OpsGuard saved {company} ({lead_id}) -> {initial_status}"
    if qinfo["quote_clamped"]:
        msg += f" [Quote clamped: {qinfo['quote_reason']}]"
    if dlq_job_id is not None:
        msg += f" [SMTP queued in DLQ #{dlq_job_id}]"

    return {
        "ok": True,
        "duplicate": False,
        "dlq_job_id": dlq_job_id,
        "message": msg,
        "record": saved,
    }


def approve_and_send_lead(
    lead_id: str,
    approver: str = "owner",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Approve a gated AWAITING_APPROVAL proposal and dispatch its SMTP email with PDF."""
    init_db(db_path)
    lead = get_lead_by_id(lead_id, db_path=db_path)
    if not lead:
        return {"ok": False, "error": f"Lead {lead_id} not found."}

    pdf_path = ROOT_DIR / lead["pdf_rel_path"]
    email_ok, email_status = send_gmail_smtp(
        to_email=lead["email"],
        subject=lead["welcome_subject"],
        body=lead["welcome_body"],
        attachment_path=pdf_path if pdf_path.is_file() else None,
    )
    now_iso = utc_now_iso()
    dlq_job_id: int | None = None
    if not email_ok and email_status.startswith("smtp-error"):
        dlq_job_id = enqueue_failed_job(
            job_type="EMAIL_SEND",
            lead_id=lead_id,
            payload={
                "to_email": lead["email"],
                "subject": lead["welcome_subject"],
                "body": lead["welcome_body"],
                "attachment_rel_path": lead["pdf_rel_path"],
            },
            error_message=email_status,
            db_path=db_path,
        )

    with db_tx(db_path) as conn:
        conn.execute(
            "UPDATE leads SET status = 'ONBOARDED', requires_approval = 0 WHERE lead_id = ?",
            (lead_id,),
        )
        conn.execute(
            """
            UPDATE proposals
            SET email_sent = ?, email_status = ?, approved_by = ?, approved_at = ?
            WHERE lead_id = ?
            """,
            (1 if email_ok else 0, email_status, approver, now_iso, lead_id),
        )

    log_event(
        "APPROVAL",
        f"Approved {lead_id} by {approver} -> email={email_status}",
        source="approval-gate",
        http_status=200,
        lead_id=lead_id,
        db_path=db_path,
    )
    return {
        "ok": True,
        "lead_id": lead_id,
        "email_sent": email_ok,
        "email_status": email_status,
        "dlq_job_id": dlq_job_id,
        "record": get_lead_by_id(lead_id, db_path=db_path),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="OpsGuard (n8n + SQL) onboarding engine.")
    parser.add_argument("--input-json", help="Raw JSON payload string.")
    parser.add_argument("--input-b64", help="Base64-encoded UTF-8 JSON payload string.")
    parser.add_argument("--file", help="Path to JSON file.")
    parser.add_argument("--stdin", action="store_true", help="Read JSON payload from stdin.")
    parser.add_argument("--source", default="n8n-webhook", help="Audit event source label.")
    parser.add_argument("--approve", help="Approve and send a gated lead by LEAD-XXXXXX.")
    args = parser.parse_args()

    if args.approve:
        res = approve_and_send_lead(args.approve.strip())
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    raw = ""
    if args.input_b64:
        raw = base64.b64decode(args.input_b64).decode("utf-8")
    elif args.input_json:
        raw = args.input_json
    elif args.file:
        raw = Path(args.file).read_text(encoding="utf-8")
    elif args.stdin:
        raw = sys.stdin.read()
    else:
        print(json.dumps({"ok": False, "error": "Provide --input-b64, --input-json, --file, --stdin, or --approve."}))
        return 1

    payload = json.loads(raw)
    res = process_onboarding(payload, source=args.source)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
