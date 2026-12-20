#!/usr/bin/env bash
set -euo pipefail

export PATH="/usr/local/bin:/usr/bin:/bin"

ROOT_DIR="/mnt/c/Users/Admin/.gemini/antigravity/scratch/opsguard-n8n-sql"
ENV_FILE="$ROOT_DIR/.env"
[[ ! -f "$ENV_FILE" ]] && ENV_FILE="$ROOT_DIR/.env.example"

if [[ -f "$ENV_FILE" ]]; then
  while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
    line="${raw_line%$'\r'}"
    [[ -z "$line" || "$line" == \#* || "$line" != *=* ]] && continue
    key="${line%%=*}"
    val="${line#*=}"
    key="$(echo "$key" | xargs)"
    val="$(echo "$val" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")"
    export "$key=$val"
  done < "$ENV_FILE"
fi

export N8N_USER_FOLDER="${N8N_USER_FOLDER:-/home/hashim/.n8n}"
export NODES_EXCLUDE="[]"
export NODE_FUNCTION_ALLOW_BUILTIN="*"
export NODE_FUNCTION_ALLOW_EXTERNAL="*"
export N8N_BLOCK_ENV_ACCESS_IN_NODE="false"
export N8N_LISTEN_ADDRESS="0.0.0.0"
export N8N_PORT="${N8N_PORT:-5678}"
export N8N_HOST="${N8N_HOST:-localhost}"
export WEBHOOK_URL="${WEBHOOK_URL:-http://localhost:${N8N_PORT}/}"
export N8N_SECURE_COOKIE="false"
export N8N_DIAGNOSTICS_ENABLED="false"
export N8N_PERSONALIZATION_ENABLED="false"
export GENERIC_TIMEZONE="${GENERIC_TIMEZONE:-Asia/Kolkata}"
export TZ="${GENERIC_TIMEZONE}"

mkdir -p "$N8N_USER_FOLDER" "$ROOT_DIR/data" "$ROOT_DIR/dropzone/processed" "$ROOT_DIR/clients"
python3 "$ROOT_DIR/scripts/db.py" 2>/dev/null || true

if [[ "${SKIP_IMPORT:-0}" != "1" ]]; then
  echo "[1/3] Importing 5 OpsGuard workflows into n8n..."
  n8n import:workflow --separate --input="$ROOT_DIR/workflows"

  echo "[2/3] Publishing OpsGuard workflows..."
  for wf_id in OpsGuardMain0001 OpsGuardWatch001 OpsGuardDrop0001 OpsGuardImap0001 OpsGuardDlq00001; do
    n8n publish:workflow --id="$wf_id"
  done
fi

if [[ "${IMPORT_ONLY:-0}" == "1" ]]; then
  echo "[done] Workflows imported and published."
  exit 0
fi

echo "[3/3] Starting n8n on http://localhost:${N8N_PORT} ..."
exec n8n start
