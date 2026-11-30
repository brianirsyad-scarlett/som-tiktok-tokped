"""Daily TikTok Shop product-traffic export (Seller Center > Analytics > Product analytics > Detail > By product > Export).

One xlsx per day, named Product_Analysis_YYYYMMDD-YYYYMMDD.xlsx, uploaded to
gs://bucket_som/sales_parquet/raw/online/data_product/scarlett/tiktok/ (was .../sales_marketplace/tiktok/product_traffic/Products/) -- the folder the in-bucket
5_product_traffic_csv_gcp.py (see bucket_scripts/) merges into Product_Traffic.csv, which BigQuery's
raw_online_marketplace_tiktok_product_traffic reads. Nothing on this Mac produced these files before
(stale since 2026-10-11, noticed by the watchdog on 2026-11-02).

How it works (found live 2026-11-10): the page cannot take a single-day range in its URL (it falls back to
"last 7 days"), so the date picker's "Day" tab is used. Export downloads the file immediately (no
"generating" queue like the affiliate reports); its first row states "Analysis date: DD/MM/YYYY~DD/MM/YYYY",
which is checked against the requested day before anything is uploaded.

    python3 product_traffic_export.py                       # yesterday + the day before (nightly default)
    python3 product_traffic_export.py --dates 2026-10-12,2026-10-13
    python3 product_traffic_export.py --start 2026-10-12 --end 2026-11-09
    add --no-upload to only download; --rebuild to also rebuild Product_Traffic.csv (off by default)
Exit code 1 if any requested day failed.
"""
import argparse
import os
import re
import shutil
import sys
import time
from datetime import date, datetime, timedelta

import openpyxl
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tokped_common import build_driver, ensure_logged_in  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(HERE, "product_traffic_exports")
RAW_DIR = os.path.join(DOWNLOAD_DIR, "_incoming")
PAGE = "https://seller-id.tokopedia.com/compass/product-analysis?shop_region=ID&platform_data_source=shop"
BUCKET = "bucket_som"
PREFIX = "sales_parquet/raw/online/data_product/scarlett/tiktok/"  # changed 2026-11-23 from sales_marketplace/tiktok/product_traffic/Products/ (per the data owner)
MIN_ROWS = 50  # a normal day has thousands of product rows; a near-empty file means the page did not load data


def log(*a):
    print(f"{datetime.now():%F %T}  [product-traffic]", *a, flush=True)


def js(d, script, *args):
    return d.execute_script(script, *args)


def dismiss_popups(d):
    for xp in ("//button[normalize-space(.)='Got it']",):
        for b in d.find_elements(By.XPATH, xp):
            try:
                js(d, "arguments[0].click()", b)
            except Exception:
                pass


def open_day_picker(d, wait):
    d.get(PAGE)
    wait.until(lambda x: x.find_elements(By.CSS_SELECTOR, ".arco-picker-range"))
    time.sleep(5)
    dismiss_popups(d)
    picker = [p for p in d.find_elements(By.CSS_SELECTOR, ".arco-picker-range") if p.is_displayed()][0]
    js(d, "arguments[0].click()", picker)
    time.sleep(1.5)
    day_tab = wait.until(lambda x: [t for t in x.find_elements(
        By.XPATH, "//div[contains(@class,'m4b-date-picker-range-mode-item')][normalize-space(.)='Day']") if t.is_displayed()])[0]
    js(d, "arguments[0].click()", day_tab)
    time.sleep(1.5)


def header_month(d):
    """(year, month) shown in the open calendar, from the 'MM/YYYY' header (exact parse, no substring matching)."""
    for h in d.find_elements(By.CSS_SELECTOR, ".arco-picker-header-value"):
        if h.is_displayed():
            m = re.fullmatch(r"\s*(\d{2})\s*/\s*(\d{4})\s*", h.text)
            if m:
                return int(m.group(2)), int(m.group(1))
    raise RuntimeError("could not read the calendar's month/year header")


def goto_month(d, year, month):
    for _ in range(36):
        cy, cm = header_month(d)
        diff = (year * 12 + month) - (cy * 12 + cm)
        if diff == 0:
            return
        icon = "right" if diff > 0 else "left"
        btn = [b for b in d.find_elements(By.CSS_SELECTOR, f".arco-picker-header-icon:has(.arco-icon-{icon})") if b.is_displayed()]
        if not btn:
            raise RuntimeError(f"no '{icon}' arrow to move the calendar from {cy}-{cm:02d} to {year}-{month:02d}")
        js(d, "arguments[0].click()", btn[0])
        time.sleep(0.6)
    raise RuntimeError(f"could not navigate the calendar to {year}-{month:02d}")


def pick_day(d, target):
    goto_month(d, target.year, target.month)
    cells = [c for c in d.find_elements(By.CSS_SELECTOR, ".arco-picker-cell-in-view")
             if c.is_displayed() and c.text.strip() == str(target.day)]
    if len(cells) != 1:
        raise RuntimeError(f"expected 1 calendar cell for day {target.day}, found {len(cells)}")
    if "arco-picker-cell-disabled" in (cells[0].get_attribute("class") or ""):
        raise RuntimeError(f"{target} is not selectable yet (no data for it)")
    js(d, "arguments[0].click()", cells[0])
    time.sleep(4)


def shown_range(d):
    return js(d, "return [...document.querySelectorAll('.arco-picker-range input')].map(i=>i.value)")


def click_export(d, wait):
    btn = wait.until(lambda x: [b for b in x.find_elements(By.XPATH, "//button[normalize-space(.)='Export']") if b.is_displayed()])[0]
    js(d, "arguments[0].click()", btn)


