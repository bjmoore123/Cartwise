"""lambda/admin.py — Admin-only endpoints.

Architecture #1: @require_admin decorator replaces per-function auth checks.
PDC-08: admin_reset_email has duplicate-check guard.
"""
import re
import json
import secrets
from collections import Counter
from datetime import datetime, timezone, timedelta
from functools import wraps

from helpers import (
    ok, err, _to_py, get_admin_auth, hash_pin,
    users_table, sessions_table, admin_sessions_tbl,
    scrape_logs_tbl, auth_logs_tbl, app_logs_tbl,
    lambda_client, logs_client, revoke_sessions, count_deleted_user, _scan_all, admin_secret_fp,
    DEFAULT_PREFS, SCRAPER_FUNCTION, LOG_GROUP,
    ADMIN_SECRET, ADMIN_SESSION_TTL_HOURS,
    EMAIL_RE, PIN_DENYLIST, ALLOWED_PREF_KEYS,
    cors_headers,
    ADMIN_COOKIE_NAME, make_cookie, read_cookie,
)
from auth import register
import metrics          # v9.12: top-level, so the deploy smoke test catches a missing module
import report
import segments         # v9.14
from shared.usage import report_window, excluded as usage_excluded   # v9.16
import timeline


import secrets as _secrets
from datetime import timedelta


# ── Admin session auth (PDC-04) ───────────────────────────────────────────────

def admin_login(event, body):
    """POST /admin/login — exchange raw secret for a short-lived session token.
    PDC-04: admin session tokens expire after ADMIN_SESSION_TTL_HOURS (12h).
    PDC-21: token set as HttpOnly cookie (was returned in JSON / stored in sessionStorage).
    Uses hmac.compare_digest to prevent timing attacks (PDC-15).
    """
    import hmac as _hmac
    if not ADMIN_SECRET:
        return err("Admin access not configured.", 503)
    candidate = (body.get("secret") or "").strip()
    if not candidate or not _hmac.compare_digest(candidate, ADMIN_SECRET):
        return err("Incorrect admin secret.", 401)

    now        = datetime.now(timezone.utc)
    token      = _secrets.token_hex(32)
    expires_at = int((now + timedelta(hours=ADMIN_SESSION_TTL_HOURS)).timestamp())
    admin_sessions_tbl.put_item(Item={
        "token":      token,
        "created_at": now.isoformat(),
        "expires_at": expires_at,
        "secret_fp":  admin_secret_fp(),        # v9.5: rotating ADMIN_SECRET ends this session
    })
    # PDC-21: set HttpOnly cookie — XSS can no longer steal admin token
    cookie = make_cookie(ADMIN_COOKIE_NAME, token, ADMIN_SESSION_TTL_HOURS * 3600)
    response = ok({"message": "Admin session started.", "expires_in": ADMIN_SESSION_TTL_HOURS * 3600},
                  _event=event)
    response["cookies"] = [cookie]
    return response


def admin_logout_session(event):
    """POST /admin/logout — delete the current admin session token.
    PDC-21: reads token from HttpOnly cookie."""
    # Read token from cookie (primary) or header (fallback during transition)
    token = _get_admin_token_from_event(event)
    if token:
        try:
            admin_sessions_tbl.delete_item(Key={"token": token})
        except Exception as e:
            print(f"[CW] admin_logout_session: {e}")
    # Clear cookie
    response = ok({"message": "Admin session ended."}, _event=event)
    response["cookies"] = [make_cookie(ADMIN_COOKIE_NAME, "", 0)]
    return response


def _get_admin_token_from_event(event) -> str:
    """Extract admin session token from HttpOnly cookie or Authorization header."""
    token = read_cookie(event, ADMIN_COOKIE_NAME)
    if token:
        return token
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    # Legacy fallback: Authorization header (transition period)
    auth = headers.get("authorization", "").strip()
    if auth.lower().startswith("admintoken "):
        return auth[len("admintoken "):].strip()
    return ""


def admin_session_info(event):
    """GET /admin/session — is this admin session still valid, and for how long? (v9.9.2)
    A cheap check the page uses on load, on focus and before the session runs out, so
    an expired session locks the dashboard instead of leaving stale data on screen."""
    if not get_admin_auth(event):
        return err("Unauthorized.", 401)
    expires_at = 0
    try:
        item = admin_sessions_tbl.get_item(Key={"token": _get_admin_token_from_event(event)}).get("Item") or {}
        expires_at = int(item.get("expires_at", 0))
    except Exception as e:
        print(f"[CW] admin_session_info: {e}")
    now_ts = int(datetime.now(timezone.utc).timestamp())
    return ok({"ok": True, "expires_in": max(0, expires_at - now_ts)}, _event=event)


