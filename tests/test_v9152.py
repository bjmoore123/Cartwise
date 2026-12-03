"""v9.15.2: deploy never replaces or prints live secrets; ignored <meta> security tags removed;
staging-only CSP response header; automated staging smoke tests. Static checks of the shipped files."""
import os
import re

_ROOT = os.path.join(os.path.dirname(__file__), "..")


def _read(*parts):
    return open(os.path.join(_ROOT, *parts), encoding="utf-8").read()


DEPLOY = _read("deploy.sh")
HTML = _read("frontend", "index.html")
JS = _read("frontend", "app.js")


def test_app_version():
    # v9.16: a later release bumps it; it must never go back below 9.15.2
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 15, 2)


# ── deploy.sh: secrets ────────────────────────────────────────────────────────
def test_deploy_stops_when_api_lambda_cannot_be_read():
    # an AWS error other than "not found" must stop the deploy before any secret is generated
    guard = DEPLOY.index("ResourceNotFoundException")
    assert DEPLOY.index("ADMIN_SECRET_GENERATED=1") > guard
    assert "Stopping so live secrets are not replaced" in DEPLOY


def test_deploy_stops_when_live_secret_missing():
    for s in ("ADMIN_SECRET", "UNSUB_SECRET", "RESEND_WEBHOOK_SECRET"):
        assert s in DEPLOY.split("for _s in", 1)[1].split("\n", 1)[0]
    assert "Stopping so the live value is not replaced" in DEPLOY


def test_deploy_never_prints_admin_secret():
    # no echo/printf of the secret's value anywhere in the script
    assert not re.search(r'(echo|printf)[^\n]*\$\{?ADMIN_SECRET\}?', DEPLOY)


def test_staging_does_not_write_shared_ssm():
    block = DEPLOY.split('if [ "${ENV}" = "staging" ]; then\n  info "SSM /publix/*', 1)
    assert len(block) == 2, "staging guard around put_ssm missing"
    assert 'put_ssm "resend-api-key"' in block[1].split("fi", 1)[0]


def test_deploy_python_output_is_utf8():
    assert "export PYTHONIOENCODING=utf-8" in DEPLOY


def test_served_at_uses_site_domain():
    assert 'ok "App served at: https://${SITE_DOMAIN}"' in DEPLOY


# ── security headers ──────────────────────────────────────────────────────────
def _meta_csp():
    m = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', HTML)
    assert m, "CSP <meta> tag missing"
    return m.group(1)


def test_ignored_meta_tags_removed():
    assert 'http-equiv="X-Frame-Options"' not in HTML
    assert "frame-ancestors" not in _meta_csp()


def test_meta_csp_still_blocks_inline_script():
    csp = _meta_csp()
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src", 1)[1].split(";", 1)[0]


def test_csp_header_is_staging_only_and_adds_frame_ancestors():
    i = DEPLOY.index("STAGING TEST — also send the CSP as a real HTTP header")
    block = DEPLOY[i:i + 2500]
    assert 'if [ "${ENV}" = "staging" ]; then' in block
    assert "frame-ancestors 'none'" in block


def test_frame_options_header_kept_for_production():
    assert '\\"FrameOptions\\": {\\"FrameOption\\": \\"DENY\\", \\"Override\\": true}' in DEPLOY


# ── smoke tests ───────────────────────────────────────────────────────────────
# v9.16: one pair of smoke scripts for both environments (smoke_staging.py -> smoke_api.py, --env),
# run by deploy.sh itself after every deploy.
def test_smoke_scripts_cover_both_envs():
    api = _read("tools", "smoke_api.py")
    for host in ("https://api-staging.cartwise.shopping", "https://api.cartwise.shopping"):
        assert host in api
    assert '"session_stg"' in api and '"admin_session"' in api
    assert "from smoke_api import" in _read("tools", "smoke_browser.py")
    assert not os.path.exists(os.path.join(_ROOT, "tools", "smoke_staging.py"))


def test_deploy_runs_smoke_tests_for_both_envs():
    tail = DEPLOY[DEPLOY.index("# ── Smoke tests (v9.16)"):]
    assert 'python tools/smoke_api.py --env "${SMOKE_ENV}"' in tail
    assert 'python tools/smoke_browser.py --env "${SMOKE_ENV}"' in tail
    assert 'exit "${SMOKE_RC}"' in tail and 'SKIP_SMOKE' in tail
    assert "smoke_" not in _read("tools", "deploy_staging.sh").split("bash deploy.sh", 1)[1].replace(
        "runs the smoke tests itself", "")   # the wrapper no longer runs them a second time
