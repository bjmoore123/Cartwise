"""v9.16: report accuracy. The report week is the last full ad week, admin and test accounts are
left out, deal fetches and deletions are counted per day, counts of 1 are hidden, "has a list"
means at least one item, and the Users table loses its duplicate and UTC-dated columns."""
import importlib.util, json, os, re, sys, types
from datetime import datetime, timezone, timedelta

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..")
THU = datetime(2026, 12, 3, 14, tzinfo=timezone.utc)          # Thursday 9 AM Eastern: the report
WEEK = ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01"]


def at(day, hour=12):
    """ISO timestamp at `hour` UTC on an Eastern day key."""
    return datetime.fromisoformat(day).replace(hour=hour, tzinfo=timezone.utc).isoformat()


def person(email, **extra):
    prefs = {"store_id": "9", "store_name": "Publix at Biltmore, Asheville, NC", "items": ["milk"], "email_enabled": True}
    prefs.update(extra.pop("prefs", {}))
    return {"email": email, "created_at": at("2026-10-01"), "email_verified": True, "prefs": prefs, **extra}


@pytest.fixture
def U():
    sys.path.insert(0, _ROOT)
    from shared import usage
    return usage


@pytest.fixture
def M(dynamodb_tables):
    import metrics
    return metrics


def build(M, users, rows=(), now=THU, auth=(), app=(), scrapes=None):
    from shared import usage
    return M.build(now, users, list(auth), list(app),
                   [{"started_at": (now - timedelta(hours=2)).isoformat(), "errors": []}] if scrapes is None else scrapes,
                   [], list(rows), window=usage.report_window(now))


# ── The report week ──────────────────────────────────────────────────────────

