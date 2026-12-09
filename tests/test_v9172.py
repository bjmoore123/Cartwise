"""v9.17.2: user-facing text no longer says alerts come "every Wednesday". Since v9.15 a store's
alert goes out the morning its new ad starts, which is Wednesday at some stores and Thursday at others."""
import os
import re

_ROOT = os.path.join(os.path.dirname(__file__), "..")
JS = open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read()
HTML = open(os.path.join(_ROOT, "frontend", "index.html"), encoding="utf-8").read()
PREFS = open(os.path.join(_ROOT, "lambda", "prefs.py"), encoding="utf-8").read()


def test_version():
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 17, 2)


def test_no_every_wednesday_left_for_users():
    for text in (HTML, JS, PREFS):
        assert "every wednesday" not in text.lower()
    assert "usually on Wednesday" not in PREFS


def test_welcome_names_both_days():
    i = HTML.index('id="wlc-step-0"')
    welcome = HTML[i:HTML.index('id="wlc-step-2"')]
    assert welcome.count("Wednesday or Thursday") == 2


def test_schedule_hint_says_daily_refresh():
    i = HTML.index('id="sched-time"')
    block = HTML[i:i + 600]
    assert "Wednesday or Thursday" in block
    assert "Deals refresh every morning" in block and "once per ad" in block


def test_label_uses_store_ad_day():
    body = JS[JS.index("function weeklyRunLabel"):JS.index("function setSchedLabel")]
    assert "Wednesday: 3, Thursday: 4" in JS
    assert "Wednesday or Thursday" in body           # fallback when the day is unknown
    assert "mornings at about" in body
    assert "getUTCDay" not in body                   # no longer pinned to Wednesday


def test_label_refreshed_when_deals_load():
    i = JS.index("adDayNoticeMaybe(wa);   // v9.15")
    assert "setSchedLabel(_adWeekday(wa && wa.valid_from));" in JS[i:i + 200]
    assert "document.addEventListener('DOMContentLoaded', () => setSchedLabel(''));" in JS


def test_label_set_with_textcontent():
    body = JS[JS.index("function setSchedLabel"):]
    body = body[:body.index("}") + 1]
    assert "textContent" in body and "innerHTML" not in body   # store names aren't HTML-escaped here


def test_test_email_names_both_days():
    assert PREFS.count("(Wednesday or Thursday") == 2
