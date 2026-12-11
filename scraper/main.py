"""
scraper/main.py  (v6 - serverless Lambda)

Lambda entry point. Triggered by EventBridge weekly.
Writes a scrape-job summary record to DynamoDB after each run.
Uses per-user notify_email for alert delivery.

v6 additions:
  - history_deals()  — writes a dated weekly snapshot to deal-history table
"""

import json
import os
import boto3
import hmac
import hashlib
import resend
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal

import time
import secrets as _secrets

from scraper import get_deals_with_status
from shared import email_render
from shared import unsub as _unsub
from shared import email_layout as L
from shared import email_import   # v9.17
from shared import mailmeta
from shared import adweek
from shared.deal_parser import effective_bogo_mode
from shared.matcher import match_deals_for_user
from shared.usage import eastern, day_key, excluded   # v9.16: day_key, excluded

# ── Config ────────────────────────────────────────────────────────────────────

AWS_REGION      = os.environ.get("PDC_REGION", os.environ.get("AWS_REGION", "us-east-1"))
USERS_TABLE     = os.environ["USERS_TABLE"]
DEALS_TABLE     = os.environ["DEALS_TABLE"]
SCRAPE_LOGS_TBL = os.environ.get("SCRAPE_LOGS_TABLE", "cartwise-scrape-logs")
HISTORY_TABLE   = os.environ.get("HISTORY_TABLE", "")
CORPUS_TABLE    = os.environ.get("CORPUS_TABLE", "")

resend.api_key  = os.environ["RESEND_API_KEY"]
FRONTEND_URL    = os.environ.get("FRONTEND_URL", "")
API_URL         = os.environ.get("API_URL", "")        # base URL for unsubscribe endpoint
UNSUB_SECRET    = (os.environ.get("UNSUB_SECRET", "") or "").strip()
RESEND_FROM    = (
    f"{os.environ.get('RESEND_FROM_NAME','Cartwise Alerts')} "
    f"<{os.environ.get('RESEND_FROM_ADDR','onboarding@resend.dev')}>"
)

dynamodb        = boto3.resource("dynamodb", region_name=AWS_REGION)
users_table     = dynamodb.Table(USERS_TABLE)
deals_table     = dynamodb.Table(DEALS_TABLE)
scrape_logs_tbl = dynamodb.Table(SCRAPE_LOGS_TBL)
APP_LOGS_TBL    = os.environ.get("APP_LOGS_TABLE", "cartwise-app-logs")
app_logs_tbl    = dynamodb.Table(APP_LOGS_TBL)
metrics_tbl     = dynamodb.Table(os.environ.get("METRICS_TABLE", "cartwise-metrics"))   # v9.12


# ── DynamoDB helpers ──────────────────────────────────────────────────────────

def to_python(obj):
    if isinstance(obj, Decimal):
        return int(obj) if obj == int(obj) else float(obj)
    if isinstance(obj, dict):  return {k: to_python(v) for k, v in obj.items()}
    if isinstance(obj, list):  return [to_python(i) for i in obj]
    return obj


def _log_email(to: str, subject: str, ok: bool, user: str = "", message: str = "", kind: str = "weekly"):
    """Log an email delivery attempt to app_logs DynamoDB table."""
    try:
        import secrets as _sec
        now = datetime.now(timezone.utc).isoformat()
        app_logs_tbl.put_item(Item={
            "log_id":  f"{now}#{_sec.token_hex(4)}",
            "ts":      now,
            "source":  "email",
            "level":   "info" if ok else "error",
            "ok":      ok,
            "to":      to,
            "subject": subject[:120],
            "kind":    kind,                    # v9.12: for the admin report
            "trigger": "scheduled",
            "user":    user,
            "message": message[:200],
            "expires_at": int((datetime.now(timezone.utc) + timedelta(days=30)).timestamp()),  # v9.3
        })
    except Exception:
        pass