# ── Decorator ─────────────────────────────────────────────────────────────────

def require_admin(f):
    """Decorator that gates a function behind admin auth (PDC-10/15 compliant)."""
    @wraps(f)
    def wrapper(event, *args, **kwargs):
        if not get_admin_auth(event):
            return err("Unauthorized.", 401)
        return f(event, *args, **kwargs)
    return wrapper


# ── User management ───────────────────────────────────────────────────────────

def _last_logins_from_auth_log() -> dict:
    """{email: newest successful login ts} from the auth log (90-day TTL) (v9.8.3).
    Backfills last_login for users who haven't signed in since it started being recorded."""
    from boto3.dynamodb.conditions import Attr
    out: dict = {}
    for row in _scan_all(auth_logs_tbl, FilterExpression=Attr("success").eq(True),
                         ProjectionExpression="email, ts"):
        em, ts = row.get("email"), str(row.get("ts") or "")
        if em and ts > out.get(em, ""):
            out[em] = ts
    return out


@require_admin
def admin_list_users(event):
    """GET /admin/users?cursor=...&limit=50 — paginated user list."""
    try:
        qs = event.get("queryStringParameters") or {}
        limit = min(int(qs.get("limit", 50)), 200)
        cursor = qs.get("cursor", "")

        scan_kwargs = {"Limit": limit + 1}  # fetch one extra to detect next page
        if cursor:
            scan_kwargs["ExclusiveStartKey"] = {"email": cursor}

        resp = users_table.scan(**scan_kwargs)
        items = _to_py(resp.get("Items", []))

        users = []
        _now = datetime.now(timezone.utc)
        _win = report_window(_now)              # v9.16: the same report week as Admin → Reports
        for u in items:
            if u.get("email") == "__meta__": continue
            p = u.get("prefs") or {}
            users.append({
                "email":          u["email"],
                "created_at":     u.get("created_at", ""),
                "store_id":       p.get("store_id", ""),
                "store_name":     p.get("store_name", ""),
                "notify_email":   p.get("notify_email") or u["email"],
                "item_count":     len(p.get("items") or []),
                "items":          p.get("items") or [],
                "sensitivity":    (p.get("matching") or {}).get("sensitivity", "normal"),
                "email_verified": u.get("email_verified", True),
                "last_login":     u.get("last_login", ""),
                # v9.13: how this person uses Cartwise, and verification emails actually sent
                "last_seen_at":         u.get("last_seen_at", ""),
                "last_alert_open_at":   u.get("last_alert_open_at", ""),
                "last_alert_click_at":  u.get("last_alert_click_at", ""),
                "site_days":            int(u.get("site_days") or 0),
                "alert_open_days":      int(u.get("alert_open_days") or 0),
                "verify_emails":        (int(u["verify_emails"]) if u.get("verify_emails") is not None else None),
                "verify_reminders":     int(u.get("verify_reminders") or 0),
                "last_verify_email_at": u.get("last_verify_email_at", ""),
                "email_bounced_at":     u.get("email_bounced_at", ""),
                "alerts_on":            p.get("email_enabled", True) is not False,
                # v9.14: groups this account is in (same definitions as Admin → Reports), and the
                # fields those groups' extra column shows
                "segments":             segments.tags(u, _now, _win),
                # v9.16: left out of reports (switched off here, or a +smoke / +test address)
                "report_exclude":       usage_excluded(u),
                "report_exclude_auto":  usage_excluded({"email": u["email"]}),
                "alerts_off":           (segments.alerts_off_at(u).isoformat() if segments.alerts_off_at(u) else ""),
                "alerts_off_via":       u.get("alerts_off_via", ""),
                "complained_at":        u.get("complained_at", ""),
                "last_verify_reminder_at": u.get("last_verify_reminder_at", ""),
                "site_last":            (segments.site_last(u).isoformat() if segments.site_last(u) else ""),
                "history_gaps":         sorted((u.get("history_gaps") or {}).keys()),
                "location":             metrics._city(p),            # same label as Reports → Users by location
                "verified_at":          u.get("verified_at", ""),
            })

        # v9.8.3: users with no last_login yet get it from the auth log, saved once
        missing = [u for u in users if not u["last_login"]]
        if missing:
            try:
                seen = _last_logins_from_auth_log()
                for u in missing:
                    ts = seen.get(u["email"])
                    if ts:
                        u["last_login"] = ts
                        users_table.update_item(
                            Key={"email": u["email"]},
                            UpdateExpression="SET last_login = :t",
                            ConditionExpression="attribute_exists(email) AND attribute_not_exists(last_login)",
                            ExpressionAttributeValues={":t": ts},
                        )
            except Exception as e:
                print(f"[CW] last_login backfill: {e}")   # never block the user list

        # Determine next cursor
        next_cursor = None
        if len(users) > limit:
            users = users[:limit]
            next_cursor = users[-1]["email"]
        elif "LastEvaluatedKey" in resp:
            next_cursor = resp["LastEvaluatedKey"].get("email", "")

        result = {"users": users, "total": len(users), "segment_catalog": segments.catalog_json()}
        if next_cursor:
            result["next_cursor"] = next_cursor
        return ok(result)
    except Exception as e:
        print(f"[CW] admin_list_users: {e}")
        return err("Failed to list users.", 500)


