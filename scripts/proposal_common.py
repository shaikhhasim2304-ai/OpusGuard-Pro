"""Shared configuration, locking, HMAC signing, LLM fallback, and audit ledger helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterator

ROOT_DIR = Path(__file__).resolve().parent.parent
CLIENTS_DIR = ROOT_DIR / "clients"
DROPZONE_DIR = ROOT_DIR / "dropzone"
LEDGER_PATH = CLIENTS_DIR / "audit_ledger.jsonl"
LEDGER_LOCK_PATH = CLIENTS_DIR / "audit_ledger.lock"


def load_env_file(env_path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from .env without overriding already-set process env vars."""
    target = env_path or (ROOT_DIR / ".env")
    if not target.exists():
        return {}
    loaded: dict[str, str] = {}
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        loaded[key] = val
        if not os.environ.get(key, "").strip() and val:
            os.environ[key] = val
    return loaded


def get_hmac_secret() -> str:
    """Return configured HMAC secret, loading .env first if available."""
    load_env_file()
    return os.environ.get("AUTOONBOARD_HMAC_SECRET", "autoonboard-dev-hmac-secret-change-in-prod")


def canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic key-sorted compact JSON encoding matching JS canonicalStringify."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_hmac_hex(payload_bytes: bytes, secret: str | None = None) -> str:
    """Compute hex-encoded HMAC-SHA256 signature for raw request bytes."""
    sec = (secret if secret is not None else get_hmac_secret()).encode("utf-8")
    return hmac.new(sec, payload_bytes, hashlib.sha256).hexdigest()


def verify_hmac_signature(payload_bytes: bytes, header_sig: str | None, secret: str | None = None) -> bool:
    """Constant-time verification supporting optional 'sha256=' prefix."""
    if not header_sig:
        return False
    cleaned = header_sig.strip()
    if cleaned.lower().startswith("sha256="):
        cleaned = cleaned[7:]
    expected = compute_hmac_hex(payload_bytes, secret)
    return hmac.compare_digest(cleaned.lower(), expected.lower())


def slugify(text: str) -> str:
    """Normalize arbitrary company/client strings into filesystem-safe slugs."""
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "client").strip().lower()).strip("-")
    return s[:48] or "client"


