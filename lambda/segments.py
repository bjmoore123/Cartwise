"""lambda/segments.py — groups of users, defined once (v9.14).

Every clickable number on Admin → Reports is the size of one of these groups, and clicking
it lists exactly the accounts tagged with that group on Admin → Users. Both come from
tags() below, so a count and its list can't disagree.

Pure functions over one account row and `now`; no AWS.

v9.16: the "_7" groups are the report week (the last full ad week, Wednesday to Tuesday,
usage.report_window) when tags() is given that window, as Reports, Users and the timeline do.
Without one they are the last 7 days, as before. Accounts left out of reports (usage.excluded)
are in one group only: "excluded".
"""
from datetime import datetime, timedelta

from shared.usage import parse, day_key, excluded, window_days, report_window

# key: (group, label, help, extra column for the Users list: (header, field) or None)
CATALOG = {
    # How people use Cartwise
    "use_both_7":   ("Usage", "Email and site, report week", "Opened a weekly alert and used the site", None),
    "use_email_7":  ("Usage", "Email only, report week", "Opened or clicked a weekly alert; no site use", ("Last alert opened", "last_alert_open_at")),
    "use_site_7":   ("Usage", "Site only, report week", "Used the site; no alert opened", ("Last on the site", "site_last")),
    "use_none_7":   ("Usage", "Not seen, report week", "No site use and no alert opened", None),
    "engaged_7":    ("Usage", "Engaged, report week", "Opened a weekly alert or used the site", None),
    "use_both_30":  ("Usage", "Email and site, last 30 days", "Opened a weekly alert and used the site", None),
    "use_email_30": ("Usage", "Email only, last 30 days", "Opened or clicked a weekly alert; no site use", ("Last alert opened", "last_alert_open_at")),
    "use_site_30":  ("Usage", "Site only, last 30 days", "Used the site; no alert opened", ("Last on the site", "site_last")),
    "use_none_30":  ("Usage", "Not seen, last 30 days", "No site use and no alert opened", None),
    "engaged_30":   ("Usage", "Engaged, last 30 days", "Opened a weekly alert or used the site", None),
    "recipient_unengaged_30": ("Usage", "Alert recipients not seen in 30 days",
                               "Getting weekly alerts but no open and no site use", None),
    "dormant_60":   ("Usage", "Not seen for 60+ days", "Account older than 60 days; no site use or alert opened in 60 days", None),
    # Email
    "alerts_off":   ("Email", "Alerts turned off", "Unsubscribed, turned off in Notifications, by an admin, or after a spam complaint",
                     ("Turned off", "alerts_off")),
    "unsub_7":      ("Email", "Alerts turned off in the report week", "Unsubscribe link, Notifications, admin or spam complaint", ("Turned off", "alerts_off")),
    "spam":         ("Email", "Marked an email as spam", "Unsubscribed automatically", ("Marked as spam", "complained_at")),
    "spam_7":       ("Email", "Marked as spam in the report week", "Unsubscribed automatically", ("Marked as spam", "complained_at")),
    "bounced":      ("Email", "Address bounced", "Resend reported a permanent bounce", ("Bounced", "email_bounced_at")),
    "alert_recipient": ("Email", "Getting weekly alerts", "Verified, alerts on, store and list set", None),
    # Verification
    "unverified":           ("Verification", "Unverified", "Email address not verified", None),
    "unverified_new_30":    ("Verification", "Signed up in 30 days, still unverified", "", None),
    "unverified_reminding": ("Verification", "Unverified, reminders still going", "One reminder a week, 4 in all", ("Reminders sent", "verify_reminders")),
    "unverified_finished":  ("Verification", "Unverified after all 4 reminders", "The last link has expired", ("Last reminder", "last_verify_reminder_at")),
    "unverified_no_email":  ("Verification", "Unverified, no verification email on record", "", None),
    "unverified_unsub":     ("Verification", "Unverified and unsubscribed", "", ("Turned off", "alerts_off")),
    # Setup (each funnel step's drop-off)
    "new_7":        ("Setup", "Signed up in the report week", "", None),
    "stop_verify":  ("Setup", "Stopped before verifying", "Signed up, not verified", None),
    "stop_store":   ("Setup", "Stopped before choosing a store", "Verified, no store", None),
    "stop_list":    ("Setup", "Stopped before adding a list item", "Verified, store chosen, no list items", None),
    "stop_alerts":  ("Setup", "Has list items, alerts off", "Verified, store and list items set, alerts turned off", ("Turned off", "alerts_off")),
    "no_store":     ("Setup", "No store", "", None),
    "empty_list":   ("Setup", "No list items", "", None),
    "history_gaps": ("Data", "History incomplete", "Some history before tracking started was not recorded", ("Missing", "history_gaps")),
    "excluded":     ("Data", "Left out of reports", "Admin or test account (switched off in Users, or a +smoke / +test address); not counted on Reports", None),
    # v9.14.2: the rest of the Reports numbers that count people
    "verified":           ("Verification", "Verified", "Email address verified", None),
    "verified_24h_30":    ("Verification", "Signed up in 30 days, verified within 24 hours", "", ("Verified", "verified_at")),
    "verified_7d_30":     ("Verification", "Signed up in 30 days, verified within 7 days", "", ("Verified", "verified_at")),
    "verified_unknown_30": ("Verification", "Signed up in 30 days, verified, time not recorded",
                            "Verified before v9.12 started recording the time", None),
    "signed_in_7":        ("Usage", "Signed in, last 7 days", "Entered their PIN in the last 7 days (rolling, not the report week)", ("Last sign-in", "last_login")),
    "signed_in_30":       ("Usage", "Signed in, last 30 days", "Entered their PIN in the last 30 days", ("Last sign-in", "last_login")),
    "never_signed_in":    ("Usage", "No sign-in on record", "", None),
    "recipient_engaged_7":  ("Usage", "Alert recipients engaged, report week", "Getting weekly alerts and opened one or used the site", None),
    "recipient_engaged_30": ("Usage", "Alert recipients engaged, last 30 days", "Getting weekly alerts and opened one or used the site", None),
    "reach_store":        ("Setup", "Verified and chose a store", "", None),
    "reach_list":         ("Setup", "Verified, store chosen and a list item", "", None),
    "with_list":          ("Setup", "Has a list item", "At least one item on the list", None),
    "new_30":             ("Setup", "Signed up in the last 30 days", "", None),
}
GROUPS = ("Usage", "Email", "Verification", "Setup", "Data")


