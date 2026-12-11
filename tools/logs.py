"""tools/logs.py — read-only view of CartWise's DynamoDB log tables, for the log-analyst agent (v9.17.1).

  python tools/logs.py --env staging|prod [--table app|auth|scrape] [--hours 24 | --since 2026-12-01]
                       [--level error] [--source frontend] [--action inbound-sig-fail]
                       [--user someone@x.com] [--grep closest] [--rows 20] [--version-at]

Default output is a summary: one line per (level, source, action, message) with a count and the first
and last time seen. --rows N also prints the newest N matching rows, compactly.
--version-at prints which release (git commit) was live at each error's time, so line numbers in a
frontend stack can be matched to the right app.js.

Diff against the last analysis (app logs):
  --since-last      read only rows since the previous --since-last run of that env (first run: --hours)
                    and label each problem NEW, RECURRING or ACKED; problems seen before with nothing
                    since are counted as quiet. Saves the run to .claude/log-state.json (git-ignored).
  --peek            with --since-last: show the diff but don't save it
  --ack "<text>"    mark known problems whose message contains <text> as acknowledged (one line in
                    later reports); --unack "<text>" undoes it
Problems are matched by level + source + action + message, with numbers, emails and ids stripped,
so the same error with a different line count or address is still the same problem.

Only Scan calls: it never writes, deletes or changes anything. Fields that could hold a secret
(token, secret, pin, hash, key, password, cookie) are never printed.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import boto3

PREFIX = {"staging": "cartwise-staging", "prod": "cartwise"}
TABLES = {"app": "app-logs", "auth": "auth-logs", "scrape": "scrape-logs"}
TIME_FIELD = {"app": "ts", "auth": "ts", "scrape": "started_at"}
HIDE = re.compile(r"token|secret|pin|hash|key|passw|cookie|authorization", re.I)
SKIP = {"log_id", "expires_at"}
MAX_FIELD = 300


def _plain(av):
    """DynamoDB attribute value -> Python."""
    (t, v), = av.items()
    if t == "S":
        return v
    if t == "N":
        return float(v) if "." in v else int(v)
    if t == "BOOL":
        return v
    if t == "NULL":
        return None
    if t == "L":
        return [_plain(x) for x in v]
    if t == "M":
        return {k: _plain(x) for k, x in v.items()}
    if t in ("SS", "NS"):
        return sorted(v)
    return str(v)


def _safe(row):
    out = {}
    for k, v in row.items():
        if k in SKIP:
            continue
        if HIDE.search(k):
            out[k] = "(hidden)"
            continue
        s = v if isinstance(v, str) else json.dumps(v, default=str)
        out[k] = s if len(s) <= MAX_FIELD else s[:MAX_FIELD] + "…"
    return out


def scan(table, since_iso, time_field):
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    kw = {"TableName": table, "FilterExpression": "#t >= :s",
          "ExpressionAttributeNames": {"#t": time_field},
          "ExpressionAttributeValues": {":s": {"S": since_iso}}}
    rows = []
    while True:                       # paginate: Scan pages stop at 1 MB
        r = ddb.scan(**kw)
        rows.extend(_plain({"M": i}) for i in r.get("Items", []))
        if "LastEvaluatedKey" not in r:
            return rows
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def _match(row, a):
    def eq(field, want):
        return not want or str(row.get(field, "")).lower() == want.lower()
    if not (eq("level", a.level) and eq("source", a.source) and eq("action", a.action)):
        return False
    if a.user and a.user.lower() not in (str(row.get("user", "")) + str(row.get("email", ""))).lower():
        return False
    if a.grep and a.grep.lower() not in json.dumps(row, default=str).lower():
        return False
    return True


def release_at(iso):
    """The newest commit on this branch at that time (what was most likely deployed)."""
    try:
        out = subprocess.run(["git", "log", f"--until={iso}", "-1", "--format=%h %cs %s"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return out or "(before git history)"
    except Exception:
        return "(git not available)"


FP_FIELDS = ("has_svix_id",)
WHY_ZERO = (("no_list", "no list"), ("no_match", "no match"), ("skipped_unverified", "unverified"),
            ("skipped_opted_out", "alerts off"), ("send_failed", "send failed"))


def _why_zero(r) -> str:
    """v9.17.3: on a send day, why the store's users got no email (the row has these from v9.17.3 on)."""
    if int(r.get("emails_sent") or 0) or "no_list" not in r:
        return ""
    parts = [f"{int(r.get(k) or 0)} {label}" for k, label in WHY_ZERO if int(r.get(k) or 0)]
    return f" ({', '.join(parts) or 'no users'})"