class TestReportWeek:
    def test_last_full_ad_week(self, U):
        s, e = U.report_window(THU)
        assert U.window_days(s, e) == WEEK
        assert s == datetime(2026, 11, 25, 5, tzinfo=timezone.utc) and e == datetime(2026, 12, 2, 5, tzinfo=timezone.utc)

    def test_changes_at_wednesday_midnight_eastern(self, U):
        tue_night = datetime(2026, 12, 2, 4, 59, tzinfo=timezone.utc)      # 11:59 PM Tuesday Eastern
        wed = datetime(2026, 12, 2, 5, 0, tzinfo=timezone.utc)
        assert U.window_days(*U.report_window(tue_night))[0] == "2026-11-18"
        assert U.window_days(*U.report_window(wed))[0] == "2026-11-25"

    def test_daylight_time_change(self, U):
        s, e = U.report_window(datetime(2026, 3, 12, 14, tzinfo=timezone.utc))
        assert U.window_days(s, e) == ["2026-03-04", "2026-03-05", "2026-03-06", "2026-03-07",
                                       "2026-03-08", "2026-03-09", "2026-03-10"]
        assert e == datetime(2026, 3, 11, 4, tzinfo=timezone.utc)          # midnight EDT

    def test_used_in_the_week_and_again_since_still_counts(self, M):
        # last_seen_at / last_alert_open_at are after the week, but the day lists say they were active in it
        site = person("s@x.com", last_seen_at=at("2026-12-02"), site_day_list=["2026-11-27", "2026-12-02"])
        mail = person("m@x.com", last_alert_open_at=at("2026-12-02"), alert_days={"2026-11-25", "2026-12-02"})
        late = person("l@x.com", last_seen_at=at("2026-12-02"), site_day_list=["2026-12-02"])
        m = build(M, [site, mail, late])
        d7 = m["usage"]["d7"]
        assert (d7["site_only"], d7["email_only"], d7["none"], d7["engaged"]) == (1, 1, 1, 2)
        assert m["segments"]["engaged_7"] == 2 and m["segments"]["use_none_7"] == 1

    def test_week_counts_stop_at_the_week_end(self, M):
        users = [person("a@x.com", created_at=at("2026-11-26")), person("b@x.com", created_at=at("2026-12-02")),
                 person("c@x.com", created_at=at("2026-11-20"))]
        app = [{"ts": at("2026-11-25", 13), "source": "email", "ok": True, "kind": "weekly", "user": "a@x.com"},
               {"ts": at("2026-12-02", 13), "source": "email", "ok": True, "kind": "weekly", "user": "a@x.com"}]
        m = build(M, users, app=app)
        assert m["headline"]["new"] == 1 and m["growth"]["new_prev"] == 1       # b is next week's, c the week before
        assert m["email"]["sent"] == 1
        assert m["window"]["kind"] == "ad_week" and (m["window"]["first_day"], m["window"]["last_day"]) == (WEEK[0], WEEK[-1])

    def test_this_weeks_deals_is_the_weeks_own_run(self, M):
        rows = [{"pk": "run#2026-12-02", "stores": 3, "users_with_list": 3, "users_matched": 3},
                {"pk": "run#2026-11-25", "stores": 10, "users_with_list": 17, "users_matched": 15, "matches_total": 150},
                {"pk": "run#2026-11-18", "stores": 9, "users_with_list": 16, "users_matched": 12},
                {"pk": "runitems#2026-11-25", "i:milk": 4, "i:eggs": 2, "i:bread": 1, "i:jam": 1}]
        v = build(M, [], rows)["value"]
        assert v["last"]["date"] == "2026-11-25" and v["last"]["match_rate"] == 88      # 15 of 17 with list items
        assert v["previous"]["date"] == "2026-11-18"
        assert [t["item"] for t in v["top_items"]] == ["milk", "eggs"] and v["top_items_singles"] == 2

    def test_no_run_for_the_week(self, M):
        v = build(M, [], [{"pk": "run#2026-12-02", "users_with_list": 3}, {"pk": "run#2026-11-18", "users_with_list": 2}])["value"]
        assert v["last"] is None and v["previous"]["date"] == "2026-11-18"

    def test_compares_with_the_snapshot_saved_before_the_week_ended(self, M):
        rows = [{"pk": "snap#2026-11-26", "total": 20}, {"pk": "snap#2026-12-03", "total": 22}]
        assert build(M, [], rows)["previous"]["week"] == "2026-11-26"           # never this week's own snapshot
        next_wed = build(M, [], rows, now=datetime(2026, 12, 9, 15, tzinfo=timezone.utc))
        assert next_wed["previous"]["week"] == "2026-12-03"

    def test_users_list_uses_the_same_week(self, dynamodb_tables, monkeypatch):
        import admin
        from shared import usage
        monkeypatch.setattr(admin, "datetime", types.SimpleNamespace(now=lambda tz=None: THU))
        dynamodb_tables.Table("test-users").put_item(Item=person("s@x.com", last_seen_at=at("2026-12-02"),
                                                                 site_day_list=["2026-11-27"]))
        out = json.loads(admin.admin_list_users.__wrapped__({})["body"])["users"]
        assert "use_site_7" in out[0]["segments"]
        assert usage.report_window(THU)[0].isoformat().startswith("2026-11-25")


# ── Admin and test accounts ──────────────────────────────────────────────────