def verified(u) -> bool:
    return u.get("email_verified") is not False


def alerts_on(u) -> bool:
    return (u.get("prefs") or {}).get("email_enabled", True) is not False


def site_last(u):
    ds = [d for d in (parse(u.get("last_seen_at")), parse(u.get("last_login"))) if d]
    return max(ds) if ds else None


def mail_last(u):
    ds = [d for d in (parse(u.get("last_alert_open_at")), parse(u.get("last_alert_click_at"))) if d]
    return max(ds) if ds else None


def route(u, now, days: int) -> str:
    """'both' | 'email' | 'site' | 'none' for the last `days` days."""
    cut = now - timedelta(days=days)
    s, m = site_last(u), mail_last(u)
    s_on, m_on = bool(s and s >= cut), bool(m and m >= cut)
    return "both" if s_on and m_on else "site" if s_on else "email" if m_on else "none"


def has_list(p: dict) -> bool:
    """At least one real item (blank strings don't count). Used everywhere a list is checked."""
    return any(isinstance(i, str) and i.strip() for i in (p.get("items") or []))


def route_in(u, start, end) -> str:
    """v9.16: like route(), for a past window [start, end). The days kept on the account
    (site_day_list, alert_days) say whether it was used then, even if it has been used since."""
    days = set(window_days(start, end))

    def _hit(day_list, last):
        return bool(days & set(day_list or [])) or bool(last and start <= last < end)
    s_on = _hit(u.get("site_day_list"), site_last(u))
    m_on = _hit(u.get("alert_days"), mail_last(u))
    return "both" if s_on and m_on else "site" if s_on else "email" if m_on else "none"


def recipient(u) -> bool:
    p = u.get("prefs") or {}
    return verified(u) and bool(p.get("store_id")) and has_list(p) and alerts_on(u)


def reminders_finished(u, now) -> bool:
    if int(u.get("verify_reminders") or 0) < 4:
        return False
    last = parse(u.get("last_verify_reminder_at"))
    return bool(last and now - last >= timedelta(days=7))


