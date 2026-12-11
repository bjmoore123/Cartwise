"""v9.17.3: verification reminders skip an address that hard-bounced (prod log, Dec 10: a mistyped
signup address bounced, and up to 4 weekly reminders would have followed it). The store-fetched log
row now says why a store sent 0 emails."""
import importlib.util
import os
import re
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..")
JS = open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read()
T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


@pytest.fixture
def mail(monkeypatch):
    sent = []
    monkeypatch.setitem(sys.modules, "resend", types.SimpleNamespace(
        api_key="", Emails=types.SimpleNamespace(send=lambda m: sent.append(m) or {"id": "x"})))
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    return sent


@pytest.fixture
def S(dynamodb_tables, mail, monkeypatch):
    monkeypatch.syspath_prepend(os.path.join(_ROOT, "scraper"))
    sys.modules.pop("scraper", None)
    spec = importlib.util.spec_from_file_location("cw_scraper_main9173", os.path.join(_ROOT, "scraper", "main.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    yield m
    sys.modules.pop("scraper", None)


def test_version():
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 17, 3)


# ── Reminders skip bounced addresses ──

def _add(ddb, email, **extra):
    ddb.Table("test-users").put_item(Item={"email": email, "email_verified": False, "prefs": {},
                                           "created_at": (T0 - timedelta(days=8)).isoformat(), **extra})


class TestBouncedReminders:
    def test_bounced_address_gets_no_reminder(self, S, mail, dynamodb_tables):
        _add(dynamodb_tables, "typo@gmial.com", email_bounced_at=(T0 - timedelta(days=8)).isoformat())
        assert S.send_verify_reminders(now=T0)["sent"] == 0 and not mail

    def test_other_unverified_accounts_still_get_theirs(self, S, mail, dynamodb_tables):
        _add(dynamodb_tables, "typo@gmial.com", email_bounced_at=T0.isoformat())
        _add(dynamodb_tables, "ok@example.com")
        assert S.send_verify_reminders(now=T0)["sent"] == 1
        assert [m["to"] for m in mail] == [["ok@example.com"]]

    def test_due_check_and_scan_both_know_the_field(self, S):
        u = {"email": "a@x.com", "email_verified": False, "created_at": (T0 - timedelta(days=8)).isoformat()}
        assert S._reminder_due(u, T0) == 1
        assert S._reminder_due({**u, "email_bounced_at": T0.isoformat()}, T0) is None
        src = open(os.path.join(_ROOT, "scraper", "main.py"), encoding="utf-8").read()
        body = src[src.index("def send_verify_reminders"):]
        assert "email_bounced_at" in body[:body.index("users_table.scan")]


# ── store-fetched row says why a store sent 0 ──

def _logs(ddb, action):
    return [r for r in ddb.Table("test-app-logs").scan()["Items"]
            if r.get("source") == "scraper" and r.get("action") == action]


def _u(email, items=("milk",), verified=True, enabled=True):
    return {"email": email, "email_verified": verified,
            "prefs": {"store_id": "9", "items": list(items), "email_enabled": enabled}}


class TestSkipCounts:
    def test_counts_every_reason(self, S, monkeypatch, dynamodb_tables):
        deals = [{"id": "d1", "title": "Milk", "saving_type": "WeeklyAd", "valid_from": "11/25", "valid_thru": "12/1"}]
        monkeypatch.setattr(S, "fetch_deals_safely", lambda sid: (deals, ""))
        monkeypatch.setattr(S, "_should_send_ad", lambda sid, d: (True, "new ad"))
        monkeypatch.setattr(S, "send_alert", lambda *a, **k: None)
        monkeypatch.setattr(S, "match_deals_for_user",
                            lambda d, items, m: [] if items == ["kale"] else [{"my_item": items[0]}])
        users = [_u("empty@x.com", items=[]), _u("blank@x.com", items=["  "]), _u("kale@x.com", items=["kale"]),
                 _u("unv@x.com", verified=False), _u("off@x.com", enabled=False), _u("ok@x.com")]
        S._store_worker({"store_id": "9", "store_name": "Beach Plaza", "users": users,
                         "send_emails": True, "job_id": "20261210-120000"})
        (r,) = _logs(dynamodb_tables, "store-fetched")
        got = {k: int(r[k]) for k in ("no_list", "no_match", "skipped_unverified", "skipped_opted_out",
                                      "emails_sent", "send_failed", "users")}
        assert got == {"no_list": 2, "no_match": 1, "skipped_unverified": 1, "skipped_opted_out": 1,
                       "emails_sent": 1, "send_failed": 0, "users": 6}

    def test_no_email_day_row_unchanged(self, S, monkeypatch, dynamodb_tables):
        monkeypatch.setattr(S, "fetch_deals_safely", lambda sid: ([{"id": "d1", "title": "Milk"}], ""))
        monkeypatch.setattr(S, "_should_send_ad", lambda sid, d: (False, "ad started 3 days ago"))
        S._store_worker({"store_id": "9", "store_name": "Beach Plaza", "users": [_u("ok@x.com")],
                         "send_emails": True, "job_id": "20261210-120000"})
        (r,) = _logs(dynamodb_tables, "store-fetched")
        assert "3 days ago" in r["alerts"] and "no_list" not in r


def test_log_tool_shows_why_zero():
    sys.path.insert(0, os.path.join(_ROOT, "tools"))
    import logs
    base = {"action": "store-fetched", "store_id": "9", "store_name": "Beach Plaza", "ts": "2026-12-10T12:01",
            "deal_count": 1800, "mode": "daily"}
    t = logs.store_table([{**base, "emails_sent": 0, "no_list": 1, "no_match": 0, "skipped_unverified": 0,
                           "skipped_opted_out": 1, "send_failed": 0}])
    assert "emails 0 (1 no list, 1 alerts off)" in t
    assert "(" not in logs.store_table([{**base, "emails_sent": 0, "alerts": "held"}]).split("emails 0")[1]
    assert "emails 2\n" in logs.store_table([{**base, "emails_sent": 2, "no_list": 3}]) + "\n"
