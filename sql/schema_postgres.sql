-- OpsGuard (n8n + SQL) PostgreSQL / Supabase Migration Schema
-- Mirrors scripts/db.py for zero-rewrite upgrade from SQLite to Postgres/Supabase.

CREATE TABLE IF NOT EXISTS clients (
    id BIGSERIAL PRIMARY KEY,
    company TEXT NOT NULL,
    slug TEXT NOT NULL,
    primary_email TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS leads (
    lead_id TEXT PRIMARY KEY,
    client_id BIGINT NOT NULL REFERENCES clients(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL UNIQUE,
    client_name TEXT NOT NULL,
    company TEXT NOT NULL,
    email TEXT NOT NULL,
    service_needed TEXT NOT NULL,
    budget_range TEXT NOT NULL,
    budget_min_usd DOUBLE PRECISION,
    budget_max_usd DOUBLE PRECISION,
    priority TEXT NOT NULL DEFAULT 'Warm',
    status TEXT NOT NULL DEFAULT 'ONBOARDED',
    requires_approval BOOLEAN NOT NULL DEFAULT FALSE,
    replied BOOLEAN NOT NULL DEFAULT FALSE,
    replied_at TIMESTAMPTZ,
    turnaround_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_epoch DOUBLE PRECISION NOT NULL,
    UNIQUE(email, service_needed)
);

CREATE TABLE IF NOT EXISTS proposals (
    id BIGSERIAL PRIMARY KEY,
    lead_id TEXT NOT NULL UNIQUE REFERENCES leads(lead_id) ON DELETE CASCADE,
    welcome_subject TEXT NOT NULL,
    welcome_body TEXT NOT NULL,
    scope_bullets_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    estimated_timeline TEXT NOT NULL,
    raw_ai_quote TEXT,
    quoted_usd DOUBLE PRECISION NOT NULL,
    quote_clamped BOOLEAN NOT NULL DEFAULT FALSE,
    quote_reason TEXT NOT NULL DEFAULT '',
    llm_source TEXT NOT NULL,
    pdf_rel_path TEXT NOT NULL,
    pdf_sha256 TEXT NOT NULL,
    email_sent BOOLEAN NOT NULL DEFAULT FALSE,
    email_status TEXT NOT NULL DEFAULT 'pending',
    approved_by TEXT,
    approved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS followups (
    id BIGSERIAL PRIMARY KEY,
    lead_id TEXT NOT NULL REFERENCES leads(lead_id) ON DELETE CASCADE,
    followup_no INTEGER NOT NULL DEFAULT 1,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    email_sent BOOLEAN NOT NULL DEFAULT FALSE,
    email_status TEXT NOT NULL DEFAULT 'pending',
    sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(lead_id, followup_no)
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id BIGSERIAL PRIMARY KEY,
    event_type TEXT NOT NULL,
    lead_id TEXT,
    source TEXT NOT NULL,
    http_status INTEGER NOT NULL DEFAULT 200,
    detail TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS failed_jobs (
    id BIGSERIAL PRIMARY KEY,
    job_type TEXT NOT NULL,
    lead_id TEXT,
    payload_json JSONB NOT NULL,
    error_message TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_retry_epoch DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_epoch ON leads(created_epoch DESC);
CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
CREATE INDEX IF NOT EXISTS idx_failed_jobs_status_retry ON failed_jobs(status, next_retry_epoch);
CREATE INDEX IF NOT EXISTS idx_webhook_events_type_time ON webhook_events(event_type, created_at DESC);