def alerts_off_at(u):
    """When alerts were turned off, best record available."""
    return parse(u.get("alerts_off_at")) or parse(u.get("unsubscribed_at")) or parse(u.get("complained_at"))


def tags(u: dict, now, win=None) -> list:
    """Every group this account belongs to. win = (start, end) of the report week (v9.16);
    None = the last 7 days."""
    if not u.get("email") or u.get("email") == "__meta__":
        return []
    if excluded(u):                                   # v9.16: in no report group
        return ["excluded"]
    out = []
    p = u.get("prefs") or {}
    created = parse(u.get("created_at"))
    w_start, w_end = win if win else (now - timedelta(days=7), None)

    def _in_week(d):
        return bool(d and d >= w_start and (w_end is None or d < w_end))
    r7 = route_in(u, *win) if win else route(u, now, 7)
    for days in (7, 30):
        r = r7 if days == 7 else route(u, now, days)
        out.append({"both": f"use_both_{days}", "email": f"use_email_{days}",
                    "site": f"use_site_{days}", "none": f"use_none_{days}"}[r])
        if r != "none":
            out.append(f"engaged_{days}")
    if recipient(u):
        out.append("alert_recipient")
        if route(u, now, 30) == "none":
            out.append("recipient_unengaged_30")
        else:
            out.append("recipient_engaged_30")
        if r7 != "none":
            out.append("recipient_engaged_7")
    login = parse(u.get("last_login"))
    if login and login >= now - timedelta(days=7):
        out.append("signed_in_7")
    if login and login >= now - timedelta(days=30):
        out.append("signed_in_30")
    if not login:
        out.append("never_signed_in")
    if route(u, now, 60) == "none" and not (created and created > now - timedelta(days=60)):
        out.append("dormant_60")                      # (an account younger than 60 days isn't dormant)

    if not alerts_on(u):
        out.append("alerts_off")
        off = alerts_off_at(u)
        if _in_week(off):
            out.append("unsub_7")
    c = parse(u.get("complained_at"))
    if c:
        out.append("spam")
        if _in_week(c):
            out.append("spam_7")
    if u.get("email_bounced_at"):
        out.append("bounced")

    if verified(u):
        out.append("verified")
        vat = parse(u.get("verified_at"))
        if created and created >= now - timedelta(days=30) and vat:
            if vat - created <= timedelta(hours=24):
                out.append("verified_24h_30")
            if vat - created <= timedelta(days=7):
                out.append("verified_7d_30")
        elif created and created >= now - timedelta(days=30):
            out.append("verified_unknown_30")
    if not verified(u):
        out.append("unverified")
        if created and created >= now - timedelta(days=30):
            out.append("unverified_new_30")
        if reminders_finished(u, now):
            out.append("unverified_finished")
        elif alerts_on(u):
            out.append("unverified_reminding")
        if u.get("verify_emails") is not None and int(u.get("verify_emails") or 0) == 0:
            out.append("unverified_no_email")
        if not alerts_on(u):
            out.append("unverified_unsub")

    if _in_week(created):
        out.append("new_7")
    if created and created >= now - timedelta(days=30):
        out.append("new_30")
    if not verified(u):
        out.append("stop_verify")
    elif not p.get("store_id"):
        out.append("stop_store")
    elif not has_list(p):
        out.append("stop_list")
    elif not alerts_on(u):
        out.append("stop_alerts")
    if verified(u) and p.get("store_id"):
        out.append("reach_store")
        if has_list(p):
            out.append("reach_list")
    if not p.get("store_id"):
        out.append("no_store")
    if has_list(p):
        out.append("with_list")
    else:
        out.append("empty_list")
    if u.get("history_gaps"):
        out.append("history_gaps")
    return out


def counts(users, now, win=None) -> dict:
    c = {k: 0 for k in CATALOG}
    for u in users:
        for t in tags(u, now, win):
            c[t] += 1
    return c


def catalog_json() -> list:
    """For the browser: labels, groups and the extra column for each group."""
    return [{"key": k, "group": g, "label": l, "help": h,
             "column": ({"header": col[0], "field": col[1]} if col else None)}
            for k, (g, l, h, col) in CATALOG.items()]
