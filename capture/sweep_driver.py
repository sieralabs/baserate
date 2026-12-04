#!/usr/bin/env python3
"""Driver for the one-off 7-day birth registry sweep, run in an E2B sandbox.

Creates an E2B sandbox, uploads the sweep script, runs it over every 5-minute
creation window of the last 7 days (oldest first), and pulls completed window
batches into the local SQLite registry while the sweep is still running.

Run on the droplet:  python3 sweep_driver.py --key-file /root/long-tail/coingecko-api-key \
                               --registry /root/long-tail/data/registry.db
The CoinGecko key is passed to the sandbox via environment variable only.
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import registry

from e2b import Sandbox

WINDOW_SEC = 300
SWEEP_REMOTE = "/data/sweep_e2b.py"
BATCH_DIR = "/data/batches"
PROGRESS = "/data/progress.json"


def log(msg: str):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ") + " " + msg, flush=True)


def sh(sbx: Sandbox, cmd: str, timeout: int = 120) -> tuple[int, str]:
    res = sbx.commands.run(cmd, timeout=timeout)
    return res.exit_code, (res.stdout or "") + (res.stderr or "")


def read_progress(sbx: Sandbox) -> dict | None:
    code, out = sh(sbx, f"cat {PROGRESS} 2>/dev/null", timeout=60)
    if code == 0 and out.strip():
        try:
            return json.loads(out.strip().splitlines()[-1])
        except json.JSONDecodeError:
            return None
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--hours", type=int, default=168, help="sweep lookback hours")
    ap.add_argument("--rate-per-min", type=int, default=450)
    ap.add_argument("--poll-sec", type=int, default=30)
    ap.add_argument("--sweep-script", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "sweep_e2b.py"))
    args = ap.parse_args()

    with open(args.key_file) as f:
        key = f.read().strip()

    # End of the sweep range: the 5-minute window that just closed. The
    # capture daemon takes over from this point on.
    now = int(time.time())
    end_ts = (now // WINDOW_SEC) * WINDOW_SEC
    start_ts = end_ts - args.hours * 3600
    # Align start to the 5-minute grid.
    start_ts = (start_ts // WINDOW_SEC) * WINDOW_SEC
    total_windows = (end_ts - start_ts) // WINDOW_SEC

    con = registry.connect(args.registry)
    log(f"sweeping {total_windows} windows "
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(start_ts))} .. "
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(end_ts))}")

    sbx = Sandbox.create(
        timeout=14400,
        envs={"CG_API_KEY": key},
        metadata={"purpose": "baserate-birth-registry-sweep"},
    )
    log(f"sandbox {sbx.sandbox_id} created")
    with open(args.sweep_script) as f:
        sbx.files.write(SWEEP_REMOTE, f.read())
    sh(sbx, f"mkdir -p {BATCH_DIR}")

    cmd = (f"cd /data && python3 {SWEEP_REMOTE} --start-ts {start_ts} "
           f"--end-ts {end_ts} --rate-per-min {args.rate_per_min} "
           f"> /data/sweep.log 2>&1")
    # background=True: the envd command runner otherwise waits for the whole
    # process tree, which blocks until the hour-long sweep finishes.
    handle = sbx.commands.run(cmd, background=True)
    log(f"sweep started in background (sandbox {sbx.sandbox_id})")

    imported = set()
    status = "running"
    last_report = 0
    while status in ("running", "starting"):
        time.sleep(args.poll_sec)
        prog = read_progress(sbx)
        if prog:
            status = prog.get("status", "running")
        else:
            # Check the process is alive.
            code, out = sh(sbx, "pgrep -f 'python3 /data/sweep_e2b.py' >/dev/null && echo running || echo dead")
            if "dead" in out and status != "done":
                status = "dead"
        code, listing = sh(sbx, f"ls {BATCH_DIR} | grep -v tmp | sort")
        names = [n for n in listing.split() if n.endswith(".ndjson")]
        new = [n for n in names if n not in imported]
        for n in new:
            data = bytes(sbx.files.read(f"{BATCH_DIR}/{n}", format="bytes"))
            local = os.path.join("/tmp", "baserate-batches")
            os.makedirs(local, exist_ok=True)
            with open(os.path.join(local, n), "wb") as f:
                f.write(data)
            recs, new_pools = registry.import_batch_file(
                con, os.path.join(local, n), "sweep")
            imported.add(n)
        if int(time.time() - last_report) >= 300:
            c = registry.counts(con)
            log(f"status={status} windows={len(imported)}/{total_windows} "
                f"registry_pools={c['pools']} prog={json.dumps(prog or {})}")
            last_report = time.time()

    # Final drain: grab anything still missing.
    for _ in range(6):
        code, listing = sh(sbx, f"ls {BATCH_DIR} | grep -v tmp | sort")
        names = [n for n in listing.split() if n.endswith(".ndjson")]
        new = [n for n in names if n not in imported]
        if not new:
            break
        for n in new:
            data = bytes(sbx.files.read(f"{BATCH_DIR}/{n}", format="bytes"))
            with open(f"/tmp/baserate-batches/{n}", "wb") as f:
                f.write(data)
            registry.import_batch_file(con, f"/tmp/baserate-batches/{n}", "sweep")
            imported.add(n)
        time.sleep(10)

    code, tail = sh(sbx, "tail -3 /data/sweep.log")
    log("sweep log tail: " + tail.strip()[:500])

    # Count API calls actually spent (pages fetched) for budget accounting.
    prog = read_progress(sbx)
    if prog:
        registry.log_calls(con, "sweep", int(prog.get("calls", 0)))

    missing = total_windows - len(imported)
    c = registry.counts(con)
    log(f"SWEEP {status}: windows={len(imported)}/{total_windows} missing={missing} "
        f"registry_pools={c['pools']}")
    for day, n in c["by_day"]:
        log(f"  born {day}: {n}")
    sbx.kill()
    log("sandbox killed")

    if missing:
        # Record which windows produced no batch so a later pass can retry them.
        expected = {start_ts + i * WINDOW_SEC for i in range(total_windows)}
        have = {int(n[1:].split(".")[0]) for n in imported}
        missing_ts = sorted(expected - have)
        with open("/root/long-tail/data/missing-windows.json", "w") as f:
            json.dump(missing_ts, f)
        log(f"missing window starts written to data/missing-windows.json "
            f"({len(missing_ts)})")
        sys.exit(1)


if __name__ == "__main__":
    main()
