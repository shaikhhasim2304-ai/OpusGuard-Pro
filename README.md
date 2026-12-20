# OpusGuard Pro (`n8n + SQL`) — Production Client Onboarding & Ops Engine (Project #2)

Upgraded from Project #1 (**OpusGuard**, kept intact at `../autoonboard-n8n-pro`) with **7 production reliability layers**:

1. **Relational SQL Layer (`scripts/db.py`, `sql/schema_postgres.sql`)** — SQLite ACID tables (`clients`, `leads`, `proposals`, `followups`, `webhook_events`, `failed_jobs`) with `UNIQUE(email, service_needed)`, foreign keys, indexes, and Postgres/Supabase migration DDL.
2. **Deterministic Quote Guardrail (`scripts/pricing_guard.py`)** — Clamps AI-generated quotes strictly inside stated budget bounds (eliminates LLM pricing hallucinations like `$8,500` on a `$600–$1,200` lead).
3. **Human-in-the-Loop Approval Gate** — Leads `>= $1,000` (configurable via `APPROVAL_THRESHOLD_USD`) are held in `AWAITING_APPROVAL` until manually released via **Approve & Send** in the dashboard.
4. **Dead-Letter Queue (DLQ) + Retry/Backoff (`scripts/dlq_worker.py`)** — Failed SMTP deliveries are queued in `failed_jobs`, retried with exponential backoff, and replayable in 1 click.
5. **Automated IMAP Reply Stop-Switch (`scripts/imap_watcher.py`)** — Scans Gmail replies (`From` / `LEAD-XXXXXX` subject) and halts follow-up watchdogs automatically.
6. **Production Packaging & CI** — `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, and comprehensive automated test suite (`tests/test_opsguard.py`).
7. **Live SQL ROI Telemetry (`portal/index.html`, `:8788`)** — Tracks leads, estimated hours saved, pending approvals, DLQ health, blocked `401`/duplicates, clamped quotes, and pipeline value.

## Quick Start (WSL2 Self-Hosted `n8n` + Windows Portal)

```powershell
powershell -ExecutionPolicy Bypass -File ".\start-opsguard-wsl.ps1"
```

- **OpusGuard Pro Command Center:** `http://127.0.0.1:8788`
- **`n8n` Canvas:** `http://localhost:5678/workflow/OpsGuardMain0001`

## Run Automated Tests

```powershell
python "tests\test_opsguard.py"
```