@require_admin
def admin_get_user(event, email: str):
    user = users_table.get_item(Key={"email": email}).get("Item")
    if not user: return err("User not found.", 404)
    safe = _to_py(user)
    safe.pop("pin_hash", None)
    for k in ("pin_reset_hash", "pin_reset_exp", "verify_token", "verify_token_exp"):   # v9.11: never leave the server
        safe.pop(k, None)
    return ok({"user": safe})


@require_admin
def admin_create_user(event, body):
    return register(body, event=event, _admin=True)


@require_admin
def admin_delete_user(event, email: str):
    if not email: return err("Missing email.")
    gone = users_table.delete_item(Key={"email": email}, ReturnValues="ALL_OLD").get("Attributes")
    revoked = revoke_sessions(email)            # v9.5
    if gone:                                    # v9.16: only a real deletion, and not admin/test accounts
        count_deleted_user(gone)
    return ok({"message": f"User {email} deleted ({revoked} session{'s' if revoked != 1 else ''} signed out)."})


@require_admin
def admin_reset_pin(event, body, email: str):
    new_pin = str(body.get("new_pin") or "").strip()
    if not re.match(r'^\d{4}$', new_pin): return err("New PIN must be 4 digits.")
    if new_pin in PIN_DENYLIST: return err("That PIN is too common.")
    if not users_table.get_item(Key={"email": email}).get("Item"):
        return err("User not found.", 404)
    # v9.2.2 (#12): a reset also clears the brute-force lockout (otherwise the user
    # stays locked out with the new PIN) and signs out sessions made with the old one.
    import time as _time
    users_table.update_item(
        Key={"email": email},
        UpdateExpression="SET pin_hash = :p, valid_after = :t "
                         "REMOVE failed_attempts, lockout_until, last_failed_at",
        ExpressionAttributeValues={":p": hash_pin(new_pin), ":t": int(_time.time())},
    )
    return ok({"message": f"PIN reset for {email}. Lockout cleared."})


@require_admin
def admin_reset_email(event, body, email: str):
    """PDC-08: duplicate-email check prevents silent overwrite; updates notify_email in prefs."""
    new_email = (body.get("new_email") or "").strip().lower()
    if not new_email.isascii() or not re.match(EMAIL_RE, new_email):
        return err("Invalid email address.")
    user = users_table.get_item(Key={"email": email}).get("Item")
    if not user: return err("User not found.", 404)
    if users_table.get_item(Key={"email": new_email}).get("Item"):
        return err("An account with that email already exists.", 409)
    new_item = {**user, "email": new_email}
    new_item.pop("pin_reset_hash", None); new_item.pop("pin_reset_exp", None)   # v9.11: a reset link is for the old address
    prefs    = _to_py(new_item.get("prefs") or {})
    if prefs.get("notify_email", "").lower() == email.lower():
        prefs["notify_email"] = new_email
        new_item["prefs"]     = prefs
    users_table.put_item(Item=new_item)
    users_table.delete_item(Key={"email": email})
    revoke_sessions(email)                      # v9.5: old-email sessions must not live on
    return ok({"message": f"Email changed from {email} to {new_email}. The user must sign in again."})