def store_table(rows) -> str:
    """Latest result per store from the scraper's app-log rows, lowest deal count first."""
    latest, low, failed = {}, {}, {}
    for r in sorted(rows, key=lambda r: str(r.get("ts", ""))):
        sid = str(r.get("store_id", ""))
        if r.get("action") == "store-fetched":
            latest[sid] = r
        elif r.get("action") == "store-low-deals":
            low[sid] = r
        elif r.get("level") == "error":
            failed[sid] = r
    if not (latest or low or failed):
        return "  per store: no store rows in this window (written from v9.17.1 on)"
    out = [f"  per store ({len(latest)} fetched, {len(low)} low, {len(failed)} failed):"]
    for sid, r in sorted(latest.items(), key=lambda kv: int(kv[1].get("deal_count") or 0)):
        prev = r.get("previous_count")
        flag = "  LOW" if sid in low else ""
        out.append(f"    {str(r.get('ts'))[:16]}  {str(r.get('store_name') or sid)[:24]:<24} #{sid:<5}"
                   f" {int(r.get('deal_count') or 0):>5} deals (before {prev if prev is not None else '?'})"
                   f"  {r.get('mode')}  emails {r.get('emails_sent', 0)}{_why_zero(r)}{flag}")
    for sid, r in failed.items():
        out.append(f"    {str(r.get('ts'))[:16]}  {str(r.get('store_name') or sid)[:24]:<24} #{sid:<5} FAILED: "
                   f"{str(r.get('message'))[:90]}")
    return "\n".join(out)


STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".claude", "log-state.json")


def fingerprint(row) -> str:
    """Same problem, whatever the numbers, addresses or ids in its message."""
    msg = str(row.get("message", ""))
    msg = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<email>", msg)
    msg = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", msg, flags=re.I)
    msg = re.sub(r"\d+(\.\d+)?", "#", msg)
    # fields that tell harmless rows from real ones with the same message: an unsigned smoke-test
    # webhook (has_svix_id False) and a real Resend delivery failing its signature (True)
    extra = [f"{f}={row[f]}" for f in FP_FIELDS if f in row]
    return "|".join([str(row.get("level", "")), str(row.get("source", "")), str(row.get("action", "")), msg[:160]]
                    + extra)


def load_state(path=None) -> dict:
    try:
        with open(path or STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state, path=None):
    path = path or STATE_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def diff(known: dict, groups: dict, now_iso: str):
    """(labels {fp: NEW|RECURRING|ACKED}, quiet count, updated known). groups: {fp: [rows]}."""
    labels, known = {}, {k: dict(v) for k, v in known.items()}
    for fp, rs in groups.items():
        k = known.get(fp)
        if not k:
            labels[fp] = "NEW"
            known[fp] = {"first_seen": str(rs[0].get("ts", now_iso)), "last_seen": str(rs[-1].get("ts", now_iso)),
                         "count": len(rs)}
        else:
            labels[fp] = "ACKED" if k.get("ack") else "RECURRING"
            k["last_seen"] = str(rs[-1].get("ts", now_iso)); k["count"] = int(k.get("count", 0)) + len(rs)
    quiet = sum(1 for fp in known if fp not in groups)
    return labels, quiet, known