class TestExcluded:
    def test_rule(self, U):
        assert U.excluded({"email": "moore.ben+smoke@gmail.com"}) and U.excluded({"email": "x+test2@y.com"})
        assert U.excluded({"email": "a@x.com", "report_exclude": True})
        assert not U.excluded({"email": "a@x.com"}) and not U.excluded({"email": "smoke@x.com"})

    def test_left_out_of_every_number(self, M):
        users = [person("a@x.com", last_seen_at=at("2026-11-27")), person("me@x.com", report_exclude=True,
                 last_seen_at=at("2026-11-27"), prefs={"items": ["kale"]}), person("t+smoke@x.com")]
        auth = [{"ts": at("2026-11-27"), "success": True, "email": "me@x.com"},
                {"ts": at("2026-11-27"), "success": True, "email": "a@x.com"}]
        app = [{"ts": at("2026-11-27"), "source": "email", "ok": True, "kind": "verify", "user": "t+smoke@x.com"}]
        rows = [{"pk": "em#1", "kind": "weekly", "account": "me@x.com", "sent_at": at("2026-11-26"), "opened_at": at("2026-11-26")}]
        m = build(M, users, rows, auth=auth, app=app)
        assert m["headline"]["total"] == 1 and m["segments"]["excluded"] == 2 and m["growth"]["excluded"] == 2
        assert m["activity"]["sign_ins"] == 1 and m["email"]["sent"] == 0 and m["engagement"]["sent"] == 0
        assert [i["item"] for i in m["lists"]["popular_items"]] == [] and m["lists"]["popular_singles"] == 1
        assert m["segments"]["engaged_7"] == 1

    def test_tags_and_users_list(self, dynamodb_tables, monkeypatch):
        import admin, segments
        assert segments.tags(person("me@x.com", report_exclude=True), THU) == ["excluded"]
        t = dynamodb_tables.Table("test-users")
        t.put_item(Item=person("me@x.com"))
        t.put_item(Item=person("t+test@x.com"))
        monkeypatch.setattr(admin, "get_admin_auth", lambda e: True)
        r = admin.admin_report_exclude({}, {"exclude": True}, "me@x.com")
        assert r["statusCode"] == 200 and t.get_item(Key={"email": "me@x.com"})["Item"]["report_exclude"] is True
        out = {u["email"]: u for u in json.loads(admin.admin_list_users.__wrapped__({})["body"])["users"]}
        assert out["me@x.com"]["report_exclude"] and not out["me@x.com"]["report_exclude_auto"]
        assert out["t+test@x.com"]["report_exclude"] and out["t+test@x.com"]["report_exclude_auto"]
        assert out["me@x.com"]["segments"] == ["excluded"]
        r = admin.admin_report_exclude({}, {"exclude": False}, "me@x.com")
        assert "report_exclude" not in t.get_item(Key={"email": "me@x.com"})["Item"]
        assert admin.admin_report_exclude({}, {"exclude": "yes"}, "me@x.com")["statusCode"] == 400
        assert admin.admin_report_exclude({}, {"exclude": True}, "nobody@x.com")["statusCode"] == 404
        assert admin.admin_report_exclude({}, {"exclude": True}, "me@x.com") and \
            admin.admin_report_exclude.__name__ == "admin_report_exclude"

    def test_route_is_admin_only(self, dynamodb_tables):
        import handler
        ev = {"requestContext": {"http": {"method": "POST", "path": "/admin/users/me%40x.com/report-exclude"}},
              "rawPath": "/admin/users/me%40x.com/report-exclude", "headers": {}, "body": json.dumps({"exclude": True})}
        assert handler.handler(ev, None)["statusCode"] == 401

    def test_daily_counts_skip_excluded(self, dynamodb_tables, U):
        users, metrics_t = dynamodb_tables.Table("test-users"), dynamodb_tables.Table("test-metrics")
        me = person("me@x.com", report_exclude=True)
        users.put_item(Item=me)
        U.touch_site(users, metrics_t, dict(me), now=THU)
        U.credit_alert(users, metrics_t, "me@x.com", "email.opened", at("2026-12-03"), now=THU)
        assert "Item" not in metrics_t.get_item(Key={"pk": "day#2026-12-03"})
        row = users.get_item(Key={"email": "me@x.com"})["Item"]
        assert row["site_day_list"] == ["2026-12-03"] and row["alert_days"] == {"2026-12-03"}   # still recorded


# ── Alert days ───────────────────────────────────────────────────────────────

