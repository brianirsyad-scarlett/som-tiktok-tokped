"""Build TikTok.parquet WITHOUT OneDrive and publish it to GCS (with guards).

Used by tiktok_pipeline_check.sh when tiktok_onedrive_health.py reports OneDrive
unhealthy (added 2026-10-08), or run by hand. Source per date, in priority order:
  1. fresh local export (~/tokopedia-automation/exports/<run>/YYYY-MM-DD.csv, last 3 days of runs)
  2. gs://bucket_som/sales_parquet/raw/online/tiktok/orders/All_order_YYYY_MM_DD.csv
  3. gs://bucket_som/sales_parquet/raw/online/tiktok/orders/YYYY-MM-DD.csv (raw archive)
Each file goes through tiktok_parquet_lib.process_one_csv (copy of the OneDrive
parquet_converter_tiktok.py -- keep in sync). Streams one file at a time, so peak RAM ~2.5GB.

Guards (any failure => nothing is published, exit 1):
  - any source file empty/unreadable/unparseable, or no fresh export in the last 2 days
  - new row count < 99.5% of the last published build, or latest Created Time went backwards
  - already published today (WIB) unless --force
Usage: tiktok_build_from_gcs.py [--check] [--force]   (--check = plan only, builds nothing)
"""
import argparse
import atexit
import datetime
import gc
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import time

os.environ.setdefault("GOOGLE_APPLICATION_CREDENTIALS",
                      os.path.expanduser("~/.config/gcloud/keys/odoo-service-account.json"))
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

BUCKET = "bucket_som"
ORDERS_PREFIX = "sales_parquet/raw/online/tiktok/orders/"
PARQUET_BLOB = "sales_parquet/raw/online/tiktok/TikTok.parquet"
EXPORTS_DIR = os.path.join(HERE, "exports")
BUILD_DIR = os.path.join(HERE, "build")
STATE = os.path.join(HERE, ".tiktok_publish_state.json")
LOCK = "/tmp/tiktok_build_from_gcs.lock"
BATCH = 20
KEEP_EXPORT_RUNS = 7
MIN_ROW_RATIO = 0.995


def log(*a):
    print(f"{datetime.datetime.now():%F %T}  [tiktok-gcs-build]", *a, flush=True)


def die(msg, code=1):
    log("ABORT:", msg)
    sys.exit(code)


