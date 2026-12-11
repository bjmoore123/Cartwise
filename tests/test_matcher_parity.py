"""tests/test_matcher_parity.py — v9.4 (#10): the Python matcher (emails) and the
JS port (web page) must give identical scores. Fixture: 3,222 real item/deal pairs."""
import json
import os

import pytest

from shared.matcher import _match_score

_HERE = os.path.dirname(__file__)
_CASES = json.load(open(os.path.join(_HERE, "fixtures", "matcher_parity.json"), encoding="utf-8"))


def test_python_scores_match_fixture():
    diffs = [(c["item"], c["deal"]["title"], c["py"], _match_score(c["item"], c["deal"]))
             for c in _CASES if _match_score(c["item"], c["deal"]) != c["py"]]
    assert not diffs, diffs[:5]


def test_punctuation_is_deleted_not_spaced():
    from shared.matcher import normalize
    assert normalize("Ben & Jerry's") == "ben jerrys"


def test_js_matches_python(run_js):
    """v9.17.3: runs in headless Chromium (conftest run_js) instead of Node, which never ran here."""
    app = open(os.path.join(_HERE, "..", "frontend", "app.js"), encoding="utf-8").read()
    start, end = app.find("// ── CartWise Matcher (JS port"), app.find("// ── End CartWise Matcher")
    assert start >= 0 and end > start, "matcher markers not found in app.js"
    js = (app[start:end] + "\nconst cases = " + json.dumps(_CASES) + ";\n"
          "const diffs = cases.filter(c => cwMatchScore(c.item, c.deal) !== c.py)"
          ".map(c => ({item: c.item, title: c.deal.title, py: c.py, js: cwMatchScore(c.item, c.deal)}));\n"
          "console.log(JSON.stringify({total: cases.length, diffs: diffs.length, examples: diffs.slice(0, 10)}));")
    got = json.loads(run_js(js))
    assert got["total"] == len(_CASES) and got["diffs"] == 0, got["examples"]
