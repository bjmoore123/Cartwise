#!/usr/bin/env python3
"""tools/smoke_staging.py — automated staging smoke test, layer 1: API only (v9.15.2).

Replaces most of the manual smoke list in docs/promotion-checklist.md:
  sign-in (incl. a failed attempt first), deals load (core + TPR), matches, history size,
  warm response times, per-environment cookie names (so staging can't log out production),
  and admin (login, session, scrape logs, app logs).

  python tools/smoke_staging.py            # run the checks; exit 1 if any fail
  python tools/smoke_staging.py --setup    # one-time: create/refresh the smoke account

STAGING ONLY: every URL and name below is the staging one.
Secrets (the smoke PIN in SSM, ADMIN_SECRET on the staging API Lambda) are read with the AWS CLI
at run time, held in memory only, and never printed.

The smoke account (moore.ben+smoke@gmail.com) has email alerts turned off and a fixed list at
store 681. Its first creation sends one verification email to the + address (Gmail delivers it
to the normal inbox).
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SITE        = "https://staging.cartwise.shopping"
API         = "https://api-staging.cartwise.shopping"
REGION      = "us-east-1"
API_LAMBDA  = "cartwise-staging-api"
SMOKE_EMAIL = "moore.ben+smoke@gmail.com"
PIN_PARAM   = "/cartwise-staging/smoke-pin"
STORE_ID    = "681"
SMOKE_ITEMS = ["milk", "eggs", "bread", "chicken breast", "cheese", "cereal",
               "coffee", "yogurt", "ice cream", "chips", "orange juice", "pasta"]

SESSION_COOKIE = "session_stg"          # production is "session"
ADMIN_COOKIE   = "admin_session_stg"    # production is "admin_session"
WARM_LIMIT_S   = 2.0                    # no API call over 2 s warm
HISTORY_MAX_KB = 100                    # /deals/history under 100 KB
DEALS_MIN, DEALS_MAX = 500, 6000        # about 2,276 Publix deals is normal

_results = []


# ── helpers ───────────────────────────────────────────────────────────────────
def check(name, passed, detail=""):
    _results.append(bool(passed))
    print(f"{'PASS' if passed else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    return passed


def aws(*args):
    """Run the AWS CLI and return stdout. Git Bash would mangle '/cartwise-staging/...' names."""
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    r = subprocess.run(["aws", *args, "--region", REGION, "--output", "text"],
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        # stderr is AWS's error message, never the secret value
        sys.exit(f"ERROR: aws {args[0]} {args[1]} failed: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def smoke_pin():
    return aws("ssm", "get-parameter", "--name", PIN_PARAM, "--with-decryption",
               "--query", "Parameter.Value")


def admin_secret():
    v = aws("lambda", "get-function-configuration", "--function-name", API_LAMBDA,
            "--query", "Environment.Variables.ADMIN_SECRET")
    if not v or v == "None":
        sys.exit(f"ERROR: ADMIN_SECRET not set on {API_LAMBDA}")
    return v


class Client:
    """Tiny HTTP client that keeps its own cookies and records every Set-Cookie it sees."""

    def __init__(self):
        self.cookies = {}       # name -> value
        self.set_cookies = []   # raw Set-Cookie headers, for the attribute checks

    def call(self, method, path, body=None, base=API):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Origin", SITE)
        req.add_header("User-Agent", "cartwise-smoke/1")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.cookies:
            req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in self.cookies.items()))
        t0 = time.perf_counter()
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            status, headers, raw = resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            status, headers, raw = e.code, e.headers, e.read()
        elapsed = time.perf_counter() - t0
        for sc in headers.get_all("Set-Cookie") or []:
            self.set_cookies.append(sc)
            name, _, rest = sc.partition("=")
            value = rest.split(";", 1)[0]
            if "Max-Age=0" in sc or not value:
                self.cookies.pop(name.strip(), None)
            else:
                self.cookies[name.strip()] = value
        try:
            js = json.loads(raw.decode() or "null")
        except ValueError:
            js = None
        return status, js, raw, elapsed

    def cookie_header(self, name):
        return next((c for c in self.set_cookies if c.split("=", 1)[0].strip() == name), "")


def why(status, js):
    """Short reason for a failed call: status + the API's error message (never a token)."""
    msg = js.get("error") if isinstance(js, dict) else None
    return f"HTTP {status}" + (f": {str(msg)[:120]}" if msg else "")


