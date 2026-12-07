"""v9.17: how to import a Publix list — a web guide with screenshots, linked from the welcome
tour and My List, and the same steps as an email (shared/email_import.py)."""
import os
import re

import pytest

from shared import email_import as EI

_ROOT = os.path.join(os.path.dirname(__file__), "..")


def _read(*parts):
    return open(os.path.join(_ROOT, *parts), encoding="utf-8").read()


GUIDE = _read("frontend", "import-guide.html")
HTML = _read("frontend", "index.html")
JS = _read("frontend", "app.js")
DEPLOY = _read("deploy.sh")
SHOTS = [f"publix-step{i}.png" for i in range(1, 6)]


def test_version():
    # v9.17.1: never below 9.17
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 17)


# ── the guide page ────────────────────────────────────────────────────────────
def test_guide_has_six_steps_and_every_screenshot():
    assert GUIDE.count("<li>\n      <h2>") == 6
    for s in SHOTS:
        assert f'src="guide/{s}"' in GUIDE
        assert os.path.exists(os.path.join(_ROOT, "frontend", "guide", s))


def test_guide_images_have_alt_and_real_sizes():
    Image = pytest.importorskip("PIL.Image")
    for m in re.finditer(r'<img src="guide/([^"]+)" width="(\d+)" height="(\d+)" alt="([^"]+)"', GUIDE):
        w, h = Image.open(os.path.join(_ROOT, "frontend", "guide", m.group(1))).size
        assert (int(m.group(2)), int(m.group(3))) == (w, h), m.group(1)
    assert len(re.findall(r'<img src="guide/', GUIDE)) == 5


def test_guide_gives_the_inbound_address_and_sender_rule():
    assert "cartwise@minaushii.resend.app" in GUIDE
    assert "sign in to Cartwise with" in GUIDE


def test_guide_follows_csp_rules():
    # no scripts and no inline handlers; CSP meta present
    assert "<script" not in GUIDE and not re.search(r"\son[a-z]+=", GUIDE)
    assert "Content-Security-Policy" in GUIDE and "script-src 'self'" in GUIDE


def test_screenshots_show_no_real_address():
    # the cleaned step 5 has you@example.com drawn over the real address; nothing personal in the files
    for s in SHOTS:
        raw = open(os.path.join(_ROOT, "frontend", "guide", s), "rb").read()
        assert b"@gmail" not in raw and b"moore" not in raw


# ── links in the app ──────────────────────────────────────────────────────────
def test_welcome_tour_links_to_guide():
    i = HTML.index('id="wlc-step-1"')
    step = HTML[i:HTML.index('id="wlc-step-2"')]
    assert 'href="import-guide.html" target="_blank" rel="noopener"' in step


def test_email_a_list_card_links_to_guide():
    i = HTML.index("📧 Email a List")
    card = HTML[i:i + 2000]
    assert 'href="import-guide.html" target="_blank" rel="noopener"' in card


# ── deploy uploads the page and images ────────────────────────────────────────
def test_deploy_uploads_guide():
    loop = DEPLOY[DEPLOY.index("for asset in favicon.ico"):DEPLOY.index("done", DEPLOY.index("for asset in favicon.ico"))]
    assert "import-guide.html" in loop
    for s in SHOTS:
        assert f"guide/{s}" in loop
    assert '*.html) ctype="text/html"; cache="no-cache"' in loop


# ── the email ─────────────────────────────────────────────────────────────────
def _mail(**kw):
    return EI.list_import_email(inbound_addr="cartwise@minaushii.resend.app",
                                site="https://staging.cartwise.shopping", **kw)


def test_email_has_six_steps_and_hosted_screenshots():
    subj, html, text = _mail()
    assert subj
    for s in SHOTS:
        assert f'src="https://staging.cartwise.shopping/guide/{s}"' in html
    for n in range(1, 7):
        assert f"\n{n}. " in "\n" + text or f"{n}. " in text


def test_email_images_fit_the_card():
    _s, html, _t = _mail()
    for w in re.findall(r'<img src="[^"]*/guide/[^"]+" width="(\d+)"', html):
        assert int(w) <= EI.IMG_MAX_W


