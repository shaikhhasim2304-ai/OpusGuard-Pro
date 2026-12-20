"""Automated IMAP reply detector that halts OpsGuard follow-up watchdogs upon client response."""

from __future__ import annotations

import email
import imaplib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import db_tx, init_db, log_event, utc_now_iso
from proposal_common import load_env_file

LEAD_ID_RE = re.compile(r"\bLEAD-[A-F0-9]{6}\b", re.I)


def match_replies_against_leads(
    messages: list[dict[str, str]],
    open_leads: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Pure matcher correlating IMAP headers (From / Subject) to unreplied lead records."""
    by_email: dict[str, list[dict[str, Any]]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for lead in open_leads:
        if lead.get("replied"):
            continue
        em = str(lead.get("email", "")).strip().lower()
        lid = str(lead.get("lead_id", "")).strip().upper()
        if em:
            by_email.setdefault(em, []).append(lead)
        if lid:
            by_id[lid] = lead

    hits: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for msg in messages:
        _, from_addr = parseaddr(str(msg.get("from", "")))
        from_addr = from_addr.strip().lower()
        subj = str(msg.get("subject", ""))
        matched: list[dict[str, Any]] = []

        for lid_hit in LEAD_ID_RE.findall(subj):
            found = by_id.get(lid_hit.upper())
            if found:
                matched.append(found)
        # Skip self-sent onboarding emails unless subject explicitly indicates a reply
        is_reply_subj = subj.strip().lower().startswith("re:") or "follow-up" in subj.lower()
        if from_addr in by_email and (is_reply_subj or len(by_email[from_addr]) > 0):
            sender_self = os.environ.get("GMAIL_SENDER", "").strip().lower()
            if from_addr != sender_self or is_reply_subj:
                matched.extend(by_email[from_addr])

        for lead in matched:
            lid = str(lead["lead_id"])
            if lid in seen_ids:
                continue
            seen_ids.add(lid)
            hits.append(
                {
                    "lead_id": lid,
                    "from": from_addr,
                    "subject": subj[:140],
                }
            )
    return hits


def scan_imap_replies(lookback_days: int = 7, db_path: Path | None = None) -> dict[str, Any]:
    """Connect to Gmail IMAP SSL, detect replies from pending leads, and update SQL status."""
    load_env_file()
    init_db(db_path)

    user = os.environ.get("GMAIL_SENDER", "").strip()
    app_pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not user or not app_pw:
        return {"ok": True, "skipped": True, "reason": "imap-unconfigured", "replies_marked": 0, "items": []}

    with db_tx(db_path) as conn:
        rows = conn.execute(
            "SELECT lead_id, email, replied, status FROM leads WHERE replied = 0"
        ).fetchall()
    open_leads = [dict(r) for r in rows]
    if not open_leads:
        return {"ok": True, "skipped": False, "replies_marked": 0, "checked_messages": 0, "items": []}

    since_str = (datetime.now(timezone.utc) - timedelta(days=max(1, lookback_days))).strftime("%d-%b-%Y")
    fetched: list[dict[str, str]] = []
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15) as imap:
            imap.login(user, app_pw)
            imap.select("INBOX", readonly=True)
            status, data = imap.search(None, f'(SINCE "{since_str}")')
            if status == "OK" and data and data[0]:
                msg_ids = data[0].split()[-50:]
                for mid in msg_ids:
                    f_status, msg_data = imap.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
                    if f_status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                        continue
                    parsed = email.message_from_bytes(msg_data[0][1])
                    fetched.append(
                        {
                            "from": str(parsed.get("From", "")),
                            "subject": str(parsed.get("Subject", "")),
                        }
                    )
    except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
        log_event("IMAP_REPLY", f"IMAP error: {type(exc).__name__}", source="imap-watcher", http_status=502, db_path=db_path)
        return {"ok": False, "error": f"IMAP error: {type(exc).__name__}", "replies_marked": 0, "items": []}

    hits = match_replies_against_leads(fetched, open_leads)
    now_iso = utc_now_iso()
    if hits:
        with db_tx(db_path) as conn:
            for hit in hits:
                conn.execute(
                    "UPDATE leads SET replied = 1, replied_at = ?, status = 'REPLIED' WHERE lead_id = ?",
                    (now_iso, hit["lead_id"]),
                )
        for hit in hits:
            log_event(
                "IMAP_REPLY",
                f"Auto-stopped watchdog for {hit['lead_id']} from {hit['from']}",
                source="imap-watcher",
                http_status=200,
                lead_id=hit["lead_id"],
                db_path=db_path,
            )

    return {
        "ok": True,
        "skipped": False,
        "checked_messages": len(fetched),
        "replies_marked": len(hits),
        "items": hits,
    }


if __name__ == "__main__":
    print(json.dumps(scan_imap_replies(), ensure_ascii=False))