class TestAlertDays:
    def test_every_open_day_is_kept_even_out_of_order(self, dynamodb_tables, U):
        users, metrics_t = dynamodb_tables.Table("test-users"), dynamodb_tables.Table("test-metrics")
        users.put_item(Item=person("a@x.com"))
        U.credit_alert(users, metrics_t, "a@x.com", "email.opened", at("2026-12-02"), now=THU)
        U.credit_alert(users, metrics_t, "a@x.com", "email.opened", at("2026-11-26"), now=THU)   # older, arrives later
        U.credit_alert(users, metrics_t, "a@x.com", "email.clicked", at("2026-11-27"), now=THU)
        row = users.get_item(Key={"email": "a@x.com"})["Item"]
        assert row["alert_days"] == {"2026-11-26", "2026-11-27", "2026-12-02"}
        assert row["last_alert_open_at"].startswith("2026-12-02")
        U.credit_alert(users, metrics_t, "nobody@x.com", "email.opened", at("2026-12-02"), now=THU)
        assert "Item" not in users.get_item(Key={"email": "nobody@x.com"})                     # no row made

    def test_backfill_once_from_stored_events(self, dynamodb_tables):
        import timeline
        users, metrics_t = dynamodb_tables.Table("test-users"), dynamodb_tables.Table("test-metrics")
        users.put_item(Item=person("a@x.com"))
        for i, (kind, acct, when) in enumerate([("weekly", "a@x.com", at("2026-11-20")), ("weekly", "a@x.com", at("2026-11-26")),
                                                ("verify", "a@x.com", at("2026-11-27")), ("weekly", "gone@x.com", at("2026-11-26"))]):
            metrics_t.put_item(Item={"pk": f"em#{i}", "kind": kind, "account": acct, "opened_at": when})
        assert timeline.backfill_alert_days(metrics_t) == {"alert_days": 1}
        assert users.get_item(Key={"email": "a@x.com"})["Item"]["alert_days"] == {"2026-11-20", "2026-11-26"}
        assert "Item" not in users.get_item(Key={"email": "gone@x.com"})
        assert timeline.backfill_alert_days(metrics_t) == {"alert_days": "done before"}

    def test_deploy_migration_runs_it(self, dynamodb_tables):
        import handler
        out = json.loads(handler.handler({"source": "history-migration"}, None)["body"])
        assert "alert_days" in out


# ── Daily deal fetch and deletions ───────────────────────────────────────────

