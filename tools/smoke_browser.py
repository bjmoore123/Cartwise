#!/usr/bin/env python3
"""tools/smoke_browser.py — automated staging smoke test, layer 2: real browser (v9.15.2).

Covers what the API checks (tools/smoke_staging.py) can't see:
  the Sign In button recovers after a validation error, deal and match cards render,
  the deal modal opens and draws its price chart, the admin page loads, and the page
  logs no JavaScript errors or CSP violations (which catch a stray inline script/onclick).

  python tools/smoke_browser.py             # headless; exit 1 if any check fails
  python tools/smoke_browser.py --headed    # watch it run

Needs: python -m pip install playwright && python -m playwright install chromium
STAGING ONLY. Uses the same smoke account and secrets as smoke_staging.py (never printed).
On a failure a screenshot is saved to smoke_screens/ (git-ignored; it can show user emails).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from smoke_staging import (SITE, API, SMOKE_EMAIL, check, finish,   # noqa: E402
                           smoke_pin, admin_secret)

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout, Error as PWError
except ImportError:
    sys.exit("Playwright is not installed: python -m pip install playwright && "
             "python -m playwright install chromium")

SHOTS = os.path.join(os.path.dirname(__file__), "..", "smoke_screens")
T = 20_000   # ms: generous for a cold Lambda + ~1,400 deals rendering

# Known, harmless console warnings: index.html sets frame-ancestors and X-Frame-Options in
# <meta> tags, which browsers ignore there. CloudFront sends X-Frame-Options: DENY as a real
# header, so framing is still blocked.
KNOWN_WARNINGS = ("'frame-ancestors' is ignored when delivered via a <meta> element",
                  "X-Frame-Options may only be set via an HTTP header")


def shot(page, name):
    os.makedirs(SHOTS, exist_ok=True)
    path = os.path.abspath(os.path.join(SHOTS, f"{time.strftime('%H%M%S')}-{name}.png"))
    try:
        page.screenshot(path=path, full_page=False)
        return path
    except Exception:
        return ""


def step(page, name, fn):
    """Run one check; on failure record it with a screenshot instead of aborting the run."""
    try:
        detail = fn()
        return check(name, True, detail or "")
    except (PWError, AssertionError) as e:   # PWTimeout is a subclass of PWError
        msg = str(e).splitlines()[0][:140] if str(e) else type(e).__name__
        return check(name, False, f"{msg}; screenshot {shot(page, name.replace(' ', '-'))}")


def dismiss_popups(page):
    """The one-time ad-day notice and the welcome wizard can cover the page."""
    for sel, btn in (("#adday-ov.vis", "[data-action=adday-ok]"),
                     ("#wlc-overlay.vis", "#wlc-next-btn")):
        if page.locator(sel).count():
            page.locator(btn).first.click()


def run(headed=False):
    pin, secret = smoke_pin(), admin_secret()
    print(f"Cartwise staging browser smoke test — {SITE}\n")
    errors = []      # console errors, page errors, CSP violations
    bad_calls = []   # API responses >= 400 that weren't expected
    state = {"signed_in": False, "admin": False}

    def on_response(r):
        if r.status < 400:
            return
        path = r.url.split("?")[0].replace(API, "")
        # Expected 401s: the page checks for a session before sign-in, and for an admin
        # session before the admin login. Anything else is a real failure.
        if r.status == 401 and ((path == "/user/prefs" and not state["signed_in"]) or
                                (path == "/admin/session" and not state["admin"])):
            return
        bad_calls.append(f"{r.status} {r.request.method} {path}")

    def on_console(m):
        if m.type != "error":
            return
        t = m.text
        if t.startswith("Failed to load resource"):
            return                                  # covered (with the URL) by on_response
        if any(k in t for k in KNOWN_WARNINGS):
            notes.add(t.split(".")[0])
            return
        errors.append(t)

    notes = set()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.set_default_timeout(T)
        page.on("console", on_console)
        page.on("response", on_response)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        # CSP violations: Chromium logs them to the console too, but listen directly as well
        page.add_init_script("""document.addEventListener('securitypolicyviolation',
            e => console.error('CSP violation: ' + e.violatedDirective + ' ' + (e.blockedURI||'inline')));""")

        page.goto(SITE + "/")
        pins = page.locator(".auth-pin")

        # 1. Validation error, then the button must still work (v9.2.2 regression)
        def validation():
            page.locator("#auth-email").fill(SMOKE_EMAIL)
            pins.nth(0).fill(pin[0]); pins.nth(1).fill(pin[1])        # only 2 of 4 digits
            page.locator("#auth-btn").click()
            page.wait_for_function("() => document.getElementById('auth-msg').textContent.includes('4-digit PIN')")
            btn = page.locator("#auth-btn")
            assert btn.is_enabled() and btn.inner_text().strip() == "Sign In", \
                f"button stuck: enabled={btn.is_enabled()} text={btn.inner_text()!r}"
            return "error shown, button still 'Sign In'"
        step(page, "sign-in validation error recovers", validation)

        # 2. Sign in for real with the same form
        def sign_in():
            for i, d in enumerate(pin):
                pins.nth(i).fill(d)
            # The 4th digit submits the form by itself; click only if it didn't
            try:
                page.locator("#app-screen.visible").wait_for(timeout=4000)
            except PWTimeout:
                page.locator("#auth-btn").click()
                page.locator("#app-screen.visible").wait_for()
            state["signed_in"] = True
            return SMOKE_EMAIL
        if not step(page, "sign-in", sign_in):
            browser.close()
            return finish()
        dismiss_popups(page)

        # 3. Deals and matches render
        def deals():
            page.locator("#deals-grid .deal-card").first.wait_for()
            return f"{page.locator('#deals-grid .deal-card').count()} cards"
        step(page, "deal cards render", deals)

        def matches():
            page.locator(".deal-card.is-match").first.wait_for()
            pill = page.locator("#match-count-pill").inner_text().strip()
            return f"{page.locator('.deal-card.is-match').count()} match cards shown, pill '{pill}'"
        step(page, "match cards render", matches)

        # 4. Deal modal opens and draws the price chart (try a few cards: new items have no history)
        def modal_chart():
            dismiss_popups(page)
            cards = page.locator("#deals-grid .deal-card")
            for i in range(min(5, cards.count())):
                cards.nth(i).click()
                page.locator("#deal-modal-overlay.vis").wait_for()
                try:
                    page.wait_for_function(
                        "() => (document.querySelector('#dm-chart-svg') || {}).childElementCount > 0",
                        timeout=6000)
                    page.locator("[data-action=close-deal-modal]").click()
                    return f"chart drawn on card {i + 1}"
                except PWTimeout:
                    page.locator("[data-action=close-deal-modal]").click()
            raise AssertionError("modal opened but no price chart drew on the first 5 cards")
        step(page, "deal modal opens with price chart", modal_chart)

        # 5. Admin page
        def admin():
            page.evaluate("location.hash = '#admin'")
            page.locator("#admin-secret-inp").fill(secret)
            page.locator("[data-action=admin-login]").click()
            page.locator("#admin-dash").wait_for(state="visible")
            state["admin"] = True     # from here on, an /admin/session 401 is a real failure
            # the table starts with a "Loading…" row; wait for a real one (the smoke account)
            page.locator("#admin-tbody tr", has_text=SMOKE_EMAIL).first.wait_for()
            n = page.locator("#admin-tbody tr").count()
            assert page.locator("#admin-secret-inp").input_value() == "", "secret left in the input"
            return f"{n} user rows, smoke account listed"
        step(page, "admin page loads", admin)

        # Sign out both sessions so the smoke run leaves nothing behind
        page.evaluate("""async (api) => {
            for (const p of ['/admin/logout', '/auth/logout'])
              await fetch(api + p, {method: 'POST', credentials: 'include'}).catch(() => {});
        }""", API)

        # 6. No JS errors / CSP violations anywhere in the run
        # A real violation: Chromium's "... violates the following Content Security Policy
        # directive ..." / "Refused to ...", or our securitypolicyviolation hook
        csp = [e for e in errors if "violates the following Content Security Policy" in e
               or e.startswith("Refused to") or e.startswith("CSP violation")]
        other = [e for e in errors if e not in csp]
        check("no CSP violations", not csp, "; ".join(csp)[:300])
        check("no JavaScript errors", not other, "; ".join(other)[:300])
        check("no unexpected API errors", not bad_calls, "; ".join(bad_calls)[:300])

        browser.close()
    for n in sorted(notes):
        print(f"NOTE  known browser warning (not a failure): {n}")
    return finish()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(run(headed="--headed" in sys.argv))
