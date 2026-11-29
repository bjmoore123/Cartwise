# CartWise: Staging → Production Promotion Checklist

**Folders (one git repo, two worktrees):**
- `C:\Projects\Cartwise\staging`: branch `staging`. All work happens here.
- `C:\Projects\Cartwise\production`: branch `main`, the main worktree. `origin` = github.com/bjmoore123/Cartwise.

**One deploy script for both:** `deploy.sh` reads `ENV`. Unset means production; `ENV=staging` targets the
`cartwise-staging-*` resources, `staging.cartwise.shopping` and `api-staging.cartwise.shopping`.
On staging, use `bash tools/deploy_staging.sh`: it refuses to run off the `staging` branch, reuses the live
secrets and runs the smoke tests at the end.

## What differs per environment (handled by `deploy.sh`, not by code)

| Setting | Production | Staging |
|---|---|---|
| Resource prefix (`APP_NAME`) | `cartwise` | `cartwise-staging` |
| Site / API | `cartwise.shopping` (+ `www`) / `api.cartwise.shopping` | `staging.cartwise.shopping` / `api-staging.cartwise.shopping` |
| API URL in `app.js` | Placeholder `https://YOUR_API_GATEWAY_URL`, replaced at upload | same mechanism |
| Session / admin cookie names | `session` / `admin_session` | `session_stg` / `admin_session_stg` |
| Email sender name | `Cartwise Alerts` | `[STAGING] Cartwise Alerts` |
| SSM secrets | `/publix/*` (shared; production writes them if missing) | `/publix/*` (read only) |
| CSP response header (v9.15.2) | not sent (the `<meta>` CSP applies) | sent by CloudFront |

The source files are therefore identical between environments. **Never commit a real API URL into
`frontend/app.js`.** Keep the `YOUR_API_GATEWAY_URL` placeholder.

## Develop and test on staging

```bash
cd /c/Projects/Cartwise/staging
python -m pytest -q tests          # all green
bash tools/deploy_staging.sh       # deploy + API smoke (24 checks) + browser smoke (9 checks)
```

The smoke tests replace most of the old manual list: sign-in after a validation error, deals (core +
TPR), matches, the deal modal chart, admin and logs, warm calls under 2 s, `/deals/history` under
100 KB, per-environment cookie names, and no CSP violations or console errors. Then run the manual checks
in the release's `docs/vX.Y-test-plan.md`.

## Promote

```bash
# 1. See exactly what will change (main should have nothing of its own)
cd /c/Projects/Cartwise/staging
git log --oneline main..staging
git diff --stat main...staging

# 2. Merge into main (fast-forward; stops if main has diverged)
git -C /c/Projects/Cartwise/production merge --ff-only staging

# 3. Test in the production folder
cd /c/Projects/Cartwise/production
python -m pytest -q tests

# 4. Deploy production (Ben)
APP_DOMAIN=cartwise.shopping ACM_CERT_ARN="<cert ARN>" bash deploy.sh

# 5. Push both branches (Ben)
git push origin main staging
```

Check the production deploy log for `Secrets: reusing values from cartwise-api` and
`Admin secret: unchanged`. If it stops with "could not read cartwise-api", nothing was changed: refresh
the AWS login and run it again.

Then smoke-test https://cartwise.shopping by hand (the automated smoke tests are staging-only):
- [ ] Sign in, and sign in with a validation error first (button must recover)
- [ ] Deals load (core + TPR), matches appear, deal modal opens with chart
- [ ] Admin (`#admin`) loads and logs show
- [ ] DevTools → Console: no errors
- [ ] Production session still valid after using staging in another tab (cookie names don't collide)

## Hotfix straight to production (exception path)

For urgent production-only fixes:
1. Fix in `production` (branch `main`), test, commit, deploy, push.
2. **Bring the same change into `staging`** right away, or the next promotion reverts it:
   `git -C /c/Projects/Cartwise/staging merge main`.
   After that, `main` and `staging` share history again and the next promotion fast-forwards.

## Rollback

```bash
cd /c/Projects/Cartwise/production
git log --oneline -5
git checkout <last-good-commit> -- .   # restore files only; history kept
APP_DOMAIN=cartwise.shopping ACM_CERT_ARN="<cert ARN>" bash deploy.sh
git commit -am "Rollback to <last-good-commit>" && git push
```

Afterwards, bring the rollback into `staging` (`git -C /c/Projects/Cartwise/staging merge main`) or
revert the bad change there, so the next promotion doesn't bring it back.