@pytest.fixture
def S(dynamodb_tables, monkeypatch):
    monkeypatch.setitem(sys.modules, "resend", types.SimpleNamespace(api_key="", Emails=types.SimpleNamespace(send=lambda m: {"id": "x"})))
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.syspath_prepend(os.path.join(_ROOT, "scraper"))
    spec = importlib.util.spec_from_file_location("cw_scraper_main916", os.path.join(_ROOT, "scraper", "main.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def _deals(n=5):
    return [{"id": f"d{i}", "title": "Milk", "saving_type": "WeeklyAd", "valid_from": "11/25", "valid_thru": "12/1"}
            for i in range(n)]


class TestDailyFetch:
    def _today(self):
        sys.path.insert(0, _ROOT)
        from shared.usage import day_key
        return day_key(datetime.now(timezone.utc))

    def test_worker_adds_the_days_totals(self, S, monkeypatch, dynamodb_tables):
        monkeypatch.setattr(S, "fetch_deals_safely", lambda sid: (_deals(), ""))
        monkeypatch.setattr(S, "_should_send_ad", lambda sid, d: (True, "new ad"))
        monkeypatch.setattr(S, "match_deals_for_user", lambda d, i, m: [{"my_item": i[0]}])
        sent = []
        monkeypatch.setattr(S, "send_alert", lambda *a, **k: sent.append(a[0]))
        users = [{"email": "a@x.com", "email_verified": True, "prefs": {"store_id": "9", "items": ["milk"]}},
                 {"email": "me@x.com", "email_verified": True, "report_exclude": True, "prefs": {"store_id": "9", "items": ["kale"]}},
                 {"email": "b@x.com", "email_verified": True, "prefs": {"store_id": "9", "items": ["  ", ""]}}]
        S._store_worker({"store_id": "9", "users": users, "send_emails": True, "job_id": "20261125-120000"})
        monkeypatch.setattr(S, "fetch_deals_safely", lambda sid: ([], "Publix returned 0 deals"))
        S._store_worker({"store_id": "8", "users": users[:1], "send_emails": True, "job_id": "20261125-120000"})
        t = dynamodb_tables.Table("test-metrics")
        f = t.get_item(Key={"pk": f"fetch#{self._today()}"})["Item"]
        assert (int(f["stores"]), int(f["stores_failed"]), int(f["deals"]), int(f["emails_sent"]), int(f["users"])) == (1, 1, 5, 2, 4)
        assert sorted(sent) == ["a@x.com", "me@x.com"]                           # excluded accounts still get alerts
        run = t.get_item(Key={"pk": "run#2026-11-25"})["Item"]
        assert (int(run["users_with_list"]), int(run["users_matched"]), int(run["emails_sent"])) == (1, 1, 1)
        items = t.get_item(Key={"pk": "runitems#2026-11-25"})["Item"]
        assert "i:kale" not in items and int(items["i:milk"]) == 1

    def test_manual_scrape_is_not_the_daily_run(self, S, monkeypatch, dynamodb_tables):
        monkeypatch.setattr(S, "fetch_deals_safely", lambda sid: (_deals(), ""))
        S._store_worker({"store_id": "9", "users": [], "send_emails": False, "job_id": "20261125-120000"})
        assert "Item" not in dynamodb_tables.Table("test-metrics").get_item(Key={"pk": f"fetch#{self._today()}"})

    def test_report_shows_the_last_day(self, M):
        rows = [{"pk": "fetch#2026-12-03", "stores": 16, "stores_failed": 1, "deals": 36000, "emails_sent": 0, "users": 21},
                {"pk": "fetch#2026-11-26", "stores": 17, "deals": 38000, "emails_sent": 4},
                {"pk": "fetch#2026-11-25", "stores": 17, "deals": 38000, "emails_sent": 7, "stores_failed": 2}]
        m = build(M, [], rows)
        h = m["health"]
        assert h["last_fetch"] == {"day": "2026-12-03", "stores": 16, "failed": 1, "deals": 36000, "emails_sent": 0, "users": 21}
        assert h["fetch_days"] == 2 and h["fetch_days_failed"] == 1
        assert any("1 of 17 stores could not be fetched on 2026-12-03" in a["text"] for a in m["attention"])

    def test_stale_after_a_day_and_a_half(self, M):
        ok = build(M, [], scrapes=[{"started_at": (THU - timedelta(hours=26)).isoformat(), "errors": []}])
        assert not any("deal-fetch" in a["text"] for a in ok["attention"])
        late = build(M, [], scrapes=[{"started_at": (THU - timedelta(hours=40)).isoformat(), "errors": []}])
        assert any("daily job may not be running" in a["text"] for a in late["attention"])


class TestDeletions:
    def test_counted_per_day_and_not_for_test_accounts(self, dynamodb_tables, monkeypatch):
        import admin
        sys.path.insert(0, _ROOT)
        from shared.usage import day_key
        monkeypatch.setattr(admin, "get_admin_auth", lambda e: True)
        t = dynamodb_tables.Table("test-users")
        for e in ("a@x.com", "x+smoke@x.com"):
            t.put_item(Item=person(e))
        t.put_item(Item=person("me@x.com", report_exclude=True))
        for e in ("a@x.com", "x+smoke@x.com", "me@x.com", "never-existed@x.com"):
            admin.admin_delete_user({}, e)
        meta = t.get_item(Key={"email": "__meta__"}).get("Item") or {}
        assert int(meta.get("deleted_count") or 0) == 1
        day = dynamodb_tables.Table("test-metrics").get_item(Key={"pk": f"del#{day_key(datetime.now(timezone.utc))}"})["Item"]
        assert int(day["count"]) == 1

    def test_report_week_deletions(self, M):
        rows = [{"pk": "del#2026-11-27", "count": 2}, {"pk": "del#2026-12-02", "count": 5}, {"pk": "del#2026-11-20", "count": 1}]
        m = build(M, [], rows)
        assert (m["growth"]["deleted_7d"], m["growth"]["deleted_prev"], m["headline"]["deleted_7d"]) == (2, 1, 2)

    def test_cleanup_counts_the_same_way(self):
        src = open(os.path.join(_ROOT, "scraper", "main.py"), encoding="utf-8").read()
        assert 'if not excluded(u):' in src and '_add_day_count("del", {"count": 1})' in src


# ── Headline, lists and labels ───────────────────────────────────────────────

class TestHeadline:
    def test_alert_recipients_engaged(self, M):
        users = [person("a@x.com", last_seen_at=at("2026-11-27")), person("b@x.com"),
                 person("c@x.com", email_verified=False, last_seen_at=at("2026-11-27")),
                 person("d@x.com", prefs={"items": ["  "]})]
        h = build(M, users)["headline"]
        assert (h["recipients_engaged_7d"], h["recipients"], h["recipients_rate_7d"]) == (1, 2, 50)
        assert {"recipients", "recipients_engaged_7d", "recipients_rate_7d", "deleted_7d"} <= set(M.SNAP_FIELDS)

    def test_a_list_means_an_item(self, M):
        users = [person("a@x.com"), person("b@x.com", prefs={"items": [" ", ""]}), person("c@x.com", prefs={"items": []})]
        m = build(M, users)
        assert m["segments"]["with_list"] == 1 and m["segments"]["empty_list"] == 2
        assert m["funnel"][3]["step"] == "Added a list item" and m["funnel"][3]["count"] == 1

    def test_counts_of_one_are_hidden(self, M):
        users = [person("a@x.com", prefs={"items": ["milk", "eggs"]}), person("b@x.com", prefs={"items": ["milk", "jam"]}),
                 person("c@x.com", prefs={"store_name": "Publix at Weaverville Plaza, Weaverville, NC", "items": ["tea"]})]
        ls = build(M, users)["lists"]
        assert ls["popular_items"] == [{"item": "milk", "count": 2}] and ls["popular_singles"] == 3
        assert ls["by_geography"] == [{"location": "Asheville", "count": 2}] and ls["geography_singles"] == 1

    def test_opens_tracked_since(self, M):
        rows = [{"pk": "em#1", "kind": "weekly", "account": "a@x.com", "opened_at": at("2026-11-24")},
                {"pk": "em#2", "kind": "admin_report", "account": "(admin)", "opened_at": at("2026-11-01")}]
        assert build(M, [], rows)["usage"]["opens_since"].startswith("2026-11-24")


class TestEmailReport:
    def test_labels(self, M):
        import report
        rows = [{"pk": "run#2026-11-25", "stores": 10, "users_with_list": 17, "users_matched": 15, "matches_total": 150},
                {"pk": "fetch#2026-12-03", "stores": 17, "deals": 38000, "emails_sent": 0}]
        m = build(M, [person("a@x.com", last_seen_at=at("2026-11-27"))], rows)
        h = report.build_html(m, "https://cartwise.shopping")
        for needle in ("Ad week Nov 25 – Dec 1", "Alert recipients engaged", "1 / 1", "Report week",
                       "Users with list items checked", "17 stores, 38,000 deals", "Days with a deal fetch"):
            assert needle in h, needle
        t = report.build_text(m, "https://cartwise.shopping")
        assert "Ad week Nov 25 – Dec 1" in t and "Alert recipients engaged: 1 of 1" in t


class TestPages:
    js = open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read()
    html = open(os.path.join(_ROOT, "frontend", "index.html"), encoding="utf-8").read()

    def test_version(self):
        # v9.17: never below 9.16 (was a '9.16' prefix check)
        v = re.search(r"const APP_VERSION = '([\d.]+)';", self.js).group(1)
        assert tuple(int(x) for x in v.split(".")) >= (9, 16)

    def test_reports_labels(self):
        for needle in ("Alert recipients engaged", "thru last week", "Accounts deleted in the report week",
                       "Left out of reports", "Days with a deal fetch", "function rptBarsOnes", "with list items",
                       "Alert opens are recorded from", "Users with a list item"):
            assert needle in self.js, needle
        assert "Engaged this week" not in self.js and "of users with a list`" not in self.js

    def test_users_table(self):
        assert ">Notify To<" not in self.html                                    # folded into the Email cell
        assert "u.created_at?.slice(0,10)" not in self.js                       # UTC date, shown as the next day
        assert "function adminJoinedHtml" in self.js and "timeZone:'America/New_York'" in self.js
        assert "data-action=\"admin-report-exclude\"" in self.js and "action === 'admin-report-exclude'" in self.js

    def test_no_duplicate_columns(self, dynamodb_tables):
        import segments
        dup = {"created_at", "verify_emails"}
        assert not [k for k, v in segments.CATALOG.items() if v[3] and v[3][1] in dup]

    def test_print_and_scroll_css(self):
        assert "@media print" in self.html and ".adm-sidebar" in self.html[self.html.index("@media print"):]
        assert ".rpt-scroll{overflow-x:auto}" in self.html
