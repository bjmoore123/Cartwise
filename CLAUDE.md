# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

CartWise: a serverless AWS grocery-savings app. It pulls Publix weekly-ad and digital-coupon deals, matches them against each user's shopping list, emails personalized alerts (Resend), and serves a web UI at https://cartwise.shopping. Stack: Lambda (Python 3.12), DynamoDB, API Gateway HTTP API, S3 + CloudFront, EventBridge, SSM. No framework, no IaC tool, no frontend build step. Owner: Ben.

## Layout
- frontend/ — vanilla JS, no framework, no build step (app.js, index.html)
- lambda/ — Python API Lambda `cartwise-api`; handler.py routes to auth, admin, deals,
  prefs, inbound, history, metrics, report, segments, timeline, feedback
- scraper/ — scraper Lambda (main.py), runs daily 12:00 UTC
- shared/ — matcher.py, deal_parser.py, adweek.py, email_*.py (used by lambda + scraper)
- tests/ — pytest + moto; one file per release: tests/test_v9xx.py
- docs/ — one test plan per release: docs/v9.xx-test-plan.md; promotion-checklist.md
- deploy.sh / teardown.sh — idempotent AWS deploy; ENV=staging targets cartwise-staging-*

## Environments
- C:\Projects\Cartwise\staging — branch `staging` (linked git worktree). All work happens here.
- C:\Projects\Cartwise\production — branch `main` (main worktree). Edit only for a hotfix Ben
  asks for, then back-port it to staging or the next merge reverts it.
- Remote: github.com/bjmoore123/Cartwise. Promote by fast-forward merge (`git -C
  /c/Projects/Cartwise/production merge --ff-only staging`); see `docs/promotion-checklist.md`.
  Design doc §15 still describes the old "staging has no git, promote with `cp -r`" setup.
- Source is identical for both; `deploy.sh` picks everything that differs from `ENV`
  (resource prefix, hosts, cookie names `session`/`session_stg`, email sender name).

## Commands (Git Bash)
- Setup: `pip install -r requirements-dev.txt` (pytest, moto, boto3, playwright), then
  `python -m playwright install chromium`
- Tests: `python -m pytest -q tests`. The JS-vs-Python checks (matcher parity, BOGO rules, chart
  text, autocomplete) run app.js code in headless Chromium through conftest's `run_js` fixture.
  Node/npm don't work on this machine — don't try to install them.
- One file / one test: `python -m pytest -q tests/test_v915.py`,
  `python -m pytest -q tests/test_matcher.py -k bogo`
- Staging deploy: `bash tools/deploy_staging.sh` (runs without asking). Never call deploy.sh directly.
  deploy.sh ends with both smoke tests, for staging and production alike; `SKIP_SMOKE=1` skips them.
- Smoke tests: `python tools/smoke_api.py --env staging|prod` (~62 API and edge checks) and
  `python tools/smoke_browser.py --env staging|prod` (`--headed` to watch; ~25 desktop + phone checks).
  Same account in both envs, moore.ben+smoke@gmail.com (alerts off; +smoke is left out of reports).
  PIN in SSM `/cartwise-staging/smoke-pin` / `/cartwise/smoke-pin`; store 681 / 1004 (ENVS in
  smoke_api.py). `--setup` creates or refreshes that env's account. They never print secrets; keep it
  that way. Writes go only to the smoke account and are undone. Check IDs (A1–G4) follow the v9.16
  smoke list. Running against prod reads the live admin secret: ask Ben first unless he asked.
- Browser smoke: Playwright for Python (`python -m pip install playwright && python -m playwright
  install chromium`). Failure screenshots go to smoke_screens/ (git-ignored). Waits must use
  function form (`"() => ..."`): string expressions need eval, which CSP blocks.
- Staging email check: `bash tools/test_emails.sh` (sends one of every email type)
- Never run a production deploy, teardown.sh, or git push. Ben does those.

## Release flow
backlog item → plan → build in staging → tests/test_v9xx.py + docs/v9.xx-test-plan.md
→ pytest green → staging deploy → Ben smoke-tests and approves → merge staging into main
→ Ben deploys production → push. Commit messages: `v9.x: short user-visible summary`.
Ship one item at a time; Ben marks backlog items shipped, deferred, or not of interest.
Mark changed lines with `# v9.x:` comments and bump `APP_VERSION` in app.js.

## Architecture