@require_admin
def admin_patch_prefs(event, body, email: str):
    user = users_table.get_item(Key={"email": email}).get("Item")
    if not user: return err("User not found.", 404)
    existing = _to_py(user.get("prefs", DEFAULT_PREFS))
    # PDC-21: filter to allowed keys — same as user-facing save_prefs
    incoming = body.get("prefs", body)
    filtered = {k: v for k, v in incoming.items() if k in ALLOWED_PREF_KEYS}
    merged   = {**existing, **filtered}
    from shared import usage
    expr, vals = usage.alerts_change(existing.get("email_enabled"), merged.get("email_enabled"), "admin")
    users_table.update_item(
        Key={"email": email},
        UpdateExpression="SET prefs = :p" + (", " + expr if expr else ""),
        ExpressionAttributeValues={":p": merged, **vals},
    )
    return ok({"message": f"Prefs updated for {email}.", "prefs": merged})


@require_admin
def admin_report_exclude(event, body, email: str):
    """v9.16: POST /admin/users/{email}/report-exclude {"exclude": true|false}. Leaves an admin or
    test account out of every Reports number (it still gets emails and stays in the Users list).
    +smoke / +test addresses are always left out; this switch can't put them back in."""
    exclude = (body or {}).get("exclude")
    if not isinstance(exclude, bool):
        return err("exclude must be true or false.")
    try:
        if exclude:
            users_table.update_item(Key={"email": email}, UpdateExpression="SET report_exclude = :t",
                                    ConditionExpression="attribute_exists(email)",
                                    ExpressionAttributeValues={":t": True})
        else:
            users_table.update_item(Key={"email": email}, UpdateExpression="REMOVE report_exclude",
                                    ConditionExpression="attribute_exists(email)")
    except Exception as e:
        if "ConditionalCheckFailed" in str(e):
            return err("User not found.", 404)
        raise
    auto = usage_excluded({"email": email})
    return ok({"message": (f"{email} is left out of reports." if exclude or auto
                           else f"{email} is counted in reports again."),
               "report_exclude": bool(exclude or auto), "report_exclude_auto": auto})


@require_admin
def admin_clear_items(event, email: str):
    user = users_table.get_item(Key={"email": email}).get("Item")
    if not user: return err("User not found.", 404)
    prefs = _to_py(user.get("prefs", DEFAULT_PREFS))
    prefs["items"] = []
    users_table.update_item(
        Key={"email": email},
        UpdateExpression="SET prefs = :p",
        ExpressionAttributeValues={":p": prefs},
    )
    return ok({"message": f"Items cleared for {email}."})


@require_admin
def admin_resend_verification(event, email: str):
    """POST /admin/users/{email}/resend-verification — resend verification email (no rate limit)."""
    from auth import _send_verification_email, VERIFY_TOKEN_TTL_HOURS
    user = users_table.get_item(Key={"email": email}).get("Item")
    if not user: return err("User not found.", 404)
    user = _to_py(user)
    if user.get("email_verified"):
        return ok({"message": f"{email} is already verified."})
    verify_token = secrets.token_urlsafe(32)
    verify_token_exp = (
        datetime.now(timezone.utc) + timedelta(hours=VERIFY_TOKEN_TTL_HOURS)
    ).isoformat()
    users_table.update_item(
        Key={"email": email},
        UpdateExpression="SET verify_token = :t, verify_token_exp = :e",
        ExpressionAttributeValues={":t": verify_token, ":e": verify_token_exp},
    )
    _send_verification_email(email, verify_token)
    return ok({"message": f"Verification email resent to {email}."})


@require_admin
def admin_metrics(event):
    """GET /admin/metrics -- every number on Admin -> Reports (v9.12; replaces /admin/stats)."""
    return metrics.admin_metrics(event)


@require_admin
def admin_user_timeline(event, email: str):
    """GET /admin/users/{email}/timeline -- one person's history (v9.14)."""
    return timeline.admin_timeline(event, email)


@require_admin
def admin_send_report(event, body=None):
    """POST /admin/report/send -- email the weekly report to the admin address now."""
    return report.admin_send_report(event, body)


# ── Scrape logs & triggers ────────────────────────────────────────────────────

@require_admin
def get_scrape_logs(event):
    try:
        # v9.5 (#13): read all rows (1-year TTL, one row per run) so "Last run" is the latest
        items = _to_py(_scan_all(scrape_logs_tbl))
        items.sort(key=lambda x: x.get("started_at", ""), reverse=True)
        return ok({"logs": items[:15]})
    except Exception as e:
        print(f"[CW] admin_scrape_logs: {e}")
        return err("Could not fetch scrape logs.", 500)


@require_admin
def invoke_scraper(event):
    try:
        lambda_client.invoke(FunctionName=SCRAPER_FUNCTION, InvocationType="Event")
        return ok({"message": "Scraper invoked. Check logs in ~30 seconds."})
    except Exception as e:
        print(f"[CW] admin_scrape_now: {e}")
        return err("Failed to invoke scraper.", 500)


