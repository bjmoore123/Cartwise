#!/bin/bash
# =============================================================================
#  deploy.sh — Cartwise v9 (Fully Serverless)
#  Idempotent: safe to re-run. Everything existing is skipped or updated.
#
#  Production (default):
#    RESEND_API_KEY="re_xxx" ADMIN_SECRET="yourpassword" bash deploy.sh
#
#  Staging:
#    ENV=staging RESEND_API_KEY="re_xxx" bash deploy.sh
#
#  With CloudFront + custom domain (Phase 3+):
#    ACM_CERT_ARN="arn:aws:acm:us-east-1:ACCOUNT:certificate/YOUR-CERT-ID" \
#    APP_DOMAIN="cartwise.shopping" \
#    RESEND_API_KEY="re_xxx" ADMIN_SECRET="yourpassword" bash deploy.sh
# =============================================================================

export MSYS_NO_PATHCONV=1
# v9.15.2: inline python prints ✓/…; on Windows, output redirected to a file defaults to
# cp1252 and crashed the upload check. Force UTF-8 for every python call in this script.
export PYTHONIOENCODING=utf-8
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_DIR_PY="$(cygpath -w "${SCRIPT_DIR}" 2>/dev/null || echo "${SCRIPT_DIR}")"
TMPDIR_PY="$(cygpath -w "$(mktemp -d)" 2>/dev/null || mktemp -d)"
win_path() { cygpath -w "$1" 2>/dev/null || echo "$1"; }

AWS_REGION="us-east-1"

# ── Environment: production (default) or staging ──────────────────────────────
ENV="${ENV:-}"
if [ "${ENV}" = "staging" ]; then
  APP_NAME="cartwise-staging"
  RESEND_FROM_NAME="[STAGING] Cartwise Alerts"
  RESEND_FROM_ADDR="alerts@cartwise.shopping"
  # Staging domains: staging.cartwise.shopping + api-staging.cartwise.shopping
  # Both are single-level subdomains covered by *.cartwise.shopping wildcard cert
  APP_DOMAIN="${APP_DOMAIN:-cartwise.shopping}"
  ACM_CERT_ARN="${ACM_CERT_ARN:-}"
  SITE_DOMAIN="staging.${APP_DOMAIN}"
  SITE_ALIASES="${SITE_DOMAIN}"   # no www alias for staging
  API_SUBDOMAIN="api-staging.${APP_DOMAIN}"
  # Distinct cookie names so a staging login never overwrites the production
  # session cookie (both environments share the cartwise.shopping parent domain).
  SESSION_COOKIE_NAME="session_stg"
  ADMIN_COOKIE_NAME="admin_session_stg"
  CF_LOG_BUCKET="${APP_NAME}-cf-logs"
  CF_LOG_PREFIX="cf/"
  CF_COMMENT="${APP_NAME}"
  echo ""
  echo "   ╔══════════════════════════════════════════╗"
  echo "   ║   🧪  STAGING ENVIRONMENT                ║"
  echo "   ║   Site: ${SITE_DOMAIN}          ║"
  echo "   ║   API:  ${API_SUBDOMAIN}     ║"
  echo "   ╚══════════════════════════════════════════╝"
  echo ""
else
  APP_NAME="cartwise"
  RESEND_FROM_NAME="Cartwise Alerts"
  RESEND_FROM_ADDR="alerts@cartwise.shopping"
  APP_DOMAIN="${APP_DOMAIN:-}"
  ACM_CERT_ARN="${ACM_CERT_ARN:-}"
  if [ -n "${APP_DOMAIN}" ]; then
    SITE_DOMAIN="${APP_DOMAIN}"
    SITE_ALIASES="${APP_DOMAIN},www.${APP_DOMAIN}"
    API_SUBDOMAIN="api.${APP_DOMAIN}"
  else
    SITE_DOMAIN=""
    SITE_ALIASES=""
    API_SUBDOMAIN=""
  fi
  CF_LOG_BUCKET="${APP_NAME}-cf-logs"
  CF_LOG_PREFIX="cf/"
  CF_COMMENT="${APP_NAME}"
  SESSION_COOKIE_NAME="session"
  ADMIN_COOKIE_NAME="admin_session"
fi
# Cookie Domain: the shared parent of the site and API hosts (empty = host-only cookie)
COOKIE_DOMAIN="${APP_DOMAIN}"
# API Lambda memory (MB). 1024 gives ~4x the CPU of the old 256 MB setting —
# faster cold starts and faster JSON handling of the ~600 KB /deals payloads.
API_MEMORY_MB="${API_MEMORY_MB:-1024}"

# v9.2: on re-deploys, reuse the secrets already configured on the live API Lambda
# when they aren't passed in. Previously a missing value was regenerated, which
# silently changed the admin password, invalidated every unsubscribe link already
# emailed, and disabled inbound list import (webhook secret reset).
_existing_env() {
  local v
  v=$(aws lambda get-function-configuration --function-name "${APP_NAME}-api" --region "${AWS_REGION}" \
        --query "Environment.Variables.$1" --output text 2>/dev/null || true)
  [ "${v}" = "None" ] && v=""
  echo "${v}"
}
# v9.15.2: find out whether the API Lambda exists BEFORE reusing its secrets. _existing_env
# hides errors, so an expired login or throttling used to look like "no secret yet": the
# deploy then generated new ones, breaking sent unsubscribe links and printing a new admin
# secret. Only a real "function not found" (first deploy) may generate secrets now.
_api_err=$(aws lambda get-function-configuration --function-name "${APP_NAME}-api" \
             --region "${AWS_REGION}" --query FunctionName --output text 2>&1 >/dev/null)
if [ $? -eq 0 ]; then
  API_EXISTS=1
elif echo "${_api_err}" | grep -q "ResourceNotFoundException"; then
  API_EXISTS=""
else
  echo "ERROR: could not read ${APP_NAME}-api from AWS (expired login, throttling or a"
  echo "       missing permission?). Stopping so live secrets are not replaced."
  echo "       ${_api_err}" | head -3
  exit 1
fi

[ -z "${ADMIN_SECRET}" ]          && ADMIN_SECRET="$(_existing_env ADMIN_SECRET)"
[ -z "${UNSUB_SECRET}" ]          && UNSUB_SECRET="$(_existing_env UNSUB_SECRET)"
[ -z "${RESEND_WEBHOOK_SECRET}" ] && RESEND_WEBHOOK_SECRET="$(_existing_env RESEND_WEBHOOK_SECRET)"

if [ -n "${API_EXISTS}" ]; then
  for _s in ADMIN_SECRET UNSUB_SECRET RESEND_WEBHOOK_SECRET; do
    if [ -z "${!_s}" ]; then
      echo "ERROR: ${APP_NAME}-api exists but ${_s} could not be read from it, and none was"
      echo "       passed in. Stopping so the live value is not replaced. Re-run, or pass ${_s}."
      exit 1
    fi
  done
  echo "   ✓ Secrets: reusing values from ${APP_NAME}-api where not provided"
fi

if [ -z "${RESEND_API_KEY}" ]; then
  RESEND_API_KEY=$(aws ssm get-parameter --name "/publix/resend-api-key" --with-decryption \
    --query Parameter.Value --output text --region "${AWS_REGION}" 2>/dev/null || true)
  [ "${RESEND_API_KEY}" = "None" ] && RESEND_API_KEY=""
fi
if [ -z "${RESEND_API_KEY}" ]; then
  echo "ERROR: RESEND_API_KEY is not set and not found in SSM /publix/resend-api-key."
  exit 1
fi

ADMIN_SECRET_GENERATED=""
if [ -z "${ADMIN_SECRET}" ]; then
  ADMIN_SECRET_GENERATED=1
  ADMIN_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))" 2>/dev/null || cat /dev/urandom | head -c 24 | base64 | tr -d '=+/')
  # v9.15.2: never print the secret; the summary at the end says how to read it.
  echo "   ℹ️  No ADMIN_SECRET set — generated a new one (stored on ${APP_NAME}-api)."
fi

# UNSUB_SECRET: salt for HMAC-based unsubscribe tokens. Auto-generated if not set.
# Rotating this value invalidates all existing unsubscribe links.
if [ -z "${UNSUB_SECRET}" ]; then
  UNSUB_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))" 2>/dev/null || cat /dev/urandom | head -c 32 | base64 | tr -d '=+/\n' | head -c 64)
  echo "   ℹ️  No UNSUB_SECRET set — generated automatically."
  echo "   To keep unsubscribe links stable across re-deploys, set UNSUB_SECRET=... before running deploy.sh"
fi

# INBOUND_EMAIL_ADDR: Resend inbound address for list-import emails.
# Change only this variable if the Resend address ever rotates.
INBOUND_EMAIL_ADDR="${INBOUND_EMAIL_ADDR:-cartwise@minaushii.resend.app}"

# RESEND_WEBHOOK_SECRET: Svix signing secret from Resend Webhooks dashboard.
# Must be set manually after registering the webhook. Lambda returns 400 until set.
if [ -z "${RESEND_WEBHOOK_SECRET}" ]; then
  echo "   ⚠️  RESEND_WEBHOOK_SECRET not set — inbound webhook will reject all requests."
  echo "   Obtain it from Resend dashboard after webhook registration, then re-deploy."
  RESEND_WEBHOOK_SECRET="not-yet-configured"
fi


AWS_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
S3_FRONTEND="${APP_NAME}-frontend-${AWS_ACCOUNT_ID}"
# Use CloudFront custom domain if configured; S3 website URL as pre-CloudFront fallback
if [ -n "${SITE_DOMAIN}" ]; then
  FRONTEND_URL="https://${SITE_DOMAIN}"
else
  FRONTEND_URL="http://${S3_FRONTEND}.s3-website-${AWS_REGION}.amazonaws.com"
fi

ok()     { echo "   ✓ $*"; }
skip()   { echo "   - $* (already exists)"; }
info()   { echo "   → $*"; }
exists() { "$@" > /dev/null 2>&1; }

# apply_env FUNCTION_NAME KEY VALUE KEY VALUE ...
# Writes Lambda env vars via a Python-generated JSON file so special chars
# ($, %, spaces) in values are never interpreted by the shell.
apply_env() {
  local fn="$1"; shift
  local env_file="${TMPDIR_PY}/env_${fn//[^a-zA-Z0-9]/_}.json"
  python3 -c "
import json, sys
args = sys.argv[1:]
it = iter(args)
variables = {k: v for k, v in zip(it, it)}
print(json.dumps({'Variables': variables}))
" "$@" > "${env_file}"
  local win_env_file
  win_env_file="$(cygpath -m "${env_file}" 2>/dev/null || echo "${env_file}")"
  MSYS_NO_PATHCONV=1 aws lambda update-function-configuration \
    --function-name "${fn}" \
    --environment "file://${win_env_file}" \
    --region "${AWS_REGION}" > /dev/null
}

echo ""
echo "╔══════════════════════════════════════════════════════╗"
echo "║   Cartwise v9 — Serverless Deployment               ║"
echo "║   Env: ${ENV:-production}   Account: ${AWS_ACCOUNT_ID}   Region: ${AWS_REGION} ║"
echo "╚══════════════════════════════════════════════════════╝"
echo ""

# ── STEP 1: DynamoDB tables ───────────────────────────────────────────────────
echo "▶  1/15  DynamoDB tables"

create_table() {
  local name="$1" pk="$2" pktype="${3:-S}"
  if ! exists aws dynamodb describe-table --table-name "${name}" --region "${AWS_REGION}"; then
    aws dynamodb create-table --table-name "${name}" \
      --attribute-definitions AttributeName="${pk}",AttributeType="${pktype}" \
      --key-schema AttributeName="${pk}",KeyType=HASH \
      --billing-mode PAY_PER_REQUEST --region "${AWS_REGION}" > /dev/null
    ok "DynamoDB table: ${name}"
  else
    skip "DynamoDB table: ${name}"
  fi
}