def get_all_users() -> list[dict]:
    items, resp = [], users_table.scan(ProjectionExpression="email, prefs, email_verified, report_exclude")
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = users_table.scan(
            ProjectionExpression="email, prefs, email_verified, report_exclude",
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        items.extend(resp.get("Items", []))
    return [to_python(u) for u in items]


CHUNK_SIZE = 200  # deals per DynamoDB row (~200 rows * ~200 bytes = ~40KB per chunk, well under 400KB)

def _chunk_key(store_id: str, gen: str, i: int) -> str:
    """Same key scheme as lambda/deals.py _chunk_key (legacy rows have no gen)."""
    return f"{store_id}#{gen}#{i}" if gen else f"{store_id}#{i}"


def cache_deals(store_id: str, deals: list[dict]):
    """Write this week's deals for a store without a window where readers see nothing.

    v9.2.2 (#6): the old version deleted the previous chunks first, so a failure
    mid-write (or a reader in between) saw a partial or empty cache. Now:
      1. write new chunks under a fresh generation key  store_id#<gen>#N
      2. switch the index row to the new generation
      3. delete the previous generation's chunks (legacy store_id#N rows included)
    """
    now        = datetime.now(timezone.utc)
    fetched_at = now.isoformat()
    gen        = now.strftime("%Y%m%dT%H%M%S") + _secrets.token_hex(2)
    ttl_epoch  = int((now + timedelta(days=10)).timestamp())
    chunks = [deals[i:i+CHUNK_SIZE] for i in range(0, max(len(deals), 1), CHUNK_SIZE)]
    num_chunks = len(chunks)

    old_meta = {}
    try:
        old_meta = deals_table.get_item(Key={"store_id": store_id}).get("Item") or {}
    except Exception as e:
        print(f"  WARNING: could not read old cache index for {store_id}: {e}")

    # 1. New chunks (if this raises, the old cache is untouched)
    for i, chunk in enumerate(chunks):
        deals_table.put_item(Item={
            "store_id":    _chunk_key(store_id, gen, i),
            "gen":         gen,
            "fetched_at":  fetched_at,
            "deals":       json.dumps(chunk),
            "count":       len(chunk),
            "num_chunks":  num_chunks,
            "chunk_index": i,
            "expires_at":  ttl_epoch,
        })

    # 2. Switch the index row (no deals, just metadata) to the new generation
    deals_table.put_item(Item={
        "store_id":   store_id,
        "fetched_at": fetched_at,
        "count":      len(deals),
        "num_chunks": num_chunks,
        "gen":        gen,
        "expires_at": ttl_epoch,
    })

    # 3. Remove the previous generation (best effort; TTL cleans up leftovers)
    old_gen = str(old_meta.get("gen", "") or "")
    if old_meta and old_gen != gen:
        for i in range(int(old_meta.get("num_chunks", 0))):
            try:
                deals_table.delete_item(Key={"store_id": _chunk_key(store_id, old_gen, i)})
            except Exception as e:
                print(f"  WARNING: could not delete old chunk {i} for {store_id}: {e}")


def _parse_valid_date(vf: str, today: date):
    """Publix valid date -> date (shared/adweek.py since v9.15.1)."""
    return adweek.parse(vf, today)


def _ad_start(deals: list[dict], today: date | None = None):
    """The day this store's weekly ad started, or None. Publix runs two cycles:
    Wednesday–Tuesday and Thursday–Wednesday, moved around holidays (v9.15)."""
    return adweek.start(deals, today)


def _week_start(deals: list[dict], today: date | None = None) -> str:
    """Monday of the ad week, from the weekly ad's valid_from dates (v9.6).

    The old version only parsed formats Publix no longer sends, looked at the first
    deal (often a TPR with a "1/1" placeholder) and fell back to "this Monday". A
    manual scrape on Monday or Tuesday therefore filed LAST week's ad under the new
    week. Now: the most common real valid_from among weekly-ad deals decides.
    """
    today = today or date.today()
    start = _ad_start(deals, today) or today
    monday = start - timedelta(days=start.weekday())
    return monday.strftime("%Y-%m-%d")


def _slim_deal(d: dict) -> dict:
    """Return a lightweight deal shape for history storage (strips large fields)."""
    return {
        "id":          d.get("id", ""),
        "title":       d.get("title", ""),
        "savings":     d.get("savings", ""),
        "saving_type": d.get("saving_type", ""),
        "is_bogo":     d.get("is_bogo", False),
        "department":  d.get("department", ""),
        "brand":       d.get("brand", ""),
        # v9.4: what history needs to chart and compare real prices
        "final_price": d.get("final_price") or 0,
        "save_line":   d.get("save_line", ""),
        **({"regular_price": d["regular_price"]} if d.get("regular_price") else {}),
    }


def history_deals(store_id: str, deals: list[dict], week_start: str):
    """
    Write a weekly snapshot of deals to the deal-history table.
    Composite key: PK=store_id (just store number), SK=week or week#chunk_index.
    Key examples: PK="1546" SK="2026-03-16" (index), SK="2026-03-16#0" (chunk).
    TTL: 52 weeks from now.
    """
    if not HISTORY_TABLE:
        return

    history_tbl = dynamodb.Table(HISTORY_TABLE)
    slim_deals  = [_slim_deal(d) for d in deals]
    fetched_at  = datetime.now(timezone.utc).isoformat()
    ttl_epoch   = int((datetime.now(timezone.utc) + timedelta(weeks=52)).timestamp())

    chunks     = [slim_deals[i:i+CHUNK_SIZE] for i in range(0, max(len(slim_deals), 1), CHUNK_SIZE)]
    num_chunks = len(chunks)

    # Delete old chunks for this store+week before writing (prevents stale accumulation)
    try:
        from boto3.dynamodb.conditions import Key as DKey
        old = history_tbl.query(
            KeyConditionExpression=DKey("store_id").eq(store_id) & DKey("sk").begins_with(f"{week_start}"),
            ProjectionExpression="store_id, sk",
        )
        for item in old.get("Items", []):
            history_tbl.delete_item(Key={"store_id": item["store_id"], "sk": item["sk"]})
    except Exception:
        pass  # table may be empty or old schema — safe to ignore

    for i, chunk in enumerate(chunks):
        history_tbl.put_item(Item={
            "store_id":    store_id,
            "sk":          f"{week_start}#{i}",
            "fetched_at":  fetched_at,
            "deals":       json.dumps(chunk),
            "count":       len(chunk),
            "num_chunks":  num_chunks,
            "chunk_index": i,
            "expires_at":  ttl_epoch,
        })

    # Index row — no deals, just metadata
    history_tbl.put_item(Item={
        "store_id":   store_id,
        "sk":         week_start,
        "week":       week_start,
        "fetched_at": fetched_at,
        "count":      len(slim_deals),
        "num_chunks": num_chunks,
        "expires_at": ttl_epoch,
    })

    # v9.2.1: invalidate the API's persisted history summary so the next
    # /deals/history request rebuilds it with this week's snapshot.
    try:
        history_tbl.delete_item(Key={"store_id": store_id, "sk": "_summary"})
    except Exception as e:
        print(f"  WARNING: could not invalidate history summary for {store_id}: {e}")

    print(f"  History snapshot written: {store_id}/{week_start} ({len(slim_deals)} deals, {num_chunks} chunk(s))")


def write_scrape_log(log: dict):
    """Persist scrape job summary to DynamoDB with a 1-year TTL."""
    try:
        log["expires_at"] = int((datetime.now(timezone.utc) + timedelta(days=365)).timestamp())
        scrape_logs_tbl.put_item(Item=log)
    except Exception as e:
        print(f"WARNING: failed to write scrape log: {e}")


# ── Email ─────────────────────────────────────────────────────────────────────

def _unsub_token(email: str) -> str:
    """HMAC-SHA256 of email — matches api.py logic. Returns hex string."""
    return hmac.new(
        UNSUB_SECRET.encode(),
        email.lower().strip().encode(),
        hashlib.sha256,
    ).hexdigest()

def _unsub_url(account_email: str) -> str:
    """Full unsubscribe URL for an account (shared/unsub.py); "" if not configured."""
    return _unsub.url(API_URL, UNSUB_SECRET, account_email)

def build_html(matches, store_id, store_name, frontend_url="", account_email="", bogo_mode="two", ad=None):
    """v9.3: rendered by shared/email_render.py from the normalized offer."""
    unsub_url = _unsub_url(account_email) if account_email else ""
    return email_render.build_html(matches, store_id, store_name, frontend_url,
                                   unsub_url=unsub_url, account_email=account_email,
                                   bogo_mode=bogo_mode, ad=ad)


def send_alert(notify_email: str, matches: list[dict], store_id: str, store_name: str,
               account_email: str = "", bogo_mode: str = "two", ad=None):
    """ad: (start, end) of the store's current ad (shared/adweek.window), shown in subject and header."""
    subject   = email_render.subject_line(matches, ad=ad)
    unsub_url = _unsub_url(account_email) if account_email else ""
    msg = {
        "from":    RESEND_FROM,
        "to":      [notify_email],
        "subject": subject,
        "html":    build_html(matches, store_id, store_name, FRONTEND_URL, account_email=account_email,
                              bogo_mode=bogo_mode, ad=ad),
        "text":    email_render.build_text(matches, store_name, unsub_url, bogo_mode=bogo_mode,
                                           frontend_url=FRONTEND_URL, ad=ad),
    }
    if unsub_url:
        # v9.3: one-click unsubscribe (RFC 8058); POST /user/unsubscribe accepts the same query
        msg["headers"] = {
            "List-Unsubscribe":      f"<{unsub_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
    msg["tags"] = mailmeta.tags("weekly")
    try:
        resp = resend.Emails.send(msg)
        mailmeta.record_send(metrics_tbl, resp, "weekly", notify_email, account_email)
        _log_email(notify_email, subject, ok=True, user=account_email)
        print(f"   Email sent → {notify_email}")
    except Exception as exc:
        _log_email(notify_email, subject, ok=False, user=account_email, message=str(exc)[:200])
        print(f"   Email FAILED → {notify_email}: {exc}")
        raise

# ── Lambda handler ────────────────────────────────────────────────────────────

def purge_inactive_users() -> None:
    """Monthly cleanup: delete accounts created > 30 days ago that have
    no store selected OR an empty shopping list. These are users who signed
    up but never completed setup and are no longer active.

    Logs each deletion and a summary to app_logs.
    """
    import secrets as _sec
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    print(f"\nMonthly cleanup — cutoff: {cutoff[:10]}")
    print("=" * 50)

    # Full scan; users table is small
    items, resp = [], users_table.scan(
        ProjectionExpression="email, created_at, prefs, report_exclude",
    )
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = users_table.scan(
            ProjectionExpression="email, created_at, prefs, report_exclude",
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        items.extend(resp.get("Items", []))

    users = [to_python(u) for u in items]
    deleted, skipped = [], []

    for u in users:
        email      = u.get("email", "")
        created_at = u.get("created_at", "")
        prefs      = u.get("prefs") or {}

        # Skip the metadata sentinel row if present
        if email == "__meta__":
            continue

        # Only target accounts older than 30 days
        if not created_at or created_at >= cutoff:
            continue

        store_id = (prefs.get("store_id") or "").strip()
        items_list = prefs.get("items") or []
        incomplete = (not store_id) or (len(items_list) == 0)

        if not incomplete:
            continue

        reason = []
        if not store_id:    reason.append("no store")
        if not items_list:  reason.append("empty list")

        try:
            users_table.delete_item(Key={"email": email})
            deleted.append(email)
            if not excluded(u):                     # v9.16: admin / test accounts aren't counted
                try:                                # v9.5: count in Admin "Users Deleted"
                    users_table.update_item(
                        Key={"email": "__meta__"},
                        UpdateExpression="ADD deleted_count :one SET last_deleted_at = :ts",
                        ExpressionAttributeValues={":one": 1, ":ts": datetime.now(timezone.utc).isoformat()},
                    )
                    _add_day_count("del", {"count": 1})     # v9.16: deletions per day, for the report week
                except Exception as e:
                    print(f"  WARNING: deleted_count update failed: {e}")
            print(f"  Deleted: {email} ({', '.join(reason)}, created {created_at[:10]})")

            now = datetime.now(timezone.utc).isoformat()
            app_logs_tbl.put_item(Item={
                "log_id":  f"{now}#{_sec.token_hex(4)}",
                "ts":      now,
                "source":  "api",
                "level":   "info",
                "action":  "cleanup-user-deleted",
                "message": f"Inactive account deleted: {email} ({', '.join(reason)})",
                "user":    email,
                "expires_at": int((datetime.now(timezone.utc) + timedelta(days=90)).timestamp()),  # v9.3
            })
        except Exception as e:
            skipped.append(email)
            print(f"  ERROR deleting {email}: {e}")

    summary = f"Cleanup complete. Deleted: {len(deleted)}, Errors: {len(skipped)}"
    print(f"\n{summary}")

    # Log summary
    try:
        now = datetime.now(timezone.utc).isoformat()
        app_logs_tbl.put_item(Item={
            "log_id":         f"{now}#{_sec.token_hex(4)}",
            "ts":             now,
            "source":         "api",
            "level":          "info",
            "action":         "cleanup-summary",
            "message":        summary,
            "deleted_count":  len(deleted),
            "error_count":    len(skipped),
            "expires_at":     int((datetime.now(timezone.utc) + timedelta(days=90)).timestamp()),  # v9.3
        })
    except Exception:
        pass


# ── Verification reminders (v9.11) ────────────────────────────────────────────
# Accounts that never clicked the verification link get up to 4 reminders, one a
# week: at 7, 14, 21 and 28 days after sign-up. Runs daily, so each person's
# reminders keep a 7-day rhythm from their own sign-up date. Each reminder carries
# a fresh link (the sign-up link expires after 48 hours) that stays valid for 7 days.
VERIFY_REMINDERS_MAX   = 4
VERIFY_REMINDER_EVERY  = timedelta(days=7)
VERIFY_REMINDER_GAP    = timedelta(days=6)      # never two within a week, even for old accounts catching up
VERIFY_REMINDER_LINK   = timedelta(days=7)


def _verify_reminder_email(email: str, verify_url: str, n: int, unsub_url: str = "") -> tuple[str, str, str]:
    """(subject, html, text) for reminder n of VERIFY_REMINDERS_MAX."""
    last = n >= VERIFY_REMINDERS_MAX
    subject = ("Last reminder: verify your Cartwise email" if last else "Reminder: verify your Cartwise email")
    reason = "Sent because this address signed up for Cartwise."
    tail = ("This is the last reminder we'll send." if last else
            f"This is reminder {n} of {VERIFY_REMINDERS_MAX}.")
    html = L.email(
        title=subject, preheader="Your weekly Publix deal alerts are waiting on one click.",
        heading="One last step" if last else "Finish setting up Cartwise",
        body=(L.p(f"You signed up with {L.addr(email)} but haven't confirmed it yet, so your weekly deal "
                  "alerts are on hold.")
              + L.button("Verify my email", verify_url)
              + L.p(f"The link expires in 7 days. {tail} Didn't sign up? Unsubscribe below and we won't "
                    "email you again.", small=True, muted=True, last=True)),
        unsub_url=unsub_url, reason=reason, site=FRONTEND_URL)
    text = L.text("Finish setting up Cartwise",
                  f"You signed up with {email} but haven't confirmed it yet, so your weekly deal alerts are on hold.",
                  f"Verify your email (link expires in 7 days):\n{verify_url}",
                  f"{tail} Didn't sign up? Unsubscribe below and we won't email you again.",
                  unsub_url=unsub_url, reason=reason, site=FRONTEND_URL)
    return subject, html, text


def _reminder_due(u: dict, now: datetime):
    """The reminder number to send now (1..4), or None."""
    if u.get("email_verified") is not False or u.get("email") == "__meta__":
        return None                                 # verified, or a legacy account with no flag
    if (u.get("prefs") or {}).get("email_enabled") is False:
        return None                                 # unsubscribed
    if u.get("email_bounced_at"):
        return None                                 # v9.17.3: the address hard-bounced; don't keep mailing it
    sent = int(u.get("verify_reminders") or 0)
    if sent >= VERIFY_REMINDERS_MAX:
        return None
    try:
        created = datetime.fromisoformat(str(u.get("created_at") or ""))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if now < created + VERIFY_REMINDER_EVERY * (sent + 1):
        return None
    last = u.get("last_verify_reminder_at")
    if last:
        try:
            last_dt = datetime.fromisoformat(str(last))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            if now - last_dt < VERIFY_REMINDER_GAP:
                return None
        except ValueError:
            pass
    return sent + 1


def _count_verify_email(email: str, now: datetime) -> None:
    """v9.13: one more verification email actually accepted by Resend (shown in Admin → Users).
    The reminder number above is claimed before sending, so it can't tell a failed send apart."""
    try:
        users_table.update_item(
            Key={"email": email}, UpdateExpression="ADD verify_emails :one SET last_verify_email_at = :now",
            ConditionExpression="attribute_exists(email)",
            ExpressionAttributeValues={":one": 1, ":now": now.isoformat()})
    except Exception as e:
        print(f"  WARNING: verify email count not saved for {email}: {e}")


def send_verify_reminders(now: datetime | None = None) -> dict:
    """Daily job: email reminders to unverified accounts that are due one."""
    import urllib.parse
    now = now or datetime.now(timezone.utc)
    fields = ("email, email_verified, created_at, verify_reminders, last_verify_reminder_at, prefs.email_enabled, "
              "email_bounced_at")   # v9.17.3
    items, resp = [], users_table.scan(ProjectionExpression=fields)
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = users_table.scan(ProjectionExpression=fields, ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    sent, failed, skipped = [], [], 0
    for u in (to_python(i) for i in items):
        n = _reminder_due(u, now)
        if not n:
            continue
        email = u["email"]
        token = _secrets.token_urlsafe(32)
        try:
            # Claim this reminder first: if two runs overlap, only one sends it.
            users_table.update_item(
                Key={"email": email},
                UpdateExpression="SET verify_reminders = :n, last_verify_reminder_at = :now, "
                                 "verify_token = :t, verify_token_exp = :e",
                ConditionExpression="email_verified = :f AND "
                                    "(attribute_not_exists(verify_reminders) OR verify_reminders = :prev)",
                ExpressionAttributeValues={":n": n, ":prev": n - 1, ":now": now.isoformat(), ":f": False,
                                           ":t": token, ":e": (now + VERIFY_REMINDER_LINK).isoformat()},
            )
        except Exception as e:
            if "ConditionalCheckFailed" in str(e):
                skipped += 1
                continue
            failed.append(email); print(f"  ERROR claiming reminder for {email}: {e}")
            continue
        url = f"{API_URL}/auth/verify-email?" + urllib.parse.urlencode({"token": token, "email": email})
        unsub_url = _unsub_url(email)
        subject, html, text = _verify_reminder_email(email, url, n, unsub_url)
        msg = {"from": RESEND_FROM, "to": [email], "subject": subject, "html": html, "text": text}
        if unsub_url:
            msg["headers"] = _unsub.headers(unsub_url)
        msg["tags"] = mailmeta.tags("reminder")
        try:
            resp = resend.Emails.send(msg)
            sent.append(email)
            mailmeta.record_send(metrics_tbl, resp, "reminder", email, email)
            _count_verify_email(email, now)
            _log_email(email, subject, True, user=email, kind="reminder",
                       message=f"verification reminder {n} of {VERIFY_REMINDERS_MAX}")
            print(f"  Reminder {n}/{VERIFY_REMINDERS_MAX} -> {email}")
        except Exception as e:
            failed.append(email)
            _log_email(email, subject, False, user=email, message=str(e), kind="reminder")
            print(f"  ERROR sending reminder to {email}: {e}")
    summary = {"sent": len(sent), "failed": len(failed), "skipped": skipped}
    try:
        stamp = now.isoformat()
        app_logs_tbl.put_item(Item={
            "log_id": f"{stamp}#{_secrets.token_hex(4)}", "ts": stamp, "source": "api",
            "level": "error" if failed else "info", "action": "verify-reminders",
            "message": f"Verification reminders: {len(sent)} sent, {len(failed)} failed",
            **summary, "expires_at": int((now + timedelta(days=90)).timestamp()),
        })
    except Exception:
        pass
    print(f"Verification reminders: {summary}")
    return summary


# ── v9.17: one-time list-import guide email ──────────────────────────────────
# Sent once to verified accounts with fewer than LIST_IMPORT_MAX_ITEMS items that have never
# imported a list by email. Waits LIST_IMPORT_WAIT after sign-up (new people are still going
# through the welcome tour, which links the same guide). Runs daily with the verify reminders.
LIST_IMPORT_MAX_ITEMS = 5
LIST_IMPORT_WAIT      = timedelta(days=3)
LIST_IMPORT_PAUSE_S   = 0.6          # stay under Resend's per-second limit on the first big run
LIST_IMPORTS_FLAG     = "list_imports_v917"   # lambda/timeline.py sets it once old imports are marked
INBOUND_EMAIL_ADDR    = os.environ.get("INBOUND_EMAIL_ADDR", "cartwise@minaushii.resend.app")


def _list_import_due(u: dict, now: datetime) -> bool:
    if not u.get("email") or u.get("email") == "__meta__":
        return False
    if u.get("email_verified") is False:                       # verify reminders handle these
        return False
    if u.get("list_import_email_at") or u.get("list_imported_at"):
        return False                                           # sent before, or has imported
    if u.get("email_bounced_at") or excluded(u):
        return False
    # Skip anyone unsubscribed NOW. Every way of opting out sets email_enabled False: the unsubscribe link,
    # one-click unsubscribe, a spam complaint, Notifications, admin. Someone who turned alerts back on
    # has re-subscribed and may get it.
    prefs = u.get("prefs") or {}
    if prefs.get("email_enabled") is False:
        return False
    if len(prefs.get("items") or []) >= LIST_IMPORT_MAX_ITEMS:
        return False
    try:
        created = datetime.fromisoformat(str(u.get("created_at") or ""))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return now >= created + LIST_IMPORT_WAIT


def send_list_import_emails(now: datetime | None = None, dry_run: bool = False) -> dict:
    """Daily job: the list-import guide email, once per account that is due it.
    dry_run: send nothing, change nothing; return who would get it (source=list-import-preview)."""
    now = now or datetime.now(timezone.utc)
    meta = to_python(users_table.get_item(Key={"email": "__meta__"}).get("Item") or {})
    if not meta.get(LIST_IMPORTS_FLAG):
        print("List-import emails: waiting for the deploy to mark earlier imports")
        return {"sent": 0, "failed": 0, "skipped": 0, "waiting": True}
    # "items" is a DynamoDB reserved word: it needs a placeholder (moto doesn't check this; AWS does)
    scan = {"ProjectionExpression": ("email, email_verified, created_at, list_import_email_at, list_imported_at, "
                                     "email_bounced_at, report_exclude, prefs.email_enabled, prefs.#it"),
            "ExpressionAttributeNames": {"#it": "items"}}
    items, resp = [], users_table.scan(**scan)
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = users_table.scan(**scan, ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    if dry_run:
        due = sorted(u["email"] for u in (to_python(i) for i in items) if _list_import_due(u, now))
        return {"would_send": len(due), "accounts": due}
    sent, failed, skipped = [], [], 0
    for u in (to_python(i) for i in items):
        if not _list_import_due(u, now):
            continue
        email = u["email"]
        try:
            # Claim it first: if two runs overlap, only one sends it; an import in between also stops it.
            users_table.update_item(
                Key={"email": email}, UpdateExpression="SET list_import_email_at = :now",
                ConditionExpression="attribute_exists(email) AND attribute_not_exists(list_import_email_at) "
                                    "AND attribute_not_exists(list_imported_at)",
                ExpressionAttributeValues={":now": now.isoformat()})
        except Exception as e:
            if "ConditionalCheckFailed" in str(e):
                skipped += 1
                continue
            failed.append(email); print(f"  ERROR claiming list-import email for {email}: {e}")
            continue
        unsub_url = _unsub_url(email)
        subject, html, text = email_import.list_import_email(
            inbound_addr=INBOUND_EMAIL_ADDR, account_email=email, site=FRONTEND_URL, unsub_url=unsub_url)
        msg = {"from": RESEND_FROM, "to": [email], "subject": subject, "html": html, "text": text,
               "tags": mailmeta.tags("list_import")}
        if unsub_url:
            msg["headers"] = _unsub.headers(unsub_url)
        if sent or failed:
            time.sleep(LIST_IMPORT_PAUSE_S)
        try:
            resp = resend.Emails.send(msg)
            sent.append(email)
            mailmeta.record_send(metrics_tbl, resp, "list_import", email, email)
            _log_email(email, subject, True, user=email, kind="list_import",
                       message=f"list-import guide ({len((u.get('prefs') or {}).get('items') or [])} items on list)")
            print(f"  List-import guide -> {email}")
        except Exception as e:
            failed.append(email)
            _log_email(email, subject, False, user=email, message=str(e), kind="list_import")
            print(f"  ERROR sending list-import guide to {email}: {e}")
            try:   # release the claim so tomorrow's run tries again
                users_table.update_item(Key={"email": email}, UpdateExpression="REMOVE list_import_email_at")
            except Exception:
                pass
    summary = {"sent": len(sent), "failed": len(failed), "skipped": skipped}
    try:
        stamp = now.isoformat()
        app_logs_tbl.put_item(Item={
            "log_id": f"{stamp}#{_secrets.token_hex(4)}", "ts": stamp, "source": "api",
            "level": "error" if failed else "info", "action": "list-import-emails",
            "message": f"List-import guide emails: {len(sent)} sent, {len(failed)} failed",
            **summary, "expires_at": int((now + timedelta(days=90)).timestamp()),
        })
    except Exception:
        pass
    print(f"List-import emails: {summary}")
    return summary


def handler(event, context):
    """Lambda entry point -- called by EventBridge, admin, or self-invoked as store worker.

    Invocation modes:
      1. EventBridge weekly rule     -> ORCHESTRATOR: scan users, fan-out per-store workers
      2. Admin manual trigger        -> ORCHESTRATOR: same fan-out, but send_emails=False
      3. source=store-worker         -> WORKER: process one store (fetch, match, email)
      4. source=manual-resend        -> scrape + email one user only
      5. source=monthly-cleanup      -> delete inactive accounts
      6. source=verify-reminders     -> daily: remind unverified accounts (4, weekly),
                                        and v9.17: the one-time list-import guide email
      7. source=list-import-preview  -> v9.17: who would get that email today (sends nothing)
    """
    source       = event.get("source", "")
    detail_type  = event.get("detail-type", "")
    target_email = (event.get("target_email") or "").strip().lower()

    # v9.11: daily verification reminders; v9.17: and the one-time list-import guide email
    if source == "verify-reminders":
        out = {"verify_reminders": send_verify_reminders()}
        try:
            out["list_import"] = send_list_import_emails()
        except Exception as e:
            print(f"ERROR list-import emails: {e}")
            out["list_import"] = "failed"
        return {"statusCode": 200, "body": json.dumps(out)}

    # v9.17: who the list-import email would go to today (sends nothing)
    if source == "list-import-preview":
        return {"statusCode": 200, "body": json.dumps(send_list_import_emails(dry_run=True))}

    # Monthly inactive-account cleanup
    if source == "monthly-cleanup":
        purge_inactive_users()
        return {"statusCode": 200, "body": "Cleanup done."}

    # Per-store worker — invoked by orchestrator
    if source == "store-worker":
        _store_worker(event)
        return {"statusCode": 200, "body": "Store worker done."}

    # Explicit resend for a single user (no fan-out, runs inline)
    if source == "manual-resend" and target_email:
        users = get_all_users()
        user = next((u for u in users if u.get("email", "").lower() == target_email), None)
        if user:
            sid = (user.get("prefs") or {}).get("store_id", "")
            if sid:
                _store_worker({
                    "source": "store-worker",
                    "store_id": sid,
                    "store_name": (user.get("prefs") or {}).get("store_name", ""),
                    "users": [user],
                    "send_emails": True,
                })
        return {"statusCode": 200, "body": "Done (single-user resend)."}

    # Scheduled EventBridge trigger or admin manual -> orchestrator fan-out
    send_emails = (source == "aws.events") or (detail_type == "Scheduled Event")
    _orchestrator(send_emails=send_emails)
    return {"statusCode": 200, "body": "Done (orchestrator)."}


FETCH_RETRY_DELAY_S = int(os.environ.get("FETCH_RETRY_DELAY_S", "20"))


def _log_scrape_problem(store_id: str, store_name: str, message: str, level: str = "error", **fields):
    """app_logs entry (source=scraper) so a skipped store shows up in Admin → Logs.
    v9.17.1: also the per-store result (info) and the low-deal-count warning."""
    try:
        now = datetime.now(timezone.utc)
        app_logs_tbl.put_item(Item={
            "log_id":     f"{now.isoformat()}#{_secrets.token_hex(4)}",
            "ts":         now.isoformat(),
            "source":     "scraper",
            "level":      level,
            "store_id":   str(store_id),
            "store_name": store_name or "",
            "message":    message[:300],
            "expires_at": int((now + timedelta(days=30)).timestamp()),
            **{k: v for k, v in fields.items() if v is not None},
        })
    except Exception as e:
        print(f"  WARNING: could not write scraper log: {e}")


def fetch_deals_safely(store_id: str):
    """Fetch deals, retrying once. Returns (deals, problem); problem is "" when the data is usable.

    Usable means every source answered and at least one deal came back. Anything
    else keeps last week's cache, history and corpus as they are (v9.2.2 #6).
    """
    problem = ""
    for attempt in (1, 2):
        try:
            deals, failed = get_deals_with_status(store_id)
        except Exception as e:
            deals, failed = [], [f"exception: {e}"]
        if failed:
            problem = f"source(s) failed: {', '.join(failed)} ({len(deals)} deals from the rest)"
        elif not deals:
            problem = "Publix returned 0 deals"
        else:
            return deals, ""
        print(f"  attempt {attempt}: {problem}")
        if attempt == 1 and FETCH_RETRY_DELAY_S > 0:
            time.sleep(FETCH_RETRY_DELAY_S)
    return deals, problem


# v9.17.1: a fetch that "worked" but brought back under this share of the store's previous count
# is logged as a warning (the deals are still used: a real ad change can lower the count, and
# keeping last week's deals would be worse). Normal is about 1,700-2,000 deals per store.
LOW_DEALS_SHARE = 0.5


def _previous_count(store_id: str):
    """Deal count in the store's cache index row before this run overwrites it, or None."""
    try:
        meta = deals_table.get_item(Key={"store_id": store_id}).get("Item") or {}
        return int(meta["count"]) if meta.get("count") is not None else None
    except Exception as e:
        print(f"  WARNING: could not read previous deal count for {store_id}: {e}")
        return None


def _run_mode(send_emails: bool, job_id: str) -> str:
    return "daily" if (send_emails and job_id) else ("resend" if send_emails else "manual")


def _store_worker(event):
    """Process a single store: fetch deals, cache, write history, match users, send emails."""
    store_id    = event["store_id"]
    store_name  = event.get("store_name", "")
    store_users = event.get("users", [])
    send_emails = event.get("send_emails", False)
    job_id      = event.get("job_id", "")

    print(f"▶ Worker: {store_name or f'Store #{store_id}'} — {len(store_users)} user(s)")
    daily = bool(send_emails and job_id)          # v9.16: the scheduled daily run (not manual / resends)

    deals, problem = fetch_deals_safely(store_id)
    if problem and daily:
        _add_day_count("fetch", {"stores_failed": 1, "users": len(store_users)})
    if problem:
        # Keep the last good cache: no cache/history/corpus writes and no emails
        # built from partial data. Admin can re-run or resend once Publix recovers.
        msg = f"Skipped store {store_id}: {problem}. Kept the previous cache; no emails sent."
        print(f"  ERROR: {msg}")
        _log_scrape_problem(store_id, store_name, msg, job_id=job_id or None,
                            deal_count=len(deals), users=len(store_users))
        return
    print(f"  {len(deals)} deals fetched")
    if daily:
        _add_day_count("fetch", {"stores": 1, "deals": len(deals), "users": len(store_users)})

    # v9.17.1: per-store result row and the low-count warning (read before cache_deals overwrites it)
    prev = _previous_count(store_id)
    result = {"job_id": job_id or None, "mode": _run_mode(send_emails, job_id), "deal_count": len(deals),
              "previous_count": prev, "users": len(store_users)}
    if prev and len(deals) < prev * LOW_DEALS_SHARE:
        _log_scrape_problem(store_id, store_name,
                            f"Store got under half its previous deal count ({len(deals)} vs {prev}); "
                            "used anyway, emails sent as usual", level="warn", action="store-low-deals", **result)

    try:
        cache_deals(store_id, deals)
    except Exception as e:
        print(f"  WARNING: cache failed: {e}")

    try:
        week_start = _week_start(deals)
        history_deals(store_id, deals, week_start)
    except Exception as e:
        print(f"  WARNING: history write failed: {e}")

    # v9.8.4: autocomplete now comes from the 52-week history index; the global
    # corpus row is no longer written (it hit the 400 KB item limit on 2026-04-08).

    # v9.15: the weekly run fires Wednesday AND Thursday. Each store emails once per ad, on the
    # run when its new ad has just started (Wednesday-cycle stores on Wednesday, Thursday-cycle
    # stores on Thursday). One-user resends (no job_id) always send.
    if send_emails and job_id:
        go, why = _should_send_ad(store_id, deals)
        print(f"  Alerts: {why}")
        if not go:
            print("  Worker done: cache refreshed, no emails this run")
            _log_scrape_problem(store_id, store_name, "Store fetched", level="info", action="store-fetched",
                                emails_sent=0, alerts=str(why)[:120], **result)     # v9.17.1
            return

    ad = adweek.window(deals, eastern(datetime.now(timezone.utc)).date())   # v9.15.1: the ad's own dates
    emails_sent = 0
    run = {"users_with_list": 0, "users_matched": 0, "matches_total": 0, "emails_sent": 0,
           "skipped_unverified": 0, "skipped_opted_out": 0, "send_failed": 0}
    matched_items: dict = {}
    # v9.17.3: every user, admin/test accounts included, so the store-fetched row shows why a store
    # sent 0 (`run` above counts only real users, for Reports)
    seen = {"no_list": 0, "no_match": 0, "skipped_unverified": 0, "skipped_opted_out": 0}
    for user in store_users:
        account_email  = user["email"]
        prefs          = user.get("prefs") or {}
        notify_email   = (prefs.get("notify_email") or account_email).strip()
        email_enabled  = prefs.get("email_enabled", True)
        email_verified = user.get("email_verified", True)
        items          = prefs.get("items") or []
        matching       = prefs.get("matching") or {}

        # v9.16: a list means at least one real item (blank strings don't count), as on Reports
        if not any(isinstance(i, str) and i.strip() for i in items):
            seen["no_list"] += 1
            continue
        counted = not excluded(user)              # v9.16: admin / test accounts get email, not counted
        if counted:
            run["users_with_list"] += 1
        matches = match_deals_for_user(deals, items, matching)
        if not matches:
            seen["no_match"] += 1
            continue
        if counted:
            run["users_matched"] += 1
            run["matches_total"] += len(matches)
            for name in {str(m.get("my_item") or "").strip().lower() for m in matches}:
                if name:
                    matched_items[name] = matched_items.get(name, 0) + 1

        if not send_emails:
            print(f"    {len(matches)} match(es) for {account_email} — skipping (manual run)")
        elif not email_verified:
            run["skipped_unverified"] += int(counted)
            seen["skipped_unverified"] += 1
            print(f"    {len(matches)} match(es) for {account_email} — skipping (not verified)")
        elif not email_enabled:
            run["skipped_opted_out"] += int(counted)
            seen["skipped_opted_out"] += 1
            print(f"    {len(matches)} match(es) for {account_email} — skipping (opted out)")
        else:
            try:
                send_alert(notify_email, matches, store_id, store_name, account_email=account_email,
                           bogo_mode=effective_bogo_mode(prefs), ad=ad)   # v9.8: store's BOGO rule
                emails_sent += 1
                run["emails_sent"] += int(counted)
            except Exception as e:
                run["send_failed"] += int(counted)
                print(f"    ERROR sending email to {notify_email}: {e}")

    if send_emails and job_id:            # the weekly run only, not a manual scrape or one-user resend
        _record_run_summary(job_id, run, matched_items)
        if emails_sent:
            _add_day_count("fetch", {"emails_sent": emails_sent})
    print(f"  Worker done: {emails_sent} email(s) sent")
    _log_scrape_problem(store_id, store_name, "Store fetched", level="info", action="store-fetched",
                        emails_sent=emails_sent, send_failed=run["send_failed"], **seen, **result)   # v9.17.1, v9.17.3


def _add_day_count(prefix: str, adds: dict, now: datetime | None = None):
    """v9.16: add to <prefix>#<Eastern day> in the metrics table (atomic ADD; workers run in
    parallel). fetch#: stores, stores_failed, deals, users, emails_sent for the daily run.
    del#: count of accounts deleted. Never raises: reporting must not break the run."""
    now = now or datetime.now(timezone.utc)
    try:
        names = {f"#f{i}": k for i, k in enumerate(adds)}
        vals = {f":v{i}": int(v) for i, v in enumerate(adds.values())}
        vals[":exp"] = int((now + timedelta(days=400)).timestamp())
        metrics_tbl.update_item(
            Key={"pk": f"{prefix}#{day_key(now)}"},
            UpdateExpression="SET expires_at = if_not_exists(expires_at, :exp) ADD "
                             + ", ".join(f"#f{i} :v{i}" for i in range(len(adds))),
            ExpressionAttributeNames=names, ExpressionAttributeValues=vals)
    except Exception as e:
        print(f"  WARNING: {prefix} day count not saved: {e}")


RUN_TOP_ITEMS = 40
AD_SENT_KEEP_DAYS = 60


def _should_send_ad(store_id: str, deals: list[dict], now: datetime | None = None):
    """(send?, reason) for the scheduled run. Send when this store's ad started today or yesterday
    (Eastern) and no run has emailed this store for this ad yet. The claim is taken before sending,
    so an overlapping or retried run can't email twice. If the ad's start can't be read, fall back
    to the old rule: Wednesday only, once per week."""
    now = now or datetime.now(timezone.utc)
    today = eastern(now).date()
    start = _ad_start(deals, today)
    if start is None:
        if today.weekday() != 2:
            return False, "ad start date unknown; sending on Wednesday only"
        key = f"adsent#{store_id}#week-{(today - timedelta(days=today.weekday())).isoformat()}"
        why = "ad start date unknown; Wednesday fallback"
    else:
        age = (today - start).days
        if age < 0 or age > 1:
            return False, (f"ad started {start.isoformat()} ({start.strftime('%A')}); "
                           f"alerts go out when the next ad starts")
        key = f"adsent#{store_id}#{start.isoformat()}"
        why = f"new ad started {start.isoformat()} ({start.strftime('%A')})"
    try:
        metrics_tbl.update_item(
            Key={"pk": key},
            UpdateExpression="SET claimed_at = :t, expires_at = :e",
            ConditionExpression="attribute_not_exists(pk)",
            ExpressionAttributeValues={":t": now.isoformat(),
                                       ":e": int((now + timedelta(days=AD_SENT_KEEP_DAYS)).timestamp())})
    except Exception as e:
        if "ConditionalCheckFailed" in type(e).__name__ or "ConditionalCheckFailed" in str(e):
            return False, why + "; already emailed for this ad"
        print(f"  WARNING: could not record the ad send ({e}); sending anyway")
    return True, why


def _run_day(job_id: str) -> str:
    """The run summary row for a job: the Wednesday on or before it, so the Wednesday and
    Thursday runs of one ad week add up in one run#<date> row (v9.15)."""
    d = date(int(job_id[0:4]), int(job_id[4:6]), int(job_id[6:8]))
    return (d - timedelta(days=(d.weekday() - 2) % 7)).isoformat()


def _record_run_summary(job_id: str, run: dict, matched_items: dict):
    """v9.12: add this store's numbers to the week's totals in the metrics table.
    Workers run in parallel (one per store), so everything is an atomic ADD:
        pk = run#YYYY-MM-DD        users_with_list, users_matched, matches_total, emails_sent, ...
        pk = runitems#YYYY-MM-DD   one counter per matched list item (how many users it matched for)
    Never raises: reporting must not break the weekly email run."""
    try:
        day = _run_day(job_id)
        exp = int((datetime.now(timezone.utc) + timedelta(days=400)).timestamp())
        names, vals, adds = {}, {":exp": exp, ":job": job_id, ":one": 1}, ["stores :one"]
        for i, (k, v) in enumerate(run.items()):
            names[f"#f{i}"] = k
            vals[f":v{i}"] = int(v)
            adds.append(f"#f{i} :v{i}")
        metrics_tbl.update_item(
            Key={"pk": f"run#{day}"},
            UpdateExpression="SET expires_at = :exp, job_id = :job ADD " + ", ".join(adds),
            ExpressionAttributeNames=names, ExpressionAttributeValues=vals)
        top = sorted(matched_items.items(), key=lambda kv: -kv[1])[:RUN_TOP_ITEMS]
        if top:
            names, vals, adds = {}, {":exp": exp}, []
            for i, (k, v) in enumerate(top):
                names[f"#i{i}"] = "i:" + k[:80]
                vals[f":c{i}"] = int(v)
                adds.append(f"#i{i} :c{i}")
            metrics_tbl.update_item(
                Key={"pk": f"runitems#{day}"},
                UpdateExpression="SET expires_at = :exp ADD " + ", ".join(adds),
                ExpressionAttributeNames=names, ExpressionAttributeValues=vals)
    except Exception as e:
        print(f"  WARNING: run summary not saved: {e}")


def _orchestrator(send_emails: bool = False):
    """Fan-out: scan all users, group by store, invoke one worker Lambda per store."""
    started_at = datetime.now(timezone.utc)
    print(f"\nCartwise Orchestrator — {date.today()}")
    print("=" * 50)

    job = {
        "job_id":          started_at.strftime("%Y%m%d-%H%M%S"),
        "started_at":      started_at.isoformat(),
        "finished_at":     "",
        "stores_examined": 0,
        "total_deals":     0,
        "emails_sent":     0,
        "total_users":     0,
        "errors":          [],
        "store_details":   [],
        "mode":            "fan-out",
    }

    users = get_all_users()
    print(f"Loaded {len(users)} registered user(s)")
    if not users:
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_scrape_log(job)
        return

    by_store: dict[str, list[dict]] = {}
    for u in users:
        sid = (u.get("prefs") or {}).get("store_id", "")
        if sid:
            by_store.setdefault(sid, []).append(u)

    if not by_store:
        print("No users have a store selected — nothing to do.")
        job["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_scrape_log(job)
        return

    job["stores_examined"] = len(by_store)
    job["total_users"]     = sum(len(v) for v in by_store.values())
    print(f"Fanning out to {len(by_store)} store worker(s) for {job['total_users']} user(s)...\n")

    # v9.8.1: workers run on THIS function. The scraper Lambda never had
    # SCRAPER_FUNCTION set, so staging fell back to "cartwise-scraper" (production)
    # and IAM refused it. AWS_LAMBDA_FUNCTION_NAME is always set by Lambda.
    scraper_fn = (os.environ.get("SCRAPER_FUNCTION") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
                  or "cartwise-scraper")
    lambda_cli = boto3.client("lambda", region_name=AWS_REGION)

    for store_id, store_users in by_store.items():
        prefs0     = store_users[0].get("prefs") or {}
        store_name = prefs0.get("store_name") or ""

        # Build lightweight user list for the worker (only fields it needs)
        slim_users = []
        for u in store_users:
            slim_users.append({
                "email":          u["email"],
                "email_verified": u.get("email_verified", True),
                "prefs":          u.get("prefs") or {},
                "report_exclude": u.get("report_exclude") is True,     # v9.16
            })

        payload = {
            "source":      "store-worker",
            "store_id":    store_id,
            "store_name":  store_name,
            "users":       slim_users,
            "send_emails": send_emails,
            "job_id":      job["job_id"],
        }

        try:
            lambda_cli.invoke(
                FunctionName=scraper_fn,
                InvocationType="Event",   # async — don't wait for response
                Payload=json.dumps(payload),
            )
            print(f"  ▶ {store_name or store_id}: dispatched ({len(slim_users)} user(s))")
            job["store_details"].append({
                "store_id": store_id, "store_name": store_name,
                "users": len(slim_users), "status": "dispatched",
            })
        except Exception as e:
            msg = f"ERROR dispatching worker for {store_id}: {e}"
            print(f"  {msg}")
            job["errors"].append(msg)

    job["finished_at"] = datetime.now(timezone.utc).isoformat()
    write_scrape_log(job)
    mode = "scheduled (emails enabled)" if send_emails else "manual (no emails)"
    sent = sum(1 for d in job["store_details"] if d.get("status") == "dispatched")
    print(f"\nOrchestrator done. Mode: {mode}. {sent} of {len(by_store)} workers dispatched.")
