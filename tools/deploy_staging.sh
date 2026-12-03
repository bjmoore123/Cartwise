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

# v9.16: deploy.sh runs the smoke tests itself (both environments); SKIP_SMOKE=1 skips them.
