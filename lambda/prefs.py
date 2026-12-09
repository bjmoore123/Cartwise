"""lambda/prefs.py — User preferences, account deletion, unsubscribe, test email.

PDC-09: save_prefs filters to ALLOWED_PREF_KEYS; validates threshold and item lengths.
"""
import os
import re
import urllib.parse
from datetime import datetime, timezone

from helpers import (
    ok, err, _to_py, get_session,
    users_table, sessions_table, revoke_sessions, count_deleted_user,
    DEFAULT_PREFS, ALLOWED_PREF_KEYS,
    FRONTEND_URL, API_URL,
    UNSUB_SECRET, _verify_unsub_token,
    EMAIL_RE, check_rate_limit,
)
from logging_utils import _log_app_event
from shared import unsub as _unsub
from shared import email_layout as L
from shared import mailmeta
from shared import usage
from html import escape as _esc


# ── Prefs ─────────────────────────────────────────────────────────────────────

def get_prefs(event):
    sess = get_session(event)
    if not sess: return err("Not authenticated.", 401)
    user = users_table.get_item(Key={"email": sess["email"]}).get("Item")
    if not user: return err("User not found.", 404)
    prefs = _to_py(user.get("prefs", DEFAULT_PREFS))
    if not prefs.get("notify_email"): prefs["notify_email"] = sess["email"]
    # v9.9: lets a restored session (page reload) know whether to show "Verify your email"
    return ok({"prefs": prefs, "email": sess["email"],
               "email_verified": _to_py(user).get("email_verified", True) is not False})


def save_prefs(event, body):
    sess = get_session(event)
    if not sess: return err("Not authenticated.", 401)
    incoming = body.get("prefs", body)
    # PDC-09: filter to allowed keys only — reject arbitrary key injection
    filtered = {k: v for k, v in incoming.items() if k in ALLOWED_PREF_KEYS}
    prefs    = {**DEFAULT_PREFS, **filtered}
    # Validate notify_email
    ne = (prefs.get("notify_email") or "").strip()
    if ne and (not ne.isascii() or not re.match(EMAIL_RE, ne)):
        return err("Invalid notification email address.")
    # PDC-21: restrict notify_email to login email to prevent email relay abuse
    if ne and ne.lower() != sess["email"].lower():
        return err("Notification email must match your login email.")
    if not ne: prefs["notify_email"] = sess["email"]
    # PDC-09: validate matching config — accept either threshold (int 40-100) or sensitivity string
    matching = prefs.get("matching") or {}
    raw_thresh = matching.get("threshold")
    if isinstance(raw_thresh, (int, float)) and 40 <= int(raw_thresh) <= 100:
        matching = {"threshold": int(raw_thresh)}
    else:
        sens = matching.get("sensitivity", "normal")
        if sens not in ("strict", "normal", "loose"):
            sens = "normal"
        matching = {"sensitivity": sens}
    prefs["matching"] = matching
    # v9.8: BOGO rule — "auto" follows the store's state; "half" / "two" are the user's choice
    if prefs.get("bogo_mode") not in ("auto", "half", "two"):
        prefs["bogo_mode"] = "auto"
    # PDC-09: cap item strings at 200 chars each, cap list at 200 items
    if isinstance(prefs.get("items"), list):
        prefs["items"] = [
            (str(i.get("name", ""))[:200] if isinstance(i, dict) else str(i)[:200])
            for i in prefs["items"][:200]
            if (i.get("name") if isinstance(i, dict) else i)
        ]
    old = users_table.update_item(
        Key={"email": sess["email"]},
        UpdateExpression="SET prefs = :p",
        ExpressionAttributeValues={":p": prefs},
        ReturnValues="UPDATED_OLD",
    ).get("Attributes") or {}
    # v9.14: when and how alerts were turned off / on (Admin → Users timeline and segments)
    old_on = (_to_py(old.get("prefs") or {}) or {}).get("email_enabled") if old.get("prefs") else None
    expr, vals = usage.alerts_change(old_on, prefs.get("email_enabled"), "settings")
    if expr:
        try:
            users_table.update_item(Key={"email": sess["email"]}, UpdateExpression="SET " + expr,
                                    ExpressionAttributeValues=vals)
        except Exception as e:
            print(f"[CW] alerts change not recorded: {e}")
    return ok({"message": "Preferences saved.", "prefs": prefs})


def delete_account(event):
    sess = get_session(event)
    if not sess: return err("Not authenticated.", 401)
    gone = users_table.delete_item(Key={"email": sess["email"]}, ReturnValues="ALL_OLD").get("Attributes")
    sessions_table.delete_item(Key={"token": sess.get("token", "")})
    revoke_sessions(sess["email"])              # v9.5: every other device too
    count_deleted_user(gone or {"email": sess["email"]})     # v9.16: not admin/test accounts
    return ok({"message": "Account deleted."})