create_table "${APP_NAME}-users"          "email"
create_table "${APP_NAME}-sessions"       "token"
create_table "${APP_NAME}-admin-sessions" "token"
create_table "${APP_NAME}-deals"          "store_id"
create_table "${APP_NAME}-scrape-logs"    "job_id"
create_table "${APP_NAME}-auth-logs"      "log_id"
create_table "${APP_NAME}-app-logs"       "log_id"
create_table "${APP_NAME}-deal-corpus"    "corpus_id"
create_table "${APP_NAME}-feedback"       "feedback_id"   # v9.9: in-app feedback
create_table "${APP_NAME}-metrics"        "pk"            # v9.12: email events, weekly run totals, weekly snapshots

# deal-history uses a composite key (PK=store_id, SK=sk) so we can Query by store
# instead of scanning the entire table. If the table exists with only a hash key,
# it must be recreated — history data rebuilds over the next 3 weekly scraper runs.
HISTORY_TABLE="${APP_NAME}-deal-history"
if exists aws dynamodb describe-table --table-name "${HISTORY_TABLE}" --region "${AWS_REGION}"; then
  HISTORY_HAS_SK=$(aws dynamodb describe-table --table-name "${HISTORY_TABLE}" --region "${AWS_REGION}" \
    --query "Table.KeySchema[?KeyType=='RANGE'].AttributeName" --output text 2>/dev/null)
  if [ -n "${HISTORY_HAS_SK}" ] && [ "${HISTORY_HAS_SK}" != "None" ]; then
    skip "DynamoDB table: ${HISTORY_TABLE} (composite key)"
  else
    info "Migrating ${HISTORY_TABLE} to composite key (PK + SK)..."
    info "History data will rebuild over the next 3 weekly scraper runs."
    aws dynamodb delete-table --table-name "${HISTORY_TABLE}" --region "${AWS_REGION}" > /dev/null 2>&1
    aws dynamodb wait table-not-exists --table-name "${HISTORY_TABLE}" --region "${AWS_REGION}" 2>/dev/null
    aws dynamodb create-table --table-name "${HISTORY_TABLE}" \
      --attribute-definitions AttributeName=store_id,AttributeType=S AttributeName=sk,AttributeType=S \
      --key-schema AttributeName=store_id,KeyType=HASH AttributeName=sk,KeyType=RANGE \
      --billing-mode PAY_PER_REQUEST --region "${AWS_REGION}" > /dev/null
    ok "DynamoDB table: ${HISTORY_TABLE} (recreated with composite key)"
  fi
else
  aws dynamodb create-table --table-name "${HISTORY_TABLE}" \
    --attribute-definitions AttributeName=store_id,AttributeType=S AttributeName=sk,AttributeType=S \
    --key-schema AttributeName=store_id,KeyType=HASH AttributeName=sk,KeyType=RANGE \
    --billing-mode PAY_PER_REQUEST --region "${AWS_REGION}" > /dev/null
  ok "DynamoDB table: ${HISTORY_TABLE} (composite key)"
fi

# Enable TTL on deal-history (expires_at attribute)
# Wait for table to reach ACTIVE status before attempting TTL update
if exists aws dynamodb describe-table --table-name "${APP_NAME}-deal-history" --region "${AWS_REGION}"; then
  TTL_STATUS=$(aws dynamodb describe-time-to-live \
    --table-name "${APP_NAME}-deal-history" --region "${AWS_REGION}" \
    --query 'TimeToLiveDescription.TimeToLiveStatus' --output text 2>/dev/null)
  if [ "${TTL_STATUS}" != "ENABLED" ]; then
    info "Waiting for deal-history table to become ACTIVE..."
    aws dynamodb wait table-exists --table-name "${APP_NAME}-deal-history" --region "${AWS_REGION}"
    TABLE_STATUS=""
    for i in $(seq 1 20); do
      TABLE_STATUS=$(aws dynamodb describe-table \
        --table-name "${APP_NAME}-deal-history" --region "${AWS_REGION}" \
        --query 'Table.TableStatus' --output text 2>/dev/null)
      [ "${TABLE_STATUS}" = "ACTIVE" ] && break
      info "  Table status: ${TABLE_STATUS} — waiting 5s..."
      sleep 5
    done
    if [ "${TABLE_STATUS}" = "ACTIVE" ]; then
      aws dynamodb update-time-to-live \
        --table-name "${APP_NAME}-deal-history" \
        --time-to-live-specification "Enabled=true,AttributeName=expires_at" \
        --region "${AWS_REGION}" > /dev/null
      ok "TTL enabled on deal-history (expires_at)"
    else
      echo "   ⚠️  deal-history table did not reach ACTIVE in time — TTL not set. Re-run deploy.sh to retry."
    fi
  else
    skip "TTL on deal-history (already enabled)"
  fi
fi

# Enable TTL on remaining tables (sessions, deals, auth-logs, app-logs)
# All use expires_at attribute; idempotent — safe to re-run
enable_ttl() {
  local tbl="${APP_NAME}-$1"
  if exists aws dynamodb describe-table --table-name "${tbl}" --region "${AWS_REGION}"; then
    local status
    status=$(aws dynamodb describe-time-to-live \
      --table-name "${tbl}" --region "${AWS_REGION}" \
      --query 'TimeToLiveDescription.TimeToLiveStatus' --output text 2>/dev/null)
    if [ "${status}" != "ENABLED" ]; then
      aws dynamodb update-time-to-live \
        --table-name "${tbl}" \
        --time-to-live-specification "Enabled=true,AttributeName=expires_at" \
        --region "${AWS_REGION}" > /dev/null 2>&1 \
        && ok "TTL enabled on ${tbl} (expires_at)" \
        || echo "   ⚠️  TTL on ${tbl} not set (table may still be creating — re-run to retry)"
    else
      skip "TTL on ${tbl} (already enabled)"
    fi
  fi
}

enable_ttl "sessions"
enable_ttl "admin-sessions"
enable_ttl "deals"
enable_ttl "auth-logs"
enable_ttl "app-logs"
enable_ttl "scrape-logs"
enable_ttl "feedback"            # v9.9: kept 1 year
enable_ttl "metrics"             # v9.12: email events 120 days, run totals 400 days; snapshots have no expiry

# ── STEP 2: IAM role ──────────────────────────────────────────────────────────
echo "▶  2/15  IAM role"

LAMBDA_ROLE="${APP_NAME}-lambda-role"
if ! exists aws iam get-role --role-name "${LAMBDA_ROLE}"; then
  aws iam create-role --role-name "${LAMBDA_ROLE}" \
    --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}' > /dev/null
  aws iam attach-role-policy --role-name "${LAMBDA_ROLE}" \
    --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  ok "IAM role: ${LAMBDA_ROLE}"
  info "Waiting 10s for role to propagate..."
  sleep 10
fi

