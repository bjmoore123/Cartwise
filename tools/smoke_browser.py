#!/usr/bin/env python3
"""tools/smoke_browser.py — automated smoke test, layer 2: real browser (v9.16).

  python tools/smoke_browser.py --env staging           # default env is staging; headless
  python tools/smoke_browser.py --env prod
  python tools/smoke_browser.py --env staging --headed  # watch it run

deploy.sh runs this after tools/smoke_api.py at the end of every deploy, for both environments.
Exit 1 if any check FAILs; WARN lines don't fail the run.

Desktop (1280 px):
  F1  Sign In recovers after a validation error, then signs in
  F2  deal cards and match cards render         F13 first card within 5 s; page weight limit
  F14 deal images load; web fonts load          F7  savings filter, search and sort change the cards
  F8  "My Matches first" toggle                 F3  deal modal draws its price chart
  F11 modal closes with the close button, the backdrop and Esc (Esc since v9.16.1)
  F6  every panel opens: My List, Notifications, My Store, Account, Feedback
  F9  My List autocomplete; add an item and remove it again
  F4  admin page loads and lists the smoke account    F10 every admin tab loads
  F12 Sign Out returns to the sign-in screen
Phone (390 px):
  G1  no sideways scrolling on Deals, My List and Admin    G2 burger menu opens and navigates
  G3  filter sheet opens and applies                       G4 deal modal fits the screen
Whole run (F5): no CSP violations, no JavaScript errors, no unexpected API errors.

Needs: python -m pip install playwright && python -m playwright install chromium
Uses the same smoke account and secrets as tools/smoke_api.py (never printed). The list item it adds
is removed again. On a failure a screenshot goes to smoke_screens/ (git-ignored; can show user emails).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
from smoke_api import (SMOKE_EMAIL, TEMP_ITEM, check, warn, finish,   # noqa: E402
                       env_from_argv, smoke_pin, admin_secret)

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout, Error as PWError
except ImportError:
    sys.exit("Playwright is not installed: python -m pip install playwright && "
             "python -m playwright install chromium")

SHOTS = os.path.join(os.path.dirname(__file__), "..", "smoke_screens")
T = 20_000                 # ms: generous for a cold Lambda + ~1,500 deals rendering
FIRST_CARD_S = 5.0         # F13
PAGE_WEIGHT_MB = 1.5       # F13: Cartwise's own bytes (page, app.js, API, fonts) for sign-in + deals
                           # (about 0.5 MB in v9.16). Product images (~4-5 MB from Publix's CDNs)
                           # are reported but not limited: their size isn't ours to control.
BROKEN_IMG_MAX = 0.2       # F14: at most 20% of deal images may fail (Publix CDN hiccups)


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
        msg = str(e).splitlines()[0][:160] if str(e) else type(e).__name__
        return check(name, False, f"{msg}; screenshot {shot(page, name.split(' ')[0])}")


def dismiss_popups(page):
    """The one-time ad-day notice and the welcome wizard can cover the page."""
    for sel, btn in (("#adday-ov.vis", "[data-action=adday-ok]"),
                     ("#wlc-overlay.vis", "#wlc-next-btn")):
        if page.locator(sel).count():
            page.locator(btn).first.click()


def first_card_id(page):
    return page.locator("#deals-grid .deal-card").first.get_attribute("data-deal-id")


def meta_text(page):
    return page.locator("#deals-meta").inner_text().strip()


def wait_changed(page, getter, old, timeout=8000):
    end = time.time() + timeout / 1000
    while time.time() < end:
        v = getter()
        if v != old:
            return v
        page.wait_for_timeout(100)
    return getter()


def no_side_scroll(page):
    return page.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")


def run(c, headed=False):
    pin, secret = smoke_pin(c), admin_secret(c)
    print(f"Cartwise {c.name} smoke test (browser) — {c.site}\n")
    errors = []      # console errors, page errors, CSP violations
    bad_calls = []   # API responses >= 400 that weren't expected
    state = {"signed_in": False, "admin": False}

    def on_response(r):
        if r.status < 400 or not r.url.startswith(c.api):
            if r.status >= 400 and r.url.startswith(c.site):
                bad_calls.append(f"{r.status} GET {r.url.replace(c.site, '')}")
            return
        path = r.url.split("?")[0].replace(c.api, "")
        # Expected 401s: the page checks for a session before sign-in (and after Sign Out), and
        # for an admin session before the admin login. Anything else is a real failure.
        if r.status == 401 and ((path == "/user/prefs" and not state["signed_in"]) or
                                (path == "/admin/session" and not state["admin"])):
            return
        bad_calls.append(f"{r.status} {r.request.method} {path}")

    def on_console(m):
        if m.type == "error" and not m.text.startswith("Failed to load resource"):
            errors.append(m.text)                  # resource failures are covered by on_response

    weight = {"own": 0, "images": 0}
    own_hosts = (c.site, c.api, "https://fonts.googleapis.com", "https://fonts.gstatic.com")

    def on_finished(req):
        try:
            sz = req.sizes()
            n = sz.get("responseBodySize", 0) + sz.get("responseHeadersSize", 0)
        except PWError:
            return
        if req.url.startswith(own_hosts):
            weight["own"] += n
        elif req.resource_type == "image":
            weight["images"] += n

    def new_page(ctx):
        page = ctx.new_page()
        page.set_default_timeout(T)
        page.on("requestfinished", on_finished)
        page.on("console", on_console)
        page.on("response", on_response)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        # CSP violations: Chromium logs them to the console too, but listen directly as well
        page.add_init_script("""document.addEventListener('securitypolicyviolation',
            e => console.error('CSP violation: ' + e.violatedDirective + ' ' + (e.blockedURI||'inline')));""")
        return page

    def sign_in(page):
        pins = page.locator(".auth-pin")
        page.locator("#auth-email").fill(SMOKE_EMAIL)
        for i, d in enumerate(pin):
            pins.nth(i).fill(d)
        # The 4th digit submits the form by itself; click only if it didn't
        try:
            page.locator("#app-screen.visible").wait_for(timeout=4000)
        except PWTimeout:
            page.locator("#auth-btn").click()
            page.locator("#app-screen.visible").wait_for()
        state["signed_in"] = True
        dismiss_popups(page)

    def admin_login(page):
        # Opening #admin checks the admin session; its 401 runs adminLock(), which empties
        # the secret field. Wait for that check before typing, or the secret gets wiped.
        state["admin"] = False
        with page.expect_response(lambda r: "/admin/session" in r.url):
            page.evaluate("location.hash = '#admin'")
        page.wait_for_timeout(300)
        page.locator("#admin-secret-inp").fill(secret)
        page.locator("[data-action=admin-login]").click()
        page.locator("#admin-dash").wait_for(state="visible")
        state["admin"] = True     # from here on, an /admin/session 401 is a real failure

    def sign_out_api(page):
        page.evaluate("""async (api) => {
            for (const p of ['/admin/logout', '/auth/logout'])
              await fetch(api + p, {method: 'POST', credentials: 'include'}).catch(() => {});
        }""", c.api)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)

        # ════════════════════════════ desktop ════════════════════════════
        page = new_page(browser.new_context(viewport={"width": 1280, "height": 900}))
        page.goto(c.site + "/")
        pins = page.locator(".auth-pin")

        def f1_validation():
            page.locator("#auth-email").fill(SMOKE_EMAIL)
            pins.nth(0).fill(pin[0]); pins.nth(1).fill(pin[1])        # only 2 of 4 digits
            page.locator("#auth-btn").click()
            page.wait_for_function("() => document.getElementById('auth-msg').textContent.includes('4-digit PIN')")
            btn = page.locator("#auth-btn")
            assert btn.is_enabled() and btn.inner_text().strip() == "Sign In", \
                f"button stuck: enabled={btn.is_enabled()} text={btn.inner_text()!r}"
            return "error shown, button still 'Sign In'"
        step(page, "F1 sign-in validation error recovers", f1_validation)

        t_signin = {}
        def f1_sign_in():
            t_signin["t"] = time.perf_counter()     # F13 measures from submitting the PIN
            sign_in(page)
            return SMOKE_EMAIL
        if not step(page, "F1 sign-in", f1_sign_in):
            browser.close()
            return finish()

        def f2_deals():
            page.locator("#deals-grid .deal-card").first.wait_for()
            t = time.perf_counter() - t_signin["t"]
            assert t < FIRST_CARD_S, f"first card after {t:.1f} s (limit {FIRST_CARD_S:.0f} s)"
            return f"{page.locator('#deals-grid .deal-card').count()} cards, first {t:.1f} s after sign-in"
        step(page, "F2 deal cards render / F13 first card within 5 s", f2_deals)

        def f2_matches():
            page.locator(".deal-card.is-match").first.wait_for()
            pill = page.locator("#match-count-pill").inner_text().strip()
            return f"{page.locator('.deal-card.is-match').count()} match cards shown, pill '{pill}'"
        step(page, "F2 match cards render", f2_matches)

        def f13_weight():
            page.wait_for_load_state("networkidle")
            own, img = weight["own"] / 1e6, weight["images"] / 1e6   # compressed bytes received
            assert own < PAGE_WEIGHT_MB, f"Cartwise files {own:.2f} MB (limit {PAGE_WEIGHT_MB} MB)"
            return f"Cartwise files {own:.2f} MB; product images {img:.1f} MB (not limited)"
        step(page, "F13 page weight", f13_weight)

        def f14_images_fonts():
            stats = page.evaluate("""async () => {
                await document.fonts.ready;
                const imgs = [...document.querySelectorAll('#deals-grid img.deal-card-img')];
                const done = imgs.filter(i => i.complete);
                const broken = done.filter(i => i.naturalWidth === 0).length;
                const fonts = ['16px Lato', '16px "DM Serif Display"', '16px "DM Mono"']
                    .filter(f => !document.fonts.check(f));
                return {imgs: imgs.length, done: done.length, broken, fonts};
            }""")
            assert not stats["fonts"], "fonts not loaded: " + ", ".join(stats["fonts"])
            share = stats["broken"] / stats["done"] if stats["done"] else 0
            assert share <= BROKEN_IMG_MAX, f"{stats['broken']} of {stats['done']} images broken"
            return f"{stats['broken']} of {stats['done']} images broken; Lato, DM Serif, DM Mono loaded"
        step(page, "F14 images and fonts load", f14_images_fonts)

        def f7_filters():
            base = meta_text(page)
            page.locator("#f-bogo").uncheck()
            changed = wait_changed(page, lambda: meta_text(page), base)
            page.locator("#f-bogo").check()
            wait_changed(page, lambda: meta_text(page), changed)
            assert changed != base, "unticking BOGOs didn't change the deal count"

            # search is debounced and redraws the grid: wait for the summary line to change, then settle
            base = meta_text(page)
            page.locator("#deals-q").fill("coffee")
            searched = wait_changed(page, lambda: meta_text(page), base)
            page.wait_for_timeout(600)
            shown = page.locator("#panel-deals .deal-card:visible")    # matches + other deals
            after = shown.count()
            titles = " ".join(shown.all_inner_texts()[:3]).lower()
            page.locator("#deals-q").fill("")
            wait_changed(page, lambda: meta_text(page), searched)
            page.wait_for_timeout(600)
            assert searched != base and after > 0 and "coffee" in titles,                 f"search 'coffee': summary {searched!r}, {after} cards"

            first = first_card_id(page)
            page.locator("#deals-sort").select_option("price-asc")
            moved = wait_changed(page, lambda: first_card_id(page), first)
            page.locator("#deals-sort").select_option("default")
            assert moved != first, "sorting by price didn't reorder the cards"
            return f"BOGO filter, search ({after} for 'coffee') and sort all change the cards"
        step(page, "F7 filters, search and sort", f7_filters)

        def f8_toggle():
            # Off: the "Your matches" section is hidden and the label says "Browse all deals"
            lbl, sec = page.locator("#toggle-bar-label"), page.locator("#matches-section")
            assert sec.is_visible(), "matches section not shown with the toggle on"
            page.locator("#match-toggle-bar .toggle-switch").click()
            sec.wait_for(state="hidden")
            off_text = lbl.inner_text().strip()
            page.locator("#match-toggle-bar .toggle-switch").click()
            sec.wait_for(state="visible")
            assert off_text == "Browse all deals", f"label {off_text!r}"
            assert page.locator("#matches-toggle").is_checked(), "toggle didn't switch back on"
            return "off hides 'Your matches'; on brings it back"
        step(page, "F8 'My Matches first' toggle", f8_toggle)

        def f3_modal_chart():
            dismiss_popups(page)
            cards = page.locator("#deals-grid .deal-card")
            for i in range(min(5, cards.count())):
                cards.nth(i).click()
                page.locator("#deal-modal-overlay.vis").wait_for()
                try:
                    page.wait_for_function(
                        "() => (document.querySelector('#dm-chart-svg') || {}).childElementCount > 0", timeout=6000)
                    return f"chart drawn on card {i + 1}"
                except PWTimeout:
                    page.locator("[data-action=close-deal-modal]").click()
            raise AssertionError("modal opened but no price chart drew on the first 5 cards")
        step(page, "F3 deal modal opens with price chart", f3_modal_chart)

        def f11_close():
            ov = page.locator("#deal-modal-overlay")
            if "vis" not in (ov.get_attribute("class") or ""):
                page.locator("#deals-grid .deal-card").first.click()
            page.locator("[data-action=close-deal-modal]").click()
            page.locator("#deal-modal-overlay.vis").wait_for(state="detached")
            page.locator("#deals-grid .deal-card").first.click()
            page.locator("#deal-modal-overlay.vis").wait_for()
            page.mouse.click(5, 5)                                   # the dimmed backdrop
            page.locator("#deal-modal-overlay.vis").wait_for(state="detached")
            return "close button and backdrop"
        step(page, "F11 modal closes (close button, backdrop)", f11_close)
        def f11_esc():
            page.locator("#deals-grid .deal-card").first.click()
            page.locator("#deal-modal-overlay.vis").wait_for()
            page.keyboard.press("Escape")
            try:
                page.locator("#deal-modal-overlay.vis").wait_for(state="detached", timeout=2000)
            except PWTimeout:
                page.locator("[data-action=close-deal-modal]").click()     # leave the page usable
                raise AssertionError("Esc didn't close the deal modal")
            return "Esc"
        step(page, "F11 modal closes with Esc", f11_esc)      # v9.16.1: was a WARN until Esc was built

        def f6_panels():
            done = []
            for name in ("list", "schedule", "store", "account"):
                page.locator(f"#nav-{name}").click()
                page.locator(f"#panel-{name}.active").wait_for()
                done.append(name)
            page.locator("#nav-feedback").click()
            page.locator("#feedback-ov.vis").wait_for()
            page.locator("#feedback-ov.vis [data-action=close-overlay]:visible").first.click()
            page.locator("#feedback-ov.vis").wait_for(state="detached")
            page.locator("#nav-deals").click()
            page.locator("#panel-deals.active").wait_for()
            return "My List, Notifications, My Store, Account, Feedback"
        step(page, "F6 every panel opens", f6_panels)

        def f9_list():
            page.locator("#nav-list").click()
            page.locator("#panel-list.active").wait_for()
            inp = page.locator("#new-item")
            inp.fill("")
            inp.press_sequentially("coff", delay=60)
            page.locator("#ac-drop .ac-item-deal").first.wait_for()
            n = page.locator("#ac-drop .ac-item-deal").count()
            inp.press("Escape")
            inp.fill(TEMP_ITEM)
            with page.expect_response(lambda r: "/user/prefs" in r.url and r.request.method == "PUT") as add:
                page.locator("[data-action=add-item]").click()
            assert add.value.status == 200, f"saving the added item: HTTP {add.value.status}"
            row = page.locator("#items-ul li", has_text=TEMP_ITEM)
            row.wait_for()
            with page.expect_response(lambda r: "/user/prefs" in r.url and r.request.method == "PUT") as rm:
                row.locator("[data-action=remove-item]").click()
            assert rm.value.status == 200, f"saving the removal: HTTP {rm.value.status}"
            row.wait_for(state="detached")
            return f"{n} suggestions for 'coff'; item added and removed"
        step(page, "F9 My List autocomplete, add and remove", f9_list)

        def f4_admin():
            admin_login(page)
            page.locator("#admin-tbody tr", has_text=SMOKE_EMAIL).first.wait_for()
            n = page.locator("#admin-tbody tr").count()
            assert page.locator("#admin-secret-inp").input_value() == "", "secret left in the input"
            return f"{n} user rows, smoke account listed"
        admin_ok = step(page, "F4 admin page loads", f4_admin)

        def f10_tabs():
            for tab in ("reports", "logging", "inbound", "feedback", "users"):
                page.locator(f"#anav-{tab}").click()
                page.locator(f"#apage-{tab}.active").wait_for()
            page.locator("#anav-reports").click()
            page.wait_for_function("""() => { const b = document.getElementById('admin-stats-body');
                return b && b.textContent.trim() && !b.textContent.includes('Loading'); }""")
            page.locator("#anav-users").click()
            return "Users, Reports, Logging, Email Import, Feedback"
        if admin_ok:
            step(page, "F10 every admin tab loads", f10_tabs)

        def f12_sign_out():
            page.evaluate("(api) => fetch(api + '/admin/logout', {method: 'POST', credentials: 'include'})", c.api)
            state["admin"] = False
            page.evaluate("location.hash = ''")
            state["signed_in"] = False
            page.locator("[data-action=do-logout]").first.click()
            page.locator("#auth-screen").wait_for(state="visible")
            page.locator("#auth-form").wait_for(state="visible")
            return "back on the sign-in screen"
        step(page, "F12 Sign Out", f12_sign_out)
        page.context.close()

        # ════════════════════════════ phone ══════════════════════════════
        mctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        m = new_page(mctx)
        m.goto(c.site + "/")
        state["signed_in"] = False

        if step(m, "G  phone sign-in", lambda: (sign_in(m), "390 px")[1]):
            def g1_deals():
                m.locator("#deals-grid .deal-card").first.wait_for()
                sw, iw = no_side_scroll(m)
                assert sw <= iw + 1, f"page is {sw} px wide on a {iw} px screen"
                return f"{sw} px <= {iw} px"
            step(m, "G1 no sideways scroll: Deals", g1_deals)

            def g3_filter_sheet():
                m.locator("[data-action=open-filter-sheet]").click()
                m.locator("#deals-filter-col.sheet-open").wait_for()
                m.locator("#filter-sheet-apply").click()
                m.locator("#deals-filter-col.sheet-open").wait_for(state="detached")
                return "opens and applies"
            step(m, "G3 filter sheet", g3_filter_sheet)

            def g4_modal():
                m.locator("#deals-grid .deal-card").first.click()
                m.locator("#deal-modal-overlay.vis").wait_for()
                m.wait_for_timeout(300)
                box = m.locator("#deal-modal").bounding_box()
                m.locator("[data-action=close-deal-modal]").click()
                assert box and box["x"] >= -1 and box["x"] + box["width"] <= 391, f"modal box {box}"
                return f"{box['width']:.0f} px wide"
            step(m, "G4 deal modal fits the screen", g4_modal)

            def g2_burger():
                m.locator("#burger-btn").click()
                m.locator("#mobile-nav.open").wait_for()
                m.locator("#mnav-list").click()
                m.locator("#panel-list.active").wait_for()
                m.locator("#mobile-nav.open").wait_for(state="detached")
                return "opens, goes to My List, closes"
            step(m, "G2 burger menu", g2_burger)

            def g1_list():
                sw, iw = no_side_scroll(m)
                assert sw <= iw + 1, f"page is {sw} px wide on a {iw} px screen"
                return f"{sw} px <= {iw} px"
            step(m, "G1 no sideways scroll: My List", g1_list)

            def g1_admin():
                admin_login(m)
                m.locator("#admin-tbody tr", has_text=SMOKE_EMAIL).first.wait_for()
                sw, iw = no_side_scroll(m)
                assert sw <= iw + 1, f"page is {sw} px wide on a {iw} px screen"
                return f"{sw} px <= {iw} px"
            step(m, "G1 no sideways scroll: Admin", g1_admin)
            sign_out_api(m)
            state["signed_in"] = state["admin"] = False
        mctx.close()

        # ═════════════════════════ whole run (F5) ═════════════════════════
        # A real violation: Chromium's "... violates the following Content Security Policy
        # directive ..." / "Refused to ...", or our securitypolicyviolation hook
        csp = [e for e in errors if "violates the following Content Security Policy" in e
               or e.startswith("Refused to") or e.startswith("CSP violation")]
        other = [e for e in errors if e not in csp]
        check("F5 no CSP violations", not csp, "; ".join(csp)[:300])
        check("F5 no JavaScript errors", not other, "; ".join(other)[:300])
        check("F5 no unexpected API errors", not bad_calls, "; ".join(bad_calls)[:300])
        browser.close()
    return finish()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(run(env_from_argv(sys.argv), headed="--headed" in sys.argv))