def cookie_attrs_ok(header):
    h = header.lower()
    return all(a in h for a in ("httponly", "secure", "samesite=lax"))


# ── one-time setup ─────────────────────────────────────────────────────────────
def setup():
    pin, secret = smoke_pin(), admin_secret()
    admin = Client()
    s, js, _, _ = admin.call("POST", "/admin/login", {"secret": secret})
    if s != 200:
        sys.exit(f"ERROR: admin login failed ({why(s, js)})")
    s, js, _, _ = admin.call("POST", "/admin/users", {"email": SMOKE_EMAIL, "pin": pin})
    if s in (200, 201):
        print(f"Created {SMOKE_EMAIL}")
    elif s == 409:
        # already exists: make sure its PIN matches SSM (also clears any lockout)
        s, js, _, _ = admin.call("POST", f"/admin/users/{urllib.parse.quote(SMOKE_EMAIL)}/reset-pin",
                                 {"new_pin": pin})
        if s != 200:
            sys.exit(f"ERROR: PIN reset failed ({why(s, js)})")
        print(f"{SMOKE_EMAIL} already exists; PIN reset to the SSM value")
    else:
        sys.exit(f"ERROR: create user failed ({why(s, js)})")
    admin.call("POST", "/admin/logout")

    user = Client()
    s, js, _, _ = user.call("POST", "/auth/login", {"email": SMOKE_EMAIL, "pin": pin})
    if s != 200:
        sys.exit(f"ERROR: smoke login failed ({why(s, js)})")
    prefs = {
        "store_id":      STORE_ID,
        "store_name":    f"Publix #{STORE_ID} (smoke test)",
        "notify_email":  SMOKE_EMAIL,
        "email_enabled": False,            # never send this account deal alerts
        "items":         SMOKE_ITEMS,
    }
    s, js, _, _ = user.call("PUT", "/user/prefs", {"prefs": prefs})
    if s != 200:
        sys.exit(f"ERROR: saving prefs failed ({why(s, js)})")
    user.call("POST", "/auth/logout")
    print(f"Smoke account ready: store {STORE_ID}, {len(SMOKE_ITEMS)} items, email alerts off")


