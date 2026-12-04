#!/usr/bin/env python3
"""Grader for the Base Rate forward test: candles grade the predictions.

The forward logger pre-registers predictions (SHA-256 on Solana devnet
before the outcomes exist). This module grades them later, using the
same candle-based outcome definitions as the training cohort:

  +25 h after issue   grade dead_next24h  (the check 24h after issue)
  +7 d + 1 h          grade all four outcomes (24h checks and 7-day
                      checks; a single 15-minute pull covers the pool's
                      full life at that point - 10.4 days of span)

The scheduler is pools/multi/megafilter-side state (the runs table);
the GRADER is always candles: a 429-graded "pool not found" would be
ambiguous (dead, or delisted, or rate-limited?), a candle pull is not -
dead pools keep returning their candles (verified 4 Dec 2026 with a
pool that had dropped off the screener days earlier).

Grade results land in forward.db (grades table), in a JSON file per
run+pass, and (best-effort) in the repo under docs/forward/grades/.
Pools whose candle pull fails are retried on later passes; a run pass
is only marked complete when every prediction has a grade or a
permanent failure reason.
"""

import calendar
import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, os.path.join(ROOT, "ohlcv"))
sys.path.insert(0, os.path.join(ROOT, "capture"))
sys.path.insert(0, BASE)
import features
import registry
from pull_ohlcv import KeyRing, fetch_ohlcv

HOUR = 3600
DAY = 86400
GRADE_24H_AFTER = 25 * HOUR        # issue + 25h
GRADE_7D_AFTER = 7 * DAY + HOUR    # issue + 7d + 1h
MAX_ATTEMPTS = 3

GRADES_DIR_DEFAULT = "/root/long-tail/data/forward/grades"
PUBLISH_DIR = os.path.join(ROOT, "docs", "forward", "grades")


def to_ts(iso):
    return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))


