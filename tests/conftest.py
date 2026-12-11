"""tests/conftest.py — Shared fixtures for all tests.

Sets environment variables before any Lambda module is imported,
then provides a moto-mocked DynamoDB fixture.
"""
import os
import sys

# Set test env vars before any Lambda module is imported
os.environ.update({
    "USERS_TABLE":       "test-users",
    "SESSIONS_TABLE":    "test-sessions",
    "DEALS_TABLE":       "test-deals",
    "SCRAPE_LOGS_TABLE": "test-scrape-logs",
    "AUTH_LOGS_TABLE":   "test-auth-logs",
    "APP_LOGS_TABLE":    "test-app-logs",
    "HISTORY_TABLE":     "test-deal-history",
    "CORPUS_TABLE":      "test-deal-corpus",
    "FEEDBACK_TABLE":    "test-feedback",
    "METRICS_TABLE":     "test-metrics",
    "ADMIN_SECRET":      "test-admin-secret-12345",
    "FRONTEND_URL":      "http://localhost:3000",
    "API_URL":           "http://localhost:3000",
    "PDC_REGION":        "us-east-1",
    "UNSUB_SECRET":      "test-unsub-secret",
    "RESEND_WEBHOOK_SECRET": "not-yet-configured",
    "INBOUND_EMAIL_ADDR":    "",
    "RESEND_API_KEY":        "",
    "RESEND_FROM_NAME":      "Test",
    "RESEND_FROM_ADDR":      "test@example.com",
})

# Add lambda/ and project root to path so imports resolve without packaging
_root = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_root, "lambda"))
sys.path.insert(0, _root)

import pytest
import boto3
from moto import mock_aws


@pytest.fixture
def dynamodb_tables():
    """Spin up mocked DynamoDB tables for each test."""
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table_defs = [
            ("test-users",        "email"),
            ("test-sessions",     "token"),
            ("test-deals",        "store_id"),
            ("test-scrape-logs",  "job_id"),
            ("test-auth-logs",    "log_id"),
            ("test-app-logs",     "log_id"),
            ("test-deal-history", "store_id"),
            ("test-deal-corpus",  "corpus_id"),
            ("test-feedback",     "feedback_id"),
            ("test-metrics",      "pk"),
        ]
        for name, key in table_defs:
            ddb.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        yield ddb


# ── v9.17.3: run frontend JavaScript in Playwright's headless Chromium ─────────────────────────────
# Node doesn't work on this machine, so the JS-vs-Python checks skipped every run. Chromium is already
# installed for tools/smoke_browser.py. run_js(src) runs src as a classic script on a blank page (no
# CSP) and returns what it console.log()ed, one line per call, like `node -e` stdout. Each call gets a
# fresh page, so top-level let/const never collide between tests.
_JS_RUNNER = r"""(src) => {
  const out = [], log = console.log;
  console.log = (...a) => out.push(a.map(String).join(' '));
  try { (0, eval)(src); } finally { console.log = log; }
  return out.join('\n');
}"""


@pytest.fixture(scope="session")
def _chromium():
    sync_api = pytest.importorskip("playwright.sync_api",
                                   reason="Playwright not installed: python -m pip install playwright")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:   # browser binary missing
            pytest.skip(f"Chromium not installed (python -m playwright install chromium): {e}")
        yield browser
        browser.close()


@pytest.fixture
def run_js(_chromium):
    def run(src: str) -> str:
        page = _chromium.new_page()
        try:
            return page.evaluate(_JS_RUNNER, src)
        finally:
            page.close()
    return run