def fresh_export_dirs():
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=3)).strftime("%Y-%m-%d")
    out = []
    for d in sorted(glob.glob(os.path.join(EXPORTS_DIR, "2*_*"))):
        base = os.path.basename(d)
        # any run with files counts (2026-11-02: one night's export came in two partial runs); gaps are caught below
        if base[:10] >= cutoff and any(f.endswith(".csv") for f in os.listdir(d)):
            out.append(d)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    today0 = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if state.get("published_epoch", 0) >= today0 and not args.force and not args.check:
        log("already published today at", state.get("published_at"), "-- nothing to do")
        return

    try:
        os.mkdir(LOCK)
    except FileExistsError:
        log("another build is running -- skipping")
        return
    atexit.register(lambda: os.path.isdir(LOCK) and os.rmdir(LOCK))

    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq
    from google.cloud import storage
    import tiktok_parquet_lib as pc

    client = storage.Client()
    bucket = client.bucket(BUCKET)

    exports = fresh_export_dirs()
    if not exports:
        die("no export run with CSVs in the last 3 days under " + EXPORTS_DIR)
    log("using export runs:", [os.path.basename(e) for e in exports])

    sources = {}  # key YYYY_MM_DD -> (kind, ref)
    for b in client.list_blobs(bucket, prefix=ORDERS_PREFIX):
        name = b.name[len(ORDERS_PREFIX):]
        m = re.match(r"^All_order_(\d{4}_\d{2}_\d{2})\.csv$", name)
        if m:
            sources[m.group(1)] = ("gcs", b)
    for b in client.list_blobs(bucket, prefix=ORDERS_PREFIX):
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})\.csv$", b.name[len(ORDERS_PREFIX):])
        if m:
            sources.setdefault(f"{m.group(1)}_{m.group(2)}_{m.group(3)}", ("gcs", b))
    nfresh = 0
    latest_export_day = ""
    for d in exports:
        for f in sorted(os.listdir(d)):
            m = re.match(r"^(\d{4})-(\d{2})-(\d{2})\.csv$", f)
            if m:
                p = os.path.join(d, f)
                if os.path.getsize(p) == 0:
                    die(f"empty export file {p}")
                sources[f"{m.group(1)}_{m.group(2)}_{m.group(3)}"] = ("local", p)
                nfresh += 1
                latest_export_day = max(latest_export_day, f[:10])
    keys = sorted(sources)
    log(f"{len(keys)} dates {keys[0]} -> {keys[-1]} ({nfresh} from fresh exports)")
    if latest_export_day < (datetime.date.today() - datetime.timedelta(days=2)).isoformat():
        die(f"freshest export day is {latest_export_day} -- exports are stale")
    d0 =datetime.date(*map(int, keys[0].split("_")))
    d1 = datetime.date(*map(int, keys[-1].split("_")))
    missing = [(d0 + datetime.timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)
               if (d0 + datetime.timedelta(days=i)).strftime("%Y_%m_%d") not in sources]
    if missing:
        die(f"{len(missing)} date(s) have no source file: {missing[:5]}")
    if args.check:
        log("check only -- plan OK, not building")
        return

    os.makedirs(BUILD_DIR, exist_ok=True)
    out = os.path.join(BUILD_DIR, "TikTok.parquet")
    tmp_out = out + ".tmp"
    tmpdir = tempfile.mkdtemp(prefix="dl_", dir=BUILD_DIR)
    atexit.register(lambda: shutil.rmtree(tmpdir, ignore_errors=True))
    final_cols = pc.EXPECTED_COLUMNS + ["File Date"]
    writer = None
    total = 0
    batch = []
    errors = []

    def flush():
        nonlocal writer, total, batch
        if not batch:
            return
        combined = pd.concat(batch, ignore_index=True)[final_cols]
        # 2026-11-12: a batch of only the newest days had RTS/Shipped/Delivered Time completely empty, which pandas
        # types as datetime64[s] while the file was started as [us] -> "Table schema does not match" and no publish.
        for col in combined.columns:
            if str(combined[col].dtype).startswith("datetime64") and str(combined[col].dtype) != "datetime64[us]":
                combined[col] = combined[col].astype("datetime64[us]")
        table = pa.Table.from_pandas(combined, preserve_index=False)
        if writer is not None and table.schema != writer.schema:
            table = table.cast(writer.schema)
        if writer is None:
            writer = pq.ParquetWriter(tmp_out, table.schema, compression="zstd")
        writer.write_table(table)
        total += len(combined)
        batch = []
        del combined, table
        gc.collect()

    try:
        for i, key in enumerate(keys, 1):
            kind, ref = sources[key]
            path = os.path.join(tmpdir, f"All_order_{key}.csv")
            try:
                if kind == "gcs":
                    for attempt in range(3):
                        try:
                            ref.download_to_filename(path, timeout=600)
                            break
                        except Exception:
                            if attempt == 2:
                                raise
                            time.sleep(5)
                else:
                    os.symlink(ref, path)
                if os.path.getsize(path) == 0:
                    raise IOError("source is empty")
                df = pc.process_one_csv(path)
                if df.empty:
                    raise IOError("no rows parsed")
                batch.append(df)
            except Exception as e:
                errors.append((key, str(e)))
                log("ERROR", key, e)
            finally:
                if os.path.lexists(path):
                    os.remove(path)
            if len(batch) >= BATCH:
                flush()
            if i % 100 == 0:
                log(f"{i}/{len(keys)} processed, rows {total + sum(len(b) for b in batch):,}")
        flush()
    finally:
        if writer is not None:
            writer.close()

    if errors:
        os.path.exists(tmp_out) and os.remove(tmp_out)
        die(f"{len(errors)} source file(s) failed, nothing published: {errors[:5]}")

    created = pq.read_table(tmp_out, columns=["Created Time"]).to_pandas()["Created Time"]
    new_rows, new_max, new_min = total, str(created.max()), str(created.min())
    log(f"built {new_rows:,} rows, Created Time {new_min} -> {new_max}")
    if state.get("rows") and new_rows < state["rows"] * MIN_ROW_RATIO:
        die(f"row count {new_rows:,} is below {MIN_ROW_RATIO:.1%} of last published {state['rows']:,}")
    if state.get("max_created") and new_max < state["max_created"]:
        die(f"latest Created Time {new_max} is older than last published {state['max_created']}")
    if not new_min.startswith("2025-01-01"):
        die(f"earliest Created Time is {new_min}, expected 2025-01-01")
    os.replace(tmp_out, out)

    size = os.path.getsize(out)
    for attempt in range(1, 4):
        try:
            blob = bucket.blob(PARQUET_BLOB)
            blob.upload_from_filename(out, timeout=600)
            blob.reload()
            if blob.size != size:
                raise IOError(f"uploaded size {blob.size} != local {size}")
            break
        except Exception as e:
            log("upload retry", attempt, e)
            if attempt == 3:
                die("could not upload parquet")
            time.sleep(5)
    log(f"published gs://{BUCKET}/{PARQUET_BLOB} ({size/1024**3:.2f} GB)")
    json.dump({"rows": new_rows, "max_created": new_max, "published_at": f"{datetime.datetime.now():%F %T}",
               "published_epoch": time.time(), "built_from": os.path.basename(exports[-1])},
              open(STATE, "w"))

    # raw audit trail: the fresh per-day exports (best effort; the parquet is already published).
    # 2026-12-22: this used to upload only the newest run folder's files. After an 11-day stall the newest folder was a
    # one-day manual run, so orders/ stayed at 12 Dec while the parquet was current. Now every date takes its file from the
    # newest run that has it (that is exactly what `sources` already holds for local files).
    up = bad = 0
    for key, (kind, ref) in sorted(sources.items()):
        if kind != "local" or os.path.getsize(ref) == 0:
            continue
        f = os.path.basename(ref)
        try:
            bucket.blob(ORDERS_PREFIX + f).upload_from_filename(ref, timeout=600)
            up += 1
        except Exception as e:
            bad += 1
            log("raw upload failed", f, e)
    log(f"raw CSVs uploaded {up}, failed {bad}")

    # keep the newest runs only: ~1GB per run, the disk is small
    runs = sorted(glob.glob(os.path.join(EXPORTS_DIR, "2*_*")))
    for d in runs[:-KEEP_EXPORT_RUNS]:
        shutil.rmtree(d, ignore_errors=True)
        log("pruned old export run", os.path.basename(d))
    log("DONE")


if __name__ == "__main__":
    main()
