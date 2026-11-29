#!/usr/bin/env bash
# Staging-only deploy. Refuses to run unless the staging branch is checked out.
set -euo pipefail
cd "$(dirname "$0")/.."

branch="$(git rev-parse --abbrev-ref HEAD)"
if [ "$branch" != "staging" ]; then
  echo "Refusing: this folder is on '$branch', not staging." >&2
  exit 1
fi

unset ADMIN_SECRET UNSUB_SECRET RESEND_WEBHOOK_SECRET RESEND_API_KEY
ENV=staging \
APP_DOMAIN=cartwise.shopping \
ACM_CERT_ARN="${ACM_CERT_ARN:-arn:aws:acm:us-east-1:797858172583:certificate/1f8bbbef-2607-4e8d-8ffd-1f4bfb3d047a}" \
bash deploy.sh "$@"

# v9.15.2: automated smoke test (API layer). Fails this script if any check fails.
# SKIP_SMOKE=1 skips it, e.g. when Publix or the scraper is known to be down.
if [ "${SKIP_SMOKE:-}" = "1" ]; then
  echo "Smoke test skipped (SKIP_SMOKE=1)."
else
  echo ""
  echo "▶  Smoke test (API)"
  python tools/smoke_staging.py
  # v9.15.2: layer 2, real browser. Skipped with a note if Playwright isn't installed.
  echo ""
  echo "▶  Smoke test (browser)"
  if python -c "import playwright" 2>/dev/null; then
    python tools/smoke_browser.py
  else
    echo "Skipped: Playwright not installed (python -m pip install playwright &&"
    echo "         python -m playwright install chromium)"
  fi
fi