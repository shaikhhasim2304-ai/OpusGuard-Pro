"""OpsGuard (n8n + SQL) local dashboard, HMAC bridge, Approval Gate, DLQ & IMAP API on 127.0.0.1:8788."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from db import (
    db_tx,
    get_db_path,
    get_lead_by_id,
    get_roi_metrics,
    init_db,
    list_failed_jobs,
    list_leads,
    list_recent_events,
    log_event,
    utc_now_iso,
)
from dlq_worker import process_due_dlq, replay_failed_job
from dropzone_processor import scan_dropzone
from followup_watchdog import run_watchdog
from generate_proposal import approve_and_send_lead, process_onboarding
from imap_watcher import scan_imap_replies
from proposal_common import (
    CLIENTS_DIR,
    DROPZONE_DIR,
    canonical_json_bytes,
    compute_hmac_hex,
    get_hmac_secret,
    load_env_file,
    verify_hmac_signature,
)

PORTAL_DIR = Path(__file__).resolve().parent


def _check_n8n_health(n8n_base: str) -> bool:
    try:
        with urllib.request.urlopen(f"{n8n_base.rstrip('/')}/healthz", timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


def _forward_to_n8n(n8n_webhook_url: str, raw_body: bytes, sig_hex: str) -> tuple[bool, int, str]:
    req = urllib.request.Request(
        n8n_webhook_url,
        data=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Signature-256": f"sha256={sig_hex}",
            "User-Agent": "OpsGuardPortal/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return True, resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return False, err.code, err.read().decode("utf-8", "replace")
    except Exception as exc:
        return False, 0, str(exc)


class OpsGuardHandler(BaseHTTPRequestHandler):
    server_version = "OpsGuardPortal/2.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[opsguard-portal] {self.address_string()} - {fmt % args}\n")

    def _send_json(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0 or length > 2_000_000:
            return b""
        return self.rfile.read(length)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            data = (PORTAL_DIR / "index.html").read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/state":
            load_env_file()
            init_db()
            n8n_port = os.environ.get("N8N_PORT", "5678")
            n8n_base = f"http://127.0.0.1:{n8n_port}"
            drop_count = 0
            if DROPZONE_DIR.exists():
                drop_count = sum(1 for f in DROPZONE_DIR.iterdir() if f.is_file() and f.suffix.lower() in {".json", ".csv"})
            records = list_leads(limit=100)
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "n8n_online": _check_n8n_health(n8n_base),
                    "n8n_url": n8n_base,
                    "db_path": str(get_db_path().name),
                    "dropzone_pending": drop_count,
                    "metrics": get_roi_metrics(),
                    "records": records,
                    "dlq_jobs": list_failed_jobs(limit=50),
                    "events": list_recent_events(limit=40),
                },
            )
            return

        if path.startswith("/files/clients/"):
            rel = unquote(path[len("/files/clients/") :]).lstrip("/")
            CLIENTS_DIR.mkdir(parents=True, exist_ok=True)
            base_resolved = CLIENTS_DIR.resolve()
            target = (CLIENTS_DIR / rel).resolve()
            if not target.is_relative_to(base_resolved) or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "File not found."})
                return
            mime = "application/pdf" if target.suffix.lower() == ".pdf" else "text/plain; charset=utf-8"
            raw = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Route not found."})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        raw_body = self._read_body()

        if path == "/api/webhook-direct":
            sig_hdr = self.headers.get("X-Signature-256")
            if not verify_hmac_signature(raw_body, sig_hdr):
                log_event("TAMPERED_401", "Rejected direct webhook with invalid HMAC", source="hmac-guard", http_status=401)
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "error": "Invalid or missing X-Signature-256 HMAC signature."},
                )
                return
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return
            res = process_onboarding(payload, source="webhook-direct")
            self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
            return

        try:
            body_obj = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Malformed JSON: {exc}"})
            return

        if path == "/api/submit":
            load_env_file()
            mode = str(body_obj.pop("_mode", "auto"))
            tamper = bool(body_obj.pop("_tamper_hmac", False))
            signed_bytes = canonical_json_bytes(body_obj)
            sig_hex = "0" * 64 if tamper else compute_hmac_hex(signed_bytes)

            if tamper:
                if not verify_hmac_signature(signed_bytes, f"sha256={sig_hex}"):
                    log_event("TAMPERED_401", f"Blocked tampered intake for {body_obj.get('company', '?')}", source="hmac-guard", http_status=401)
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        {"ok": False, "route": "hmac-guard", "error": "HTTP 401 Rejected: Tampered X-Signature-256 HMAC."},
                    )
                    return

            n8n_port = os.environ.get("N8N_PORT", "5678")
            n8n_hook = f"http://127.0.0.1:{n8n_port}/webhook/opsguard-intake"
            if mode in ("auto", "n8n"):
                ok, status, resp_text = _forward_to_n8n(n8n_hook, signed_bytes, sig_hex)
                if ok:
                    try:
                        parsed_n8n = json.loads(resp_text)
                    except Exception:
                        parsed_n8n = {"ok": True, "raw": resp_text}
                    parsed_n8n["route"] = "n8n-opsguard-webhook"
                    self._send_json(HTTPStatus.OK, parsed_n8n)
                    return
                if mode == "n8n":
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"ok": False, "route": "n8n-opsguard-webhook", "error": f"n8n webhook unavailable (status={status}): {resp_text}"},
                    )
                    return

            res = process_onboarding(body_obj, source="portal-local-fallback")
            res["route"] = "local-sql-engine"
            self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
            return

        if path == "/api/approve":
            lead_id = str(body_obj.get("lead_id", "")).strip()
            approver = str(body_obj.get("approver", "owner")).strip() or "owner"
            res = approve_and_send_lead(lead_id, approver=approver)
            self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.NOT_FOUND, res)
            return

        if path == "/api/dlq/replay":
            if body_obj.get("all"):
                self._send_json(HTTPStatus.OK, process_due_dlq(force=True))
                return
            job_id = int(body_obj.get("job_id", 0))
            res = replay_failed_job(job_id, force=True)
            self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST, res)
            return

        if path == "/api/imap-sync":
            lookback = int(body_obj.get("lookback_days", 7))
            res = scan_imap_replies(lookback_days=lookback)
            self._send_json(HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_GATEWAY, res)
            return

        if path == "/api/watchdog":
            min_age = float(body_obj.get("min_age_seconds", 5))
            self._send_json(HTTPStatus.OK, run_watchdog(min_age_seconds=min_age, dry_run=False))
            return

        if path == "/api/dropzone":
            self._send_json(HTTPStatus.OK, scan_dropzone())
            return

        if path == "/api/mark-replied":
            lead_id = str(body_obj.get("lead_id", "")).strip()
            lead = get_lead_by_id(lead_id)
            if not lead:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Lead ID not found."})
                return
            with db_tx() as conn:
                conn.execute(
                    "UPDATE leads SET replied = 1, replied_at = ?, status = 'REPLIED' WHERE lead_id = ?",
                    (utc_now_iso(), lead_id),
                )
            log_event("IMAP_REPLY", f"Manual mark-replied for {lead_id}", source="portal-ui", http_status=200, lead_id=lead_id)
            self._send_json(HTTPStatus.OK, {"ok": True, "lead_id": lead_id})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Route not found."})


def main() -> None:
    load_env_file()
    init_db()
    port = int(os.environ.get("PORT", "8788"))
    _ = get_hmac_secret()
    srv = ThreadingHTTPServer(("127.0.0.1", port), OpsGuardHandler)
    sys.stderr.write(f"[opsguard-portal] Running on http://127.0.0.1:{port}\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.server_close()


if __name__ == "__main__":
    main()
