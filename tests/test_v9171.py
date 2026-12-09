"""v9.17.1: page-wide event listeners no longer throw when the event's target isn't an element
(production log: "TypeError: e.target.closest is not a function" from the blur listener when the
window lost focus, Nov 18)."""
import os
import re

_ROOT = os.path.join(os.path.dirname(__file__), "..")
JS = open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read()


def test_version():
    # v9.17.2: never below 9.17.1
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 17, 1)


def test_no_bare_target_closest_left():
    assert "e.target.closest(" not in JS
    assert JS.count("_evEl(e)?.closest(") == 8


def test_helper_handles_document_and_text_nodes():
    m = re.search(r"const _evEl = \(e\) => \{([^}]*)\};", JS)
    assert m, "helper missing"
    body = m.group(1)
    assert "instanceof Element" in body and "parentElement" in body and "|| null" in body


def test_helper_defined_before_the_listeners_use_it():
    assert JS.index("const _evEl") < JS.index("document.addEventListener('click'")


def test_blur_listener_is_guarded():
    i = JS.index("// ── Blur delegation")
    assert "_evEl(e)?.closest('[data-action]')" in JS[i:i + 300]


# ── v9.17.1: one app-log row per store fetch, and a warning when the count drops by half ──
import importlib.util  # noqa: E402
import sys  # noqa: E402
import types  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture
def S(dynamodb_tables, monkeypatch):
    monkeypatch.setitem(sys.modules, "resend", types.SimpleNamespace(api_key="", Emails=types.SimpleNamespace(send=lambda m: {"id": "x"})))
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.syspath_prepend(os.path.join(_ROOT, "scraper"))
    sys.modules.pop("scraper", None)
    spec = importlib.util.spec_from_file_location("cw_scraper_main9171", os.path.join(_ROOT, "scraper", "main.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    yield m
    sys.modules.pop("scraper", None)


def _deals(n):
    return [{"id": f"d{i}", "title": "Milk", "saving_type": "WeeklyAd", "valid_from": "11/25", "valid_thru": "12/1"}
            for i in range(n)]


def _logs(ddb, action=None):
    rows = ddb.Table("test-app-logs").scan()["Items"]
    return [r for r in rows if r.get("source") == "scraper" and (action is None or r.get("action") == action)]


def _run(S, monkeypatch, n, send=True, go=True, users=()):
    monkeypatch.setattr(S, "fetch_deals_safely", lambda sid: (_deals(n), ""))
    monkeypatch.setattr(S, "_should_send_ad", lambda sid, d: (go, "new ad" if go else "ad started 3 days ago"))
    monkeypatch.setattr(S, "send_alert", lambda *a, **k: None)
    monkeypatch.setattr(S, "match_deals_for_user", lambda d, i, m: [{"my_item": i[0]}])
    S._store_worker({"store_id": "9", "store_name": "Beach Plaza", "users": list(users),
                     "send_emails": send, "job_id": "20261207-120000" if send else ""})


USER = {"email": "a@x.com", "email_verified": True, "prefs": {"store_id": "9", "items": ["milk"]}}


class TestStoreRows:
    def test_row_per_store_on_an_email_day(self, S, monkeypatch, dynamodb_tables):
        _run(S, monkeypatch, 40, users=[USER])
        (r,) = _logs(dynamodb_tables, "store-fetched")
        assert (r["level"], r["store_id"], r["store_name"], int(r["deal_count"]), int(r["emails_sent"])) == \
               ("info", "9", "Beach Plaza", 40, 1)
        assert r["mode"] == "daily" and r["job_id"] == "20261207-120000" and "previous_count" not in r   # first fetch

    def test_row_on_a_no_email_day_says_why(self, S, monkeypatch, dynamodb_tables):
        _run(S, monkeypatch, 40, go=False, users=[USER])
        (r,) = _logs(dynamodb_tables, "store-fetched")
        assert int(r["emails_sent"]) == 0 and "3 days ago" in r["alerts"]

    def test_manual_scrape_is_marked_manual(self, S, monkeypatch, dynamodb_tables):
        _run(S, monkeypatch, 40, send=False)
        assert _logs(dynamodb_tables, "store-fetched")[0]["mode"] == "manual"

    def test_previous_count_is_read_before_the_cache_is_replaced(self, S, monkeypatch, dynamodb_tables):
        _run(S, monkeypatch, 40)
        _run(S, monkeypatch, 30)
        rows = sorted(_logs(dynamodb_tables, "store-fetched"), key=lambda r: r["ts"])
        assert int(rows[1]["previous_count"]) == 40 and int(rows[1]["deal_count"]) == 30
        assert _logs(dynamodb_tables, "store-low-deals") == []            # 30 of 40 is not under half

    def test_under_half_is_a_warning_and_the_deals_are_still_used(self, S, monkeypatch, dynamodb_tables):
        _run(S, monkeypatch, 40)
        _run(S, monkeypatch, 19, users=[USER])
        (w,) = _logs(dynamodb_tables, "store-low-deals")
        assert w["level"] == "warn" and int(w["deal_count"]) == 19 and int(w["previous_count"]) == 40
        assert "under half" in w["message"]
        idx = dynamodb_tables.Table("test-deals").get_item(Key={"store_id": "9"})["Item"]
        assert int(idx["count"]) == 19                                    # cache replaced as usual
        last = sorted(_logs(dynamodb_tables, "store-fetched"), key=lambda r: r["ts"])[-1]
        assert int(last["emails_sent"]) == 1                              # emails still sent

    def test_failed_fetch_still_logs_its_error_only(self, S, monkeypatch, dynamodb_tables):
        monkeypatch.setattr(S, "fetch_deals_safely", lambda sid: ([], "Publix returned 0 deals"))
        S._store_worker({"store_id": "9", "users": [], "send_emails": True, "job_id": "20261207-120000"})
        rows = _logs(dynamodb_tables)
        assert len(rows) == 1 and rows[0]["level"] == "error" and "Skipped store 9" in rows[0]["message"]
