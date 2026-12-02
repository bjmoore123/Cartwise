"""lambda/metrics.py — the numbers behind Admin → Reports and the weekly admin email (v9.12).

    GET /admin/metrics          everything below, for the last 7 days (admin only)

build() is a pure function over rows already read from the tables, so every definition
here is unit-tested without AWS. collect() does the reading. Definitions, in one place:

  verified          email_verified is not False (accounts from before verification count as verified)
  new sign-ups      accounts created in the window. Deleted accounts vanish from this table, so a
                    week's number can shrink later; the weekly snapshot keeps what was true then.
  active            signed in within N days (users.last_login)
  setup funnel      cumulative: signed up -> verified -> store chosen -> list started -> alerts on
  email sent        rows in the app log (kept 30 days) with source=email, grouped by kind
  engagement        one row per message from Resend's events (kept 3 years from v9.14); rates are over
                    unique messages: delivered / sent, opened / delivered, clicked / delivered
  value             the weekly run's own totals (run#<date> rows written by the scraper workers)

v9.16: "this week" is the last full ad week (Wednesday to Tuesday, Eastern; usage.report_window),
passed in as `window` by collect(). Without a window, build() uses the last `days` days, as before.
Accounts left out of reports (usage.excluded: switched off in Admin -> Users, or +smoke / +test)
are dropped before anything is counted. Daily deal-fetch totals come from fetch#<day> rows and
deletions from del#<day> rows (both written as they happen).

Weekly snapshots (snap#<date>, written when the Thursday report is sent, never expire) are
what make week-over-week and the 12-week trend possible: logs expire and deleted accounts
take their history with them.
"""
import os
from collections import Counter
from datetime import datetime, timezone, timedelta

from helpers import (ok, err, _to_py, _scan_all, users_table, auth_logs_tbl, app_logs_tbl,
                     scrape_logs_tbl, dynamodb)
from shared import mailmeta
from shared import usage as usage_mod
import segments

metrics_tbl = dynamodb.Table(os.environ.get("METRICS_TABLE", "cartwise-metrics"))
feedback_tbl = dynamodb.Table(os.environ.get("FEEDBACK_TABLE", "cartwise-feedback"))

WINDOW_DAYS = 7
ADMIN_KINDS = ("admin_report", "feedback")          # mail to the admin, left out of user-facing totals
FUNNEL_STEPS = ("Signed up", "Verified email", "Chose a store", "Added a list item", "Alerts on")   # v9.16
SNAP_FIELDS = ("total", "new", "verified", "unverified", "verified_rate", "active_7d", "active_30d",
               "engaged_7d", "engaged_30d", "engaged_email_30d", "engaged_site_30d",
               "emails_sent", "emails_failed", "unsubscribed_total", "delivered_rate", "open_rate",
               "click_rate", "bounced", "users_matched", "match_rate", "feedback_open", "errors",
               "recipients", "recipients_engaged_7d", "recipients_rate_7d", "deleted_7d")      # v9.16
FETCH_STALE_DAYS = 1.5      # v9.16: deals are fetched daily, so a day and a half without a run is late


def _dt(value):
    """ISO string -> aware datetime, or None. Tolerates 'Z', naive values and junk."""
    if not value or not isinstance(value, str):
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _pct(part, whole, digits: int = 0):
    """Percentage, or None when there is nothing to divide by (shown as a dash, never 0%)."""
    if not whole:
        return None
    v = round(100.0 * part / whole, digits)
    return int(v) if digits == 0 else v


def _in(d, start, end) -> bool:
    return d is not None and start <= d < end


def _verified(u) -> bool:
    return u.get("email_verified") is not False


def _reminders_finished(u, now) -> bool:
    if int(u.get("verify_reminders") or 0) < 4:
        return False
    last = _dt(u.get("last_verify_reminder_at"))
    return bool(last and now - last >= timedelta(days=7))


def _latest(*values):
    ds = [d for d in (_dt(v) for v in values) if d]
    return max(ds) if ds else None


def _city(prefs: dict) -> str:
    name, sid = prefs.get("store_name") or "", prefs.get("store_id") or ""
    if name:
        parts = [x.strip() for x in name.split(",")]
        return parts[-2] if len(parts) >= 2 else (parts[-1] if parts else sid or "Unknown")
    return f"Store #{sid}" if sid else "No store set"