# ── the smoke test ─────────────────────────────────────────────────────────────
def smoke():
    pin, secret = smoke_pin(), admin_secret()
    print(f"Cartwise staging smoke test — {API}\n")

    # Site: page loads and app.js points at the staging API (placeholder replaced)
    site = Client()
    s, _, _, _ = site.call("GET", "/", base=SITE)
    check("site / loads", s == 200, f"HTTP {s}")
    s, _, raw, _ = site.call("GET", "/app.js", base=SITE)
    js_text = raw.decode("utf-8", "replace")
    check("app.js uses the staging API URL",
          s == 200 and API in js_text and "YOUR_API_GATEWAY_URL" not in js_text,
          f"HTTP {s}")

    # Sign-in: a failed attempt first, then success. An empty email is rejected before any
    # user lookup, so it never counts toward the 5-failure lockout.
    u = Client()
    s, js, _, _ = u.call("POST", "/auth/login", {"email": "", "pin": "12"})
    check("bad sign-in is rejected", s == 401, why(s, js))
    s, js, _, _ = u.call("POST", "/auth/login", {"email": SMOKE_EMAIL, "pin": pin})
    if not check("sign-in after a failed attempt", s == 200, why(s, js)):
        return finish()
    sc = u.cookie_header(SESSION_COOKIE)
    check(f"session cookie is '{SESSION_COOKIE}'", bool(sc))
    check("no production 'session' cookie set", not u.cookie_header("session"))
    check("session cookie HttpOnly; Secure; SameSite=Lax", cookie_attrs_ok(sc))

    s, js, _, _ = u.call("GET", "/user/prefs")
    prefs = (js or {}).get("prefs", js) if isinstance(js, dict) else {}
    ok_prefs = (s == 200 and prefs.get("store_id") == STORE_ID and prefs.get("items"))
    check("prefs load (store + list)", ok_prefs,
          why(s, js) if s != 200 else f"store {prefs.get('store_id')}, {len(prefs.get('items') or [])} items"
          + ("" if ok_prefs else " — run with --setup"))

    # Deals, TPR, history, matches. First call may hit a cold Lambda; the second is the warm one.
    calls = {
        "deals (core)":   f"/deals?store_id={STORE_ID}&types=core",
        "deals (TPR)":    f"/deals?store_id={STORE_ID}&types=tpr",
        "deals history":  f"/deals/history?store_id={STORE_ID}",
        "matches":        "/user/matches",
    }
    first = {k: u.call("GET", p) for k, p in calls.items()}
    warm  = {k: u.call("GET", p) for k, p in calls.items()}

    s, js, _, _ = first["deals (core)"]
    total_all = (js or {}).get("total_all", 0) if isinstance(js, dict) else 0
    core = (js or {}).get("total", 0) if isinstance(js, dict) else 0
    check("deals load", s == 200 and DEALS_MIN <= total_all <= DEALS_MAX,
          why(s, js) if s != 200 else f"{core} core of {total_all} total")
    s, js, _, _ = first["deals (TPR)"]
    tpr = (js or {}).get("total", 0) if isinstance(js, dict) else 0
    check("TPR deals load", s == 200 and tpr > 0, why(s, js) if s != 200 else f"{tpr} TPR")
    s, js, raw, _ = first["deals history"]
    kb = len(raw) / 1024
    check(f"history under {HISTORY_MAX_KB} KB", s == 200 and kb < HISTORY_MAX_KB,
          why(s, js) if s != 200 else f"{kb:.0f} KB")
    s, js, _, _ = first["matches"]
    n = (js or {}).get("total", 0) if isinstance(js, dict) else 0
    check("matches found", s == 200 and n > 0,
          why(s, js) if s != 200 else f"{n} matches" + ("" if n else f": {(js or {}).get('message', '')}"))

    for k, (s, js, _, t) in warm.items():
        check(f"{k} warm under {WARM_LIMIT_S:.0f} s", s == 200 and t < WARM_LIMIT_S, f"{t:.2f} s")

    # Admin
    a = Client()
    s, js, _, _ = a.call("POST", "/admin/login", {"secret": secret})
    if check("admin sign-in", s == 200, why(s, js)):
        asc = a.cookie_header(ADMIN_COOKIE)
        check(f"admin cookie is '{ADMIN_COOKIE}'", bool(asc) and not a.cookie_header("admin_session"))
        check("admin cookie HttpOnly; Secure; SameSite=Lax", cookie_attrs_ok(asc))
        s, js, _, _ = a.call("GET", "/admin/session")
        check("admin session valid", s == 200, why(s, js))
        s, js, _, t = a.call("GET", "/admin/scrape-logs")
        logs = (js or {}).get("logs") if isinstance(js, dict) else None
        check("admin scrape logs load", s == 200 and isinstance(logs, list),
              why(s, js) if s != 200 else f"{len(logs or [])} runs, {t:.2f} s")
        s, js, _, t = a.call("GET", "/admin/app-logs?limit=20")
        check("admin app logs load", s == 200, why(s, js) if s != 200 else f"{t:.2f} s")
        a.call("POST", "/admin/logout")

    # Sign out: the old session token must stop working (replay it after logout)
    old = u.cookies.get(SESSION_COOKIE, "")
    s, js, _, _ = u.call("POST", "/auth/logout")
    check("sign-out", s == 200, why(s, js))
    u.cookies = {SESSION_COOKIE: old}
    s, _, _, _ = u.call("GET", "/user/prefs")
    check("old session refused after sign-out", s == 401, f"HTTP {s}")
    return finish()


def finish():
    failed = _results.count(False)
    print(f"\n{len(_results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if "--setup" in sys.argv:
        setup()
        sys.exit(0)
    sys.exit(smoke())