@require_admin
def get_log_tail(event):
    try:
        streams = logs_client.describe_log_streams(
            logGroupName=LOG_GROUP, orderBy="LastEventTime",
            descending=True, limit=3,
        ).get("logStreams", [])
        if not streams: return ok({"lines": [], "stream": None})
        all_lines = []
        for stream_info in streams[:2]:
            stream = stream_info["logStreamName"]
            events = logs_client.get_log_events(
                logGroupName=LOG_GROUP, logStreamName=stream,
                limit=150, startFromHead=False,
            ).get("events", [])
            for e in events:
                ts = datetime.fromtimestamp(e["timestamp"] / 1000, tz=timezone.utc)
                all_lines.append({"ts": ts.isoformat(), "msg": e["message"].rstrip("\n")})
        all_lines.sort(key=lambda x: x["ts"])
        return ok({"lines": all_lines[-150:], "stream": streams[0]["logStreamName"]})
    except Exception as e:
        print(f"[CW] admin_logs_tail: {e}")
        return err("Could not fetch logs.", 500)


# ── Auth logs & app logs ──────────────────────────────────────────────────────

@require_admin
def get_auth_logs(event):
    try:
        params = event.get("queryStringParameters") or {}
        limit  = min(int(params.get("limit", 100)), 500)
        # v9.3 (#13): Scan `Limit` caps items examined (in hash order), so the old
        # single page returned an arbitrary 100 rows, not the newest. The table is
        # bounded by its 90-day TTL, so read it all and sort.
        items, resp = [], auth_logs_tbl.scan()
        items.extend(resp.get("Items", []))
        while "LastEvaluatedKey" in resp:
            resp = auth_logs_tbl.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))
        items = _to_py(items)
        items.sort(key=lambda x: x.get("ts", ""), reverse=True)
        return ok({"logs": items[:limit]})
    except Exception as e:
        print(f"[CW] admin_auth_logs: {e}")
        return err("Could not fetch auth logs.", 500)


@require_admin
def get_app_logs(event):
    try:
        params = event.get("queryStringParameters") or {}
        limit  = min(int(params.get("limit", 200)), 500)
        source = (params.get("source") or "").strip()

        # DynamoDB Scan `Limit` caps items *examined*, not returned — a small
        # Limit will miss sparse sources (e.g. email) buried beyond the first page.
        # Solution: paginate the full table, applying a server-side FilterExpression
        # when a specific source is requested to reduce read volume.
        scan_kwargs = {}
        if source:
            from boto3.dynamodb.conditions import Attr
            scan_kwargs["FilterExpression"] = Attr("source").eq(source)

        items, resp = [], app_logs_tbl.scan(**scan_kwargs)
        items.extend(resp.get("Items", []))
        while "LastEvaluatedKey" in resp:
            resp = app_logs_tbl.scan(
                ExclusiveStartKey=resp["LastEvaluatedKey"],
                **scan_kwargs,
            )
            items.extend(resp.get("Items", []))

        items = _to_py(items)
        items.sort(key=lambda x: x.get("ts", ""), reverse=True)
        return ok({"logs": items[:limit]})
    except Exception as e:
        print(f"[CW] admin_app_logs: {e}")
        return err("Could not fetch app logs.", 500)


@require_admin
def admin_inbound_logs(event):
    """GET /admin/inbound-logs — app-log entries for inbound email import events."""
    try:
        from boto3.dynamodb.conditions import Attr
        params = event.get("queryStringParameters") or {}
        limit  = min(int(params.get("limit", 200)), 500)
        sender = (params.get("sender") or "").strip().lower()
        fe     = Attr("action").begins_with("inbound-")
        if sender:
            fe = fe & (Attr("sender").eq(sender) | Attr("user").eq(sender))
        items = _to_py(_scan_all(app_logs_tbl, FilterExpression=fe))   # v9.5: was the first 2,000 rows examined
        items.sort(key=lambda x: x.get("ts", ""), reverse=True)
        return ok({"logs": items[:limit], "sender_filter": sender or None})
    except Exception as e:
        print(f"[CW] admin_inbound_logs: {e}")
        return err("Could not fetch inbound logs.", 500)


# ── Feedback (v9.9) ───────────────────────────────────────────────────────────

@require_admin
def admin_feedback_list(event):
    from feedback import admin_list_feedback
    return admin_list_feedback(event)


@require_admin
def admin_feedback_update(event, body, feedback_id):
    from feedback import admin_update_feedback
    return admin_update_feedback(event, body, feedback_id)