# ── Unsubscribe ───────────────────────────────────────────────────────────────

def unsubscribe(event):
    """
    GET  /user/unsubscribe?email=...&token=...  → HTML confirmation page
    POST /user/unsubscribe?email=...&token=...  → sets email_enabled=False
    Token-only auth; no session required. Scope limited to email_enabled toggle.
    """
    qs     = event.get("queryStringParameters") or {}
    email  = (qs.get("email") or "").strip().lower()
    token  = (qs.get("token") or "").strip()
    method = event.get("httpMethod", event.get("requestContext", {}).get("http", {}).get("method", "GET")).upper()

    if not email or not token:
        return _unsub_html("This link isn't complete", "The unsubscribe link is missing part of its address. Try the link from the most recent email.", success=False)
    if not UNSUB_SECRET or UNSUB_SECRET == "changeme-set-in-deploy":
        return _unsub_html("Configuration Error", "Unsubscribe isn't set up on this server yet. Please try again later.", success=False)
    if not _verify_unsub_token(email, token):
        return _unsub_html("This link isn't valid", "The unsubscribe link may have been cut off. Try the link from the most recent email, or sign in and turn off emails in Notifications.", success=False)

    # v9.11: works for every account, verified or not: the signed link is the proof,
    # and an unverified address is exactly the one that may never have asked for mail.
    item = users_table.get_item(Key={"email": email}).get("Item")
    if not item:
        return _unsub_html("Nothing to unsubscribe", "There's no Cartwise account for this address any more, so we won't send it anything.")

    if method == "GET":
        already_off = (_to_py(item.get("prefs") or {}).get("email_enabled", True) is False)
        if already_off:
            return _unsub_html("Already unsubscribed",
                f"Cartwise emails are already turned off for {L.addr(email)}.")
        return _unsub_confirm_page(email, token)

    if method == "POST":
        prefs = _to_py(item.get("prefs") or {}) or {**DEFAULT_PREFS, "notify_email": email}
        prefs["email_enabled"] = False
        now_iso = datetime.now(timezone.utc).isoformat()
        users_table.update_item(
            Key={"email": email},
            UpdateExpression="SET prefs = :p, unsubscribed_at = :t, alerts_off_at = :t, alerts_off_via = :v",
            ExpressionAttributeValues={":p": prefs, ":t": now_iso, ":v": "unsubscribe link"},
        )
        _log_app_event("api", "info", action="unsubscribe", email=email,
                       verified=bool(_to_py(item).get("email_verified", True)))
        return _unsub_html("You're unsubscribed", UNSUB_DONE_MSG.format(email=L.addr(email)))

    return _unsub_html("Something went wrong", "Please open the unsubscribe link from your email again.", success=False)


UNSUB_DONE_MSG = ("You won't get deal alerts or reminders from Cartwise at {email}. "
                  "We'll still send emails you ask for, like a PIN reset link. "
                  "To turn alerts back on, sign in and open Notifications.")


def _unsub_html(title: str, body_html: str, success: bool = True) -> dict:
    app = _esc((FRONTEND_URL or "https://www.cartwise.shopping").rstrip("/"))
    return L.landing_page(title, body_html, ok=success, site=FRONTEND_URL,
                          action_html=f'<a class="btn" href="{app}">Go to Cartwise</a>')


def _unsub_confirm_page(email: str, token: str) -> dict:
    app = _esc((FRONTEND_URL or "https://www.cartwise.shopping").rstrip("/"))
    action_url = f"{API_URL}/user/unsubscribe" if API_URL else "/user/unsubscribe"
    action = _esc(action_url + "?" + urllib.parse.urlencode({"email": email, "token": token}))
    return L.landing_page(
        "Unsubscribe from Cartwise emails?",
        f"This stops weekly deal alerts and reminders to {L.addr(email)}. "
        "You can turn alerts back on whenever you like.",
        site=FRONTEND_URL, ask=True,
        action_html=(f'<form method="POST" action="{action}"><button class="btn danger" type="submit">'
                     f'Yes, unsubscribe me</button></form>'
                     f'<a class="alt" href="{app}">Cancel, keep my emails</a>'))


# ── Test email ────────────────────────────────────────────────────────────────

