"""Catch-up copy of the TikTok order exports into OneDrive "TikTok Seller Data" (added 2026-12-03).

The nightly export copies its CSVs there itself, but at night OneDrive often refuses writes
(EDEADLK on cloud-only placeholders); since ~2026-10-20 most nights copied only 1 of 46 files.
This copies every day-file from the newest export runs (newest run wins per day) whose OneDrive
copy is missing, a different size, or older. GCS / TikTok.parquet never depend on this folder.

    python3 onedrive_sync_tiktok.py            # copy what is out of date
    python3 onedrive_sync_tiktok.py --check    # only list it
Exit 1 if anything is still out of date afterwards.
"""
import argparse
import glob
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from tokped_export import ONEDRIVE_EXPORT_DIR, _copy_to_onedrive_with_retry  # noqa: E402

EXPORTS_DIR = os.path.join(HERE, "exports")
RUNS_TO_SCAN = 3


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    newest = {}  # YYYY-MM-DD.csv -> path in the newest run that has it
    for run in sorted(glob.glob(os.path.join(EXPORTS_DIR, "2*_*")))[-RUNS_TO_SCAN:]:
        for f in os.listdir(run):
            p = os.path.join(run, f)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.csv", f) and os.path.getsize(p) > 0:
                newest[f] = p

    todo = []
    for name, src in sorted(newest.items()):
        dest = os.path.join(ONEDRIVE_EXPORT_DIR, name)
        try:
            st = os.stat(dest)  # works on cloud-only placeholders without downloading them
            if st.st_size == os.path.getsize(src) and st.st_mtime >= os.path.getmtime(src) - 2:
                continue
        except FileNotFoundError:
            pass
        todo.append((name, src, dest))

    print(f"{len(newest)} day-file(s) in the newest export runs, {len(todo)} out of date in OneDrive")
    if args.check or not todo:
        for name, _, _ in todo:
            print("  out of date:", name)
        sys.exit(1 if (args.check and todo) else 0)

    copied, failed_in_a_row, left = 0, 0, []
    for name, src, dest in todo:
        if failed_in_a_row >= 3:
            left.append(name)
            continue
        if _copy_to_onedrive_with_retry(src, dest):
            copied += 1
            failed_in_a_row = 0
        else:
            failed_in_a_row += 1
            left.append(name)
    print(f"copied {copied}/{len(todo)}" + (f"; still out of date: {', '.join(left)}" if left else ""))
    sys.exit(1 if left else 0)


if __name__ == "__main__":
    main()
