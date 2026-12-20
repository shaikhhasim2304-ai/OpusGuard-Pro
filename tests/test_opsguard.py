"""Comprehensive automated test suite for OpsGuard (Project #2 — n8n + SQL)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "scripts"))
sys.path.insert(0, str(ROOT_DIR / "portal"))

import db
import dlq_worker
import dropzone_processor
import followup_watchdog
import generate_proposal
import imap_watcher
import pricing_guard
import proposal_common
import server as portal_server


class TestOpsGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "opsguard_test.db"
        self.clients_dir = self.base / "clients"
        self.dropzone_dir = self.base / "dropzone"
        self.clients_dir.mkdir(parents=True, exist_ok=True)
        self.dropzone_dir.mkdir(parents=True, exist_ok=True)

        self._orig_env = {
            "OPSGUARD_DB_PATH": os.environ.get("OPSGUARD_DB_PATH"),
            "SMTP_ENABLED": os.environ.get("SMTP_ENABLED"),
            "APPROVAL_THRESHOLD_USD": os.environ.get("APPROVAL_THRESHOLD_USD"),
        }
        os.environ["OPSGUARD_DB_PATH"] = str(self.db_path)
        os.environ["SMTP_ENABLED"] = "0"
        os.environ["APPROVAL_THRESHOLD_USD"] = "1000"

        self._orig_clients_gp = generate_proposal.CLIENTS_DIR
        self._orig_root_gp = generate_proposal.ROOT_DIR
        self._orig_root_dlq = dlq_worker.ROOT_DIR
        self._orig_drop_dz = dropzone_processor.DROPZONE_DIR
        self._orig_clients_ps = portal_server.CLIENTS_DIR
        self._orig_drop_ps = portal_server.DROPZONE_DIR

        generate_proposal.CLIENTS_DIR = self.clients_dir
        generate_proposal.ROOT_DIR = self.base
        dlq_worker.ROOT_DIR = self.base
        dropzone_processor.DROPZONE_DIR = self.dropzone_dir
        portal_server.CLIENTS_DIR = self.clients_dir
        portal_server.DROPZONE_DIR = self.dropzone_dir
        db.init_db(self.db_path)

    def tearDown(self) -> None:
        generate_proposal.CLIENTS_DIR = self._orig_clients_gp
        generate_proposal.ROOT_DIR = self._orig_root_gp
        dlq_worker.ROOT_DIR = self._orig_root_dlq
        dropzone_processor.DROPZONE_DIR = self._orig_drop_dz
        portal_server.CLIENTS_DIR = self._orig_clients_ps
        portal_server.DROPZONE_DIR = self._orig_drop_ps
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _mock_lead(self, email: str, budget: str = "$400 - $800", ai_quote: str = "550", **extra) -> dict:
        data = {
            "client_name": "Test Owner",
            "company": "OpsGuard Demo Corp",
            "email": email,
            "service_needed": "Invoice Automation Pipeline",
            "budget_range": budget,
            "_mock_ai_plan": {
                "priority": "Warm",
                "welcome_subject": "Welcome OpsGuard Demo",
                "welcome_body": "Proposal attached.",
                "scope_bullets": ["SQL schema", "DLQ retry", "HMAC security"],
                "estimated_timeline": "5 Working Days",
                "estimated_quote_usd": ai_quote,
            },
        }
        data.update(extra)
        return data

    def test_1_sql_schema_and_unique_duplicate_guard(self) -> None:
        res1 = generate_proposal.process_onboarding(self._mock_lead("dupe@test.local"))
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["duplicate"])
        res2 = generate_proposal.process_onboarding(self._mock_lead("dupe@test.local"))
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["duplicate"])
        metrics = db.get_roi_metrics()
        self.assertEqual(metrics["total_leads"], 1)
        self.assertEqual(metrics["blocked_duplicates"], 1)

    def test_2_quote_hallucination_clamp_and_pdf_sha256(self) -> None:
        q = pricing_guard.evaluate_quote("$600 - $1200", "8500")
        self.assertTrue(q["quote_clamped"])
        self.assertEqual(q["quoted_usd"], 1200.0)

        res = generate_proposal.process_onboarding(
            self._mock_lead("clamp@test.local", budget="$500 - $900", ai_quote="8500")
        )
        rec = res["record"]
        self.assertTrue(rec["quote_clamped"])
        self.assertEqual(rec["quoted_usd"], 900.0)
        self.assertEqual(rec["status"], "ONBOARDED")
        pdf_path = self.base / rec["pdf_rel_path"]
        self.assertTrue(pdf_path.exists())
        self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF-1.4"))
        self.assertEqual(hashlib.sha256(pdf_path.read_bytes()).hexdigest(), rec["pdf_sha256"])

    def test_3_approval_gate_blocks_autosend_and_watchdog(self) -> None:
        res = generate_proposal.process_onboarding(
            self._mock_lead("vip@test.local", budget="$1200 - $1800", ai_quote="1500")
        )
        rec = res["record"]
        self.assertEqual(rec["status"], "AWAITING_APPROVAL")
        self.assertTrue(rec["requires_approval"])
        self.assertEqual(rec["email_status"], "held-awaiting-approval")

        # Watchdog must not nag deals waiting on internal approval
        wd1 = followup_watchdog.run_watchdog(min_age_seconds=0)
        self.assertEqual(wd1["followups_triggered"], 0)

        # Human approves -> status flips to ONBOARDED and watchdog becomes eligible
        app = generate_proposal.approve_and_send_lead(rec["lead_id"], approver="Hashim")
        self.assertTrue(app["ok"])
        self.assertEqual(app["record"]["status"], "ONBOARDED")
        self.assertEqual(app["record"]["approved_by"], "Hashim")

        wd2 = followup_watchdog.run_watchdog(min_age_seconds=0)
        self.assertEqual(wd2["followups_triggered"], 1)

    def test_4_dlq_enqueue_and_replay_resolution(self) -> None:
        res = generate_proposal.process_onboarding(
            self._mock_lead("dlq@test.local", _simulate_smtp_error=True)
        )
        self.assertIsNotNone(res["dlq_job_id"])
        jobs = db.list_failed_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["status"], "PENDING")

        rep = dlq_worker.replay_failed_job(jobs[0]["id"], force=True)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["status"], "RESOLVED")
        metrics = db.get_roi_metrics()
        self.assertEqual(metrics["dlq_pending"], 0)
        self.assertEqual(metrics["dlq_resolved"], 1)

    def test_5_imap_reply_matcher_and_watchdog_skip(self) -> None:
        r = generate_proposal.process_onboarding(self._mock_lead("alice@client.org"))
        lid = r["record"]["lead_id"]
        open_leads = db.list_leads()
        messages = [
            {"from": "Alice <alice@client.org>", "subject": f"Re: Proposal ({lid})"},
            {"from": "hm007freeky@gmail.com", "subject": "Unrelated self note"},
        ]
        hits = imap_watcher.match_replies_against_leads(messages, open_leads)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["lead_id"], lid)

        with db.db_tx(self.db_path) as conn:
            conn.execute("UPDATE leads SET replied = 1, status = 'REPLIED' WHERE lead_id = ?", (lid,))
        wd = followup_watchdog.run_watchdog(min_age_seconds=0)
        self.assertEqual(wd["followups_triggered"], 0)

    def test_6_dropzone_csv_and_roi_metrics(self) -> None:
        csv_file = self.dropzone_dir / "leads.csv"
        csv_file.write_text(
            "client_name,company,email,service_needed,budget_range\n"
            "Neha Rao,Kaveri Textiles,neha@kaveri.local,Order Tracking SQL,$400 - $700\n",
            encoding="utf-8",
        )
        dz = dropzone_processor.scan_dropzone()
        self.assertEqual(dz["files_processed"], 1)
        self.assertEqual(dz["leads_handled"], 1)
        self.assertTrue((self.dropzone_dir / "processed" / "leads.csv").exists())
        self.assertGreater(db.get_roi_metrics()["estimated_hours_saved"], 0)

    def test_7_http_portal_hmac_401_200_and_state(self) -> None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), portal_server.OpsGuardHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            body_obj = self._mock_lead("http@test.local")
            raw = proposal_common.canonical_json_bytes(body_obj)

            # Tampered signature -> 401 + SQL TAMPERED_401 logged
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/webhook-direct",
                data=raw,
                headers={"Content-Type": "application/json", "X-Signature-256": "sha256=" + "0" * 64},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            # Valid signature -> 200
            sig = proposal_common.compute_hmac_hex(raw)
            ok_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/webhook-direct",
                data=raw,
                headers={"Content-Type": "application/json", "X-Signature-256": f"sha256={sig}"},
                method="POST",
            )
            with urllib.request.urlopen(ok_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                pdf_rel = payload["record"]["pdf_rel_path"]

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/files/{pdf_rel}", timeout=5) as pr:
                self.assertEqual(pr.status, 200)
                self.assertTrue(pr.read().startswith(b"%PDF-1.4"))

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as sr:
                st = json.loads(sr.read().decode("utf-8"))
                self.assertEqual(st["metrics"]["blocked_tampered_401"], 1)
                self.assertEqual(st["metrics"]["total_leads"], 1)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
