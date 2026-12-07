"""tools/logs.py (v9.17.1): the --since-last diff, acknowledgements and the state file. No AWS: scan() is faked."""
import importlib.util
import json
import os

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..")


@pytest.fixture
def L(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cw_logs_tool", os.path.join(_ROOT, "tools", "logs.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    monkeypatch.setattr(m, "STATE_PATH", str(tmp_path / "log-state.json"))
    m._rows = []
    monkeypatch.setattr(m, "scan", lambda table, since, tf: [r for r in m._rows if r["ts"] >= since])
    return m


def _err(ts, msg="TypeError: e.target.closest is not a function", user="a@x.com", level="error"):
    return {"ts": ts, "level": level, "source": "frontend", "message": msg, "user": user}


def test_fingerprint_ignores_numbers_emails_and_ids(L):
    a = L.fingerprint(_err("t", "Failed for pat@x.com after 3 tries (id 9f8e7d6c5b)"))
    b = L.fingerprint(_err("t", "Failed for sam@y.org after 12 tries (id 0a1b2c3d4e)"))
    assert a == b
    assert L.fingerprint(_err("t", "other")) != a


def test_first_run_new_then_recurring_then_quiet(L, capsys):
    L._rows = [_err("2026-12-01T10:00:00+00:00")]
    L.main(["--env", "prod", "--since-last", "--hours", "100000"])
    out = capsys.readouterr().out
    assert "first analysis" in out and "NEW" in out
    st = json.load(open(L.STATE_PATH))
    assert st["prod"]["last_run"] and len(st["prod"]["problems"]) == 1

    L._rows.append(_err("2999-01-01T00:00:00+00:00"))               # same problem again, after the last run
    L._rows.append(_err("2999-01-01T00:00:01+00:00", "Brand new failure"))
    L.main(["--env", "prod", "--since-last"])
    out = capsys.readouterr().out
    assert "1 new, 1 recurring, 0 acknowledged, 0 quiet" in out
    assert out.index("NEW") < out.index("RECURRING")                # new problems first
    assert "known since 2026-12-01" in out


def test_old_rows_are_not_reported_again(L, capsys):
    L._rows = [_err("2026-12-01T10:00:00+00:00")]
    L.main(["--env", "prod", "--since-last", "--hours", "100000"])
    capsys.readouterr()
    L.main(["--env", "prod", "--since-last"])
    out = capsys.readouterr().out
    assert ": 0 rows since" in out and "0 new, 0 recurring, 0 acknowledged, 1 quiet" in out
    assert "TypeError" not in out


def test_ack_makes_it_one_line_and_unack_undoes(L, capsys):
    L._rows = [_err("2026-12-01T10:00:00+00:00")]
    L.main(["--env", "prod", "--since-last", "--hours", "100000"]); capsys.readouterr()
    L.main(["--env", "prod", "--ack", "closest"])
    assert "acknowledged 1 problem" in capsys.readouterr().out
    L._rows.append(_err("2999-01-01T00:00:00+00:00"))
    L.main(["--env", "prod", "--since-last", "--peek"])
    out = capsys.readouterr().out
    assert "ACKED" in out and "first " not in out.split("ACKED", 1)[1].split("\n", 1)[0]
    L.main(["--env", "prod", "--unack", "closest"]); capsys.readouterr()
    L.main(["--env", "prod", "--since-last", "--peek"])
    assert "RECURRING" in capsys.readouterr().out


def test_peek_does_not_save(L, capsys):
    L._rows = [_err("2026-12-01T10:00:00+00:00")]
    L.main(["--env", "prod", "--since-last", "--peek", "--hours", "100000"])
    assert not os.path.exists(L.STATE_PATH)


def test_envs_are_kept_apart(L, capsys):
    L._rows = [_err("2026-12-01T10:00:00+00:00")]
    L.main(["--env", "prod", "--since-last", "--hours", "100000"]); capsys.readouterr()
    L.main(["--env", "staging", "--since-last", "--hours", "100000"])
    assert "first analysis" in capsys.readouterr().out


def test_without_since_last_nothing_changes(L, capsys):
    L._rows = [_err("2026-12-01T10:00:00+00:00")]
    L.main(["--env", "prod", "--hours", "100000"])
    out = capsys.readouterr().out
    assert "TypeError" in out and "NEW" not in out and not os.path.exists(L.STATE_PATH)


def test_state_file_is_git_ignored():
    assert ".claude/log-state.json" in open(os.path.join(_ROOT, ".gitignore"), encoding="utf-8").read()


def test_real_signature_failure_is_not_hidden_by_acking_the_smoke_one(L, capsys):
    smoke = {"ts": "2026-12-01T10:00:00+00:00", "level": "warn", "source": "api", "action": "inbound-sig-fail",
             "message": "Webhook signature verification failed", "has_svix_id": False}
    L._rows = [smoke]
    L.main(["--env", "prod", "--since-last", "--hours", "100000"]); capsys.readouterr()
    L.main(["--env", "prod", "--ack", "inbound-sig-fail"]); capsys.readouterr()
    L._rows.append({**smoke, "ts": "2999-01-01T00:00:00+00:00", "has_svix_id": True})
    L.main(["--env", "prod", "--since-last", "--peek"])
    out = capsys.readouterr().out
    assert "1 new, 0 recurring, 0 acknowledged" in out


def test_store_table_lists_lowest_first_and_flags(L):
    rows = [
        {"ts": "2026-12-08T12:00:01", "source": "scraper", "level": "info", "action": "store-fetched",
         "store_id": "1", "store_name": "Big", "deal_count": 2000, "previous_count": 1900, "mode": "daily", "emails_sent": 0},
        {"ts": "2026-12-08T12:00:02", "source": "scraper", "level": "warn", "action": "store-low-deals",
         "store_id": "2", "store_name": "Small", "deal_count": 150, "previous_count": 1900},
        {"ts": "2026-12-08T12:00:03", "source": "scraper", "level": "info", "action": "store-fetched",
         "store_id": "2", "store_name": "Small", "deal_count": 150, "previous_count": 1900, "mode": "daily", "emails_sent": 1},
        {"ts": "2026-12-08T12:00:04", "source": "scraper", "level": "error", "store_id": "3", "store_name": "Down",
         "message": "Skipped store 3: Publix returned 0 deals."},
    ]
    out = L.store_table(rows)
    assert "2 fetched, 1 low, 1 failed" in out
    assert out.index("Small") < out.index("Big")
    assert "LOW" in out.split("Small", 1)[1].split("\n", 1)[0]
    assert "FAILED" in out.split("Down", 1)[1].split("\n", 1)[0]
    assert "no store rows" in L.store_table([])