**Two Lambdas share `shared/`.** `deploy.sh` builds each zip by copying `lambda/` or `scraper/` plus every `shared/*.py` file into a flat package. Lambda code therefore imports sibling modules directly (`from helpers import ...`) and imports shared code as `shared.x`. `tests/conftest.py` reproduces this by putting both `lambda/` and the repo root on `sys.path`, and it sets every table-name/secret env var *before* any Lambda module is imported. Modules read config from env at import time.

- **API Lambda** (entry `handler.handler`): `handler.py` is a thin if-chain router with no business logic. `helpers.py` holds the response helpers (`ok`/`err`), CORS, and session/cookie utilities. `inbound.py` is the Resend inbound webhook: users forward their Publix list email to it. The handler also answers direct (non-HTTP) invokes identified by `event["source"]`: `history-migration` (deploy.sh calls it on every deploy) and `admin-weekly-report` (EventBridge). These are recognized by the *absence* of `requestContext`.
- **Scraper Lambda** (`scraper/main.py` + `scraper/scraper.py`, the Publix API client): groups users by store, fetches each store once, caches deals in DynamoDB in chunks, writes history snapshots and corpus entries, and emails matches. Since v9.15 a store emails only when its new ad started today or yesterday (Eastern), and only once per ad (the `adsent#<store>#<ad start>` row in the metrics table). Ad-week logic lives in `shared/adweek.py`. Admin can also invoke it manually (scrape and cache only) or to resend one user's email.
- **`shared/`**: `deal_parser.py` normalizes raw Publix deals; `classify_offer()` is the single offer model that the cards, the modal and the email all render from. `email_render.py`/`email_layout.py` render the HTML and plain-text emails. `unsub.py` makes the HMAC unsubscribe tokens.
- **Frontend**: uploaded to S3 as-is. Admin lives behind `/#admin`.
- **DynamoDB**: single-hash-key tables (users by `email`, sessions by `token`, deals and deal-history by `store_id`, the log tables by `log_id`/`job_id`, feedback by `feedback_id`, metrics by `pk`). The full list is in conftest's `dynamodb_tables` fixture. Add any new table to `deploy.sh`, `teardown.sh`, conftest's env vars and the fixture.

## Rules that have bitten before
- shared/matcher.py and its JS port in app.js (cwMatchScore, cwMatchDealsForUser) are
  KEEP IN SYNC. Change both and run tests/test_matcher_parity.py. Both must match the scores
  in tests/fixtures/matcher_parity.json (regenerate it only for an intended score change).
  Keep the `// ── CartWise Matcher (JS port` / `// ── End CartWise Matcher` markers in
  app.js; tests/test_matcher_parity.py extracts the code by them.
- Keep the `https://YOUR_API_GATEWAY_URL` placeholder in app.js; deploy.sh fills it in.
- No inline event handlers or inline scripts: CSP has no 'unsafe-inline'. Use
  data-action delegation.
- Publix returns "Tpr" in mixed case: compare lowercased.
- DynamoDB Scan with Limit caps items examined: always paginate with LastEvaluatedKey.
- The scraper deletes old chunks before writing new ones.
- Don't inject TPR server-side (adds 1.4–3 s); the frontend fetches TPR in parallel.
- No ThreadPoolExecutor in Lambda; read DynamoDB chunks sequentially.
- About 1,700–2,000 Publix deals per store is normal (Dec 2026); a store under half its previous
  count logs a `store-low-deals` warning.
- Matching sensitivity is a numeric slider 40–100 (default 75), not tiers.
- Secrets live in SSM (`/publix/*`, shared by both environments) and the live Lambda env;
  deploy.sh reuses them. Never print or commit a secret.

## AWS CLI in Git Bash
- No jq and no `date -d`: use --query/--output text, and python for JSON or dates.
- Use fileb:// with relative paths; write output files to the current folder, not /tmp.
  Windows aws.exe can't read `/c/...` paths: use `win_path`/`cygpath -w` (see deploy.sh).
- `.gitattributes` forces LF; CRLF breaks the shell scripts.

## Not wanted
Push/SMS notifications, multi-store support.

## Reference
- cartwise-design-document-v9.7.md: architecture, data model, API, security, limits.
- The newest docs/ test plan shows the house format.
- publix_deal_checker_project.md is an outdated v5 planning doc (e.g. it mentions
  `lambda/api.py`, which no longer exists).
