#!/usr/bin/env python3
"""
Checkpoint the AML evaluation database so a box failure never costs progress.

The platform drives OUR add/search endpoint for the whole run (~0.5-2 days), so the
memories in axiom_mem.db ARE the run's progress. If the box dies mid-run, a restart must
come back with the same memories or the evaluation restarts from zero.

This takes a CONSISTENT snapshot of the live database (sqlite3's backup API copies pages
safely while the service is still writing - it is not a file copy, which would tear under
WAL), verifies it, rotates old copies, and can push the newest ones offsite.

Usage:
  checkpoint.py                 take one snapshot, rotate, push offsite
  checkpoint.py --verify FILE   integrity-check one snapshot and report row counts
"""
import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone

AML = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.environ.get("AXIOM_DB_PATH", os.path.join(AML, "data", "axiom_mem.db"))
CKPT = os.environ.get("AXIOM_CKPT_DIR", os.path.join(AML, "checkpoints"))
LOG = os.path.join(CKPT, "checkpoint.log")

KEEP_RECENT = 12          # last ~1h at 5-min cadence
KEEP_HOURLY = 24          # ~1 day of hourly
SSH_KEY = os.environ.get("AXIOM_SSH_KEY", os.path.expanduser("~/.ssh/vast_ed25519"))
SSH_HOST = os.environ.get("AXIOM_SSH_HOST", "root@ssh1.vast.ai")
SSH_PORT = os.environ.get("AXIOM_SSH_PORT", "24096")
VAST_SSH = ["ssh", "-i", SSH_KEY, "-p", SSH_PORT,
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15",
            SSH_HOST]


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}"
    os.makedirs(CKPT, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")
    print(line)


def snapshot():
    if not os.path.exists(DB):
        log(f"ERROR: no database at {DB}")
        return None
    os.makedirs(CKPT, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(CKPT, f"axiom_mem_{ts}.db")
    tmp = dest + ".part"
    try:
        src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        out = sqlite3.connect(tmp)
        with out:
            src.backup(out)               # consistent page-level copy under live writes
        out.close()
        src.close()
        # Verify before trusting it: integrity + row counts must be sane.
        check = sqlite3.connect(tmp)
        ok = check.execute("PRAGMA integrity_check").fetchone()[0]
        mem = check.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        req = check.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        check.close()
        if ok != "ok":
            log(f"ERROR: snapshot integrity check failed ({ok}) - discarding {tmp}")
            os.remove(tmp)
            return None
        os.replace(tmp, dest)
        size = os.path.getsize(dest) // 1048576
        log(f"snapshot {os.path.basename(dest)} memories={mem} requests={req} {size}MB")
        return dest
    except Exception as e:
        log(f"ERROR taking snapshot: {e}")
        if os.path.exists(tmp):
            os.remove(tmp)
        return None


def rotate():
    files = sorted(f for f in os.listdir(CKPT) if f.startswith("axiom_mem_") and f.endswith(".db"))
    if len(files) <= KEEP_RECENT + KEEP_HOURLY:
        return
    # keep the newest KEEP_RECENT, then one per hour from the rest, hour-bucketed.
    keep = set(files[-KEEP_RECENT:])
    seen_hours = set()
    for f in reversed(files[:-KEEP_RECENT]):
        hb = f[len("axiom_mem_"):len("axiom_mem_") + 11]  # YYYYMMDD-HH
        if hb in seen_hours:
            continue
        seen_hours.add(hb)
        keep.add(f)
        if len(seen_hours) >= KEEP_HOURLY:
            break
    for f in files:
        if f not in keep:
            os.remove(os.path.join(CKPT, f))
    log(f"rotated: kept {len(keep)} of {len(files)} snapshots")


def push_offsite(newest):
    """Copy the newest snapshot to the Vast box, so a laptop death still leaves a copy.

    Newest only: each snapshot is a full ~345 MB copy, so shipping several every cycle
    would saturate the link for no gain — the local rotation already keeps history, and
    offsite only needs a current copy plus a little slack.

    Retried: the Vast host intermittently times out at the SSH banner ("banner exchange"),
    which is transient — a single attempt made the offsite copy silently fall behind while
    the local snapshots kept advancing. Three tries with backoff, then give up for this
    cycle and say so; the next cycle (5 min) tries again.
    """
    if not newest:
        return
    remote_dir = "/root/aml-checkpoints"
    for attempt in range(1, 4):
        try:
            subprocess.run(VAST_SSH + [f"mkdir -p {remote_dir}"], timeout=40,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            r = subprocess.run(["rsync", "-e", " ".join(VAST_SSH[:-1]) + " -o ConnectTimeout=20",
                                "-a", "--no-compress", newest, f"{VAST_SSH[-1]}:{remote_dir}/"],
                               timeout=300, capture_output=True)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.decode()[:140])
            # keep the remote side from growing forever
            subprocess.run(VAST_SSH + [
                f"ls -t {remote_dir}/axiom_mem_*.db 2>/dev/null | tail -n +7 | xargs -r rm -f"],
                timeout=40, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log(f"offsite: pushed {os.path.basename(newest)} to vast:{remote_dir}")
            return
        except Exception as e:
            if attempt == 3:
                log(f"offsite push failed after 3 tries ({str(e)[:100]}) — local snapshots are intact")
                return
            time.sleep(15 * attempt)


def verify(path):
    c = sqlite3.connect(path)
    print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0])
    print("memories :", c.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
    print("requests :", c.execute("SELECT COUNT(*) FROM requests").fetchone()[0])
    c.close()


def restore(path):
    """Put a snapshot back as the live database. Stops the service, preserves what was there,
    and restarts. Use the NEWEST snapshot: the platform's progress is ahead of an older one,
    so restoring an old copy loses memories it will search for."""
    if not os.path.exists(path):
        log(f"ERROR: no such snapshot {path}")
        return 1
    # prove it is a usable database before touching the live one
    c = sqlite3.connect(path)
    if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        log("ERROR: snapshot fails integrity check - refusing to restore")
        c.close()
        return 1
    mem = c.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    c.close()
    log(f"restoring {os.path.basename(path)} ({mem} memories) over {DB}")
    subprocess.run(["systemctl", "--user", "stop", "axiom-mem"], check=False)
    time.sleep(2)
    if os.path.exists(DB):
        keep = DB + f".pre-restore-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
        shutil.move(DB, keep)
        log(f"preserved previous database as {os.path.basename(keep)}")
    for side in (DB + "-wal", DB + "-shm"):
        if os.path.exists(side):
            os.remove(side)
    shutil.copy2(path, DB)
    subprocess.run(["systemctl", "--user", "start", "axiom-mem"], check=False)
    time.sleep(5)
    log("restore complete; verify with: curl -s https://axiom.helpotron.dpdns.org/health")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify")
    ap.add_argument("--restore", metavar="FILE")
    ap.add_argument("--no-offsite", action="store_true")
    a = ap.parse_args()
    if a.verify:
        verify(a.verify)
        return
    if a.restore:
        sys.exit(restore(a.restore))
    newest = snapshot()
    if newest:
        rotate()
        if not a.no_offsite:
            push_offsite(newest)


if __name__ == "__main__":
    main()