def test_email_links_to_guide_and_names_the_inbound_address():
    _s, html, text = _mail()
    assert "https://staging.cartwise.shopping/import-guide.html" in html
    assert "https://staging.cartwise.shopping/import-guide.html" in text
    assert 'href="mailto:cartwise@minaushii.resend.app"' in html
    assert "cartwise@minaushii.resend.app" in text


def test_email_names_the_account_address_when_given():
    _s, html, text = _mail(account_email="pat@example.com")
    assert 'href="mailto:pat@example.com"' in html
    assert "pat@example.com" in text and "&#8204;" not in text


def test_email_unsubscribe_link_when_given():
    _s, html, text = _mail(unsub_url="https://api.example/unsub?t=x")
    assert "https://api.example/unsub?t=x" in html and "https://api.example/unsub?t=x" in text


# ── v9.17: who gets the list-import email, and only once ──────────────────────
import importlib.util  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
import types  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

T0 = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)


@pytest.fixture
def mail(monkeypatch):
    sent = []

    def _send(m):
        sent.append(m)
        return {"id": f"m{len(sent)}"}
    monkeypatch.setitem(sys.modules, "resend", types.SimpleNamespace(api_key="", Emails=types.SimpleNamespace(send=_send)))
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    return sent


@pytest.fixture
def scraper(dynamodb_tables, mail, monkeypatch):
    monkeypatch.syspath_prepend(os.path.join(_ROOT, "scraper"))
    sys.modules.pop("scraper", None)
    spec = importlib.util.spec_from_file_location("cw_scraper_main917", os.path.join(_ROOT, "scraper", "main.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    dynamodb_tables.Table("test-users").put_item(Item={"email": "__meta__", mod.LIST_IMPORTS_FLAG: "2026-12-01"})
    yield mod
    sys.modules.pop("scraper", None)


def _person(ddb, email, items=1, days_ago=10, verified=True, **extra):
    item = {"email": email, "created_at": (T0 - timedelta(days=days_ago)).isoformat(),
            "prefs": {"email_enabled": True, "items": [f"item{i}" for i in range(items)]}, **extra}
    if verified is not None:
        item["email_verified"] = verified
    ddb.Table("test-users").put_item(Item=item)


def _to(mail):
    return sorted(m["to"][0] for m in mail)


class TestListImportEmail:
    def test_sent_once_to_a_small_list(self, scraper, mail, dynamodb_tables):
        _person(dynamodb_tables, "a@x.com", items=1)
        for day in range(5):
            scraper.send_list_import_emails(now=T0 + timedelta(days=day))
        assert _to(mail) == ["a@x.com"]
        m = mail[0]
        assert m["subject"] == "Fill your Cartwise list from your Publix purchases"
        assert {t["name"]: t["value"] for t in m["tags"]}["kind"] == "list_import"
        row = dynamodb_tables.Table("test-users").get_item(Key={"email": "a@x.com"})["Item"]
        assert row["list_import_email_at"]

    def test_four_items_yes_five_no(self, scraper, mail, dynamodb_tables):
        _person(dynamodb_tables, "four@x.com", items=4)
        _person(dynamodb_tables, "five@x.com", items=5)
        _person(dynamodb_tables, "none@x.com", items=0)
        scraper.send_list_import_emails(now=T0)
        assert _to(mail) == ["four@x.com", "none@x.com"]

    def test_never_to_someone_who_imported(self, scraper, mail, dynamodb_tables):
        _person(dynamodb_tables, "imp@x.com", items=1, list_imported_at="2026-10-01T00:00:00+00:00")
        scraper.send_list_import_emails(now=T0)
        assert mail == []

    def test_skips_unverified_unsubscribed_bounced_and_test_accounts(self, scraper, mail, dynamodb_tables):
        _person(dynamodb_tables, "unv@x.com", verified=False)
        _person(dynamodb_tables, "legacy@x.com", verified=None)             # no flag = verified (pre-v9)
        _person(dynamodb_tables, "b@x.com", email_bounced_at="2026-11-01")
        _person(dynamodb_tables, "me+smoke@x.com")
        _person(dynamodb_tables, "ex@x.com", report_exclude=True)
        dynamodb_tables.Table("test-users").put_item(Item={
            "email": "off@x.com", "email_verified": True, "created_at": (T0 - timedelta(days=10)).isoformat(),
            "prefs": {"email_enabled": False, "items": []}})
        scraper.send_list_import_emails(now=T0)
        assert _to(mail) == ["legacy@x.com"]

    def test_waits_three_days_after_sign_up(self, scraper, mail, dynamodb_tables):
        _person(dynamodb_tables, "new@x.com", days_ago=0)
        sent_on = []
        for day in range(6):
            before = len(mail)
            scraper.send_list_import_emails(now=T0 + timedelta(days=day))
            if len(mail) > before:
                sent_on.append(day)
        assert sent_on == [3]

    def test_waits_for_the_deploy_backfill(self, scraper, mail, dynamodb_tables):
        dynamodb_tables.Table("test-users").delete_item(Key={"email": "__meta__"})
        _person(dynamodb_tables, "a@x.com")
        assert scraper.send_list_import_emails(now=T0)["waiting"] is True
        assert mail == []

    def test_failed_send_is_retried_next_day(self, scraper, mail, dynamodb_tables, monkeypatch):
        _person(dynamodb_tables, "a@x.com")
        def boom(m):
            raise RuntimeError("resend down")
        monkeypatch.setattr(scraper.resend.Emails, "send", boom)
        assert scraper.send_list_import_emails(now=T0)["failed"] == 1
        row = dynamodb_tables.Table("test-users").get_item(Key={"email": "a@x.com"})["Item"]
        assert "list_import_email_at" not in row
        monkeypatch.setattr(scraper.resend.Emails, "send", lambda m: mail.append(m) or {"id": "x"})
        scraper.send_list_import_emails(now=T0 + timedelta(days=1))
        assert _to(mail) == ["a@x.com"]

    def test_email_names_the_account_and_has_unsubscribe(self, scraper, mail, dynamodb_tables):
        _person(dynamodb_tables, "a@x.com")
        scraper.send_list_import_emails(now=T0)
        assert 'href="mailto:a@x.com"' in mail[0]["html"]
        assert "/guide/publix-step3.png" in mail[0]["html"] and "/import-guide.html" in mail[0]["text"]

    def test_daily_job_runs_it(self, scraper, mail, dynamodb_tables):
        out = json.loads(scraper.handler({"source": "verify-reminders"}, None)["body"])
        assert "verify_reminders" in out and "list_import" in out


class TestImportMarker:
    def test_inbound_marks_the_account(self):
        src = _read("lambda", "inbound.py")
        assert "list_imported_at = if_not_exists(list_imported_at, :now)" in src
        assert "ADD list_imports :one" in src

    def test_backfill_from_logs_once(self, dynamodb_tables):
        import timeline
        users, logs = dynamodb_tables.Table("test-users"), dynamodb_tables.Table("test-app-logs")
        users.put_item(Item={"email": "a@x.com"})
        for i, (who, ts) in enumerate([("a@x.com", "2026-11-20T10:00:00+00:00"), ("a@x.com", "2026-11-10T10:00:00+00:00"),
                                       ("gone@x.com", "2026-11-12T00:00:00+00:00")]):
            logs.put_item(Item={"log_id": f"l{i}", "ts": ts, "action": "inbound-list-imported", "user": who})
        logs.put_item(Item={"log_id": "other", "ts": "2026-11-01", "action": "inbound-no-from", "user": "b@x.com"})
        assert timeline.backfill_list_imports() == {"list_imports": 1}
        assert users.get_item(Key={"email": "a@x.com"})["Item"]["list_imported_at"] == "2026-11-10T10:00:00+00:00"
        assert "Item" not in users.get_item(Key={"email": "gone@x.com"})
        assert timeline.backfill_list_imports() == {"list_imports": "done before"}

    def test_deploy_migration_runs_it(self, dynamodb_tables):
        import handler
        out = json.loads(handler.handler({"source": "history-migration"}, None)["body"])
        assert "list_imports" in out

    def test_flag_names_match(self, dynamodb_tables):
        import timeline
        assert f'LIST_IMPORTS_FLAG     = "{timeline.LIST_IMPORTS_FLAG}"' in _read("scraper", "main.py")


def test_mail_kind_label():
    from shared import mailmeta
    assert "list_import" in mailmeta.KINDS and mailmeta.KIND_LABELS["list_import"] == "List-import guide"
    assert mailmeta.kind_from_subject("Fill your Cartwise list from your Publix purchases") == "list_import"


def test_preview_sends_and_changes_nothing(scraper, mail, dynamodb_tables):
    _person(dynamodb_tables, "a@x.com")
    _person(dynamodb_tables, "big@x.com", items=9)
    out = scraper.send_list_import_emails(now=T0, dry_run=True)
    assert out == {"would_send": 1, "accounts": ["a@x.com"]}
    assert mail == [] and "list_import_email_at" not in dynamodb_tables.Table("test-users").get_item(Key={"email": "a@x.com"})["Item"]
    body = json.loads(scraper.handler({"source": "list-import-preview"}, None)["body"])
    assert "would_send" in body and mail == []


def test_scan_uses_a_placeholder_for_the_reserved_word_items():
    # moto accepts "prefs.items"; real DynamoDB rejects it (found by the staging preview)
    src = _read("scraper", "main.py")
    job = src[src.index("def send_list_import_emails"):src.index("def handler(")]
    assert "prefs.#it" in job and '{"#it": "items"}' in job and "prefs.items" not in job


class TestOnlyCurrentlyUnsubscribedAreSkipped:
    T = "2026-11-01T00:00:00+00:00"

    def _off(self, ddb, email, **extra):
        ddb.Table("test-users").put_item(Item={
            "email": email, "email_verified": True, "created_at": (T0 - timedelta(days=10)).isoformat(),
            "prefs": {"email_enabled": False, "items": []}, **extra})

    def test_unsubscribed_now_is_skipped_whatever_the_way(self, scraper, mail, dynamodb_tables):
        T = self.T
        _person(dynamodb_tables, "ok@x.com")
        self._off(dynamodb_tables, "link@x.com", unsubscribed_at=T, alerts_off_at=T, alerts_off_via="unsubscribe link")
        self._off(dynamodb_tables, "spam@x.com", complained_at=T, unsubscribed_at=T, alerts_off_at=T)
        self._off(dynamodb_tables, "settings@x.com", alerts_off_at=T, alerts_off_via="settings")
        self._off(dynamodb_tables, "old@x.com")                      # off, from before the dates were kept
        scraper.send_list_import_emails(now=T0)
        assert _to(mail) == ["ok@x.com"]

    def test_resubscribed_people_get_it(self, scraper, mail, dynamodb_tables):
        T = self.T
        _person(dynamodb_tables, "back@x.com", unsubscribed_at=T, alerts_off_at=T, alerts_on_at=T)
        _person(dynamodb_tables, "spamback@x.com", complained_at=T, unsubscribed_at=T, alerts_off_at=T, alerts_on_at=T)
        _person(dynamodb_tables, "toggled@x.com", alerts_off_at=T, alerts_on_at=T)
        scraper.send_list_import_emails(now=T0)
        assert _to(mail) == ["back@x.com", "spamback@x.com", "toggled@x.com"]

    def test_real_unsubscribe_link_blocks_it_until_alerts_are_back_on(self, scraper, mail, dynamodb_tables):
        import prefs
        from shared import unsub
        _person(dynamodb_tables, "u@x.com")
        tok = unsub.token(prefs.UNSUB_SECRET, "u@x.com")         # the same token the email links carry
        prefs.unsubscribe({"queryStringParameters": {"email": "u@x.com", "token": tok},
                           "requestContext": {"http": {"method": "POST"}}, "headers": {}})
        scraper.send_list_import_emails(now=T0)
        assert mail == []
        dynamodb_tables.Table("test-users").update_item(Key={"email": "u@x.com"},
                                                       UpdateExpression="SET prefs.email_enabled = :t",
                                                       ExpressionAttributeValues={":t": True})
        scraper.send_list_import_emails(now=T0 + timedelta(days=1))
        assert _to(mail) == ["u@x.com"]


def test_wording_is_about_purchase_history_not_online_shopping():
    # in-store purchases show up too when you give your phone number at checkout
    assert "Shop at Publix online?" not in HTML
    assert "import your purchase history from your Publix.com account" in HTML
    assert "phone number at" in " ".join(GUIDE.split())
    _s, html, text = _mail()
    assert "phone number at checkout" in html and "phone number at checkout" in text