def ensure_schema(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS runs(
      run_id INTEGER PRIMARY KEY AUTOINCREMENT,
      issued_at TEXT, sha256 TEXT, signature TEXT,
      model_version TEXT, pool_count INTEGER, json_path TEXT);
    CREATE TABLE IF NOT EXISTS grades(
      run_id INTEGER NOT NULL,
      address TEXT NOT NULL,
      outcome TEXT NOT NULL,
      value INTEGER,
      observable INTEGER NOT NULL,
      graded_at TEXT NOT NULL,
      attempt INTEGER DEFAULT 1,
      PRIMARY KEY(run_id, address, outcome));
    CREATE TABLE IF NOT EXISTS grade_failures(
      run_id INTEGER NOT NULL,
      address TEXT NOT NULL,
      reason TEXT NOT NULL,
      attempts INTEGER NOT NULL,
      last_at TEXT NOT NULL,
      PRIMARY KEY(run_id, address));
    """)
    have = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
    for col in ("graded24_at", "graded7d_at"):
        if col not in have:
            con.execute(f"ALTER TABLE runs ADD COLUMN {col} TEXT")
    con.commit()


def grade_one(address, created_at, age_hours_s, outcomes, key, ring):
    """Pull candles once, compute the requested outcomes.

    Returns (outcomes_dict, error_reason)."""
    birth = to_ts(created_at)
    candles_raw, code = fetch_ohlcv(address, key, ring)
    if candles_raw is None:
        return None, f"ohlcv_error:{code}"
    candles = features.parse_candles(candles_raw)
    out = {}
    for name, spec in outcomes.items():
        kind = spec["kind"]
        if kind == "dead":
            v = features.dead_at(candles, birth, age_hours_s + spec["age_s"])
        else:
            v = features.reached_multiple(candles, birth, age_hours_s,
                                          spec["mult"],
                                          age_hours_s + spec["age_s"])
            if v is None:
                out[name] = {"value": None, "observable": 0}
                continue
        out[name] = {"value": 1 if v else 0, "observable": 1}
    return out, None


def _grade_pass(run, pass_name, outcomes, key, ring, registry_db,
                workers=4, log=print):
    """Grade one run for the given outcomes. Returns (n_graded, n_failed)."""
    con_reg = sqlite3.connect(registry_db, timeout=120,
                              check_same_thread=False)
    with open(run["json_path"]) as f:
        doc = json.load(f)
    preds = [p for p in doc.get("predictions", [])
             if p.get("address") and p.get("age_hours") is not None
             and p.get("created_at")]
    issue_ts = to_ts(run["issued_at"])
    con = sqlite3.connect(run["db"], timeout=120,
                          check_same_thread=False)
    ensure_schema(con)
    already = {(a, o) for a, o in con.execute(
        "SELECT address, outcome FROM grades WHERE run_id=?",
        (run["run_id"],))}
    failures = {a: (r, n) for a, r, n in con.execute(
        "SELECT address, reason, attempts FROM grade_failures WHERE run_id=?",
        (run["run_id"],))}
    todo = [p for p in preds
            if any((p["address"], o) not in already for o in outcomes)]
    n_graded = n_failed = 0
    grades_json = []
    lock = __import__("threading").Lock()

    def work(p):
        nonlocal n_graded, n_failed
        addr = p["address"]
        prev = failures.get(addr)
        if prev and prev[1] >= MAX_ATTEMPTS:
            return
        try:
            res, err = grade_one(addr, p["created_at"],
                                 p["age_hours"] * HOUR, outcomes, key, ring)
        except Exception as e:  # never abort the pass for one pool
            res, err = None, f"grade_error:{str(e)[:80]}"
        with lock:
            registry.log_calls(con_reg, "forward-grader", 1)
            if err:
                n_failed += 1
                attempts = (prev[1] + 1) if prev else 1
                con.execute(
                    """INSERT INTO grade_failures(run_id, address, reason,
                       attempts, last_at) VALUES(?,?,?,?,?)
                       ON CONFLICT(run_id, address) DO UPDATE SET
                       attempts=excluded.attempts, reason=excluded.reason,
                       last_at=excluded.last_at""",
                    (run["run_id"], addr, err, attempts,
                     time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
                return
            n_graded += 1
            con.execute("DELETE FROM grade_failures WHERE run_id=? AND "
                        "address=?", (run["run_id"], addr))
            graded_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for name, g in res.items():
                con.execute(
                    """INSERT OR REPLACE INTO grades(run_id, address,
                       outcome, value, observable, graded_at)
                       VALUES(?,?,?,?,?,?)""",
                    (run["run_id"], addr, name, g["value"], g["observable"],
                     graded_at))

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(work, todo))
    con.commit()
    con_reg.close()

    # summary against predictions (calibration-style, per outcome)
    summary = {}
    for name in outcomes:
        rows = con.execute(
            """SELECT g.value FROM grades g WHERE g.run_id=?
               AND g.outcome=? AND g.observable=1""", (run["run_id"], name)).fetchall()
        if rows:
            k = sum(r[0] for r in rows)
            summary[name] = {"n": len(rows), "actual_rate": round(k / len(rows), 4)}
    con.close()

    out_doc = {
        "run_id": run["run_id"],
        "run_issued_at": run["issued_at"],
        "run_sha256": run["sha256"],
        "run_signature": run["signature"],
        "pass": pass_name,
        "graded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "n_predictions": len(preds),
        "n_graded": n_graded,
        "n_failed": n_failed,
        "outcomes": sorted(outcomes),
        "summary": summary,
        "grades": grades_json,
    }
    # grades so far for this run+pass (earlier attempts included), from
    # the DB - the DB is the source of truth, the JSON is a view of it
    con = sqlite3.connect(run["db"], timeout=120)
    for p in preds:
        graded = {}
        for name in outcomes:
            row = con.execute(
                "SELECT value, observable FROM grades WHERE run_id=? "
                "AND address=? AND outcome=?",
                (run["run_id"], p["address"], name)).fetchone()
            if row:
                graded[name] = {"value": row[0], "observable": row[1]}
        if graded:
            grades_json.append({
                "address": p["address"], "launchpad": p.get("launchpad"),
                "age_hours_at_issue": p.get("age_hours"),
                "predicted": {k: p.get(k) for k in (
                    "p_dead_next24h", "odds", "estimate_source")},
                "graded": graded,
            })
    con.close()
    os.makedirs(run["grades_dir"], exist_ok=True)
    gpath = os.path.join(run["grades_dir"],
                         f"run{run['run_id']}-{pass_name}.json")
    with open(gpath, "w") as f:
        json.dump(out_doc, f, indent=1, sort_keys=True)
    log(f"graded run {run['run_id']} ({pass_name}): {n_graded} graded, "
        f"{n_failed} failed, summary={json.dumps(summary)}")
    return n_graded, n_failed, gpath, out_doc


def publish(paths, note, repo_root):
    """Best-effort commit + push of grade artifacts to main.

    Copies each grade JSON into docs/forward/grades/ inside the repo
    first - the file written under grades_dir is outside the repo."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

    def git(*a):
        return subprocess.run(["git", "-C", repo_root] + list(a), env=env,
                               capture_output=True, text=True)
    r = git("pull", "--rebase")
    if r.returncode != 0:
        print("publish: git pull --rebase failed:", r.stderr.strip()[:200])
        git("rebase", "--abort")  # never leave the repo mid-rebase
        return False
    dest_dir = os.path.join(repo_root, "docs", "forward", "grades")
    os.makedirs(dest_dir, exist_ok=True)
    staged = False
    for path in paths:
        dest = os.path.join(dest_dir, os.path.basename(path))
        if not os.path.exists(dest) or open(dest, "rb").read() != open(path, "rb").read():
            with open(path, "rb") as src, open(dest, "wb") as out:
                out.write(src.read())
            staged = True
    if not staged:
        return True  # already published, byte-identical
    git("add", os.path.join("docs", "forward", "grades"))
    r = git("commit", "-m", note)
    if r.returncode != 0:
        print("publish: git commit failed:", (r.stderr or r.stdout).strip()[:200])
        return False
    r = git("push", "origin", "main")
    if r.returncode != 0:
        print("publish: git push failed:", r.stderr.strip()[:200])
        return False
    return True


def grade_due(db_path, registry_db, key, grades_dir=None, log=print):
    """Grade every run that is due. Called by the logger every 6 hours."""
    grades_dir = grades_dir or GRADES_DIR_DEFAULT
    con = sqlite3.connect(db_path, timeout=120)
    ensure_schema(con)
    now = time.time()
    runs = []
    for row in con.execute(
            "SELECT run_id, issued_at, sha256, signature, json_path, "
            "graded24_at, graded7d_at FROM runs ORDER BY run_id"):
        runs.append({"run_id": row[0], "issued_at": row[1],
                     "sha256": row[2], "signature": row[3],
                     "json_path": row[4], "db": db_path,
                     "grades_dir": grades_dir,
                     "graded24_at": row[5], "graded7d_at": row[6]})
    con.close()
    published = []
    for run in runs:
        if not os.path.exists(run["json_path"]):
            continue
        age_s = now - to_ts(run["issued_at"])
        ring = KeyRing(400)
        if age_s >= GRADE_24H_AFTER and not run["graded24_at"]:
            outcomes = {"dead_next24h": {"kind": "dead", "age_s": DAY}}
            n_g, n_f, gpath, gdoc = _grade_pass(run, "24h", outcomes, key,
                                                ring, registry_db, log=log)
            if n_f == 0:
                con = sqlite3.connect(db_path, timeout=120)
                con.execute("UPDATE runs SET graded24_at=? WHERE run_id=?",
                            (time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                           time.gmtime()), run["run_id"]))
                con.commit()
                con.close()
            published.append((gpath, gdoc))
        if age_s >= GRADE_7D_AFTER and not run["graded7d_at"]:
            outcomes = {
                "dead_next24h": {"kind": "dead", "age_s": DAY},
                "dead_7d": {"kind": "dead", "age_s": 7 * DAY},
                "reached_2x_7d": {"kind": "mult", "mult": 2.0,
                                  "age_s": 7 * DAY},
                "reached_5x_7d": {"kind": "mult", "mult": 5.0,
                                  "age_s": 7 * DAY},
            }
            n_g, n_f, gpath, gdoc = _grade_pass(run, "7d", outcomes, key,
                                                ring, registry_db, log=log)
            if n_f == 0:
                con = sqlite3.connect(db_path, timeout=120)
                con.execute("UPDATE runs SET graded7d_at=? WHERE run_id=?",
                            (time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                           time.gmtime()), run["run_id"]))
                con.commit()
                con.close()
            published.append((gpath, gdoc))
    return published


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/root/long-tail/data/forward.db")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--grades-dir", default=GRADES_DIR_DEFAULT)
    ap.add_argument("--publish", action="store_true")
    args = ap.parse_args()
    with open(args.key_file) as f:
        key = f.read().strip()
    published = grade_due(args.db, args.registry, key, args.grades_dir)
    if args.publish and published:
        for gpath, gdoc in published:
            note = (f"Forward grades: run {gdoc['run_id']} {gdoc['pass']} - "
                    f"{gdoc['n_graded']} graded")
            publish([gpath], note, ROOT)
    print(f"GRADER-DONE passes={len(published)}")


if __name__ == "__main__":
    main()