def sha256_file(path: Path) -> str:
    """Return hex SHA-256 digest of a file on disk."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def ledger_lock(timeout_s: float = 5.0) -> Iterator[None]:
    """Cross-process atomic lockfile guard around JSONL audit ledger mutations."""
    CLIENTS_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    fd: int | None = None
    while time.monotonic() < deadline:
        try:
            fd = os.open(str(LEDGER_LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            break
        except FileExistsError:
            # Break stale locks older than 30s left by crashed runs
            try:
                if time.time() - LEDGER_LOCK_PATH.stat().st_mtime > 30:
                    LEDGER_LOCK_PATH.unlink(missing_ok=True)
            except OSError:
                pass
            time.sleep(0.05)
    if fd is None:
        raise TimeoutError(f"Timed out waiting for lock: {LEDGER_LOCK_PATH}")
    try:
        yield
    finally:
        try:
            os.close(fd)
        finally:
            LEDGER_LOCK_PATH.unlink(missing_ok=True)


def read_ledger_records() -> list[dict[str, Any]]:
    """Read all valid records from clients/audit_ledger.jsonl."""
    if not LEDGER_PATH.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in LEDGER_PATH.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        records.append(json.loads(raw))
    return records


def write_ledger_records(records: list[dict[str, Any]]) -> None:
    """Atomically rewrite audit_ledger.jsonl via temp file replace."""
    CLIENTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = LEDGER_PATH.with_suffix(".jsonl.tmp")
    content = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, LEDGER_PATH)


def build_idempotency_key(email: str, service_needed: str) -> str:
    """Deterministic key blocking duplicate onboarding per email + requested service."""
    norm = f"{email.strip().lower()}|{service_needed.strip().lower()}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _call_openai_compat(
    url: str,
    model: str,
    api_key: str,
    prompt: str,
    timeout_s: float,
    use_json_mode: bool = False,
) -> dict[str, Any] | None:
    """Query an OpenAI-compatible /chat/completions endpoint and parse JSON content."""
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.3,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an agency onboarding architect. Respond ONLY with strict JSON having keys: "
                    "priority (Hot|Warm|Standard), welcome_subject, welcome_body, scope_bullets (array of 3 strings), "
                    "estimated_timeline, estimated_quote_usd. "
                    "CRITICAL RULE: estimated_quote_usd MUST stay strictly inside the client's stated Budget."
                ),
            },
            {"role": "user", "content": prompt},
        ],
    }
    if use_json_mode:
        payload["response_format"] = {"type": "json_object"}
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "AutoOnboardPro/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        content = raw["choices"][0]["message"]["content"].strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.S).strip()
        return json.loads(content)
    except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError, ValueError):
        return None


def generate_ai_onboarding_plan(lead: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Probe private localhost LLM first, then free cloud APIs, then deterministic fallback."""
    load_env_file()
    company = str(lead.get("company", "Client")).strip()
    name = str(lead.get("client_name", "Team")).strip()
    service = str(lead.get("service_needed", "Workflow Automation")).strip()
    budget = str(lead.get("budget_range", "$300 - $800")).strip()
    prompt = (
        f"Lead Name: {name}\nCompany: {company}\nService Needed: {service}\nBudget: {budget}\n"
        "Create concise, practical agency onboarding proposal fields."
    )

    local_url = os.environ.get("LOCAL_LLM_URL", "http://127.0.0.1:11434/v1/chat/completions")
    local_model = os.environ.get("LOCAL_LLM_MODEL", "llama3.2")
    local_res = _call_openai_compat(local_url, local_model, "", prompt, timeout_s=1.2)
    if local_res and isinstance(local_res.get("scope_bullets"), list):
        return local_res, f"local-llm ({local_model})"

    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    if groq_key:
        groq_model = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"
        groq_res = _call_openai_compat(
            "https://api.groq.com/openai/v1/chat/completions",
            groq_model,
            groq_key,
            prompt,
            timeout_s=10.0,
            use_json_mode=True,
        )
        if groq_res and isinstance(groq_res.get("scope_bullets"), list):
            return groq_res, f"groq-cloud ({groq_model})"

    or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if or_key:
        or_res = _call_openai_compat(
            "https://openrouter.ai/api/v1/chat/completions",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            or_key,
            prompt,
            timeout_s=10.0,
        )
        if or_res and isinstance(or_res.get("scope_bullets"), list):
            return or_res, "openrouter-cloud"

    high_budget = any(tok in budget for tok in ("500", "1000", "1,000", "Enterprise", "Urgent"))
    priority = "Hot" if high_budget else "Warm"
    fallback = {
        "priority": priority,
        "welcome_subject": f"Welcome to {company} Onboarding | Custom Proposal & Next Steps",
        "welcome_body": (
            f"Hi {name},\n\nThank you for reaching out regarding '{service}' for {company}. "
            f"Your dedicated onboarding workspace and branded proposal PDF are attached.\n\n"
            f"We have logged your priority tier as {priority} and reserved kickoff slots this week."
        ),
        "scope_bullets": [
            f"Workflow Audit & Webhook Integration for {service} (Duplicate & HMAC Guarded)",
            "Self-Hosted n8n Automation Setup with Automated Error Alerting & Audit Ledger",
            "End-to-End Test Validation, Handover Walkthrough & 48h Follow-Up Watchdog",
        ],
        "estimated_timeline": "4 - 6 Working Days",
        "estimated_quote_usd": budget or "$350 - $600",
    }
    return fallback, "deterministic-offline-fallback"


DEMO_EMAIL_SUFFIXES = (".local", ".invalid", ".test", "@example.com", "@example.org", "@example.net")


def send_gmail_smtp(
    to_email: str,
    subject: str,
    body: str,
    attachment_path: Path | None = None,
) -> tuple[bool, str]:
    """Send an email via Gmail SMTP SSL using a 16-char App Password with demo-domain safety guards."""
    load_env_file()
    enabled = os.environ.get("SMTP_ENABLED", "1").strip().lower()
    if enabled in ("0", "false", "no", "off"):
        return False, "skipped-disabled"

    recipient = (to_email or "").strip().lower()
    if not recipient or "@" not in recipient:
        return False, "skipped-invalid-recipient"
    if any(recipient.endswith(suf) for suf in DEMO_EMAIL_SUFFIXES):
        return False, "skipped-demo-domain"

    sender = os.environ.get("GMAIL_SENDER", "").strip()
    app_pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not sender or not app_pw:
        return False, "skipped-unconfigured"

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)

    if attachment_path is not None and attachment_path.is_file():
        msg.add_attachment(
            attachment_path.read_bytes(),
            maintype="application",
            subtype="pdf",
            filename=attachment_path.name,
        )

    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ctx, timeout=15) as srv:
            srv.login(sender, app_pw)
            srv.send_message(msg)
        return True, "sent-via-gmail-smtp"
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        return False, f"smtp-error: {type(exc).__name__}"


def send_telegram_alert(text: str) -> tuple[bool, str]:
    """Optional free Telegram Bot notification for approvals, DLQ failures, and incidents."""
    load_env_file()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False, "skipped-unconfigured"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": chat_id, "text": str(text)[:3500]}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status == 200, "sent-telegram"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"telegram-error: {type(exc).__name__}"
