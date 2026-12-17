"""v9.17.4: Christmas week. Publix dated ~400 of a store's ad deals through 12/25 and ~310 through
12/24, so the Dec 16 email header said "through Thu 12/25" while some rows said 12/24, and every
Publix is closed Christmas Day. A deal dated through a closed day now ends the day before."""
import os
import re
from datetime import date

from shared import adweek, email_render
from shared.deal_parser import parse_deal

_ROOT = os.path.join(os.path.dirname(__file__), "..")
JS = open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read()
TODAY = date(2026, 12, 17)


def test_version():
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 17, 4)


def test_closed_days():
    assert adweek.closed(date(2026, 12, 25))
    assert adweek.closed(date(2026, 11, 26))           # Thanksgiving 2026
    assert adweek.closed(date(2027, 11, 25))           # Thanksgiving 2027
    assert adweek.closed(date(2026, 4, 5))             # Easter 2026
    assert adweek.closed(date(2027, 3, 28))            # Easter 2027
    for open_day in (date(2026, 12, 24), date(2026, 12, 26), date(2026, 11, 19), date(2026, 4, 6)):
        assert not adweek.closed(open_day)


def test_open_thru_formats():
    assert adweek.open_thru("12/25", TODAY) == "12/24"
    assert adweek.open_thru("12/24", TODAY) == "12/24"
    assert adweek.open_thru("12/25/2026", TODAY) == "12/24/2026"
    assert adweek.open_thru("2026-12-25", TODAY) == "2026-12-24"
    assert adweek.open_thru("Dec 25, 2026", TODAY) == "Dec 24, 2026"
    assert adweek.open_thru("11/26", date(2026, 11, 20)) == "11/25"
    for keep in ("1/1", "", None, "12/31"):            # placeholders and ordinary days untouched
        assert adweek.open_thru(keep, TODAY) == keep


def test_parse_deal_shortens_christmas():
    d = parse_deal({"id": "1", "title": "Ham", "savingType": "WeeklyAd",
                    "wa_startDateFormatted": "12/17", "wa_endDateFormatted": "12/25"})
    assert (d["valid_from"], d["valid_thru"]) == ("12/17", "12/24")
    # re-parsing a cached deal (the API does this on every read) is stable
    assert parse_deal(d)["valid_thru"] == "12/24"
    tpr = parse_deal({"id": "2", "title": "Milk", "savingType": "Tpr",
                      "wa_startDateFormatted": "1/1", "wa_endDateFormatted": "1/1"})
    assert tpr["valid_thru"] == "1/1"


def _store_week():
    """The real 12/17 split at Holmes Beach (store 681), scaled down."""
    raw = ([{"id": f"a{i}", "title": f"A{i}", "savingType": "WeeklyAd", "wa_startDateFormatted": "12/17",
             "wa_endDateFormatted": "12/25"} for i in range(40)]
           + [{"id": f"b{i}", "title": f"B{i}", "savingType": "WeeklyAd", "wa_startDateFormatted": "12/17",
               "wa_endDateFormatted": "12/24"} for i in range(31)])
    return [parse_deal(d) for d in raw]


def test_header_and_rows_agree():
    deals = _store_week()
    win = adweek.window(deals, TODAY)
    assert win == (date(2026, 12, 17), date(2026, 12, 24))
    assert adweek.span(win) == "Thu 12/17 – Thu 12/24"
    matches = [dict(d, my_item="ham", deal_name=d["title"]) for d in (deals[0], deals[-1])]
    assert "Thu 12/24" in email_render.subject_line(matches, TODAY, ad=win)
    html = email_render.build_html(matches, "681", "Holmes Beach", ad=win)
    text = email_render.build_text(matches, "Holmes Beach", ad=win)
    assert "12/25" not in html and "12/25" not in text
    assert "Valid 12/17" not in html and "valid 12/17" not in text    # no row repeats the ad's dates