def send_test_email(event):
    """POST /user/test-email — sends a test alert to the user's notify_email.
    PDC-21: rate-limited to 1 per user per 10 minutes (6/hour bucket)."""
    sess = get_session(event)
    if not sess: return err("Not authenticated.", 401)
    # PDC-21: rate-limit test emails per user
    if not check_rate_limit("test-email", sess["email"], 6):
        return err("Please wait a few minutes before sending another test email.", 429)
    user = users_table.get_item(Key={"email": sess["email"]}).get("Item")
    if not user: return err("User not found.", 404)
    if not _to_py(user).get("email_verified", True):
        return err("Please verify your email address before sending test emails.", 403)
    prefs        = _to_py(user.get("prefs", DEFAULT_PREFS))
    notify_email = (prefs.get("notify_email") or sess["email"]).strip()

    resend_key  = os.environ.get("RESEND_API_KEY", "")
    resend_from = (f"{os.environ.get('RESEND_FROM_NAME','Cartwise Alerts')} "
                   f"<{os.environ.get('RESEND_FROM_ADDR','onboarding@resend.dev')}>")
    if not resend_key:
        return err("Resend API key not configured.", 500)

    link = _unsub.url(API_URL, UNSUB_SECRET, sess["email"])
    hdrs = _unsub.headers(link)
    reason = "Sent because you asked for a test email."
    acct = sess["email"]
    from_line = ("" if notify_email.lower() == acct.lower() else
                 L.p(f"Sent from the Cartwise account {L.addr(acct)}.", small=True, muted=True))
    app = (FRONTEND_URL or "https://www.cartwise.shopping").rstrip("/")
    html = L.email(
        title="Cartwise test email", preheader="Your weekly deal alerts will arrive at this address.",
        heading="Your alerts are set up",
        body=(L.p(f"This is a test from Cartwise. Your weekly deal alerts will arrive at {L.addr(notify_email)}, "
                  "on the morning your store's new Publix ad starts (Wednesday or Thursday, "
                  "depending on the store).")   # v9.17.2
              + from_line + L.button("Open Cartwise", app)),
        unsub_url=link, reason=reason, site=FRONTEND_URL)
    text = L.text("Your Cartwise alerts are set up",
                  f"This is a test from Cartwise. Your weekly deal alerts will arrive at {notify_email}, on the "
                  "morning your store's new Publix ad starts (Wednesday or Thursday, depending on the store).",
                  (f"Sent from the Cartwise account {acct}." if from_line else ""),
                  unsub_url=link, reason=reason, site=FRONTEND_URL)
    try:
        import resend as _resend
        _resend.api_key = resend_key
        msg = {"from": resend_from, "to": [notify_email], "subject": "Cartwise test email",
               "html": html, "text": text}
        if hdrs:
            msg["headers"] = hdrs
        msg["tags"] = mailmeta.tags("test")
        resp = _resend.Emails.send(msg)
        from helpers import dynamodb as _ddb
        mailmeta.record_send(_ddb.Table(os.environ.get("METRICS_TABLE", "cartwise-metrics")), resp, "test",
                             notify_email, sess["email"])
        _log_app_event("email", "info", ok=True,
                       to=notify_email, subject="test-email", kind="test",
                       trigger="manual", user=sess["email"])
        return ok({"message": f"Test email sent to {notify_email}."})
    except Exception as e:
        _log_app_event("email", "error", ok=False,
                       to=notify_email, subject="test-email", kind="test",
                       trigger="manual", user=sess["email"], message=str(e)[:200])
        print(f"[CW] send_test_email: {e}")
        return err("Failed to send email.", 500)


def resend_weekly_email(event):
    """POST /user/resend-weekly — re-trigger the scraper for just this user's email.
    PDC-21: rate-limited to 3 per user per hour."""
    sess = get_session(event)
    if not sess: return err("Not authenticated.", 401)
    # PDC-21: rate-limit resend-weekly per user
    if not check_rate_limit("resend-weekly", sess["email"], 3):
        return err("Please wait before requesting another weekly email.", 429)
    user = users_table.get_item(Key={"email": sess["email"]}).get("Item")
    if not user: return err("User not found.", 404)

    user_py = _to_py(user)
    if not user_py.get("email_verified", True):
        return err("Please verify your email address first.", 403)
    prefs     = user_py.get("prefs", DEFAULT_PREFS)
    store_id  = prefs.get("store_id", "")
    if not store_id:
        return err("No store selected. Please choose a store first.")
    if not prefs.get("email_enabled", True):
        return err("Email alerts are disabled. Enable them in Notifications first.")

    notify_email = (prefs.get("notify_email") or sess["email"]).strip()
    scraper_fn   = os.environ.get("SCRAPER_FUNCTION", "")
    if not scraper_fn:
        return err("Scraper function not configured.", 500)

    import json as _json
    try:
        from helpers import lambda_client
        payload = _json.dumps({
            "source":       "manual-resend",
            "send_emails":  True,
            "target_email": sess["email"],
        }).encode()
        lambda_client.invoke(
            FunctionName  = scraper_fn,
            InvocationType= "Event",   # async — don't wait
            Payload       = payload,
        )
        _log_app_event("email", "info", action="resend-weekly-triggered",
                       user=sess["email"], notify_email=notify_email, store_id=store_id)
        return ok({"message": f"Weekly deals email queued for {notify_email}. It will arrive within a few minutes."})
    except Exception as e:
        print(f"[CW] resend_weekly_email invoke: {e}")
        return err("Failed to trigger email.", 500)
