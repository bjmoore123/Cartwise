"""v9.17.5: New Year's week. The 12/26/2026 ad ran 12/26 to 1/1, but "1/1" was always read as Publix's
"no date" placeholder, so ~550 deals per store lost their end date and the 12 deals running to 1/12 or
1/13 set the email header. "1/1" is the placeholder only when it is on both ends of a deal."""
import os
import re
from datetime import date

import pytest

from shared import adweek, email_render
from shared.deal_parser import parse_deal

_ROOT = os.path.join(os.path.dirname(__file__), "..")
JS = open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read()
TODAY = date(2026, 12, 26)
AD = (date(2026, 12, 26), date(2027, 1, 1))


def _deals(n, vf, vt, kind="WeeklyAd"):
    return [parse_deal({"id": f"{kind}{vf}{vt}{i}", "title": f"Item {i}", "savingType": kind,
                        "wa_startDateFormatted": vf, "wa_endDateFormatted": vt}) for i in range(n)]


def _store_1546():
    """Weaverville Plaza's real counts from the 12/27 cache (same ad as the 12/26 email)."""
    return (_deals(728, "1/1", "1/1", "Tpr") + _deals(549, "12/26", "1/1")
            + _deals(117, "1/1", "1/1", "DigitalCoupon") + _deals(72, "12/16", "12/31")
            + _deals(11, "12/26", "1/12") + _deals(8, "12/26", "1/1", "Stacked")
            + _deals(1, "12/26", "1/12", "Stacked"))


def _store_681():
    """Holmes Beach's real counts from the 12/27 cache."""
    return (_deals(580, "1/1", "1/1", "Tpr") + _deals(528, "12/26", "1/1")
            + _deals(100, "1/1", "1/1", "DigitalCoupon") + _deals(72, "12/17", "1/1")
            + _deals(11, "12/26", "1/13") + _deals(8, "12/26", "1/1", "Stacked")
            + _deals(1, "12/26", "1/13", "Stacked"))


def _match(vf, vt, title="Fresh Express Salad Blends"):
    d = parse_deal({"id": "m", "title": title, "savingType": "WeeklyAd", "savings": "Buy 1 Get 1 FREE",
                    "wa_startDateFormatted": vf, "wa_endDateFormatted": vt})
    return dict(d, my_item="salad", deal_name=title)


def test_version():
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 17, 5)


@pytest.mark.parametrize("store", [_store_1546, _store_681])
def test_new_year_ad_ends_january_1(store):
    deals = store()
    assert adweek.window(deals, TODAY) == AD
    assert adweek.window(deals, date(2026, 12, 27)) == AD
    assert adweek.window(deals, date(2027, 1, 1)) == AD           # read again after the year turns
    assert adweek.span(adweek.window(deals, TODAY)) == "Sat 12/26 – Fri 1/1"


def test_dates_tells_january_1_from_the_placeholder():
    def dates(vf, vt):
        return adweek.dates({"valid_from": vf, "valid_thru": vt}, TODAY)
    assert dates("12/26", "1/1") == AD
    assert dates("12/26", "01/01") == AD
    assert dates("1/1", "1/7") == (date(2027, 1, 1), date(2027, 1, 7))
    for vf, vt in (("1/1", "1/1"), ("01/01", "01/01"), ("1/1", ""), ("", "1/1"), (None, None), ("1/1", "TBD")):
        assert dates(vf, vt) == (None, None)
    assert dates("12/26", "") == (date(2026, 12, 26), None)       # a missing end stays unknown


def test_undated_deals_never_make_a_window():
    assert adweek.window(_deals(50, "1/1", "1/1", "Tpr") + _deals(50, "1/1", "1/1", "DigitalCoupon"), TODAY) is None
    assert adweek.window(_deals(5, "12/26", ""), TODAY) is None   # no end date: no header, not a guess


def test_ad_starting_january_1():
    deals = _deals(30, "1/1", "1/6") + _deals(5, "12/24", "1/6") + _deals(50, "1/1", "1/1", "Tpr")
    assert adweek.window(deals, date(2027, 1, 1)) == (date(2027, 1, 1), date(2027, 1, 6))


def test_ordinary_and_christmas_weeks_unchanged():
    for vf, vt, today, win in (
            ("12/2", "12/8", date(2026, 12, 2), (date(2026, 12, 2), date(2026, 12, 8))),       # Wednesday
            ("12/3", "12/9", date(2026, 12, 3), (date(2026, 12, 3), date(2026, 12, 9))),       # Thursday
            ("12/17", "12/25", date(2026, 12, 17), (date(2026, 12, 17), date(2026, 12, 24)))):  # Christmas
        assert adweek.window([dict(d, valid_thru=adweek.open_thru(vt, today)) for d in _deals(20, vf, vt)]
                             + _deals(40, "1/1", "1/1", "Tpr"), today) == win


def test_email_header_and_rows():
    win = adweek.window(_store_1546(), TODAY)
    matches = [_match("12/26", "1/1")]
    assert "(Sat 12/26 – Fri 1/1)" in email_render.subject_line(matches, TODAY, ad=win)
    html = email_render.build_html(matches, "1546", "Weaverville Plaza", ad=win)
    text = email_render.build_text(matches, "Weaverville Plaza", ad=win)
    assert "Sat 12/26 – Fri 1/1" in html and "Sat 12/26 – Fri 1/1" in text
    assert "1/12" not in html and "1/12" not in text
    assert "Valid 12/26" not in html and "valid 12/26" not in text   # same dates as the header


def test_rows_with_other_dates_show_them():
    for vf, vt in (("12/26", "1/12"), ("12/17", "1/1")):          # the second had no dates before v9.17.5
        m = [_match(vf, vt)]
        assert f"Valid {vf} – {vt}" in email_render.build_html(m, "681", "Holmes Beach", ad=AD)
        assert f"valid {vf} – {vt}" in email_render.build_text(m, "Holmes Beach", ad=AD)
    tpr = [dict(_match("1/1", "1/1"), saving_type="Tpr")]
    assert "Valid 1/1" not in email_render.build_html(tpr, "681", "Holmes Beach", ad=AD)