def set_ack(state: dict, env: str, text: str, on: bool) -> int:
    n = 0
    for fp, k in state.get(env, {}).get("problems", {}).items():
        if text.lower() in fp.lower():
            if on:
                k["ack"] = datetime.now(timezone.utc).isoformat()
            else:
                k.pop("ack", None)
            n += 1
    return n


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--env", required=True, choices=PREFIX)
    p.add_argument("--table", default="app", choices=TABLES)
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--since", help="ISO date/time; overrides --hours")
    p.add_argument("--level"); p.add_argument("--source"); p.add_argument("--action")
    p.add_argument("--user"); p.add_argument("--grep")
    p.add_argument("--rows", type=int, default=0)
    p.add_argument("--version-at", action="store_true")
    p.add_argument("--since-last", action="store_true")
    p.add_argument("--peek", action="store_true")
    p.add_argument("--ack"); p.add_argument("--unack")
    a = p.parse_args(argv)

    if a.ack or a.unack:
        state = load_state()
        n = set_ack(state, a.env, a.ack or a.unack, bool(a.ack))
        save_state(state)
        print(f"{'acknowledged' if a.ack else 'un-acknowledged'} {n} problem(s) in {a.env}")
        return

    now_iso = datetime.now(timezone.utc).isoformat()
    since = a.since or (datetime.now(timezone.utc) - timedelta(hours=a.hours)).isoformat()
    state = load_state() if a.since_last else {}
    env_state = state.get(a.env, {})
    if a.since_last and env_state.get("last_run") and not a.since:
        since = env_state["last_run"]
    table = f"{PREFIX[a.env]}-{TABLES[a.table]}"
    tf = TIME_FIELD[a.table]
    rows = sorted((r for r in scan(table, since, tf) if _match(r, a)), key=lambda r: str(r.get(tf, "")))
    print(f"{table}: {len(rows)} rows since {since[:19]}")

    if a.table == "app":
        groups = defaultdict(list)
        for r in rows:
            groups[fingerprint(r)].append(r)
        labels, quiet = {}, 0
        if a.since_last:
            prev = env_state.get("problems", {})
            labels, quiet, known = diff(prev, groups, now_iso)
            if env_state.get("last_run"):
                print(f"  since last analysis ({env_state['last_run'][:19]}): "
                      f"{sum(v == 'NEW' for v in labels.values())} new, "
                      f"{sum(v == 'RECURRING' for v in labels.values())} recurring, "
                      f"{sum(v == 'ACKED' for v in labels.values())} acknowledged, {quiet} quiet")
            else:
                print("  first analysis: everything is NEW; later --since-last runs show only what changed")
        order = {"NEW": 0, "RECURRING": 1, "ACKED": 2}
        lvl = {"error": 0, "warn": 1, "info": 2}
        for fp, rs in sorted(groups.items(), key=lambda kv: (order.get(labels.get(kv[0]), 0),
                                                             lvl.get(str(kv[1][0].get("level")), 3), -len(kv[1]))):
            r0 = rs[0]
            lv, src, act, msg = (str(r0.get("level", "")), str(r0.get("source", "")), str(r0.get("action", "")),
                                 str(r0.get("message", ""))[:160])
            tag = f"{labels[fp]:<9} " if fp in labels else ""
            users = {str(r.get("user") or r.get("email") or "") for r in rs} - {""}
            if labels.get(fp) == "ACKED":
                print(f"{len(rs):>5}  {tag}{lv:<5} {act or '-'}: {msg[:80]}  (last {str(rs[-1].get('ts'))[:19]})")
                continue
            print(f"{len(rs):>5}  {tag}{lv:<5} {src:<9} {act or '-':<28} {msg}")
            seen = ""
            if labels.get(fp) in ("RECURRING",):
                k = env_state.get("problems", {}).get(fp, {})
                seen = f"  known since {str(k.get('first_seen'))[:10]}"
            print(f"       first {str(rs[0].get('ts'))[:19]}  last {str(rs[-1].get('ts'))[:19]}"
                  f"  accounts {len(users)}{seen}")
            if a.version_at and lv == "error":
                print(f"       live then: {release_at(str(rs[-1].get('ts')))}")
        if a.since_last and not a.peek:
            state[a.env] = {"last_run": now_iso, "problems": known}
            save_state(state)
            print(f"  saved to .claude/log-state.json (next --since-last starts at {now_iso[:19]})")
    elif a.table == "auth":
        ok = sum(1 for r in rows if r.get("success") is True)
        print(f"  sign-ins ok {ok}, failed {len(rows) - ok}")
        reasons = defaultdict(int)
        for r in rows:
            if r.get("success") is not True:
                reasons[str(r.get("reason", ""))] += 1
        for k, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
            print(f"{n:>5}  failed: {k or '(no reason)'}")
    else:
        # a fan-out row only records which stores it handed to per-store workers; its deal and email
        # totals stay 0 by design (workers log their own results to the app logs, source scraper)
        for r in rows[-10:]:
            det = r.get("store_details") or []
            disp = sum(1 for d in det if isinstance(d, dict) and d.get("status") == "dispatched")
            other = [d.get("status") for d in det if isinstance(d, dict) and d.get("status") != "dispatched"]
            fin = "finished" if r.get("finished_at") else "NOT FINISHED"
            extra = (f"  deals {r.get('total_deals')}  emails {r.get('emails_sent')}" if r.get("mode") != "fan-out" else "")
            print(f"  {str(r.get('started_at'))[:19]}  {r.get('mode')}  {fin}  stores {r.get('stores_examined')}"
                  f"  dispatched {disp}{'  other: ' + ','.join(map(str, other)) if other else ''}"
                  f"  users {r.get('total_users')}{extra}  errors {len(r.get('errors') or [])}")
        # v9.17.1: what each store's worker got (app-log rows, source scraper)
        app = f"{PREFIX[a.env]}-{TABLES['app']}"
        per = [r for r in scan(app, since, "ts") if r.get("source") == "scraper"]
        print(store_table(per))

    for r in rows[-a.rows:] if a.rows else []:
        print(json.dumps(_safe(r), ensure_ascii=False, default=str))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