# Always refresh inline policy to ensure new table permissions are present
aws iam put-role-policy --role-name "${LAMBDA_ROLE}" \
  --policy-name "${APP_NAME}-lambda-policy" \
  --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[
    {\"Effect\":\"Allow\",\"Action\":[\"dynamodb:GetItem\",\"dynamodb:PutItem\",\"dynamodb:UpdateItem\",\"dynamodb:DeleteItem\",\"dynamodb:Scan\",\"dynamodb:Query\"],
     \"Resource\":[
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-users\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-sessions\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-admin-sessions\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-deals\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-scrape-logs\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-auth-logs\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-app-logs\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-deal-history\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-deal-corpus\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-feedback\",
       \"arn:aws:dynamodb:${AWS_REGION}:${AWS_ACCOUNT_ID}:table/${APP_NAME}-metrics\"
     ]},
    {\"Effect\":\"Allow\",\"Action\":[\"lambda:InvokeFunction\"],
     \"Resource\":\"arn:aws:lambda:${AWS_REGION}:${AWS_ACCOUNT_ID}:function:${APP_NAME}-scraper\"},
    {\"Effect\":\"Allow\",\"Action\":[\"logs:DescribeLogStreams\",\"logs:GetLogEvents\",\"logs:FilterLogEvents\"],
     \"Resource\":\"arn:aws:logs:${AWS_REGION}:${AWS_ACCOUNT_ID}:log-group:/aws/lambda/${APP_NAME}-scraper:*\"},
    {\"Effect\":\"Allow\",\"Action\":[\"acm:DescribeCertificate\"],
     \"Resource\":\"arn:aws:acm:us-east-1:${AWS_ACCOUNT_ID}:certificate/*\"},
    {\"Effect\":\"Allow\",\"Action\":[\"s3:GetObject\",\"s3:ListBucket\"],
     \"Resource\":[\"arn:aws:s3:::${CF_LOG_BUCKET}\",\"arn:aws:s3:::${CF_LOG_BUCKET}/*\"]}
  ]}" > /dev/null
skip "IAM role: ${LAMBDA_ROLE} (policy refreshed)"

LAMBDA_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${LAMBDA_ROLE}"

# ── STEP 3: API Lambda ────────────────────────────────────────────────────────
echo "▶  3/15  API Lambda"

LAMBDA_API="${APP_NAME}-api"
LAMBDA_API_ZIP="${TMPDIR_PY}/lambda_api.zip"

if [ ! -f "${SCRIPT_DIR}/lambda/handler.py" ]; then echo "ERROR: lambda/handler.py not found"; exit 1; fi

PIP_CMD=$(which pip3 2>/dev/null || which pip 2>/dev/null || echo "python3 -m pip")

API_BUILD_TMP="${TMPDIR_PY}/api_build"
rm -rf "${API_BUILD_TMP}"; mkdir -p "${API_BUILD_TMP}"
# Copy every lambda module (v9.9.1: was a fixed list; a new module missing from it
# crashed the API on startup, so every request returned 500)
for f in "${SCRIPT_DIR}"/lambda/*.py; do
  cp "${f}" "${API_BUILD_TMP}/"
done
# Include shared libraries (deal_parser + matcher)
mkdir -p "${API_BUILD_TMP}/shared"
cp "${SCRIPT_DIR}"/shared/*.py "${API_BUILD_TMP}/shared/"      # v9.11: every module, not a fixed list
info "Installing api dependencies (resend)..."
${PIP_CMD} install resend \
  --target "${API_BUILD_TMP}" --quiet \
  --platform manylinux2014_x86_64 \
  --python-version 3.12 \
  --only-binary=:all: 2>/dev/null || \
${PIP_CMD} install resend --target "${API_BUILD_TMP}" --quiet
python3 -c "
import zipfile, os
build_dir=r'${API_BUILD_TMP}'
dst=r'${LAMBDA_API_ZIP}'
with zipfile.ZipFile(dst,'w',zipfile.ZIP_DEFLATED) as z:
    for root,dirs,files in os.walk(build_dir):
        dirs[:]=[d for d in dirs if d not in ['__pycache__']]
        for f in files:
            if f.endswith('.pyc'): continue
            fp=os.path.join(root,f)
            z.write(fp,os.path.relpath(fp,build_dir))
print('API zip: '+dst)
" || { echo "ERROR: Failed to create API zip"; exit 1; }

# Resolve Resend API key — prefer SSM (survives redeploys without re-passing key on CLI)
# Falls back to shell env var if SSM param not yet set.
RESEND_KEY_VAL=$(aws ssm get-parameter --name "/publix/resend-api-key" \
  --with-decryption --query Parameter.Value --output text --region "${AWS_REGION}" 2>/dev/null || echo "${RESEND_API_KEY}")

# v9.7: optional full-access Resend key used only to READ received emails (inbound
# list import). Sending-only keys get 403 from /emails/receiving/{id}.
RESEND_RECEIVING_KEY_VAL=$(aws ssm get-parameter --name "/publix/resend-receiving-key" \
  --with-decryption --query Parameter.Value --output text --region "${AWS_REGION}" 2>/dev/null || true)
[ "${RESEND_RECEIVING_KEY_VAL}" = "None" ] && RESEND_RECEIVING_KEY_VAL=""
if [ -n "${RESEND_RECEIVING_KEY_VAL}" ]; then ok "Resend receiving key found (inbound import enabled)"
else info "No /publix/resend-receiving-key in SSM: inbound list import will log a 403 hint"; fi

# v9.9: where in-app feedback is emailed. Kept in SSM so the address is never in the repo or the page.
FEEDBACK_TO_VAL=$(aws ssm get-parameter --name "/publix/feedback-to" \
  --query Parameter.Value --output text --region "${AWS_REGION}" 2>/dev/null || true)
[ "${FEEDBACK_TO_VAL}" = "None" ] && FEEDBACK_TO_VAL=""
if [ -n "${FEEDBACK_TO_VAL}" ]; then ok "Feedback notifications go to the /publix/feedback-to address"
else info "No /publix/feedback-to in SSM: feedback is saved (Admin → Feedback) but not emailed"; fi

# env applied via apply_env (supports special chars in ADMIN_SECRET)

if ! exists aws lambda get-function --function-name "${LAMBDA_API}" --region "${AWS_REGION}"; then
  aws lambda create-function \
    --function-name "${LAMBDA_API}" \
    --runtime python3.12 \
    --role "${LAMBDA_ROLE_ARN}" \
    --handler handler.handler \
    --zip-file "fileb://$(win_path "${LAMBDA_API_ZIP}")" \
    --timeout 30 \
    --memory-size "${API_MEMORY_MB}" \
    --region "${AWS_REGION}" > /dev/null
  aws lambda wait function-active --function-name "${LAMBDA_API}" --region "${AWS_REGION}"
  apply_env "${LAMBDA_API}" \
    "USERS_TABLE" "${APP_NAME}-users" \
    "SESSIONS_TABLE" "${APP_NAME}-sessions" \
    "ADMIN_SESSIONS_TABLE" "${APP_NAME}-admin-sessions" \
    "DEALS_TABLE" "${APP_NAME}-deals" \
    "SCRAPE_LOGS_TABLE" "${APP_NAME}-scrape-logs" \
    "AUTH_LOGS_TABLE" "${APP_NAME}-auth-logs" \
    "APP_LOGS_TABLE" "${APP_NAME}-app-logs" \
    "HISTORY_TABLE" "${APP_NAME}-deal-history" \
    "CORPUS_TABLE" "${APP_NAME}-deal-corpus" \
    "ADMIN_SECRET" "${ADMIN_SECRET}" \
    "SCRAPER_FUNCTION" "${APP_NAME}-scraper" \
    "PDC_REGION" "${AWS_REGION}" \
    "RESEND_API_KEY" "${RESEND_KEY_VAL}" \
    "RESEND_FROM_NAME" "${RESEND_FROM_NAME}" \
    "RESEND_FROM_ADDR" "${RESEND_FROM_ADDR}" \
    "FRONTEND_URL" "${FRONTEND_URL}" \
    "API_URL" "${API_URL}" \
    "UNSUB_SECRET" "${UNSUB_SECRET}" \
    "INBOUND_EMAIL_ADDR" "${INBOUND_EMAIL_ADDR}" \
    "RESEND_WEBHOOK_SECRET" "${RESEND_WEBHOOK_SECRET}" \
    "RESEND_RECEIVING_KEY" "${RESEND_RECEIVING_KEY_VAL}" \
    "FEEDBACK_TABLE" "${APP_NAME}-feedback" \
    "METRICS_TABLE" "${APP_NAME}-metrics" \
    "FEEDBACK_TO" "${FEEDBACK_TO_VAL}" \
    "ACM_CERT_ARN" "${ACM_CERT_ARN}" \
    "CF_LOG_BUCKET" "${CF_LOG_BUCKET}" \
    "CF_LOG_PREFIX" "${CF_LOG_PREFIX}" \
    "SESSION_COOKIE_NAME" "${SESSION_COOKIE_NAME}" \
    "ADMIN_COOKIE_NAME" "${ADMIN_COOKIE_NAME}" \
    "COOKIE_DOMAIN" "${COOKIE_DOMAIN}"
  ok "Lambda created: ${LAMBDA_API}"
else
  aws lambda wait function-active --function-name "${LAMBDA_API}" --region "${AWS_REGION}" 2>/dev/null || true
  aws lambda update-function-code \
    --function-name "${LAMBDA_API}" \
    --zip-file "fileb://$(win_path "${LAMBDA_API_ZIP}")" \
    --region "${AWS_REGION}" > /dev/null
  aws lambda wait function-updated --function-name "${LAMBDA_API}" --region "${AWS_REGION}" 2>/dev/null || sleep 5
  aws lambda update-function-configuration \
    --function-name "${LAMBDA_API}" \
    --handler handler.handler \
    --memory-size "${API_MEMORY_MB}" \
    --region "${AWS_REGION}" > /dev/null
  aws lambda wait function-updated --function-name "${LAMBDA_API}" --region "${AWS_REGION}" 2>/dev/null || sleep 5
  apply_env "${LAMBDA_API}" \
    "USERS_TABLE" "${APP_NAME}-users" \
    "SESSIONS_TABLE" "${APP_NAME}-sessions" \
    "ADMIN_SESSIONS_TABLE" "${APP_NAME}-admin-sessions" \
    "DEALS_TABLE" "${APP_NAME}-deals" \
    "SCRAPE_LOGS_TABLE" "${APP_NAME}-scrape-logs" \
    "AUTH_LOGS_TABLE" "${APP_NAME}-auth-logs" \
    "APP_LOGS_TABLE" "${APP_NAME}-app-logs" \
    "HISTORY_TABLE" "${APP_NAME}-deal-history" \
    "CORPUS_TABLE" "${APP_NAME}-deal-corpus" \
    "ADMIN_SECRET" "${ADMIN_SECRET}" \
    "SCRAPER_FUNCTION" "${APP_NAME}-scraper" \
    "PDC_REGION" "${AWS_REGION}" \
    "RESEND_API_KEY" "${RESEND_KEY_VAL}" \
    "RESEND_FROM_NAME" "${RESEND_FROM_NAME}" \
    "RESEND_FROM_ADDR" "${RESEND_FROM_ADDR}" \
    "FRONTEND_URL" "${FRONTEND_URL}" \
    "API_URL" "${API_URL}" \
    "UNSUB_SECRET" "${UNSUB_SECRET}" \
    "INBOUND_EMAIL_ADDR" "${INBOUND_EMAIL_ADDR}" \
    "RESEND_WEBHOOK_SECRET" "${RESEND_WEBHOOK_SECRET}" \
    "RESEND_RECEIVING_KEY" "${RESEND_RECEIVING_KEY_VAL}" \
    "FEEDBACK_TABLE" "${APP_NAME}-feedback" \
    "METRICS_TABLE" "${APP_NAME}-metrics" \
    "FEEDBACK_TO" "${FEEDBACK_TO_VAL}" \
    "ACM_CERT_ARN" "${ACM_CERT_ARN}" \
    "CF_LOG_BUCKET" "${CF_LOG_BUCKET}" \
    "CF_LOG_PREFIX" "${CF_LOG_PREFIX}" \
    "SESSION_COOKIE_NAME" "${SESSION_COOKIE_NAME}" \
    "ADMIN_COOKIE_NAME" "${ADMIN_COOKIE_NAME}" \
    "COOKIE_DOMAIN" "${COOKIE_DOMAIN}"
  ok "Lambda updated: ${LAMBDA_API}"
fi

# v9.9.1: smoke test. A preflight request runs the handler's imports; if the API
# can't start, stop here instead of finishing a deploy that serves only 500s.
aws lambda wait function-updated --function-name "${LAMBDA_API}" --region "${AWS_REGION}" 2>/dev/null || sleep 5
SMOKE_OUT="${TMPDIR_PY}/api_smoke.json"
SMOKE_ERR=$(MSYS_NO_PATHCONV=1 aws lambda invoke --function-name "${LAMBDA_API}" --region "${AWS_REGION}" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"requestContext":{"http":{"method":"OPTIONS","path":"/user/prefs"}},"headers":{}}' \
  --query FunctionError --output text "$(win_path "${SMOKE_OUT}")" 2>&1)
if [ -n "${SMOKE_ERR}" ] && [ "${SMOKE_ERR}" != "None" ]; then
  echo "   ❌ API smoke test failed (${SMOKE_ERR}): the API Lambda cannot start."
  cat "${SMOKE_OUT}" 2>/dev/null | head -c 600; echo
  echo "   Fix the error above and re-run deploy.sh."
  exit 1
else
  ok "API smoke test passed (handler starts and answers)"
fi

# v9.14: preserve each account's history (copies the 90-day sign-in log and 30-day email log
# onto accounts and records what's missing). Runs every deploy; accounts already done are
# skipped, so after the first time it does nothing. Never fails the deploy.
HIST_OUT="${TMPDIR_PY}/history_migration.json"
if MSYS_NO_PATHCONV=1 aws lambda invoke --function-name "${LAMBDA_API}" --region "${AWS_REGION}" \
     --cli-binary-format raw-in-base64-out --payload '{"source":"history-migration"}' \
     "${HIST_OUT}" > /dev/null 2>&1; then
  ok "Account history preserved: $(cat "${HIST_OUT}" 2>/dev/null | head -c 300)"
else
  echo "   ⚠️  Account history step didn't run (the site is fine). Re-run deploy.sh later to retry."
fi

LAMBDA_API_ARN=$(aws lambda get-function --function-name "${LAMBDA_API}" --region "${AWS_REGION}" --query 'Configuration.FunctionArn' --output text)

# ── STEP 4: Scraper Lambda ────────────────────────────────────────────────────
echo "▶  4/15  Scraper Lambda"

LAMBDA_SCRAPER="${APP_NAME}-scraper"
LAMBDA_SCRAPER_ZIP="${TMPDIR_PY}/lambda_scraper.zip"

for f in main.py scraper.py; do
  [ ! -f "${SCRIPT_DIR}/scraper/${f}" ] && { echo "ERROR: Missing: ${SCRIPT_DIR}/scraper/${f}"; exit 1; }
done

SCRAPER_TMP="${TMPDIR_PY}/scraper_build"
rm -rf "${SCRAPER_TMP}"; mkdir -p "${SCRAPER_TMP}"
cp "${SCRIPT_DIR}/scraper/main.py"    "${SCRAPER_TMP}/"
cp "${SCRIPT_DIR}/scraper/scraper.py" "${SCRAPER_TMP}/"
# Include shared libraries (deal_parser + matcher)
mkdir -p "${SCRAPER_TMP}/shared"
cp "${SCRIPT_DIR}"/shared/*.py "${SCRAPER_TMP}/shared/"       # v9.11: every module, not a fixed list

info "Installing scraper dependencies..."
${PIP_CMD} install resend \
  --target "${SCRAPER_TMP}" --quiet \
  --platform manylinux2014_x86_64 \
  --python-version 3.12 \
  --only-binary=:all: 2>/dev/null || \
${PIP_CMD} install resend --target "${SCRAPER_TMP}" --quiet

python3 -c "
import zipfile, os
build_dir=r'${SCRAPER_TMP}'
dst=r'${LAMBDA_SCRAPER_ZIP}'
with zipfile.ZipFile(dst,'w',zipfile.ZIP_DEFLATED) as z:
    for root,dirs,files in os.walk(build_dir):
        dirs[:]=[d for d in dirs if d not in ['__pycache__']]
        for f in files:
            if f.endswith('.pyc'): continue
            fp=os.path.join(root,f)
            z.write(fp,os.path.relpath(fp,build_dir))
print('Scraper zip: '+dst)
" || { echo "ERROR: Failed to create scraper zip"; exit 1; }

RESEND_KEY_VAL=$(aws ssm get-parameter --name "/publix/resend-api-key" \
  --with-decryption --query Parameter.Value --output text --region "${AWS_REGION}" 2>/dev/null || echo "${RESEND_API_KEY}")

# env applied via apply_env (see below)

if ! exists aws lambda get-function --function-name "${LAMBDA_SCRAPER}" --region "${AWS_REGION}"; then
  aws lambda create-function \
    --function-name "${LAMBDA_SCRAPER}" \
    --runtime python3.12 \
    --role "${LAMBDA_ROLE_ARN}" \
    --handler main.handler \
    --zip-file "fileb://$(win_path "${LAMBDA_SCRAPER_ZIP}")" \
    --timeout 300 \
    --memory-size 512 \
    --region "${AWS_REGION}" > /dev/null
  aws lambda wait function-active --function-name "${LAMBDA_SCRAPER}" --region "${AWS_REGION}"
  apply_env "${LAMBDA_SCRAPER}" \
    "SCRAPER_FUNCTION" "${LAMBDA_SCRAPER}" \
    "FRONTEND_URL" "${FRONTEND_URL}" \
    "API_URL" "${API_URL}" \
    "UNSUB_SECRET" "${UNSUB_SECRET}" \
    "USERS_TABLE" "${APP_NAME}-users" \
    "DEALS_TABLE" "${APP_NAME}-deals" \
    "SCRAPE_LOGS_TABLE" "${APP_NAME}-scrape-logs" \
    "APP_LOGS_TABLE" "${APP_NAME}-app-logs" \
    "HISTORY_TABLE" "${APP_NAME}-deal-history" \
    "CORPUS_TABLE" "${APP_NAME}-deal-corpus" \
    "METRICS_TABLE" "${APP_NAME}-metrics" \
    "RESEND_API_KEY" "${RESEND_KEY_VAL}" \
    "RESEND_FROM_NAME" "${RESEND_FROM_NAME}" \
    "RESEND_FROM_ADDR" "${RESEND_FROM_ADDR}" \
    "PDC_REGION" "${AWS_REGION}"
  ok "Lambda created: ${LAMBDA_SCRAPER}"
else
  aws lambda wait function-active --function-name "${LAMBDA_SCRAPER}" --region "${AWS_REGION}" 2>/dev/null || true
  aws lambda update-function-code \
    --function-name "${LAMBDA_SCRAPER}" \
    --zip-file "fileb://$(win_path "${LAMBDA_SCRAPER_ZIP}")" \
    --region "${AWS_REGION}" > /dev/null
  aws lambda wait function-updated --function-name "${LAMBDA_SCRAPER}" --region "${AWS_REGION}" 2>/dev/null || sleep 5
  apply_env "${LAMBDA_SCRAPER}" \
    "SCRAPER_FUNCTION" "${LAMBDA_SCRAPER}" \
    "FRONTEND_URL" "${FRONTEND_URL}" \
    "API_URL" "${API_URL}" \
    "UNSUB_SECRET" "${UNSUB_SECRET}" \
    "USERS_TABLE" "${APP_NAME}-users" \
    "DEALS_TABLE" "${APP_NAME}-deals" \
    "SCRAPE_LOGS_TABLE" "${APP_NAME}-scrape-logs" \
    "APP_LOGS_TABLE" "${APP_NAME}-app-logs" \
    "HISTORY_TABLE" "${APP_NAME}-deal-history" \
    "CORPUS_TABLE" "${APP_NAME}-deal-corpus" \
    "METRICS_TABLE" "${APP_NAME}-metrics" \
    "RESEND_API_KEY" "${RESEND_KEY_VAL}" \
    "RESEND_FROM_NAME" "${RESEND_FROM_NAME}" \
    "RESEND_FROM_ADDR" "${RESEND_FROM_ADDR}" \
    "PDC_REGION" "${AWS_REGION}"
  ok "Lambda updated: ${LAMBDA_SCRAPER}"
fi

LAMBDA_SCRAPER_ARN=$(aws lambda get-function --function-name "${LAMBDA_SCRAPER}" --region "${AWS_REGION}" --query 'Configuration.FunctionArn' --output text)

# ── STEP 5: SSM secrets (optional, for reference) ─────────────────────────────
echo "▶  5/15  SSM secrets"
put_ssm() {
  local name="$1" val="$2" type="${3:-SecureString}"
  if ! exists aws ssm get-parameter --name "/publix/${name}" --region "${AWS_REGION}"; then
    aws ssm put-parameter --name "/publix/${name}" --value "${val}" --type "${type}" --region "${AWS_REGION}" > /dev/null
    ok "SSM /publix/${name}"
  else
    skip "SSM /publix/${name}"
  fi
}
# v9.15.2: /publix/* is shared with production, so staging never writes it (only reads).
if [ "${ENV}" = "staging" ]; then
  info "SSM /publix/*: shared with production, not written by staging deploys"
else
  put_ssm "resend-api-key"   "${RESEND_API_KEY}"
  put_ssm "resend-from-name" "${RESEND_FROM_NAME}" "String"
  put_ssm "resend-from-addr" "${RESEND_FROM_ADDR}" "String"
fi

# ── STEP 6: API Gateway ───────────────────────────────────────────────────────
echo "▶  6/15  API Gateway"

# Look up by custom domain mapping first (survives renames), then by name
if [ -n "${API_SUBDOMAIN}" ]; then
  API_ID=$(aws apigatewayv2 get-api-mappings --domain-name "${API_SUBDOMAIN}" --region "${AWS_REGION}"     --query "Items[0].ApiId" --output text 2>/dev/null || true)
  # Verify the mapped API actually belongs to this environment (prevents cross-env contamination)
  if [ -n "${API_ID}" ] && [ "${API_ID}" != "None" ]; then
    MAPPED_API_NAME=$(aws apigatewayv2 get-api --api-id "${API_ID}" --region "${AWS_REGION}" \
      --query "Name" --output text 2>/dev/null || true)
    if [ "${MAPPED_API_NAME}" != "${APP_NAME}-api-gw" ]; then
      info "Domain ${API_SUBDOMAIN} maps to ${MAPPED_API_NAME} (expected ${APP_NAME}-api-gw) — ignoring stale mapping"
      API_ID=""
    fi
  fi
fi
if [ -z "${API_ID}" ] || [ "${API_ID}" = "None" ]; then
  API_ID=$(aws apigatewayv2 get-apis --region "${AWS_REGION}"     --query "Items[?Name=='${APP_NAME}-api-gw'].ApiId" --output text 2>/dev/null | awk '{print $1}')
fi

# Safety (v9.2): this ENV-aware script came from staging and has never created
# production's API. Refuse to create a second production API Gateway if the
# exact-name lookup misses: that would split traffic and break api.${APP_DOMAIN}.
if { [ -z "${API_ID}" ] || [ "${API_ID}" = "None" ]; } && [ "${ENV}" != "staging" ] && [ "${ALLOW_NEW_API:-}" != "1" ]; then
  EXISTING_APIS=$(aws apigatewayv2 get-apis --region "${AWS_REGION}" --query "Items[].Name" --output text 2>/dev/null || true)
  if [ -n "${EXISTING_APIS}" ]; then
    echo "ERROR: no API Gateway named '${APP_NAME}-api-gw' found, but these exist: ${EXISTING_APIS}"
    echo "       Refusing to create a new production API. Rename/check, or re-run with ALLOW_NEW_API=1."
    exit 1
  fi
fi
if [ -z "${API_ID}" ] || [ "${API_ID}" = "None" ]; then
  API_ID=$(aws apigatewayv2 create-api \
    --name "${APP_NAME}-api-gw" \
    --protocol-type HTTP \
    --region "${AWS_REGION}" \
    --query 'ApiId' --output text)
  ok "API Gateway created: ${API_ID}"
fi

# Always set exact CORS origins
APIGW_CORS_FILE="${TMPDIR_PY}/apigw_cors.json"
python3 -c "
import json, sys
api_id = sys.argv[1]
aliases = sys.argv[2]
if aliases:
    origins = [f'https://{d.strip()}' for d in aliases.split(',') if d.strip()]
else:
    origins = ['http://localhost']
cfg = {
  'ApiId': api_id,
  'CorsConfiguration': {
    'AllowOrigins':     origins,
    'AllowMethods':     ['GET','POST','PUT','DELETE','OPTIONS'],
    'AllowHeaders':     ['Content-Type','Authorization','Cookie'],
    'AllowCredentials': True,
    'MaxAge':           86400,
  }
}
print(json.dumps(cfg))
" "${API_ID}" "${SITE_ALIASES}" > "${APIGW_CORS_FILE}"
MSYS_NO_PATHCONV=1 aws apigatewayv2 update-api \
  --cli-input-json "file://$(cygpath -m "${APIGW_CORS_FILE}" 2>/dev/null || echo "${APIGW_CORS_FILE}")" \
  --region "${AWS_REGION}" > /dev/null

API_URL="https://${API_ID}.execute-api.${AWS_REGION}.amazonaws.com"
# If custom domain is configured, use it for API_URL so app.js gets the right URL at upload time
if [ -n "${API_SUBDOMAIN}" ]; then
  API_URL="https://${API_SUBDOMAIN}"
fi

INTEG_ID=$(aws apigatewayv2 get-integrations \
  --api-id "${API_ID}" --region "${AWS_REGION}" \
  --query 'Items[0].IntegrationId' --output text 2>/dev/null)

if [ -z "${INTEG_ID}" ] || [ "${INTEG_ID}" = "None" ]; then
  INTEG_ID=$(aws apigatewayv2 create-integration \
    --api-id "${API_ID}" \
    --integration-type AWS_PROXY \
    --integration-uri "${LAMBDA_API_ARN}" \
    --payload-format-version 2.0 \
    --region "${AWS_REGION}" \
    --query 'IntegrationId' --output text)
  aws apigatewayv2 create-route \
    --api-id "${API_ID}" \
    --route-key "\$default" \
    --target "integrations/${INTEG_ID}" \
    --region "${AWS_REGION}" > /dev/null
  aws apigatewayv2 create-stage \
    --api-id "${API_ID}" \
    --stage-name "\$default" \
    --auto-deploy \
    --region "${AWS_REGION}" > /dev/null
  ok "API Gateway integration + route created"
else
  # Always update integration URI to point to current Lambda (handles Lambda renames)
  aws apigatewayv2 update-integration \
    --api-id "${API_ID}" \
    --integration-id "${INTEG_ID}" \
    --integration-uri "${LAMBDA_API_ARN}" \
    --region "${AWS_REGION}" > /dev/null
  ok "API Gateway integration (already exists)"
fi
# Always ensure Lambda invoke permission is correct for THIS API GW
# Remove first then re-add (add-permission won't update an existing statement)
aws lambda remove-permission \
  --function-name "${LAMBDA_API}" \
  --statement-id "apigateway-invoke" \
  --region "${AWS_REGION}" > /dev/null 2>&1 || true
aws lambda add-permission \
  --function-name "${LAMBDA_API}" \
  --statement-id "apigateway-invoke" \
  --action lambda:InvokeFunction \
  --principal apigateway.amazonaws.com \
  --source-arn "arn:aws:execute-api:${AWS_REGION}:${AWS_ACCOUNT_ID}:${API_ID}/*" \
  --region "${AWS_REGION}" > /dev/null 2>&1 || true
# Always update API GW name to match current app name
aws apigatewayv2 update-api \
  --api-id "${API_ID}" \
  --name "${APP_NAME}-api-gw" \
  --region "${AWS_REGION}" > /dev/null 2>&1 || true

# PDC-21: API Gateway throttling — prevents DDoS / cost abuse
aws apigatewayv2 update-stage \
  --api-id "${API_ID}" \
  --stage-name '$default' \
  --default-route-settings '{"ThrottlingBurstLimit":200,"ThrottlingRateLimit":100}' \
  --region "${AWS_REGION}" > /dev/null 2>&1 \
  && ok "API Gateway throttling set (100 rps, burst 200)" \
  || echo "   ⚠️  Could not set API Gateway throttling — set manually if needed"

# ── STEP 7: Frontend ──────────────────────────────────────────────────────────
echo "▶  7/15  Frontend (S3 static site)"

if ! exists aws s3api head-bucket --bucket "${S3_FRONTEND}"; then
  aws s3api create-bucket --bucket "${S3_FRONTEND}" --region "${AWS_REGION}" > /dev/null
  aws s3api put-public-access-block --bucket "${S3_FRONTEND}" \
    --public-access-block-configuration \
    "BlockPublicAcls=false,IgnorePublicAcls=false,BlockPublicPolicy=false,RestrictPublicBuckets=false"
  aws s3api put-bucket-website --bucket "${S3_FRONTEND}" \
    --website-configuration '{"IndexDocument":{"Suffix":"index.html"}}'
  aws s3api put-bucket-policy --bucket "${S3_FRONTEND}" \
    --policy "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":\"*\",\"Action\":\"s3:GetObject\",\"Resource\":\"arn:aws:s3:::${S3_FRONTEND}/*\"}]}"
  ok "S3 bucket (frontend): ${S3_FRONTEND}"
else
  skip "S3 bucket (frontend): ${S3_FRONTEND}"
fi

python3 -c "
import re, os
src = open(r'${SCRIPT_DIR_PY}/frontend/index.html', encoding='utf-8').read()
out = src.replace('https://YOUR_API_GATEWAY_URL', '${API_URL}').replace('window.CARTWISE_API_URL', 'window.CARTWISE_API_URL')
open('index_deploy_tmp.html', 'w', encoding='utf-8').write(out)
js = open(r'${SCRIPT_DIR_PY}/frontend/app.js', encoding='utf-8').read()
js_out = js.replace('https://YOUR_API_GATEWAY_URL', '${API_URL}')
open('app_deploy_tmp.js', 'w', encoding='utf-8').write(js_out)
"
MSYS_NO_PATHCONV=1 aws s3 cp index_deploy_tmp.html \
  "s3://${S3_FRONTEND}/index.html" \
  --content-type "text/html" --cache-control "no-cache, no-store, must-revalidate" --no-progress
MSYS_NO_PATHCONV=1 aws s3 cp app_deploy_tmp.js \
  "s3://${S3_FRONTEND}/app.js" \
  --content-type "application/javascript" --cache-control "no-cache, no-store, must-revalidate" --no-progress
# v9.4: icons and web manifest (linked from index.html; were never uploaded before)
# v9.11: email-logo.png is the header image in every email (emails can't use SVG)
# v9.17: import-guide.html and its screenshots (guide/) — the Publix list-import how-to
for asset in favicon.ico apple-touch-icon.png icon-192.png icon-512.png cartwise_logo.svg email-logo.png manifest.json              import-guide.html guide/publix-step1.png guide/publix-step2.png guide/publix-step3.png              guide/publix-step4.png guide/publix-step5.png; do
  [ -f "${SCRIPT_DIR}/frontend/${asset}" ] || continue
  cache="public, max-age=86400"
  case "${asset}" in
    *.html) ctype="text/html"; cache="no-cache" ;;
    *.ico)  ctype="image/x-icon" ;;
    *.png)  ctype="image/png" ;;
    *.svg)  ctype="image/svg+xml" ;;
    *.json) ctype="application/manifest+json" ;;
  esac
  # v9.7: Windows aws.exe can't read Git Bash "/c/..." paths; convert like the zip uploads do
  MSYS_NO_PATHCONV=1 aws s3 cp "$(win_path "${SCRIPT_DIR}/frontend/${asset}")" "s3://${S3_FRONTEND}/${asset}" \
    --content-type "${ctype}" --cache-control "${cache}" --no-progress
done


# Verify uploads succeeded by comparing local MD5 to S3 ETag
# S3 ETag for non-multipart uploads equals the MD5 of the uploaded bytes
python3 -c "
import hashlib, subprocess, sys
files = [('index_deploy_tmp.html','index.html'), ('app_deploy_tmp.js','app.js')]
ok = True
for local, key in files:
    local_md5 = hashlib.md5(open(local,'rb').read()).hexdigest()
    result = subprocess.run(
        ['aws','s3api','head-object','--bucket','${S3_FRONTEND}','--key',key,'--query','ETag','--output','text'],
        capture_output=True, text=True
    )
    remote_etag = result.stdout.strip().strip('\"')
    if local_md5 == remote_etag:
        print(f'  ✓ {key} upload verified ({local_md5[:8]}…)')
    else:
        print(f'  ✗ WARNING: {key} ETag mismatch — local {local_md5[:8]}… != remote {remote_etag[:8]}…', file=sys.stderr)
        ok = False
if not ok:
    print('  Re-run deploy.sh if frontend changes are not visible after a hard refresh.', file=sys.stderr)
"
rm -f index_deploy_tmp.html app_deploy_tmp.js
# Use CloudFront URL if domain is configured, otherwise S3 website URL as fallback
if [ -n "${SITE_DOMAIN}" ]; then
  FRONTEND_URL="https://${SITE_DOMAIN}"
  ok "Frontend deployed: ${FRONTEND_URL} (via CloudFront)"
else
  FRONTEND_URL="http://${S3_FRONTEND}.s3-website-${AWS_REGION}.amazonaws.com"
  ok "Frontend deployed: ${FRONTEND_URL}"
fi

# ── STEP 8: EventBridge ───────────────────────────────────────────────────────
echo "▶  8/15  EventBridge weekly trigger"

RULE_NAME="${APP_NAME}-weekly"
RULE_ARN=$(aws events put-rule \
  --name "${RULE_NAME}" \
  --schedule-expression "cron(0 12 * * ? *)" \
  --state ENABLED \
  --description "Cartwise — daily deal check; each store emails once per ad, the morning it starts" \
  --region "${AWS_REGION}" \
  --query 'RuleArn' --output text)
ok "EventBridge rule: ${RULE_NAME} (daily 12:00 UTC; alerts when each store's ad starts)"

aws lambda add-permission \
  --function-name "${LAMBDA_SCRAPER}" \
  --statement-id "eventbridge-invoke" \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn "${RULE_ARN}" \
  --region "${AWS_REGION}" > /dev/null 2>&1 || true

aws events put-targets \
  --rule "${RULE_NAME}" \
  --targets "Id=scraper,Arn=${LAMBDA_SCRAPER_ARN}" \
  --region "${AWS_REGION}" > /dev/null
ok "EventBridge → scraper target set"

# ── STEP 8b: Monthly cleanup rule ───────────────────────────────────────────────
CLEANUP_RULE="${APP_NAME}-monthly-cleanup"
CLEANUP_ARN=$(aws events put-rule \
  --name "${CLEANUP_RULE}" \
  --schedule-expression "cron(0 13 1 * ? *)" \
  --state ENABLED \
  --description "Cartwise — monthly inactive-account cleanup" \
  --region "${AWS_REGION}" \
  --query 'RuleArn' --output text)
ok "EventBridge rule: ${CLEANUP_RULE}"

aws lambda add-permission \
  --function-name "${LAMBDA_SCRAPER}" \
  --statement-id "eventbridge-cleanup-invoke" \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn "${CLEANUP_ARN}" \
  --region "${AWS_REGION}" > /dev/null 2>&1 || true

aws events put-targets \
  --rule "${CLEANUP_RULE}" \
  --targets "Id=cleanup,Arn=${LAMBDA_SCRAPER_ARN},Input=\"{\\\"source\\\":\\\"monthly-cleanup\\\"}\"" \
  --region "${AWS_REGION}" > /dev/null
ok "EventBridge → cleanup target set (1st of month, 13:00 UTC)"

# ── STEP 8c: Daily verification reminders (v9.11) ─────────────────────────────
# Unverified accounts get up to 4 reminders, 7 days apart from their own sign-up date.
REMIND_RULE="${APP_NAME}-verify-reminders"
REMIND_ARN=$(aws events put-rule \
  --name "${REMIND_RULE}" \
  --schedule-expression "cron(0 15 * * ? *)" \
  --state ENABLED \
  --description "Cartwise — daily verification reminders (4 max, weekly)" \
  --region "${AWS_REGION}" \
  --query 'RuleArn' --output text)
ok "EventBridge rule: ${REMIND_RULE}"

aws lambda add-permission \
  --function-name "${LAMBDA_SCRAPER}" \
  --statement-id "eventbridge-verify-reminders-invoke" \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn "${REMIND_ARN}" \
  --region "${AWS_REGION}" > /dev/null 2>&1 || true

aws events put-targets \
  --rule "${REMIND_RULE}" \
  --targets "Id=verify-reminders,Arn=${LAMBDA_SCRAPER_ARN},Input=\"{\\\"source\\\":\\\"verify-reminders\\\"}\"" \
  --region "${AWS_REGION}" > /dev/null
ok "EventBridge → verification reminders target set (daily, 15:00 UTC)"

# ── STEP 8d: Weekly admin report (v9.12) ──────────────────────────────────────
# Thursday 14:00 UTC = 9 AM Eastern in winter, 10 AM in summer: the morning after the
# Wednesday deal emails. Targets the API Lambda (it can read every table) with a marker
# event; lambda/handler.py only accepts it on a direct invoke. Staging gets the rule too,
# but DISABLED, so staging doesn't email a report every week (use Admin → Reports → Send now).
REPORT_RULE="${APP_NAME}-admin-report"
REPORT_STATE="ENABLED"; [ "${ENV}" = "staging" ] && REPORT_STATE="DISABLED"
REPORT_ARN=$(aws events put-rule \
  --name "${REPORT_RULE}" \
  --schedule-expression "cron(0 14 ? * THU *)" \
  --state "${REPORT_STATE}" \
  --description "Cartwise — weekly admin report email (Thursday morning ET)" \
  --region "${AWS_REGION}" \
  --query 'RuleArn' --output text)
ok "EventBridge rule: ${REPORT_RULE} (${REPORT_STATE})"

aws lambda add-permission \
  --function-name "${LAMBDA_API}" \
  --statement-id "eventbridge-admin-report-invoke" \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn "${REPORT_ARN}" \
  --region "${AWS_REGION}" > /dev/null 2>&1 || true

aws events put-targets \
  --rule "${REPORT_RULE}" \
  --targets "Id=admin-report,Arn=${LAMBDA_API_ARN},Input=\"{\\\"source\\\":\\\"admin-weekly-report\\\"}\"" \
  --region "${AWS_REGION}" > /dev/null
ok "EventBridge → weekly admin report target set (Thursday 14:00 UTC)"

# ── Final env update: re-apply both Lambda configs now that API_URL and FRONTEND_URL are known ──
# On first deploy these were empty; this pass fills them in correctly.
# env applied via apply_env (supports special chars in ADMIN_SECRET)
# env applied via apply_env (see below)
apply_env "${LAMBDA_API}" \
    "USERS_TABLE" "${APP_NAME}-users" \
    "SESSIONS_TABLE" "${APP_NAME}-sessions" \
    "ADMIN_SESSIONS_TABLE" "${APP_NAME}-admin-sessions" \
    "DEALS_TABLE" "${APP_NAME}-deals" \
    "SCRAPE_LOGS_TABLE" "${APP_NAME}-scrape-logs" \
    "AUTH_LOGS_TABLE" "${APP_NAME}-auth-logs" \
    "APP_LOGS_TABLE" "${APP_NAME}-app-logs" \
    "HISTORY_TABLE" "${APP_NAME}-deal-history" \
    "CORPUS_TABLE" "${APP_NAME}-deal-corpus" \
    "ADMIN_SECRET" "${ADMIN_SECRET}" \
    "SCRAPER_FUNCTION" "${APP_NAME}-scraper" \
    "PDC_REGION" "${AWS_REGION}" \
    "RESEND_API_KEY" "${RESEND_KEY_VAL}" \
    "RESEND_FROM_NAME" "${RESEND_FROM_NAME}" \
    "RESEND_FROM_ADDR" "${RESEND_FROM_ADDR}" \
    "FRONTEND_URL" "${FRONTEND_URL}" \
    "API_URL" "${API_URL}" \
    "UNSUB_SECRET" "${UNSUB_SECRET}" \
    "INBOUND_EMAIL_ADDR" "${INBOUND_EMAIL_ADDR}" \
    "RESEND_WEBHOOK_SECRET" "${RESEND_WEBHOOK_SECRET}" \
    "RESEND_RECEIVING_KEY" "${RESEND_RECEIVING_KEY_VAL}" \
    "FEEDBACK_TABLE" "${APP_NAME}-feedback" \
    "METRICS_TABLE" "${APP_NAME}-metrics" \
    "FEEDBACK_TO" "${FEEDBACK_TO_VAL}" \
    "ACM_CERT_ARN" "${ACM_CERT_ARN}" \
    "CF_LOG_BUCKET" "${CF_LOG_BUCKET}" \
    "CF_LOG_PREFIX" "${CF_LOG_PREFIX}" \
    "SESSION_COOKIE_NAME" "${SESSION_COOKIE_NAME}" \
    "ADMIN_COOKIE_NAME" "${ADMIN_COOKIE_NAME}" \
    "COOKIE_DOMAIN" "${COOKIE_DOMAIN}"
aws lambda wait function-updated --function-name "${LAMBDA_API}" --region "${AWS_REGION}" 2>/dev/null || sleep 5
apply_env "${LAMBDA_SCRAPER}" \
    "SCRAPER_FUNCTION" "${LAMBDA_SCRAPER}" \
    "FRONTEND_URL" "${FRONTEND_URL}" \
    "API_URL" "${API_URL}" \
    "UNSUB_SECRET" "${UNSUB_SECRET}" \
    "USERS_TABLE" "${APP_NAME}-users" \
    "DEALS_TABLE" "${APP_NAME}-deals" \
    "SCRAPE_LOGS_TABLE" "${APP_NAME}-scrape-logs" \
    "APP_LOGS_TABLE" "${APP_NAME}-app-logs" \
    "HISTORY_TABLE" "${APP_NAME}-deal-history" \
    "CORPUS_TABLE" "${APP_NAME}-deal-corpus" \
    "METRICS_TABLE" "${APP_NAME}-metrics" \
    "RESEND_API_KEY" "${RESEND_KEY_VAL}" \
    "RESEND_FROM_NAME" "${RESEND_FROM_NAME}" \
    "RESEND_FROM_ADDR" "${RESEND_FROM_ADDR}" \
    "PDC_REGION" "${AWS_REGION}"
ok "Lambda env vars updated with final URLs (FRONTEND_URL, API_URL, UNSUB_SECRET)"

# ── STEP 9–15: CloudFront + Custom Domain (Phase 3+) ─────────────────────────
# These steps are skipped if ACM_CERT_ARN or APP_DOMAIN are not set.
# Complete Phases 1 & 2 of the domain/SSL plan first, then re-run deploy.sh
# with ACM_CERT_ARN and APP_DOMAIN set as environment variables.

CF_DIST_ID=""   # will be populated in step 12 if CF exists or is created

if [ -z "${ACM_CERT_ARN}" ] || [ -z "${SITE_DOMAIN}" ]; then
  echo "▶  9-15/15  CloudFront + domain — SKIPPED"
  info "Set ACM_CERT_ARN and APP_DOMAIN to activate CloudFront deployment."
  info "See domain/SSL planning doc Phases 1-2 for prerequisites."
else

  # ── STEP 9: S3 log bucket ──────────────────────────────────────────────────
  echo "▶  9/15  S3 CloudFront log bucket"

  if ! aws s3api head-bucket --bucket "${CF_LOG_BUCKET}" > /dev/null 2>&1; then
    aws s3api create-bucket \
      --bucket "${CF_LOG_BUCKET}" \
      --region "${AWS_REGION}" > /dev/null
    # Grant CloudFront log delivery write access
    # BucketOwnerPreferred is required before ACLs can be granted on new buckets
    aws s3api put-bucket-ownership-controls \
      --bucket "${CF_LOG_BUCKET}" \
      --ownership-controls '{"Rules":[{"ObjectOwnership":"BucketOwnerPreferred"}]}' > /dev/null
    aws s3api put-bucket-acl \
      --bucket "${CF_LOG_BUCKET}" \
      --acl log-delivery-write > /dev/null 2>&1 || true
    # Block all public access on the log bucket
    aws s3api put-public-access-block \
      --bucket "${CF_LOG_BUCKET}" \
      --public-access-block-configuration \
        "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" > /dev/null
    # Expire logs after 90 days to control storage cost
    aws s3api put-bucket-lifecycle-configuration \
      --bucket "${CF_LOG_BUCKET}" \
      --lifecycle-configuration '{
        "Rules": [{
          "ID": "expire-cf-logs",
          "Status": "Enabled",
          "Filter": {"Prefix": ""},
          "Expiration": {"Days": 90}
        }]
      }' > /dev/null
    ok "S3 log bucket: ${CF_LOG_BUCKET}"
  else
    skip "S3 log bucket: ${CF_LOG_BUCKET}"
  fi

  # ── STEP 10: CloudFront Origin Access Control ──────────────────────────────
  echo "▶  10/15  CloudFront Origin Access Control (OAC)"

  OAC_NAME="${APP_NAME}-oac"
  OAC_ID=$(aws cloudfront list-origin-access-controls \
    --query "OriginAccessControlList.Items[?Name=='${OAC_NAME}'].Id" \
    --output text 2>/dev/null)

  if [ -z "${OAC_ID}" ] || [ "${OAC_ID}" = "None" ]; then
    OAC_ID=$(aws cloudfront create-origin-access-control \
      --origin-access-control-config "{
        \"Name\": \"${OAC_NAME}\",
        \"Description\": \"${APP_NAME} S3 OAC\",
        \"SigningProtocol\": \"sigv4\",
        \"SigningBehavior\": \"always\",
        \"OriginAccessControlOriginType\": \"s3\"
      }" \
      --query 'OriginAccessControl.Id' --output text)
    ok "CloudFront OAC: ${OAC_ID}"
  else
    skip "CloudFront OAC: ${OAC_ID}"
  fi

  # ── STEP 11: Response headers policy (security headers) ───────────────────
  echo "▶  11/15  CloudFront response headers policy"

  HEADERS_POLICY_NAME="${APP_NAME}-security-headers"
  HEADERS_POLICY_ID=$(aws cloudfront list-response-headers-policies \
    --type custom \
    --query "ResponseHeadersPolicyList.Items[?ResponseHeadersPolicy.ResponseHeadersPolicyConfig.Name=='${HEADERS_POLICY_NAME}'].ResponseHeadersPolicy.Id" \
    --output text 2>/dev/null)

  if [ -z "${HEADERS_POLICY_ID}" ] || [ "${HEADERS_POLICY_ID}" = "None" ]; then
    HEADERS_POLICY_ID=$(aws cloudfront create-response-headers-policy \
      --response-headers-policy-config "{
        \"Name\": \"${HEADERS_POLICY_NAME}\",
        \"Comment\": \"Security headers for ${APP_DOMAIN}\",
        \"SecurityHeadersConfig\": {
          \"StrictTransportSecurity\": {
            \"Override\": true,
            \"AccessControlMaxAgeSec\": 31536000,
            \"IncludeSubdomains\": true,
            \"Preload\": true
          },
          \"ContentTypeOptions\": {\"Override\": true},
          \"FrameOptions\": {\"FrameOption\": \"DENY\", \"Override\": true},
          \"XSSProtection\": {\"Protection\": true, \"ModeBlock\": true, \"Override\": true},
          \"ReferrerPolicy\": {
            \"ReferrerPolicy\": \"strict-origin-when-cross-origin\",
            \"Override\": true
          }
        }
      }" \
      --query 'ResponseHeadersPolicy.Id' --output text)
    ok "Response headers policy: ${HEADERS_POLICY_ID}"
  else
    skip "Response headers policy: ${HEADERS_POLICY_ID}"
  fi

  # v9.15.2: STAGING TEST — also send the CSP as a real HTTP header. The <meta> copy in
  # index.html can't enforce frame-ancestors (browsers ignore it there). The value is read
  # from that <meta> tag so the two never drift. Production is untouched until promoted.
  if [ "${ENV}" = "staging" ]; then
    HP_ID="${HEADERS_POLICY_ID}" INDEX_HTML="${SCRIPT_DIR_PY}/frontend/index.html" \
    AWS_REGION="${AWS_REGION}" python3 - <<'PY' || echo "   ⚠️  CSP header not updated (see error above); deploy continues"
import json, os, re, subprocess, sys
html = open(os.environ["INDEX_HTML"], encoding="utf-8").read()
m = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', html)
if not m:
    sys.exit("   ✗ CSP <meta> tag not found in index.html")
csp = m.group(1).strip().rstrip(";")
# frame-ancestors only works as a header, so it lives here, not in the <meta> tag
if "frame-ancestors" not in csp:
    csp += "; frame-ancestors 'none'"
csp += ";"
def aws(*a):
    r = subprocess.run(["aws", "cloudfront", *a, "--output", "json"], capture_output=True, text=True)
    if r.returncode:
        sys.exit("   ✗ aws cloudfront " + a[0] + ": " + r.stderr.strip()[:300])
    return json.loads(r.stdout or "{}")
got = aws("get-response-headers-policy-config", "--id", os.environ["HP_ID"])
cfg, etag = got["ResponseHeadersPolicyConfig"], got["ETag"]
want = {"ContentSecurityPolicy": csp, "Override": True}
sec = cfg.setdefault("SecurityHeadersConfig", {})
if sec.get("ContentSecurityPolicy") == want:
    print("   - CSP response header already current (staging)")
else:
    sec["ContentSecurityPolicy"] = want
    aws("update-response-headers-policy", "--id", os.environ["HP_ID"], "--if-match", etag,
        "--response-headers-policy-config", json.dumps(cfg))
    print("   ✓ CSP response header set from index.html <meta> (staging test)")
PY
  fi

  # ── STEP 12: CloudFront distribution ──────────────────────────────────────
  echo "▶  12/15  CloudFront distribution"

  # Look up by CNAME (resilient to app renames) then fall back to Comment
  CF_DIST_ID=$(aws cloudfront list-distributions     --query "DistributionList.Items[?Aliases.Items[?@=='${SITE_DOMAIN}']].Id"     --output text 2>/dev/null)
  if [ -z "${CF_DIST_ID}" ] || [ "${CF_DIST_ID}" = "None" ]; then
    CF_DIST_ID=$(aws cloudfront list-distributions       --query "DistributionList.Items[?Comment=='${CF_COMMENT}'].Id"       --output text 2>/dev/null)
  fi
  if [ -z "${CF_DIST_ID}" ] || [ "${CF_DIST_ID}" = "None" ]; then
    CF_DIST_ID=$(aws cloudfront create-distribution \
      --distribution-config "{
        \"CallerReference\": \"${APP_NAME}-$(date +%s)\",
        \"Comment\": \"${CF_COMMENT}\",
        \"Enabled\": true,
        \"HttpVersion\": \"http2and3\",
        \"IsIPV6Enabled\": true,
        \"DefaultRootObject\": \"index.html\",
        $(python3 -c "
import sys
aliases = [a.strip() for a in sys.argv[1].split(',') if a.strip()]
items = ', '.join(f'\"{a}\"' for a in aliases)
print(f'\"Aliases\": {{\"Quantity\": {len(aliases)}, \"Items\": [{items}]}}')
" "${SITE_ALIASES}"),
        \"Origins\": {
          \"Quantity\": 1,
          \"Items\": [{
            \"Id\": \"s3-origin\",
            \"DomainName\": \"${S3_FRONTEND}.s3.${AWS_REGION}.amazonaws.com\",
            \"S3OriginConfig\": {\"OriginAccessIdentity\": \"\"},
            \"OriginAccessControlId\": \"${OAC_ID}\"
          }]
        },
        \"DefaultCacheBehavior\": {
          \"TargetOriginId\": \"s3-origin\",
          \"ViewerProtocolPolicy\": \"redirect-to-https\",
          \"CachePolicyId\": \"658327ea-f89d-4fab-a63d-7e88639e58f6\",
          \"OriginRequestPolicyId\": \"88a5eaf4-2fd4-4709-b370-b4c650ea3fcf\",
          \"ResponseHeadersPolicyId\": \"${HEADERS_POLICY_ID}\",
          \"Compress\": true,
          \"AllowedMethods\": {
            \"Quantity\": 2,
            \"Items\": [\"GET\", \"HEAD\"],
            \"CachedMethods\": {\"Quantity\": 2, \"Items\": [\"GET\", \"HEAD\"]}
          }
        },
        \"CustomErrorResponses\": {
          \"Quantity\": 1,
          \"Items\": [{
            \"ErrorCode\": 403,
            \"ResponsePagePath\": \"/index.html\",
            \"ResponseCode\": \"200\",
            \"ErrorCachingMinTTL\": 10
          }]
        },
        \"Logging\": {
          \"Enabled\": true,
          \"Bucket\": \"${CF_LOG_BUCKET}.s3.amazonaws.com\",
          \"Prefix\": \"${CF_LOG_PREFIX}\",
          \"IncludeCookies\": false
        },
        \"ViewerCertificate\": {
          \"ACMCertificateArn\": \"${ACM_CERT_ARN}\",
          \"SSLSupportMethod\": \"sni-only\",
          \"MinimumProtocolVersion\": \"TLSv1.2_2021\"
        },
        \"Restrictions\": {
          \"GeoRestriction\": {
            \"RestrictionType\": \"whitelist\",
            \"Quantity\": 1,
            \"Items\": [\"US\"]
          }
        }
      }" \
      --query 'Distribution.Id' --output text)
    ok "CloudFront distribution created: ${CF_DIST_ID}"
    info "Distribution takes ~15 minutes to deploy globally."

    # Update S3 bucket policy to OAC-only now that we have the distribution ID
    aws s3api put-bucket-policy --bucket "${S3_FRONTEND}" \
      --policy "{
        \"Version\": \"2012-10-17\",
        \"Statement\": [{
          \"Sid\": \"AllowCloudFrontOAC\",
          \"Effect\": \"Allow\",
          \"Principal\": {\"Service\": \"cloudfront.amazonaws.com\"},
          \"Action\": \"s3:GetObject\",
          \"Resource\": \"arn:aws:s3:::${S3_FRONTEND}/*\",
          \"Condition\": {
            \"StringEquals\": {
              \"AWS:SourceArn\": \"arn:aws:cloudfront::${AWS_ACCOUNT_ID}:distribution/${CF_DIST_ID}\"
            }
          }
        }]
      }" > /dev/null
    ok "S3 bucket policy updated (OAC-only, dist: ${CF_DIST_ID})"

    # Block direct public access — CloudFront is the only entry point
    aws s3api put-public-access-block --bucket "${S3_FRONTEND}" \
      --public-access-block-configuration \
        "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" > /dev/null
    ok "S3 public access blocked (CloudFront-only)"
  else
    # Distribution exists — verify origin and logging bucket match current config.
    # This handles bucket renames (e.g. publix-deal-checker → cartwise).
    CURRENT_ORIGIN=$(aws cloudfront get-distribution \
      --id "${CF_DIST_ID}" \
      --query "Distribution.DistributionConfig.Origins.Items[0].DomainName" \
      --output text 2>/dev/null)
    EXPECTED_ORIGIN="${S3_FRONTEND}.s3.${AWS_REGION}.amazonaws.com"

    if [ "${CURRENT_ORIGIN}" != "${EXPECTED_ORIGIN}" ]; then
      info "CloudFront origin mismatch (${CURRENT_ORIGIN} → ${EXPECTED_ORIGIN}), updating..."
      CF_ETAG=$(aws cloudfront get-distribution-config \
        --id "${CF_DIST_ID}" --query "ETag" --output text)
      CF_TMP="$(cygpath -m "${SCRIPT_DIR}" 2>/dev/null || echo "${SCRIPT_DIR}")/cf_update_tmp.json"
      python3 -c "
import json, subprocess
result = subprocess.run(
    ['aws','cloudfront','get-distribution-config','--id','${CF_DIST_ID}','--output','json'],
    capture_output=True, text=True)
d = json.loads(result.stdout)
cfg = d['DistributionConfig']
cfg['Origins']['Items'][0]['DomainName'] = '${EXPECTED_ORIGIN}'
if cfg.get('Logging',{}).get('Bucket'):
    cfg['Logging']['Bucket'] = '${CF_LOG_BUCKET}.s3.amazonaws.com'
with open('${CF_TMP}', 'w') as f:
    json.dump(cfg, f)
print('Config written to ${CF_TMP}')
"
      MSYS_NO_PATHCONV=1 aws cloudfront update-distribution \
        --id "${CF_DIST_ID}" \
        --if-match "${CF_ETAG}" \
        --distribution-config "file://${CF_TMP}" \
        --query "Distribution.Status" --output text > /dev/null && \
        ok "CloudFront origin updated → ${EXPECTED_ORIGIN}" || \
        warn "CloudFront origin update failed — run manually if needed"
      rm -f "${CF_TMP}"

      # Apply OAC bucket policy to new bucket
      aws s3api put-bucket-policy --bucket "${S3_FRONTEND}" \
        --policy "{
          \"Version\": \"2012-10-17\",
          \"Statement\": [{
            \"Sid\": \"AllowCloudFrontOAC\",
            \"Effect\": \"Allow\",
            \"Principal\": {\"Service\": \"cloudfront.amazonaws.com\"},
            \"Action\": \"s3:GetObject\",
            \"Resource\": \"arn:aws:s3:::${S3_FRONTEND}/*\",
            \"Condition\": {
              \"StringEquals\": {
                \"AWS:SourceArn\": \"arn:aws:cloudfront::${AWS_ACCOUNT_ID}:distribution/${CF_DIST_ID}\"
              }
            }
          }]
        }" > /dev/null && ok "S3 bucket policy updated for new origin"
      aws s3api put-public-access-block --bucket "${S3_FRONTEND}" \
        --public-access-block-configuration \
        "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" > /dev/null
    else
      skip "CloudFront distribution: ${CF_DIST_ID}"
    fi
  fi

  # Fetch the CloudFront domain name for Route 53 (needed whether new or existing)
  CF_DOMAIN=$(aws cloudfront get-distribution \
    --id "${CF_DIST_ID}" \
    --query 'Distribution.DomainName' --output text 2>/dev/null)
  info "CloudFront domain: ${CF_DOMAIN}"

  # ── STEP 13: Route 53 DNS records ─────────────────────────────────────────
  echo "▶  13/15  Route 53 DNS records"

  # Z2FDTNDATAQYW2 is the fixed hosted zone ID for ALL CloudFront distributions
  CF_HOSTED_ZONE="Z2FDTNDATAQYW2"

  HOSTED_ZONE_ID=$(aws route53 list-hosted-zones-by-name \
    --dns-name "${APP_DOMAIN}" \
    --query 'HostedZones[0].Id' \
    --output text 2>/dev/null | sed 's|/hostedzone/||')

  if [ -z "${HOSTED_ZONE_ID}" ] || [ "${HOSTED_ZONE_ID}" = "None" ]; then
    echo "   ⚠️  No Route 53 hosted zone found for ${APP_DOMAIN} — DNS records skipped."
    echo "   Complete Phase 1 of the domain/SSL plan (register domain via Route 53) first."
  else
    info "Hosted zone: ${HOSTED_ZONE_ID}"

    # Upsert A alias records for all site aliases → CloudFront
    R53_CHANGES=$(python3 -c "
import json, sys
aliases = [a.strip() for a in sys.argv[1].split(',') if a.strip()]
cf_domain = sys.argv[2]
cf_hz = sys.argv[3]
changes = []
for alias in aliases:
    changes.append({
        'Action': 'UPSERT',
        'ResourceRecordSet': {
            'Name': alias,
            'Type': 'A',
            'AliasTarget': {
                'HostedZoneId': cf_hz,
                'DNSName': cf_domain,
                'EvaluateTargetHealth': False
            }
        }
    })
print(json.dumps({'Changes': changes}))
" "${SITE_ALIASES}" "${CF_DOMAIN}" "${CF_HOSTED_ZONE}")

    aws route53 change-resource-record-sets \
      --hosted-zone-id "${HOSTED_ZONE_ID}" \
      --change-batch "${R53_CHANGES}" > /dev/null
    for alias in $(echo "${SITE_ALIASES}" | tr ',' ' '); do
      ok "Route 53: ${alias} → ${CF_DOMAIN}"
    done

    # ── API CloudFront distribution (api.cartwise.shopping → API Gateway) ─────
    # Route API traffic through CloudFront so the Lambda receives
    # CloudFront-Viewer-Country / CloudFront-Viewer-City headers for geo-IP
    # logging. Also enforces US-only geo restriction on the API.
    #
    # Architecture:
    #   Browser → api.cartwise.shopping (Route 53 alias → CF distribution)
    #           → API GW execute-api URL (CustomOrigin, HTTPS, AllViewer policy)
    #           → Lambda
    #
    # The API GW custom domain (api.cartwise.shopping → API GW regional) is
    # kept as the CloudFront origin so the Host header resolves correctly and
    # the stage mapping is preserved. Route 53 is repointed from the API GW
    # regional domain to the new CF distribution.

    # ── 13a: API Gateway custom domain (origin for CF, if not already created) ─
    API_CUSTOM_DOMAIN_EXISTS=$(aws apigatewayv2 get-domain-name \
      --domain-name "${API_SUBDOMAIN}" \
      --query 'DomainName' --output text 2>/dev/null)

    if [ -z "${API_CUSTOM_DOMAIN_EXISTS}" ] || [ "${API_CUSTOM_DOMAIN_EXISTS}" = "None" ]; then
      aws apigatewayv2 create-domain-name \
        --domain-name "${API_SUBDOMAIN}" \
        --domain-name-configurations \
          "CertificateArn=${ACM_CERT_ARN},EndpointType=REGIONAL" > /dev/null
      ok "API Gateway custom domain: ${API_SUBDOMAIN}"
    else
      skip "API Gateway custom domain: ${API_SUBDOMAIN}"
    fi

    # Map the API Gateway stage to the custom domain.
    # Replace the mapping only when it points at a DIFFERENT API (stale/cross-env);
    # deleting and recreating a correct mapping causes a brief API outage on every deploy.
    EXISTING_MAPPING=$(aws apigatewayv2 get-api-mappings \
      --domain-name "${API_SUBDOMAIN}" --region "${AWS_REGION}" \
      --query "Items[0].[ApiMappingId,ApiId]" --output text 2>/dev/null || true)
    EXISTING_MAPPING_ID=$(echo "${EXISTING_MAPPING}" | awk '{print $1}')
    EXISTING_MAPPED_API=$(echo "${EXISTING_MAPPING}" | awk '{print $2}')
    if [ -n "${EXISTING_MAPPING_ID}" ] && [ "${EXISTING_MAPPING_ID}" != "None" ] && [ "${EXISTING_MAPPED_API}" != "${API_ID}" ]; then
      aws apigatewayv2 delete-api-mapping \
        --domain-name "${API_SUBDOMAIN}" \
        --api-mapping-id "${EXISTING_MAPPING_ID}" \
        --region "${AWS_REGION}" > /dev/null 2>&1 || true
      EXISTING_MAPPED_API=""
    fi
    if [ "${EXISTING_MAPPED_API}" != "${API_ID}" ]; then
      aws apigatewayv2 create-api-mapping \
        --domain-name "${API_SUBDOMAIN}" \
        --api-id "${API_ID}" \
        --stage '$default' \
        --region "${AWS_REGION}" > /dev/null 2>&1 || true
    fi

    # The raw API GW execute-api URL is the CloudFront origin (not the custom domain).
    # CloudFront connects to it over HTTPS using the Host header for routing.
    API_GW_ORIGIN="${API_ID}.execute-api.${AWS_REGION}.amazonaws.com"

    # ── 13b-i: Custom origin request policy (AllViewer + CF geo headers) ────
    # The managed AllViewer policy (b689b0a8) forwards all viewer-sent headers
    # but NOT CloudFront-injected headers like CloudFront-Viewer-Country/City.
    # We need a custom policy that adds those two headers so Lambda receives
    # them and can write geo-IP data to auth logs.
    GEO_ORP_NAME="${APP_NAME}-allviewer-geo"
    GEO_ORP_ID=$(aws cloudfront list-origin-request-policies \
      --type custom \
      --query "OriginRequestPolicyList.Items[?OriginRequestPolicy.OriginRequestPolicyConfig.Name=='${GEO_ORP_NAME}'].OriginRequestPolicy.Id" \
      --output text 2>/dev/null)

    GEO_ORP_CONFIG="{
      \"Name\": \"${GEO_ORP_NAME}\",
      \"Comment\": \"AllViewer plus CloudFront geo headers for ${APP_NAME}\",
      \"HeadersConfig\": {
        \"HeaderBehavior\": \"allViewerAndWhitelistCloudFront\",
        \"Headers\": {
          \"Quantity\": 3,
          \"Items\": [
            \"CloudFront-Viewer-Country\",
            \"CloudFront-Viewer-Country-Region\",
            \"CloudFront-Viewer-City\"
          ]
        }
      },
      \"CookiesConfig\": {\"CookieBehavior\": \"all\"},
      \"QueryStringsConfig\": {\"QueryStringBehavior\": \"all\"}
    }"

    if [ -z "${GEO_ORP_ID}" ] || [ "${GEO_ORP_ID}" = "None" ]; then
      GEO_ORP_ID=$(aws cloudfront create-origin-request-policy \
        --origin-request-policy-config "${GEO_ORP_CONFIG}" \
        --query 'OriginRequestPolicy.Id' --output text)
      ok "Origin request policy (geo headers): ${GEO_ORP_ID}"
    else
      # Update existing policy to ensure Country-Region header is included
      GEO_ORP_ETAG=$(aws cloudfront get-origin-request-policy \
        --id "${GEO_ORP_ID}" --query 'ETag' --output text 2>/dev/null)
      aws cloudfront update-origin-request-policy \
        --id "${GEO_ORP_ID}" --if-match "${GEO_ORP_ETAG}" \
        --origin-request-policy-config "${GEO_ORP_CONFIG}" > /dev/null 2>&1 \
        && ok "Origin request policy updated (added Country-Region): ${GEO_ORP_ID}" \
        || skip "Origin request policy (geo headers): ${GEO_ORP_ID}"
    fi

    # ── 13b: API CloudFront distribution ──────────────────────────────────────
    API_CF_DIST_ID=$(aws cloudfront list-distributions \
      --query "DistributionList.Items[?Aliases.Items[?@=='${API_SUBDOMAIN}']].Id" \
      --output text 2>/dev/null)

    if [ -z "${API_CF_DIST_ID}" ] || [ "${API_CF_DIST_ID}" = "None" ]; then
      API_CF_DIST_ID=$(aws cloudfront create-distribution \
        --distribution-config "{
          \"CallerReference\": \"${APP_NAME}-api-$(date +%s)\",
          \"Comment\": \"${CF_COMMENT}-api\",
          \"Enabled\": true,
          \"HttpVersion\": \"http2and3\",
          \"IsIPV6Enabled\": true,
          \"Aliases\": {
            \"Quantity\": 1,
            \"Items\": [\"${API_SUBDOMAIN}\"]
          },
          \"Origins\": {
            \"Quantity\": 1,
            \"Items\": [{
              \"Id\": \"api-origin\",
              \"DomainName\": \"${API_GW_ORIGIN}\",
              \"CustomOriginConfig\": {
                \"HTTPSPort\": 443,
                \"HTTPPort\": 80,
                \"OriginProtocolPolicy\": \"https-only\",
                \"OriginSslProtocols\": {
                  \"Quantity\": 1,
                  \"Items\": [\"TLSv1.2\"]
                }
              }
            }]
          },
          \"DefaultCacheBehavior\": {
            \"TargetOriginId\": \"api-origin\",
            \"ViewerProtocolPolicy\": \"https-only\",
            \"CachePolicyId\": \"4135ea2d-6df8-44a3-9df3-4b5a84be39ad\",
            \"OriginRequestPolicyId\": \"${GEO_ORP_ID}\",
            \"ResponseHeadersPolicyId\": \"${HEADERS_POLICY_ID}\",
            \"Compress\": true,
            \"AllowedMethods\": {
              \"Quantity\": 7,
              \"Items\": [\"GET\",\"HEAD\",\"OPTIONS\",\"PUT\",\"POST\",\"PATCH\",\"DELETE\"],
              \"CachedMethods\": {\"Quantity\": 2, \"Items\": [\"GET\",\"HEAD\"]}
            }
          },
          \"ViewerCertificate\": {
            \"ACMCertificateArn\": \"${ACM_CERT_ARN}\",
            \"SSLSupportMethod\": \"sni-only\",
            \"MinimumProtocolVersion\": \"TLSv1.2_2021\"
          },
          \"Restrictions\": {
            \"GeoRestriction\": {
              \"RestrictionType\": \"whitelist\",
              \"Quantity\": 1,
              \"Items\": [\"US\"]
            }
          }
        }" \
        --query 'Distribution.Id' --output text)
      ok "API CloudFront distribution created: ${API_CF_DIST_ID}"
      info "API distribution takes ~15 minutes to deploy globally."
    else
      skip "API CloudFront distribution: ${API_CF_DIST_ID}"
    fi

    # Fetch the CF domain name for Route 53
    API_CF_DOMAIN=$(aws cloudfront get-distribution \
      --id "${API_CF_DIST_ID}" \
      --query 'Distribution.DomainName' --output text 2>/dev/null)

    # ── 13c: Route 53 — point api. alias at CF distribution (not API GW directly) ─
    if [ -n "${API_CF_DOMAIN}" ] && [ "${API_CF_DOMAIN}" != "None" ]; then
      aws route53 change-resource-record-sets \
        --hosted-zone-id "${HOSTED_ZONE_ID}" \
        --change-batch "{
          \"Changes\": [{
            \"Action\": \"UPSERT\",
            \"ResourceRecordSet\": {
              \"Name\": \"${API_SUBDOMAIN}\",
              \"Type\": \"A\",
              \"AliasTarget\": {
                \"HostedZoneId\": \"Z2FDTNDATAQYW2\",
                \"DNSName\": \"${API_CF_DOMAIN}\",
                \"EvaluateTargetHealth\": false
              }
            }
          }]
        }" > /dev/null
      ok "Route 53: ${API_SUBDOMAIN} → ${API_CF_DOMAIN} (via CloudFront)"
    fi

    # Update FRONTEND_URL and API_URL to use the custom domain
    FRONTEND_URL="https://${SITE_DOMAIN}"
    API_URL="https://${API_SUBDOMAIN}"
    info "URLs updated: FRONTEND_URL=${FRONTEND_URL}  API_URL=${API_URL}"
  fi

  # ── STEP 14: CloudFront cache invalidation ─────────────────────────────────
  echo "▶  14/15  CloudFront cache invalidation"

  if [ -n "${CF_DIST_ID}" ] && [ "${CF_DIST_ID}" != "None" ]; then
    INVAL_ID=$(aws cloudfront create-invalidation \
      --distribution-id "${CF_DIST_ID}" \
      --paths '/*' \
      --query 'Invalidation.Id' --output text 2>/dev/null)
    ok "Frontend cache invalidation queued: ${INVAL_ID}"
  else
    skip "Frontend cache invalidation (no distribution ID)"
  fi

  # Invalidate the API distribution too (picks up any Lambda/config changes)
  if [ -n "${API_CF_DIST_ID}" ] && [ "${API_CF_DIST_ID}" != "None" ]; then
    API_INVAL_ID=$(aws cloudfront create-invalidation \
      --distribution-id "${API_CF_DIST_ID}" \
      --paths '/*' \
      --query 'Invalidation.Id' --output text 2>/dev/null)
    ok "API cache invalidation queued: ${API_INVAL_ID}"
  fi

  # ── STEP 15: Update S3 website config ─────────────────────────────────────
  # Once CloudFront is in front, the S3 website endpoint is no longer needed.
  # Static website hosting can stay enabled (harmless) but direct HTTP access
  # is blocked by the public access block applied in Step 12.
  echo "▶  15/15  CloudFront domain active"
  ok "App served at: https://${SITE_DOMAIN}"   # v9.15.2: was APP_DOMAIN (wrong on staging)
  ok "API served at: https://${API_SUBDOMAIN}"

fi  # end CloudFront block

# ── Summary ───────────────────────────────────────────────────────────────────
echo ""
echo "╔═══════════════════════════════════════════════════════════════════╗"
echo "║  ✅  Deployment complete!  (v9)                                   ║"
echo "╠═══════════════════════════════════════════════════════════════════╣"
echo "║  Frontend:  ${FRONTEND_URL}"
echo "║  API:       ${API_URL}"
if [ -n "${CF_DIST_ID}" ] && [ "${CF_DIST_ID}" != "None" ]; then
echo "║  CF Frontend: ${CF_DIST_ID}"
fi
if [ -n "${API_CF_DIST_ID}" ] && [ "${API_CF_DIST_ID}" != "None" ]; then
echo "║  CF API:      ${API_CF_DIST_ID}"
fi
echo "╠═══════════════════════════════════════════════════════════════════╣"
# v9.7: only show the admin secret when this run generated it (it used to be printed
# on every deploy, which is how it ended up in terminal logs and chat).
if [ -n "${ADMIN_SECRET_GENERATED}" ]; then
  # v9.15.2: not printed (terminal logs and chat transcripts keep it). Read it from the Lambda.
  echo "║  NEW admin secret generated. Read it with:                        ║"
  echo "║    aws lambda get-function-configuration --function-name ${APP_NAME}-api \\"
  echo "║      --region ${AWS_REGION} --query Environment.Variables.ADMIN_SECRET --output text"
else
  echo "║  Admin secret: unchanged (reused from the live API Lambda)        ║"
fi
echo "╠═══════════════════════════════════════════════════════════════════╣"
echo "║  Test scraper now:                                                ║"
echo "║    aws lambda invoke --function-name ${LAMBDA_SCRAPER} \\"
echo "║      --region ${AWS_REGION} out.json && cat out.json"
echo "║  Tail logs:                                                       ║"
echo "║    aws logs tail /aws/lambda/${LAMBDA_SCRAPER} --follow"
echo "╚═══════════════════════════════════════════════════════════════════╝"
echo ""

# ── Smoke tests (v9.16): both environments, after every deploy ────────────────
# tools/smoke_api.py (API and edge) then tools/smoke_browser.py (headless Chromium; skipped with a
# note if Playwright isn't installed). A failed check makes deploy.sh exit 1; the deploy itself is
# already live. SKIP_SMOKE=1 skips them (e.g. Publix is down). They need the env's smoke account:
#   python tools/smoke_api.py --env <staging|prod> --setup
SMOKE_ENV="prod"; [ "${ENV}" = "staging" ] && SMOKE_ENV="staging"
SMOKE_RC=0
if [ "${SKIP_SMOKE:-}" = "1" ]; then
  echo "Smoke tests skipped (SKIP_SMOKE=1)."
elif [ -z "${SITE_DOMAIN}" ]; then
  echo "Smoke tests skipped: no custom domain (APP_DOMAIN unset)."
else
  cd "${SCRIPT_DIR}"
  echo "▶  Smoke test (API, ${SMOKE_ENV})"
  python tools/smoke_api.py --env "${SMOKE_ENV}" || SMOKE_RC=1
  echo ""
  echo "▶  Smoke test (browser, ${SMOKE_ENV})"
  if python -c "import playwright" 2>/dev/null; then
    python tools/smoke_browser.py --env "${SMOKE_ENV}" || SMOKE_RC=1
  else
    echo "Skipped: Playwright not installed (python -m pip install playwright &&"
    echo "         python -m playwright install chromium)"
  fi
  echo ""
  if [ "${SMOKE_RC}" -ne 0 ]; then
    echo "✗ Smoke tests FAILED on ${SMOKE_ENV} (the deploy is live). See the FAIL lines above."
  else
    echo "✓ Smoke tests passed on ${SMOKE_ENV}."
  fi
fi
exit "${SMOKE_RC}"