# ── The calculation ──────────────────────────────────────────────────────────

def _singles(counter_items, keep: int):
    """v9.16: (rows with a count of 2 or more, how many rows had a count of 1)."""
    rows = list(counter_items)
    return [r for r in rows if r[1] >= 2][:keep], sum(1 for r in rows if r[1] == 1)


def build(now, users, auth_logs, app_logs, scrape_logs, feedback, metric_rows,
          deleted_total: int = 0, days: int = WINDOW_DAYS, window=None) -> dict:
    # v9.16: window = (start, end) of the report week; otherwise the last `days` days
    start, end = window if window else (now - timedelta(days=days), now)
    prev_start = start - (end - start)
    week_days = usage_mod.window_days(start, end)
    everyone = [u for u in users if u.get("email") != "__meta__"]
    users = [u for u in everyone if not usage_mod.excluded(u)]
    left_out = {str(u["email"]).lower() for u in everyone if usage_mod.excluded(u)}

    def _out(addr) -> bool:
        a = str(addr or "").lower()
        return a in left_out or usage_mod.excluded({"email": a})
    auth_logs = [a for a in auth_logs if not _out(a.get("email"))]
    app_logs = [r for r in app_logs if not _out(r.get("user") or r.get("to"))]
    total = len(users)

    # ── Growth ───────────────────────────────────────────────────────────────
    created = {u["email"]: _dt(u.get("created_at")) for u in users}
    new = sum(1 for d in created.values() if _in(d, start, end))
    new_prev = sum(1 for d in created.values() if _in(d, prev_start, start))
    verified_n = sum(1 for u in users if _verified(u))
    by_month = Counter(d.strftime("%Y-%m") for d in created.values() if d)
    del_rows = {str(r["pk"])[4:]: int(r.get("count") or 0) for r in metric_rows if str(r.get("pk", "")).startswith("del#")}
    prev_days = usage_mod.window_days(prev_start, start)
    growth = {
        "total": total, "new": new, "new_prev": new_prev, "deleted_total": int(deleted_total or 0),
        "deleted_7d": sum(del_rows.get(d, 0) for d in week_days),          # v9.16
        "deleted_prev": sum(del_rows.get(d, 0) for d in prev_days),
        "excluded": len(left_out),
        "verified": verified_n, "unverified": total - verified_n,
        "verified_rate": _pct(verified_n, total),
        "by_month": [{"month": k, "count": v} for k, v in sorted(by_month.items())][-12:],
    }

    # ── Verification funnel ──────────────────────────────────────────────────
    cohort_start = now - timedelta(days=30)
    cohort = [u for u in users if _in(created[u["email"]], cohort_start, end)]
    c = Counter()
    for u in cohort:
        if not _verified(u):
            c["still_unverified"] += 1
            continue
        vat, cat = _dt(u.get("verified_at")), created[u["email"]]
        if not vat:
            c["verified_time_unknown"] += 1
        elif vat - cat <= timedelta(hours=24):
            c["within_24h"] += 1
        elif vat - cat <= timedelta(days=7):
            c["within_7d"] += 1
        else:
            c["later"] += 1
    by_reminder = Counter()
    for u in users:
        if _verified(u) and u.get("verified_at"):
            by_reminder[min(4, int(u.get("verified_after_reminders") or 0))] += 1
    unverified = [u for u in users if not _verified(u)]
    verification = {
        "cohort_days": 30, "cohort": len(cohort),
        "within_24h": c["within_24h"], "within_7d": c["within_7d"], "later": c["later"],
        "verified_time_unknown": c["verified_time_unknown"], "still_unverified": c["still_unverified"],
        "within_24h_rate": _pct(c["within_24h"], len(cohort)),
        "within_7d_rate": _pct(c["within_24h"] + c["within_7d"], len(cohort)),
        "by_reminder": [{"after": n, "count": by_reminder.get(n, 0)} for n in range(5)],
        "tracked": sum(by_reminder.values()),
        # v9.13: "finished" = all 4 reminders sent AND the last link (7 days) has expired. Account
        # age alone is wrong: accounts older than 28 days only started getting reminders in v9.11.
        "reminders_finished": sum(1 for u in unverified if _reminders_finished(u, now)),
        "reminders_in_progress": sum(1 for u in unverified
                                     if not _reminders_finished(u, now)
                                     and (u.get("prefs") or {}).get("email_enabled") is not False),
        "verify_emails_known": sum(1 for u in unverified if u.get("verify_emails") is not None),
        "no_verify_email": sum(1 for u in unverified
                               if u.get("verify_emails") is not None and int(u.get("verify_emails") or 0) == 0),
        "reminders_pending": [{"sent": n, "count": sum(1 for u in unverified
                                                       if min(4, int(u.get("verify_reminders") or 0)) == n)}
                              for n in range(5)],
        "unverified_unsubscribed": sum(1 for u in unverified
                                       if (u.get("prefs") or {}).get("email_enabled") is False),
    }

    # ── Setup funnel (cumulative) ────────────────────────────────────────────
    steps = [0, 0, 0, 0, 0]
    for u in users:
        p = u.get("prefs") or {}
        checks = (True, _verified(u), bool(p.get("store_id")), bool(p.get("items")),
                  p.get("email_enabled", True) is not False)
        for i, passed in enumerate(checks):
            if not passed:
                break
            steps[i] += 1
    funnel = [{"step": FUNNEL_STEPS[i], "count": steps[i], "pct": _pct(steps[i], total),
               "lost": (steps[i - 1] - steps[i]) if i else 0} for i in range(5)]

    # ── Activity ─────────────────────────────────────────────────────────────
    last_login = {u["email"]: _dt(u.get("last_login")) for u in users}
    def _active(n):
        return sum(1 for d in last_login.values() if d and d >= now - timedelta(days=n))
    week_auth = [a for a in auth_logs if _in(_dt(a.get("ts")), start, end)]
    reasons = Counter((a.get("reason") or "") for a in week_auth)
    activity = {
        "active_7d": _active(7), "active_30d": _active(30),
        "active_7d_rate": _pct(_active(7), total), "active_30d_rate": _pct(_active(30), total),
        "dormant_60d": sum(1 for e, d in last_login.items()
                           if (d and d < now - timedelta(days=60))
                           or (not d and created[e] and created[e] < now - timedelta(days=60))),
        "never_signed_in": sum(1 for d in last_login.values() if not d),
        "sign_ins": sum(1 for a in week_auth if a.get("success") and not a.get("reason")),
        "failed_sign_ins": reasons["bad_pin"], "lockouts": reasons["locked_out"],
        "pin_resets_requested": reasons["pin_reset_requested"], "pin_resets_done": reasons["pin_reset"],
    }

    # ── How people use Cartwise: site, email, or both ─────────────────────────
    # site  = last_seen_at (any signed-in visit, v9.13+) or last_login (password sign-in)
    # email = opened or clicked a weekly deal alert (Resend events, v9.12+)
    recipients = {u["email"] for u in users if segments.recipient(u)}
    site_last = {u["email"]: _latest(u.get("last_seen_at"), u.get("last_login")) for u in users}
    mail_last = {u["email"]: _latest(u.get("last_alert_open_at"), u.get("last_alert_click_at")) for u in users}
    names = {"both": "both", "site": "site_only", "email": "email_only", "none": "none"}

    def _split(n_days, in_window=False):
        c = Counter()
        rc = Counter()
        for u in users:
            key = names[segments.route_in(u, start, end) if in_window else segments.route(u, now, n_days)]
            c[key] += 1
            if u["email"] in recipients:
                rc[key] += 1
        engaged = c["both"] + c["site_only"] + c["email_only"]
        r_eng = rc["both"] + rc["site_only"] + rc["email_only"]
        return {"days": n_days, "both": c["both"], "site_only": c["site_only"], "email_only": c["email_only"],
                "none": c["none"], "engaged": engaged, "engaged_rate": _pct(engaged, total),
                "by_email": c["both"] + c["email_only"], "by_site": c["both"] + c["site_only"],
                "recipients": len(recipients), "recipients_engaged": r_eng,
                "recipients_rate": _pct(r_eng, len(recipients))}
    days_rows = {r["pk"][4:]: r for r in metric_rows if str(r.get("pk", "")).startswith("day#")}
    first_day = min(days_rows) if days_rows else None
    daily = []
    for i in range(29, -1, -1):
        d = (usage_mod.eastern(now) - timedelta(days=i)).strftime("%Y-%m-%d")
        r = days_rows.get(d)
        tracked = bool(first_day and d >= first_day)
        daily.append({"day": d, "site_users": int(r.get("site_users") or 0) if r else (0 if tracked else None),
                      "alert_openers": int(r.get("alert_openers") or 0) if r else (0 if tracked else None)})
    opens = [d for d in (_dt(r.get("opened_at")) for r in metric_rows
                         if str(r.get("pk", "")).startswith("em#") and r.get("kind") not in ADMIN_KINDS) if d]
    usage = {
        "d7": _split(7, in_window=bool(window)), "d30": _split(30), "daily": daily, "tracking_since": first_day,
        "opens_since": min(opens).isoformat() if opens else None,         # v9.16: first open on record
        "never": sum(1 for e in site_last if not site_last[e] and not mail_last[e]),
        "site_ever": sum(1 for v in site_last.values() if v), "email_ever": sum(1 for v in mail_last.values() if v),
    }

    # ── Email sent (app log) ─────────────────────────────────────────────────
    sent, failed, admin_log = Counter(), Counter(), Counter()
    errors_by_source, errors_prev = Counter(), 0
    for row in app_logs:
        ts = _dt(row.get("ts"))
        if row.get("level") == "error":
            if _in(ts, start, end):
                errors_by_source[row.get("source") or "other"] += 1
            elif _in(ts, prev_start, start):
                errors_prev += 1
        if row.get("source") != "email" or "ok" not in row or row.get("action") or not _in(ts, start, end):
            continue
        kind = row.get("kind") or mailmeta.kind_from_subject(row.get("subject") or "")
        if kind in ADMIN_KINDS:                      # mail to the admin: shown on its own line
            admin_log["sent" if row.get("ok") else "failed"] += 1
            continue
        (sent if row.get("ok") else failed)[kind] += 1
    kinds = [k for k in mailmeta.KINDS + ("other",) if sent.get(k) or failed.get(k)]
    unsubscribed_total = sum(1 for u in users if (u.get("prefs") or {}).get("email_enabled") is False)
    email = {
        "by_kind": [{"kind": k, "label": mailmeta.KIND_LABELS.get(k, k), "sent": sent.get(k, 0),
                     "failed": failed.get(k, 0)} for k in kinds],
        "sent": sum(sent.values()), "failed": sum(failed.values()),
        "unsubscribes": sum(1 for u in users if _in(_dt(u.get("unsubscribed_at")), start, end)),
        "unsubscribed_total": unsubscribed_total,
        "unsubscribed_rate": _pct(unsubscribed_total, total),
        "spam_complaints": sum(1 for u in users if _in(_dt(u.get("complained_at")), start, end)),
        "bounced_accounts": sum(1 for u in users if u.get("email_bounced_at")),
    }

    # ── Email engagement (Resend events) ─────────────────────────────────────
    eng_kind, problems, admin_eng = {}, [], Counter()
    for row in metric_rows:
        if not str(row.get("pk", "")).startswith("em#"):
            continue
        first = _dt(row.get("sent_at")) or _dt(row.get("first_seen")) or _dt(row.get("delivered_at"))
        kind = row.get("kind") or "other"
        if not _in(first, start, end) or (kind not in ADMIN_KINDS and _out(row.get("account") or row.get("to"))):
            continue
        k = admin_eng if kind in ADMIN_KINDS else eng_kind.setdefault(kind, Counter())
        k["sent"] += 1
        for field, name in (("delivered_at", "delivered"), ("opened_at", "opened"), ("clicked_at", "clicked"),
                            ("bounced_at", "bounced"), ("complained_at", "complained")):
            if row.get(field):
                k[name] += 1
        if kind not in ADMIN_KINDS and (row.get("bounced_at") or row.get("complained_at")):
            problems.append({"to": row.get("to", ""), "kind": mailmeta.KIND_LABELS.get(kind, kind),
                             "what": "Marked as spam" if row.get("complained_at")
                                     else f"Bounced ({row.get('bounce_type') or 'unknown'})",
                             "when": row.get("complained_at") or row.get("bounced_at")})
    tot = Counter()
    for k in eng_kind.values():
        tot.update(k)
    def _eng(k):
        return {"sent": k["sent"], "delivered": k["delivered"], "opened": k["opened"], "clicked": k["clicked"],
                "bounced": k["bounced"], "complained": k["complained"],
                "delivered_rate": _pct(k["delivered"], k["sent"]), "open_rate": _pct(k["opened"], k["delivered"]),
                "click_rate": _pct(k["clicked"], k["delivered"]), "bounce_rate": _pct(k["bounced"], k["sent"], 1)}
    engagement = {
        "has_data": tot["sent"] > 0, **_eng(tot),
        "has_opens": tot["opened"] > 0, "has_clicks": tot["clicked"] > 0,
        # v9.12.1: has any event arrived at all this week (user or admin mail)? Tells "Resend isn't
        # set up" apart from "set up, but no user email has been tracked yet".
        "tracking_seen": tot["sent"] + admin_eng["sent"] > 0,
        "opens_seen": tot["opened"] + admin_eng["opened"] > 0,
        "admin": {"logged_sent": admin_log["sent"], "logged_failed": admin_log["failed"], **_eng(admin_eng)},
        "by_kind": [{"kind": k, "label": mailmeta.KIND_LABELS.get(k, k), **_eng(v)}
                    for k, v in sorted(eng_kind.items(), key=lambda kv: -kv[1]["sent"])],
        "problems": sorted(problems, key=lambda p: p["when"] or "", reverse=True)[:20],
    }

    # ── Value delivered (weekly run totals) ──────────────────────────────────
    runs = sorted((r for r in metric_rows if str(r.get("pk", "")).startswith("run#")),
                  key=lambda r: r["pk"], reverse=True)
    if window:
        # v9.16: run#<Wednesday> holds the Wednesday and Thursday sends of one ad week
        by_pk = {r["pk"]: r for r in runs}
        wk = datetime.strptime(week_days[0], "%Y-%m-%d")
        runs = [r for r in (by_pk.get(f"run#{week_days[0]}"),
                            by_pk.get(f"run#{(wk - timedelta(days=7)):%Y-%m-%d}")) if r]
        if runs and runs[0]["pk"] != f"run#{week_days[0]}":
            runs = [None] + runs
    def _run(r):
        with_list, matched = int(r.get("users_with_list") or 0), int(r.get("users_matched") or 0)
        return {"date": r["pk"][4:], "stores": int(r.get("stores") or 0),
                "users_with_list": with_list, "users_matched": matched,
                "zero_match": max(0, with_list - matched), "match_rate": _pct(matched, with_list),
                "matches_total": int(r.get("matches_total") or 0),
                "avg_matches": round(int(r.get("matches_total") or 0) / matched, 1) if matched else None,
                "emails_sent": int(r.get("emails_sent") or 0),
                "skipped_unverified": int(r.get("skipped_unverified") or 0),
                "skipped_opted_out": int(r.get("skipped_opted_out") or 0),
                "send_failed": int(r.get("send_failed") or 0)}
    value = {"has_data": bool(runs and runs[0]), "last": _run(runs[0]) if runs and runs[0] else None,
             "previous": _run(runs[1]) if len(runs) > 1 and runs[1] else None, "top_items": [],
             "top_items_singles": 0, "week": week_days[0] if window else None}
    if runs and runs[0]:
        items_row = next((r for r in metric_rows if r.get("pk") == "runitems#" + runs[0]["pk"][4:]), {})
        top = sorted(((k[2:], int(v)) for k, v in items_row.items() if str(k).startswith("i:")),
                     key=lambda kv: (-kv[1], kv[0]))
        top, value["top_items_singles"] = _singles(top, 10)          # v9.16: hide counts of 1
        value["top_items"] = [{"item": k, "count": v} for k, v in top]

    # ── Lists and stores ─────────────────────────────────────────────────────
    all_items, by_city, by_store, sizes = Counter(), Counter(), Counter(), []
    for u in users:
        p = u.get("prefs") or {}
        by_city[_city(p)] += 1
        if p.get("store_id"):
            by_store[str(p["store_id"])] += 1
        its = [i.strip().lower() for i in (p.get("items") or []) if isinstance(i, str) and i.strip()]
        sizes.append(len(its))
        all_items.update(its)
    with_list = [s for s in sizes if s]
    popular, popular_singles = _singles(all_items.most_common(), 25)       # v9.16: hide counts of 1
    places, places_singles = _singles(by_city.most_common(), 20)
    lists = {
        "avg_items": round(sum(sizes) / total, 1) if total else 0,
        "avg_items_nonempty": round(sum(with_list) / len(with_list), 1) if with_list else 0,
        "with_list": len(with_list), "empty_lists": total - len(with_list),
        "stores": len(by_store), "single_user_stores": sum(1 for v in by_store.values() if v == 1),
        "no_store": total - sum(by_store.values()),
        "popular_items": [{"item": k, "count": v} for k, v in popular], "popular_singles": popular_singles,
        "by_geography": [{"location": k, "count": v} for k, v in places], "geography_singles": places_singles,
    }

    # ── Site health ──────────────────────────────────────────────────────────
    week_scrapes = sorted((s for s in scrape_logs if _in(_dt(s.get("started_at")), start, end)),
                          key=lambda s: s.get("started_at", ""), reverse=True)
    all_scrapes = sorted(scrape_logs, key=lambda s: s.get("started_at", ""), reverse=True)
    def _scrape(s):
        return {"started_at": s.get("started_at", ""), "stores": int(s.get("stores_examined") or 0),
                "deals": int(s.get("total_deals") or 0), "emails_sent": int(s.get("emails_sent") or 0),
                "errors": len(s.get("errors") or [])}
    week_fb = [f for f in feedback if _in(_dt(f.get("ts")), start, end)]
    fetch_rows = sorted((r for r in metric_rows if str(r.get("pk", "")).startswith("fetch#")),
                        key=lambda r: r["pk"], reverse=True)

    def _fetch(r):
        return {"day": r["pk"][6:], "stores": int(r.get("stores") or 0), "failed": int(r.get("stores_failed") or 0),
                "deals": int(r.get("deals") or 0), "emails_sent": int(r.get("emails_sent") or 0),
                "users": int(r.get("users") or 0)}
    health = {
        "last_fetch": _fetch(fetch_rows[0]) if fetch_rows else None,           # v9.16: the day's own totals
        "fetch_days": sum(1 for r in fetch_rows if r["pk"][6:] in week_days),
        "fetch_days_failed": sum(1 for r in fetch_rows if r["pk"][6:] in week_days and int(r.get("stores_failed") or 0)),
        "scrape_runs": len(week_scrapes),
        "scrape_runs_with_errors": sum(1 for s in week_scrapes if s.get("errors")),
        "last_scrape": _scrape(all_scrapes[0]) if all_scrapes else None,
        "last_scrape_days": (round((now - _dt(all_scrapes[0].get("started_at"))).total_seconds() / 86400, 1)
                             if all_scrapes and _dt(all_scrapes[0].get("started_at")) else None),
        "errors": sum(errors_by_source.values()), "errors_prev": errors_prev,
        "errors_by_source": [{"source": k, "count": v} for k, v in errors_by_source.most_common()],
        "feedback_new": len(week_fb), "feedback_open": sum(1 for f in feedback if f.get("status") == "new"),
    }

    # ── Trend and week-over-week (snapshots) ─────────────────────────────────
    snaps = sorted((r for r in metric_rows if str(r.get("pk", "")).startswith("snap#")),
                   key=lambda r: r["pk"])
    trend = [{"week": r["pk"][5:], **{f: r.get(f) for f in SNAP_FIELDS}} for r in snaps][-12:]
    # "last week" = the newest snapshot at least 5 days old (so re-running today compares to last week).
    # v9.16: with a report week, the newest snapshot saved before that week ended (the Thursday
    # report saves the week that ended the day before, so it never compares with itself).
    if window:
        end_day = usage_mod.day_key(end)
        older = [t for t in trend if t["week"] < end_day]
    else:
        cutoff = (now - timedelta(days=5)).strftime("%Y-%m-%d")
        older = [t for t in trend if t["week"] <= cutoff]
    previous = older[-1] if older else None

    headline = {
        "total": total, "new": new, "verified": verified_n, "unverified": total - verified_n,
        "verified_rate": growth["verified_rate"],
        "active_7d": activity["active_7d"], "active_30d": activity["active_30d"],
        "engaged_7d": usage["d7"]["engaged"], "engaged_30d": usage["d30"]["engaged"],
        "engaged_email_30d": usage["d30"]["by_email"], "engaged_site_30d": usage["d30"]["by_site"],
        "emails_sent": email["sent"], "emails_failed": email["failed"],
        "unsubscribed_total": unsubscribed_total,
        "delivered_rate": engagement["delivered_rate"], "open_rate": engagement["open_rate"],
        "click_rate": engagement["click_rate"], "bounced": engagement["bounced"],
        "users_matched": value["last"]["users_matched"] if value["last"] else None,
        "match_rate": value["last"]["match_rate"] if value["last"] else None,
        "feedback_open": health["feedback_open"], "errors": health["errors"],
    }

    out = {
        "generated_at": now.isoformat(),
        "window": {"days": len(week_days), "start": start.isoformat(), "end": end.isoformat(),
                   "kind": "ad_week" if window else "rolling",
                   "first_day": week_days[0] if week_days else "", "last_day": week_days[-1] if week_days else ""},
        "env": mailmeta.env_name(),
        "headline": headline, "previous": previous,
        "growth": growth, "verification": verification, "funnel": funnel, "activity": activity, "usage": usage,
        "email": email, "engagement": engagement, "value": value, "lists": lists, "health": health,
        "trend": trend,
    }
    # v9.14: group sizes, one definition (segments.py). Numbers that link to a list on
    # Admin → Users are taken from here, so the count and the list always agree.
    seg = segments.counts(users, now, window)
    seg["excluded"] = len(left_out)                    # v9.16 (they're dropped above, so count them here)
    out["segments"] = seg
    out["segment_catalog"] = segments.catalog_json()
    activity["dormant_60d"] = seg["dormant_60"]
    email["unsubscribes"] = seg["unsub_7"]
    email["spam_complaints"] = seg["spam_7"]
    email["bounced_accounts"] = seg["bounced"]
    email["unsubscribed_total"] = seg["alerts_off"]
    lists["empty_lists"] = seg["empty_list"]
    lists["no_store"] = seg["no_store"]
    lists["with_list"] = seg["with_list"]
    activity["active_7d"], activity["active_30d"] = seg["signed_in_7"], seg["signed_in_30"]
    activity["never_signed_in"] = seg["never_signed_in"]
    verification["cohort"] = seg["new_30"]
    verification["within_24h"] = seg["verified_24h_30"]
    verification["within_7d"] = seg["verified_7d_30"] - seg["verified_24h_30"]       # 24 h – 7 days
    verification["verified_time_unknown"] = seg["verified_unknown_30"]
    usage["d7"]["recipients_engaged"], usage["d30"]["recipients_engaged"] = seg["recipient_engaged_7"], seg["recipient_engaged_30"]
    for k in ("d7", "d30"):
        usage[k]["recipients"] = seg["alert_recipient"]
        usage[k]["recipients_rate"] = _pct(usage[k]["recipients_engaged"], seg["alert_recipient"])
    headline["recipients"] = seg["alert_recipient"]                  # v9.16: the headline engagement number
    headline["recipients_engaged_7d"] = seg["recipient_engaged_7"]
    headline["recipients_rate_7d"] = usage["d7"]["recipients_rate"]
    headline["deleted_7d"] = growth["deleted_7d"]
    reach = [total, seg["verified"], seg["reach_store"], seg["reach_list"], seg["alert_recipient"]]
    for i, f in enumerate(funnel):
        f["count"], f["pct"] = reach[i], _pct(reach[i], total)
        f["lost"] = (reach[i - 1] - reach[i]) if i else 0
    out["attention"] = _attention(out, now)
    return out


