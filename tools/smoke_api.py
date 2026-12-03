#!/usr/bin/env python3
"""tools/smoke_api.py — automated smoke test, layer 1: API and edge (v9.16; was smoke_staging.py).

  python tools/smoke_api.py --env staging           # default env is staging
  python tools/smoke_api.py --env prod
  python tools/smoke_api.py --env prod --setup      # one-time: create/refresh that env's smoke account

deploy.sh runs this (and tools/smoke_browser.py) at the end of every deploy, for both environments.
Exit 1 if any check FAILs. WARN lines are reported but don't fail the run.

Checks (IDs from the v9.16 smoke-test list):
  A  site and edge: site, app.js API URL, live version = repo version, http->https (+ www on prod),
     TLS certificates, security headers, static files, no secrets in the page
  B  API basics: CORS (own origin allowed, others not), preflight, 404 / malformed JSON, warm times,
     history size
  C  data freshness: last scraper run, this store's cache, current ad week, deal count, error logs (warn)
  D  sign-in and security: enumeration-safe errors, failed-attempt reset, cookie name/flags/domain,
     401s without a session, admin routes refused, wrong admin secret, bad unsubscribe / webhook /
     verification links, sign-out revokes the session
  E  features: prefs, prefs round trip, threshold changes matches, store search, autocomplete list,
     per-title history, matches, admin, metrics exclude the smoke account

Secrets (the smoke PIN in SSM, ADMIN_SECRET on the API Lambda) are read with the AWS CLI at run time,
held in memory only, and never printed. Writes go only to the smoke account (moore.ben+smoke@gmail.com:
alerts off, left out of every report as a +smoke address), and its prefs are restored at the end.
No email is sent.
"""
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _ROOT)
from shared import adweek                      # noqa: E402
from shared.usage import eastern               # noqa: E402

REGION      = "us-east-1"
SMOKE_EMAIL = "moore.ben+smoke@gmail.com"      # same address in both envs (separate user tables)
SMOKE_ITEMS = ["milk", "eggs", "bread", "chicken breast", "cheese", "cereal",
               "coffee", "yogurt", "ice cream", "chips", "orange juice", "pasta"]
TEMP_ITEM   = "smoke check item"               # E2: added, verified, removed

ENVS = {
    "staging": dict(
        name="staging", site="https://staging.cartwise.shopping", api="https://api-staging.cartwise.shopping",
        lambda_name="cartwise-staging-api", pin_param="/cartwise-staging/smoke-pin", store="681",
        session="session_stg", admin_cookie="admin_session_stg",
        other_session="session", other_admin="admin_session",
        csp_header=True, www=None),
    "prod": dict(
        name="prod", site="https://cartwise.shopping", api="https://api.cartwise.shopping",
        lambda_name="cartwise-api", pin_param="/cartwise/smoke-pin", store="1004",
        session="session", admin_cookie="admin_session",
        other_session="session_stg", other_admin="admin_session_stg",
        csp_header=False, www="https://www.cartwise.shopping"),
}

COOKIE_DOMAIN  = "cartwise.shopping"
WARM_LIMIT_S   = 2.0          # B4: no API call over 2 s warm
HISTORY_MAX_KB = 100          # B5
DEALS_MIN, DEALS_MAX = 500, 6000   # C4: about 2,276 Publix deals is normal
FRESH_HOURS    = 26           # C1/C2: the scraper runs daily at 12:00 UTC
TLS_MIN_DAYS   = 30           # A5
STATIC_FILES   = ["favicon.ico", "apple-touch-icon.png", "icon-192.png", "icon-512.png",
                  "cartwise_logo.svg", "email-logo.png", "manifest.json"]

_results = []   # True / False per check; WARNs are not counted
_warns = []


