"""v9.16.1: Esc closes the deal modal (before, only Esc inside the list autocomplete did)."""
import os
import re

_ROOT = os.path.join(os.path.dirname(__file__), "..")
JS = open(os.path.join(_ROOT, "frontend", "app.js"), encoding="utf-8").read()


def _keydown_handler():
    i = JS.index("// ── Keydown delegation")
    return JS[i:JS.index("});", i)]


def test_version():
    # v9.17: later releases bump it; it must never go back below 9.16.1
    v = re.search(r"const APP_VERSION = '([\d.]+)';", JS).group(1)
    assert tuple(int(x) for x in v.split(".")) >= (9, 16, 1)


def test_esc_closes_deal_modal_anywhere_on_the_page():
    h = _keydown_handler()
    line = next(l for l in h.splitlines() if "deal-modal-overlay" in l)
    assert "e.key === 'Escape'" in line and "classList.contains('vis')" in line and "closeDealModal()" in line


def test_esc_check_runs_before_the_data_action_filter():
    # most keydowns have no [data-action] target (focus is on the page or the modal), so the Esc
    # check must come before the handler returns for those
    h = _keydown_handler()
    assert h.index("deal-modal-overlay") < h.index("if (!el) return;")


def test_esc_only_when_the_modal_is_open():
    # without the open check, Esc anywhere would still run closeDealModal (harmless, but noisy)
    assert re.search(r"Escape'\s*&&\s*document\.getElementById\('deal-modal-overlay'\)\?\.classList\.contains\('vis'\)", JS)


def test_close_deal_modal_still_restores_scrolling():
    i = JS.index("function closeDealModal()")
    body = JS[i:JS.index("}", i)]
    assert "classList.remove('vis')" in body and "document.body.style.overflow = ''" in body


def test_browser_smoke_checks_esc_as_a_real_check():
    s = open(os.path.join(_ROOT, "tools", "smoke_browser.py"), encoding="utf-8").read()
    assert 'step(page, "F11 modal closes with Esc", f11_esc)' in s
    assert "doesn't close with Esc" not in s       # no longer a WARN