def _attention(m: dict, now) -> list:
    """Only the things worth acting on this week. Empty list = nothing to do."""
    out = []
    def add(level, text, seg=None, log=None, tab=None):
        # seg: a list on Admin → Users; log: "scrape" | "app:<source>"; tab: an Admin tab
        out.append({"level": level, "text": text, **({"seg": seg} if seg else {}),
                    **({"log": log} if log else {}), **({"tab": tab} if tab else {})})
    h, e, g, v = m["health"], m["email"], m["engagement"], m["value"]
    if h.get("last_fetch") and h["last_fetch"]["failed"]:
        f = h["last_fetch"]
        add("warn", f'{f["failed"]} of {f["stores"] + f["failed"]} stores could not be fetched on {f["day"]} '
                    f'(the previous deals were kept).', log="scrape")
    if h["scrape_runs_with_errors"]:
        add("bad", f'{h["scrape_runs_with_errors"]} of {h["scrape_runs"]} deal-fetch runs had errors '
                   f'(Admin → Logging → scrape log).', log="scrape")
    # v9.13: by the age of the last run. "No run in the 7-day window" fired falsely every Wednesday
    # just before the new run was logged (last week's run is then exactly 7 days old).
    if h["last_scrape_days"] is None:
        add("bad", "No deal-fetch run has been recorded. The daily job may not be running.")
    elif h["last_scrape_days"] > FETCH_STALE_DAYS:
        # v9.16: deals are fetched every day (was: weekly, warned after 8 days)
        add("bad", f'The last deal-fetch run was {h["last_scrape_days"]:.1f} days ago. '
                   f'The daily job may not be running.', log="scrape")
    if e["failed"]:
        add("bad", f'{e["failed"]} email{"s" if e["failed"] != 1 else ""} failed to send '
                   f'(Admin → Logging → email).', log="app:email")
    elif v["last"] and v["last"]["send_failed"]:
        add("bad", f'{v["last"]["send_failed"]} weekly alert(s) failed to send in the last run.')
    if e["spam_complaints"] or g["complained"]:
        n = max(e["spam_complaints"], g["complained"])
        add("bad", f'{n} spam complaint{"s" if n != 1 else ""}. Those accounts were unsubscribed automatically.', "spam_7")
    if g["bounced"]:
        add("warn", f'{g["bounced"]} email{"s" if g["bounced"] != 1 else ""} bounced '
                    f'({g["bounce_rate"]}% of sent). The addresses are listed in Admin → Reports.', "bounced")
    if h["errors"] >= 10 and h["errors"] > 2 * max(1, h["errors_prev"]):
        add("warn", f'Errors jumped to {h["errors"]} this week from {h["errors_prev"]} last week.', log="app:all")
    if h["feedback_open"]:
        add("warn", f'{h["feedback_open"]} feedback message{"s" if h["feedback_open"] != 1 else ""} '
                    f'waiting in Admin → Feedback.', tab="feedback")
    if m["verification"]["reminders_finished"]:
        n = m["verification"]["reminders_finished"]
        add("info", f'{n} account{"s" if n != 1 else ""} still unverified after all 4 reminders '
                    f'(the last link has expired).', "unverified_finished")
    if not g["tracking_seen"] and e["sent"]:
        add("info", "No delivery or open data yet. Turn on the email events in Resend (see the v9.12 test plan).")
    return out