# ── helpers ───────────────────────────────────────────────────────────────────
def check(name, passed, detail=""):
    _results.append(bool(passed))
    print(f"{'PASS' if passed else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    return passed


def warn(name, detail=""):
    _warns.append(name)
    print(f"WARN  {name}" + (f"  ({detail})" if detail else ""))


def finish():
    failed = _results.count(False)
    print(f"\n{len(_results) - failed} passed, {failed} failed" + (f", {len(_warns)} warnings" if _warns else ""))
    return 1 if failed else 0


def env_from_argv(argv):
    name = "staging"
    if "--env" in argv:
        i = argv.index("--env")
        name = argv[i + 1] if i + 1 < len(argv) else ""
    name = {"production": "prod"}.get(name, name)
    if name not in ENVS:
        sys.exit(f"ERROR: --env must be staging or prod (got {name!r})")
    return SimpleNamespace(**ENVS[name])


def aws(*args):
    """Run the AWS CLI; return stdout. Git Bash would mangle '/cartwise-staging/...' names."""
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    r = subprocess.run(["aws", *args, "--region", REGION, "--output", "text"],
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        # stderr is AWS's error message, never the secret value
        sys.exit(f"ERROR: aws {args[0]} {args[1]} failed: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def smoke_pin(c):
    return aws("ssm", "get-parameter", "--name", c.pin_param, "--with-decryption",
               "--query", "Parameter.Value")


def admin_secret(c):
    v = aws("lambda", "get-function-configuration", "--function-name", c.lambda_name,
            "--query", "Environment.Variables.ADMIN_SECRET")
    if not v or v == "None":
        sys.exit(f"ERROR: ADMIN_SECRET not set on {c.lambda_name}")
    return v


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


_no_redirect = urllib.request.build_opener(_NoRedirect)


class Client:
    """Tiny HTTP client that keeps its own cookies and records every Set-Cookie it sees."""

    def __init__(self, c, origin=None):
        self.c = c
        self.origin = c.site if origin is None else origin
        self.cookies = {}
        self.set_cookies = []

    def call(self, method, path, body=None, base=None, raw_body=None, headers=None, follow=True):
        base = self.c.api if base is None else base
        data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(base + path, data=data, method=method)
        if self.origin:
            req.add_header("Origin", self.origin)
        req.add_header("User-Agent", "cartwise-smoke/2")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        if self.cookies:
            req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in self.cookies.items()))
        t0 = time.perf_counter()
        try:
            resp = (urllib.request.urlopen if follow else _no_redirect.open)(req, timeout=30)
            status, hdrs, raw = resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            status, hdrs, raw = e.code, e.headers, e.read()
        elapsed = time.perf_counter() - t0
        for sc in hdrs.get_all("Set-Cookie") or []:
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
        return SimpleNamespace(status=status, js=js, raw=raw, t=elapsed, headers=hdrs)

    def cookie_header(self, name):
        return next((c for c in self.set_cookies if c.split("=", 1)[0].strip() == name), "")


def why(r):
    """Short reason for a failed call: status + the API's error message (never a token)."""
    msg = r.js.get("error") if isinstance(r.js, dict) else None
    return f"HTTP {r.status}" + (f": {str(msg)[:120]}" if msg else "")


def jget(r, *keys, default=None):
    v = r.js if isinstance(r.js, dict) else {}
    for k in keys:
        v = v.get(k) if isinstance(v, dict) else None
    return default if v is None else v


def cookie_attrs_ok(header):
    h = header.lower()
    return all(a in h for a in ("httponly", "secure", "samesite=lax"))


def _parse_iso(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _hours_ago(s):
    d = _parse_iso(s)
    return (datetime.now(timezone.utc) - d).total_seconds() / 3600 if d else None


def _tls_days_left(url):
    host = urllib.parse.urlparse(url).hostname
    ctx = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=10) as s:
        with ctx.wrap_socket(s, server_hostname=host) as t:
            end = datetime.strptime(t.getpeercert()["notAfter"], "%b %d %H:%M:%S %Y %Z")
    return (end.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).days


def _repo_version():
    m = re.search(r"const APP_VERSION = '([^']+)'", open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read())
    return m.group(1) if m else ""


# ── one-time setup ─────────────────────────────────────────────────────────────
def setup(c):
    pin, secret = smoke_pin(c), admin_secret(c)
    admin = Client(c)
    r = admin.call("POST", "/admin/login", {"secret": secret})
    if r.status != 200:
        sys.exit(f"ERROR: admin login failed ({why(r)})")
    r = admin.call("POST", "/admin/users", {"email": SMOKE_EMAIL, "pin": pin})
    if r.status in (200, 201):
        print(f"Created {SMOKE_EMAIL} on {c.name}")
    elif r.status == 409:
        # already exists: make sure its PIN matches SSM (also clears any lockout)
        r = admin.call("POST", f"/admin/users/{urllib.parse.quote(SMOKE_EMAIL)}/reset-pin", {"new_pin": pin})
        if r.status != 200:
            sys.exit(f"ERROR: PIN reset failed ({why(r)})")
        print(f"{SMOKE_EMAIL} already exists on {c.name}; PIN reset to the SSM value")
    else:
        sys.exit(f"ERROR: create user failed ({why(r)})")
    admin.call("POST", "/admin/logout")

    u = Client(c)
    r = u.call("POST", "/auth/login", {"email": SMOKE_EMAIL, "pin": pin})
    if r.status != 200:
        sys.exit(f"ERROR: smoke login failed ({why(r)})")
    prefs = {
        "store_id":      c.store,
        "store_name":    f"Publix #{c.store} (smoke test)",
        "notify_email":  SMOKE_EMAIL,
        "email_enabled": False,            # never send this account deal alerts
        "items":         SMOKE_ITEMS,
    }
    r = u.call("PUT", "/user/prefs", {"prefs": prefs})
    if r.status != 200:
        sys.exit(f"ERROR: saving prefs failed ({why(r)})")
    u.call("POST", "/auth/logout")
    print(f"Smoke account ready on {c.name}: store {c.store}, {len(SMOKE_ITEMS)} items, email alerts off")


# ── A. site and edge ──────────────────────────────────────────────────────────
def site_checks(c, secret):
    s = Client(c, origin="")
    r = s.call("GET", "/", base=c.site)
    html = r.raw.decode("utf-8", "replace")
    check("A1 site / loads", r.status == 200, f"HTTP {r.status}")
    r = s.call("GET", "/app.js", base=c.site)
    js = r.raw.decode("utf-8", "replace")
    check("A2 app.js uses this env's API URL",
          r.status == 200 and c.api in js and "YOUR_API_GATEWAY_URL" not in js, f"HTTP {r.status}")
    m = re.search(r"const APP_VERSION = '([^']+)'", js)
    live, repo = (m.group(1) if m else "?"), _repo_version()
    # Right after a deploy CloudFront may still be finishing its cache invalidation: retry ~2 min
    for _ in range(12):
        if live == repo:
            break
        time.sleep(10)
        m = re.search(r"const APP_VERSION = '([^']+)'", s.call("GET", "/app.js", base=c.site).raw.decode("utf-8", "replace"))
        live = m.group(1) if m else "?"
    check("A3 live version matches the repo", live == repo, f"live {live}, repo {repo}")

    r = s.call("GET", "/", base=c.site.replace("https://", "http://"), follow=False)
    loc = r.headers.get("Location", "")
    check("A4 http redirects to https", r.status in (301, 308) and loc.startswith(c.site),
          f"HTTP {r.status} -> {loc or 'none'}")
    if c.www:
        r = s.call("GET", "/", base=c.www, follow=False)
        loc = r.headers.get("Location", "")
        check("A4 www serves the site", r.status == 200 or (r.status in (301, 308) and loc.startswith(c.site)),
              f"HTTP {r.status}" + (f" -> {loc}" if loc else ""))

    for label, url in (("site", c.site), ("API", c.api)):
        try:
            days = _tls_days_left(url)
            check(f"A5 {label} TLS certificate valid {TLS_MIN_DAYS}+ days", days >= TLS_MIN_DAYS, f"{days} days left")
        except Exception as e:
            check(f"A5 {label} TLS certificate valid {TLS_MIN_DAYS}+ days", False, str(e)[:120])

    r = s.call("GET", "/", base=c.site)
    h = {k.lower(): v for k, v in r.headers.items()}
    missing = [k for k, want in (("strict-transport-security", "max-age"), ("x-frame-options", "DENY"),
                                 ("x-content-type-options", "nosniff"), ("referrer-policy", ""))
               if want not in h.get(k, "") or k not in h]
    check("A6 security headers (HSTS, X-Frame-Options, nosniff, Referrer-Policy)", not missing,
          "missing: " + ", ".join(missing) if missing else "")
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', html)
    if c.csp_header:
        csp = h.get("content-security-policy", "")
        check("A6 CSP header (script-src 'self', frame-ancestors 'none')",
              "script-src 'self'" in csp and "frame-ancestors 'none'" in csp, "absent" if not csp else "")
    else:
        check("A6 CSP <meta> (script-src 'self')", bool(meta) and "script-src 'self'" in meta.group(1))

    bad = []
    for f in STATIC_FILES:
        r = s.call("GET", "/" + f, base=c.site)
        if r.status != 200 or not r.raw:
            bad.append(f"{f} {r.status}")
        elif f == "manifest.json" and not isinstance(r.js, dict):
            bad.append("manifest.json not JSON")
    check("A7 static files load", not bad, "; ".join(bad) if bad else f"{len(STATIC_FILES)} files")

    leaks = [n for n, src in (("app.js", js), ("index.html", html))
             if re.search(r"\bre_[A-Za-z0-9_]{16,}", src) or (secret and secret in src)]
    check("A8 no secrets in the page", not leaks, "found in " + ", ".join(leaks) if leaks else "")


# ── B, D (no session) ─────────────────────────────────────────────────────────
def anonymous_checks(c, secret):
    a = Client(c)
    r = a.call("GET", f"/deals?store_id={c.store}")
    acao, vary = r.headers.get("Access-Control-Allow-Origin", ""), r.headers.get("Vary", "")
    check("B1 CORS allows this site", acao == c.site and "origin" in vary.lower()
          and r.headers.get("Access-Control-Allow-Credentials", "") == "true",
          f"allow-origin {acao or 'none'}, vary {vary or 'none'}")
    r = Client(c, origin="https://evil.example").call("GET", f"/deals?store_id={c.store}")
    acao = r.headers.get("Access-Control-Allow-Origin", "")
    check("B1 CORS refuses other origins", acao not in ("https://evil.example", "*"), f"allow-origin {acao or 'none'}")
    r = a.call("OPTIONS", "/user/prefs", headers={"Access-Control-Request-Method": "PUT"})
    check("B2 preflight", r.status in (200, 204) and r.headers.get("Access-Control-Allow-Origin") == c.site,
          f"HTTP {r.status}")
    r = a.call("GET", "/no-such-route")
    check("B3 unknown route is a clean 404", r.status == 404 and isinstance(r.js, dict) and "error" in r.js,
          f"HTTP {r.status}")
    r = a.call("POST", "/auth/login", raw_body=b"{not json")
    text = r.raw.decode("utf-8", "replace")
    check("B3 malformed JSON gets a clean error", 400 <= r.status < 500 and isinstance(r.js, dict)
          and "Traceback" not in text, f"HTTP {r.status}")

    for path in ("/user/prefs", f"/deals?store_id={c.store}", "/user/matches"):
        r = a.call("GET", path)
        check(f"D5 {path.split('?')[0]} refused without a session", r.status == 401, f"HTTP {r.status}")
    for path in ("/admin/users", "/admin/metrics"):
        r = a.call("GET", path)
        check(f"D6 {path} refused without admin", r.status == 401, f"HTTP {r.status}")
    r = a.call("POST", "/admin/login", {"secret": "wrong-" + str(int(time.time()))})
    check("D7 wrong admin secret refused", r.status == 401 and not a.cookie_header(c.admin_cookie), f"HTTP {r.status}")

    r = a.call("POST", f"/user/unsubscribe?email={urllib.parse.quote(SMOKE_EMAIL)}&token=bad")
    page = r.raw.decode("utf-8", "replace")
    check("D10 bad unsubscribe link refused", "isn&#x27;t valid" in page or "isn't valid" in page, f"HTTP {r.status}")
    r = a.call("POST", "/inbound/email-list", {"type": "email.received"})
    check("D11 unsigned inbound webhook refused", r.status in (400, 401, 403), why(r))
    r = a.call("GET", "/auth/verify-email?token=bad")
    page = r.raw.decode("utf-8", "replace")
    check("D12 bad verification link refused", r.status == 400 and ("isn&#x27;t valid" in page or "isn't valid" in page),
          f"HTTP {r.status}")


# ── the smoke test ─────────────────────────────────────────────────────────────
def smoke(c):
    pin, secret = smoke_pin(c), admin_secret(c)
    print(f"Cartwise {c.name} smoke test (API) — {c.api}\n")
    site_checks(c, secret)
    anonymous_checks(c, secret)

    # D8/D9: an unknown email and a wrong PIN must look the same; then the right PIN signs in
    # and clears the failed-attempt count (one failure, never near the 5-failure lockout).
    a = Client(c)
    wrong = "0000" if pin != "0000" else "1357"
    r_unknown = a.call("POST", "/auth/login",
                       {"email": f"moore.ben+smoke-nobody{int(time.time())}@gmail.com", "pin": pin})
    r_wrong = a.call("POST", "/auth/login", {"email": SMOKE_EMAIL, "pin": wrong})
    check("D9 wrong PIN refused", r_wrong.status == 401, why(r_wrong))
    check("D8 unknown email and wrong PIN look the same",
          (r_unknown.status, jget(r_unknown, "error")) == (r_wrong.status, jget(r_wrong, "error")),
          f"{why(r_unknown)} vs {why(r_wrong)}")

    u = Client(c)
    r = u.call("POST", "/auth/login", {"email": SMOKE_EMAIL, "pin": pin})
    if not check("D1 sign-in after a failed attempt", r.status == 200, why(r)):
        return finish()
    sc = u.cookie_header(c.session)
    check(f"D2 session cookie is '{c.session}'", bool(sc))
    check(f"D2 no '{c.other_session}' cookie (the other env's) set", not u.cookie_header(c.other_session))
    check("D2 session cookie HttpOnly; Secure; SameSite=Lax", cookie_attrs_ok(sc))
    m = re.search(r"Max-Age=(\d+)", sc)
    check(f"D3 cookie Domain={COOKIE_DOMAIN}, sensible Max-Age",
          f"Domain={COOKIE_DOMAIN}" in sc and m and 3600 <= int(m.group(1)) <= 90 * 86400,
          f"Max-Age {m.group(1) if m else 'none'}")
    for path in ("/admin/users", "/admin/metrics"):
        r = u.call("GET", path)
        check(f"D6 {path} refused with a user session", r.status == 401, f"HTTP {r.status}")

    r = u.call("GET", "/user/prefs")
    prefs = jget(r, "prefs", default=r.js if isinstance(r.js, dict) else {})
    ok_prefs = r.status == 200 and prefs.get("store_id") == c.store and prefs.get("items")
    check("E1 prefs load (store + list)", ok_prefs,
          why(r) if r.status != 200 else f"store {prefs.get('store_id')}, {len(prefs.get('items') or [])} items"
          + ("" if ok_prefs else " — run with --setup"))
    original = {k: prefs[k] for k in prefs if k in ("store_id", "store_name", "store_address", "notify_email",
                                                    "email_enabled", "items", "matching", "notifications",
                                                    "bogo_mode")}

    calls = {
        "deals (core)":  f"/deals?store_id={c.store}&types=core",
        "deals (TPR)":   f"/deals?store_id={c.store}&types=tpr",
        "deals history": f"/deals/history?store_id={c.store}",
        "matches":       "/user/matches",
    }
    first = {k: u.call("GET", p) for k, p in calls.items()}
    warm = {k: u.call("GET", p) for k, p in calls.items()}

    r = first["deals (core)"]
    core_deals = jget(r, "deals", default=[])
    total_all = jget(r, "total_all", default=0)
    check("C4 deals load", r.status == 200 and DEALS_MIN <= total_all <= DEALS_MAX,
          why(r) if r.status != 200 else f"{len(core_deals)} core of {total_all} total")
    hrs = _hours_ago(jget(r, "updated_at", default=""))
    check(f"C2 store {c.store} cache fetched within {FRESH_HOURS} h", hrs is not None and hrs <= FRESH_HOURS,
          f"{hrs:.1f} h ago" if hrs is not None else f"updated_at {jget(r, 'updated_at')!r}")
    today = eastern(datetime.now(timezone.utc)).date()
    win = adweek.window(core_deals, today)
    check("C3 ad week is current", bool(win) and win[0] <= today <= win[1],
          adweek.span(win) if win else "no ad dates found")
    r = first["deals (TPR)"]
    tpr = jget(r, "total", default=0)
    check("C4 TPR deals load", r.status == 200 and tpr > 0, why(r) if r.status != 200 else f"{tpr} TPR")
    r = first["deals history"]
    kb = len(r.raw) / 1024
    check(f"B5 history under {HISTORY_MAX_KB} KB", r.status == 200 and kb < HISTORY_MAX_KB,
          why(r) if r.status != 200 else f"{kb:.0f} KB")
    r = first["matches"]
    base_n = jget(r, "total", default=0)
    matches = jget(r, "matches", default=[])
    check("E7 matches found", r.status == 200 and base_n > 0,
          why(r) if r.status != 200 else f"{base_n} matches at threshold {jget(r, 'threshold')}")
    for k, r in warm.items():
        check(f"B4 {k} warm under {WARM_LIMIT_S:.0f} s", r.status == 200 and r.t < WARM_LIMIT_S, f"{r.t:.2f} s")

    # E2 prefs round trip, E3 threshold — always restore the original prefs afterwards
    try:
        trial = {**original, "items": list(original.get("items") or []) + [TEMP_ITEM]}
        r1 = u.call("PUT", "/user/prefs", {"prefs": trial})
        got = jget(u.call("GET", "/user/prefs"), "prefs", default={})
        check("E2 prefs save and read back", r1.status == 200 and TEMP_ITEM in (got.get("items") or []), why(r1))
        strict = {**original, "matching": {**(original.get("matching") or {}), "threshold": 95}}
        u.call("PUT", "/user/prefs", {"prefs": strict})
        r = u.call("GET", "/user/matches")
        n95 = jget(r, "total", default=-1)
        check("E3 higher threshold gives fewer matches", r.status == 200 and 0 <= n95 < base_n,
              f"{base_n} at {jget(first['matches'], 'threshold')} -> {n95} at 95")
    finally:
        u.call("PUT", "/user/prefs", {"prefs": original})
    got = jget(u.call("GET", "/user/prefs"), "prefs", default={})
    check("E2 prefs restored", TEMP_ITEM not in (got.get("items") or [])
          and got.get("matching") == original.get("matching") and got.get("email_enabled") is False,
          f"{len(got.get('items') or [])} items, alerts {'on' if got.get('email_enabled') else 'off'}")

    r = u.call("GET", f"/stores/search?q={c.store}")
    stores = jget(r, "stores", default=[])
    check("E4 store search finds the store", r.status == 200 and stores and stores[0].get("id") == c.store,
          why(r) if r.status != 200 else (stores[0].get("name", "") if stores else "no stores"))
    r = u.call("GET", f"/deals/corpus?store_id={c.store}")
    n = jget(r, "count", default=0)
    check("E5 autocomplete list loads", r.status == 200 and n > 100, why(r) if r.status != 200 else f"{n} terms")
    pts, title = 0, ""
    for mt in matches[:8]:
        title = (mt.get("deal") or mt).get("title", "") if isinstance(mt, dict) else ""
        if not title:
            continue
        r = u.call("GET", f"/deals/history?store_id={c.store}&title={urllib.parse.quote(title)}")
        pts = len(jget(r, "points", default=[]))
        if pts:
            break
    check("E6 per-title price history", pts > 0, f"{pts} points for {title[:40]!r}" if title else "no titles")

    # Admin
    adm = Client(c)
    r = adm.call("POST", "/admin/login", {"secret": secret})
    if check("E8 admin sign-in", r.status == 200, why(r)):
        asc = adm.cookie_header(c.admin_cookie)
        check(f"D2 admin cookie is '{c.admin_cookie}'", bool(asc) and not adm.cookie_header(c.other_admin))
        check("D2 admin cookie HttpOnly; Secure; SameSite=Lax", cookie_attrs_ok(asc))
        r = adm.call("GET", "/admin/session")
        check("E8 admin session valid", r.status == 200, why(r))

        r = adm.call("GET", "/admin/scrape-logs")
        logs = jget(r, "logs", default=None)
        check("E8 admin scrape logs load", r.status == 200 and isinstance(logs, list),
              why(r) if r.status != 200 else f"{len(logs or [])} runs, {r.t:.2f} s")
        last = (logs or [{}])[0]
        hrs = _hours_ago(last.get("started_at", ""))
        check(f"C1 last scraper run within {FRESH_HOURS} h and finished",
              hrs is not None and hrs <= FRESH_HOURS and bool(last.get("finished_at")),
              (f"{hrs:.1f} h ago" if hrs is not None else "no runs") + ("" if last.get("finished_at") else ", not finished"))

        r = adm.call("GET", "/admin/app-logs?limit=200")
        check("E8 admin app logs load", r.status == 200, why(r) if r.status != 200 else f"{r.t:.2f} s")
        day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
        errs = [x for x in (jget(r, "logs", default=[]) or [])
                if x.get("level") == "error" and (_parse_iso(x.get("ts", "")) or day_ago) > day_ago]
        if errs:
            srcs = sorted({str(x.get("source", "?")) for x in errs})
            warn("C6 error-level app logs in the last 24 h", f"{len(errs)} ({', '.join(srcs)}); see Admin -> Logging")
        else:
            check("C6 no error-level app logs in the last 24 h", True)

        r = adm.call("GET", "/admin/metrics")
        ex = jget(r, "growth", "excluded")
        if r.status != 200:
            check("E9 admin metrics load", False, why(r))
        elif ex is None:
            warn("E9 metrics have no 'excluded' count", "server older than v9.16")
        else:
            check("E9 metrics load and leave out the smoke account", ex >= 1, f"{ex} accounts left out")

        r = adm.call("GET", f"/admin/users/{urllib.parse.quote(SMOKE_EMAIL)}")
        usr = jget(r, "user", default={})
        check("D9 failed attempts cleared after the good sign-in",
              r.status == 200 and not usr.get("failed_attempts") and not usr.get("lockout_until"),
              why(r) if r.status != 200 else f"failed_attempts {usr.get('failed_attempts', 0)}")
        adm.call("POST", "/admin/logout")

    # D4 sign-out: the old session token must stop working (replay it after logout)
    old = u.cookies.get(c.session, "")
    r = u.call("POST", "/auth/logout")
    check("D4 sign-out", r.status == 200, why(r))
    u.cookies = {c.session: old}
    r = u.call("GET", "/user/prefs")
    check("D4 old session refused after sign-out", r.status == 401, f"HTTP {r.status}")
    return finish()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    cfg = env_from_argv(sys.argv)
    if "--setup" in sys.argv:
        setup(cfg)
        sys.exit(0)
    sys.exit(smoke(cfg))
