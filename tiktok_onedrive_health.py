"""Pre-flight check: can the OneDrive-based TikTok converters be trusted to run?

Exit 0 = healthy, exit 1 = unhealthy (reason printed). Cheap: stat() only, plus
a few bounded reads. Introduced 2026-10-08 after OneDrive started serving
zero-byte / unreadable files (EDEADLK "Resource deadlock avoided"), which made
the converters silently do nothing and the nightly run upload a stale parquet.
"""
import datetime
import os
import random
import subprocess
import sys

ECOM = ("/Users/salesops/Library/CloudStorage/OneDrive-PT.OptoLumbungSejahtera/"
        "SOM/Anchanto Report/E-Commerce Data")
FOLDERS = ["TikTok", "TikTok Seller Data"]
PROBE_FILES = 3
PROBE_TIMEOUT_S = 45


def log(msg):
    print(f"{datetime.datetime.now():%F %T}  [onedrive-health] {msg}", flush=True)


def main():
    problems = []
    cloud_only = []
    for sub in FOLDERS:
        p = os.path.join(ECOM, sub)
        try:
            names = [n for n in os.listdir(p) if n.lower().endswith(".csv")]
        except OSError as e:
            problems.append(f"cannot list '{sub}': {e}")
            continue
        zero = [n for n in names if os.stat(os.path.join(p, n)).st_size == 0]
        cloud = [n for n in names
                 if os.stat(os.path.join(p, n)).st_size > 0 and os.stat(os.path.join(p, n)).st_blocks == 0]
        log(f"'{sub}': {len(names)} csv, {len(zero)} zero-byte, {len(cloud)} cloud-only")
        if zero:
            problems.append(f"'{sub}' has {len(zero)} zero-byte CSV(s), e.g. {zero[:3]}")
        cloud_only += [os.path.join(p, n) for n in cloud]

    # Bounded read probe: cloud-only files must actually download in reasonable time.
    if cloud_only and not problems:
        random.seed(0)
        sample = sorted(cloud_only, key=lambda f: os.stat(f).st_size)[:PROBE_FILES]
        for f in sample:
            try:
                r = subprocess.run(["cat", f], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   timeout=PROBE_TIMEOUT_S)
                if r.returncode != 0:
                    problems.append(f"read of {os.path.basename(f)} failed: {r.stderr.decode()[:80].strip()}")
                    break
            except subprocess.TimeoutExpired:
                problems.append(f"read of {os.path.basename(f)} hung > {PROBE_TIMEOUT_S}s")
                break

    if problems:
        log("UNHEALTHY: " + " | ".join(problems))
        sys.exit(1)
    log("healthy")


if __name__ == "__main__":
    main()