def wait_for_download(before, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        new = [f for f in os.listdir(RAW_DIR) if f not in before and f.endswith(".xlsx")]
        if new and not any(f.endswith(".crdownload") for f in os.listdir(RAW_DIR)):
            path = os.path.join(RAW_DIR, new[0])
            s1 = os.path.getsize(path)
            time.sleep(2)
            if os.path.getsize(path) == s1 and s1 > 0:
                return path
        time.sleep(1)
    raise TimeoutError("export file did not appear")


def check_file(path, target):
    """Row 1 must say 'Analysis date: DD/MM/YYYY~DD/MM/YYYY' with exactly the target day on both sides; rows must be real."""
    wb = openpyxl.load_workbook(path)  # not read_only: these files declare a wrong sheet size, so read-only sees one column
    ws = wb.active
    first = ws.cell(1, 1).value or ""
    m = re.search(r"(\d{2}/\d{2}/\d{4})\s*~\s*(\d{2}/\d{2}/\d{4})", str(first))
    want = target.strftime("%d/%m/%Y")
    if not m or m.group(1) != want or m.group(2) != want:
        raise RuntimeError(f"file says {first!r}, expected {want}~{want}")
    n = sum(1 for r in range(5, ws.max_row + 1) if ws.cell(r, 2).value)  # rows with a Product ID
    wb.close()
    if n < MIN_ROWS:
        raise RuntimeError(f"only {n} product rows -- looks empty")
    return n


def export_day(d, wait, target):
    open_day_picker(d, wait)
    pick_day(d, target)
    log(f"{target}: picker shows {shown_range(d)}")
    for stale in os.listdir(RAW_DIR):  # leftovers of a failed attempt must not be mistaken for the new download
        os.remove(os.path.join(RAW_DIR, stale))
    before = set(os.listdir(RAW_DIR))
    click_export(d, wait)
    path = wait_for_download(before)
    try:
        rows = check_file(path, target)
    except Exception:
        os.remove(path)
        raise
    final = os.path.join(DOWNLOAD_DIR, f"Product_Analysis_{target:%Y%m%d}-{target:%Y%m%d}.xlsx")
    shutil.move(path, final)
    log(f"{target}: OK, {rows:,} product rows -> {os.path.basename(final)}")
    return final


def upload(files):
    os.environ.setdefault("GOOGLE_APPLICATION_CREDENTIALS", os.path.expanduser("~/.config/gcloud/keys/odoo-service-account.json"))
    from google.cloud import storage
    bucket = storage.Client().bucket(BUCKET)
    done, failed = [], []
    for f in files:
        name = os.path.basename(f)
        for attempt in range(1, 4):
            try:
                bucket.blob(PREFIX + name).upload_from_filename(f, timeout=300)
                done.append(name)
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 3:
                    failed.append((name, str(e)))
                time.sleep(5)
    return done, failed


def rebuild_csv():
    """Product_Traffic.csv is a merge of every daily xlsx; nothing else was found that triggers it, so do it here (idempotent)."""
    import subprocess
    script = os.path.join(HERE, "bucket_scripts", "product_traffic", "5_product_traffic_csv_gcp.py")
    env = dict(os.environ, PRODUCT_TRAFFIC_SOURCE_PREFIX=PREFIX)
    r = subprocess.run([sys.executable, script], capture_output=True, text=True, timeout=1800, env=env)
    tail = "\n".join(r.stdout.strip().splitlines()[-6:])
    log(f"Product_Traffic.csv rebuild exit={r.returncode}\n{tail}")
    return r.returncode == 0


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--rebuild", action="store_true", help="also rebuild Product_Traffic.csv (off by default since 2026-11-30: the data owner moved the folder and builds data_product_scarlett.csv herself)")
    ap.add_argument("--no-rebuild", action="store_true", help="(kept for old callers; rebuild is already off)")
    return ap.parse_args()


def main():
    args = parse_args()
    if args.dates:
        dates = sorted(date.fromisoformat(x.strip()) for x in args.dates.split(",") if x.strip())
    elif args.start:
        s, e = date.fromisoformat(args.start), date.fromisoformat(args.end or (date.today() - timedelta(days=1)).isoformat())
        dates = [s + timedelta(days=i) for i in range((e - s).days + 1)]
    else:
        today = date.today()
        dates = [today - timedelta(days=2), today - timedelta(days=1)]
    os.makedirs(RAW_DIR, exist_ok=True)
    log(f"exporting {len(dates)} day(s): {dates[0]} .. {dates[-1]}")

    d = build_driver(download_dir=RAW_DIR)
    wait = WebDriverWait(d, 25)
    files, failed = [], []
    try:
        ensure_logged_in(d, wait, interactive=False)
        for target in dates:
            for attempt in range(1, 4):
                try:
                    files.append(export_day(d, wait, target))
                    break
                except Exception as e:  # noqa: BLE001
                    log(f"{target}: attempt {attempt}/3 failed: {type(e).__name__}: {str(e)[:200]}")
                    if attempt == 3:
                        failed.append(target)
                    time.sleep(3)
    finally:
        d.quit()

    if files and not args.no_upload:
        done, bad = upload(files)
        log(f"uploaded {len(done)}/{len(files)} file(s) to gs://{BUCKET}/{PREFIX}")
        for name, err in bad:
            log(f"UPLOAD FAILED {name}: {err}")
            failed.append(name)
        if done and args.rebuild and not args.no_rebuild:
            if not rebuild_csv():
                failed.append("Product_Traffic.csv rebuild")
    if failed:
        log("FAILED: " + ", ".join(str(x) for x in failed))
        sys.exit(1)
    log("done")


if __name__ == "__main__":
    main()