# ── Reading the tables ───────────────────────────────────────────────────────

def collect(now=None, days: int = WINDOW_DAYS) -> dict:
    now = now or datetime.now(timezone.utc)
    users = _to_py(_scan_all(users_table))
    meta = next((u for u in users if u.get("email") == "__meta__"), {})
    return build(
        now, users,
        auth_logs=_to_py(_scan_all(auth_logs_tbl, ProjectionExpression="ts, success, reason, email")),
        app_logs=_to_py(_scan_all(app_logs_tbl, ProjectionExpression="ts, #s, #l, ok, kind, subject, #a, #u, #t",
                                  ExpressionAttributeNames={"#s": "source", "#l": "level", "#a": "action",
                                                            "#u": "user", "#t": "to"})),
        scrape_logs=_to_py(_scan_all(scrape_logs_tbl)),
        feedback=_to_py(_scan_all(feedback_tbl, ProjectionExpression="ts, #s",
                                  ExpressionAttributeNames={"#s": "status"})),
        metric_rows=_to_py(_scan_all(metrics_tbl)),
        deleted_total=int(meta.get("deleted_count") or 0), days=days,
        window=usage_mod.report_window(now))                 # v9.16: the last full ad week


def save_snapshot(m: dict, now=None) -> str:
    """Keep this week's headline numbers forever (one small row per report date)."""
    now = now or datetime.now(timezone.utc)
    key = f"snap#{now:%Y-%m-%d}"
    item = {"pk": key, "saved_at": now.isoformat()}
    for f in SNAP_FIELDS:
        val = m["headline"].get(f)
        if val is not None:
            item[f] = int(val) if float(val).is_integer() else str(val)
    metrics_tbl.put_item(Item=item)
    return key


def admin_metrics(event):
    """GET /admin/metrics (wrapped with require_admin in admin.py)."""
    try:
        return ok(collect())
    except Exception as e:
        print(f"[CW] admin_metrics: {e}")
        return err("Could not build the report.", 500)
