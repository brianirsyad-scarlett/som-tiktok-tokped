"""Daily watchdog: is each pipeline's data in GCS actually fresh?

Independent of the jobs themselves, so it also catches a job that never started (a missing browser,
a launchd job that stopped, an expired login -- all of which went unnoticed for two weeks in
October 2026). Runs from launchd at 07:30 WIB, after the nightly jobs and safety nets.

On any problem: macOS notification + ~/Desktop/PIPELINE_ALERT.txt (removed again when all is well)
+ ~/Library/Logs/pipeline-watchdog.log. Exit code 1 if anything is wrong.
"""
import datetime
import glob
import os
import re
import shutil
import subprocess
import sys

os.environ.setdefault("GOOGLE_APPLICATION_CREDENTIALS",
                      os.path.expanduser("~/.config/gcloud/keys/odoo-service-account.json"))
from google.cloud import storage

BUCKET = "bucket_som"
ONLINE = "sales_parquet/raw/online/"
NOW = datetime.datetime.now(datetime.timezone.utc)
LOG = os.path.expanduser("~/Library/Logs/pipeline-watchdog.log")
ALERT_FILE = os.path.expanduser("~/Desktop/PIPELINE_ALERT.txt")

TOKPED_LOGIN = "python3 ~/tokopedia-automation/tokped_login.py"
SHOPEE_LOGIN = "python3 ~/shopee_export_orders.py --start-date <first missing day> --end-date <today>"


def age_h(ts):
    return (NOW - ts).total_seconds() / 3600


def newest(client, prefix, pattern=None):
    best = None
    for b in client.list_blobs(BUCKET, prefix=prefix):
        if pattern and not re.search(pattern, b.name):
            continue
        if best is None or b.updated > best.updated:
            best = b
    return best


def last_tokped_status():
    try:
        lines = open(os.path.expanduser("~/Library/Logs/tokped-daily.log"), errors="replace").read().splitlines()
    except OSError:
        return None, ""
    done = [l for l in lines if "=====" in l and "done" in l]
    tail = "\n".join(lines[-400:])
    return (done[-1] if done else None), tail


def main():
    client = storage.Client()
    problems = []

    b = client.bucket(BUCKET).get_blob(ONLINE + "tiktok/TikTok.parquet")
    status, tail = last_tokped_status()
    login_expired = "Login didn't reach the homepage" in tail
    if b is None or age_h(b.updated) > 30:
        when = "never" if b is None else f"{age_h(b.updated) / 24:.1f} days ago"
        why = (f"the saved Tokopedia login has expired -- run: {TOKPED_LOGIN}" if login_expired
               else "check ~/Library/Logs/tokped-daily.log and tiktok-pipeline-check.log")
        problems.append(f"TikTok data is stale (last published {when}): {why}")
    elif status and "FAILED" in status:
        problems.append(f"TikTok export failed last night but data is still fresh: {status.strip()}")

    b = client.bucket(BUCKET).get_blob(ONLINE + "shopee/Shopee_bq.parquet")
    n = newest(client, ONLINE + "shopee/", r"/(scarlett[^/]+)/")
    raw_old = n is None or age_h(n.updated) > 48
    if raw_old:
        when = "never" if n is None else f"{age_h(n.updated) / 24:.1f} days ago"
        problems.append(f"Shopee raw files are stale (newest uploaded {when}). Most likely the saved Shopee login "
                        f"expired or the job crashed -- see ~/shopee_export_orders_scheduled.log and /tmp/shopee_export_error.log; "
                        f"to log in again: {SHOPEE_LOGIN}")
    if b is None or age_h(b.updated) > 30:
        problems.append("Shopee_bq.parquet was not rebuilt in the last 30 hours "
                        "(GitHub Actions: som-shopee-report-automation)")

    a = newest(client, ONLINE + "anchanto/scrwms/", r"\.csv$")
    if a is None or age_h(a.updated) > 8:
        problems.append("Anchanto (scrwms) files are older than 8 hours -- the 2-hourly job may have stopped "
                        "(see ~/Library/Logs/scrwms-2h.log)")

    newest_aff = ""
    for folder in ("Creator", "Products", "Video", "Live"):
        for blob in client.list_blobs(BUCKET, prefix=f"{ONLINE}tiktok/affiliate/{folder}/"):
            m = re.search(r"List_(\d{8})-", blob.name)
            if m:
                newest_aff = max(newest_aff, m.group(1))
    if not newest_aff or (NOW.date() - datetime.datetime.strptime(newest_aff, "%Y%m%d").date()).days > 6:
        problems.append(f"Affiliate files are stale (newest day {newest_aff or 'none'}); usually the same expired "
                        f"Tokopedia login: {TOKPED_LOGIN}")

    newest_traffic = ""
    for blob in client.list_blobs(BUCKET, prefix="sales_parquet/raw/online/data_product/scarlett/tiktok/"):
        m = re.search(r"Product_Analysis_(\d{8})-", blob.name)
        if m:
            newest_traffic = max(newest_traffic, m.group(1))
    if not newest_traffic or (NOW.date() - datetime.datetime.strptime(newest_traffic, "%Y%m%d").date()).days > 5:
        problems.append(f"TikTok product-traffic files are stale (newest day {newest_traffic or 'none'}). Produced nightly by "
                        "product_traffic_export.py (launchd com.salesops.product-traffic-daily, 06:20) -- check "
                        "~/Library/Logs/product-traffic-daily.log; an expired Tokopedia login is the usual cause: " + TOKPED_LOGIN)

    # Alfamart B2B pull (07:00, ~/alfamart-automation): it only reports FAILED lines in its own log and its e-mail
    # notification is not configured, so a rejected login went unnoticed from at least 2026-10-21 to 2026-12-10.
    try:
        alog = open(os.path.expanduser("~/Library/Logs/alfamart-daily.log"), errors="replace").read().splitlines()
        status = [l for l in alog if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}  [A-Z]+ ", l)]
        failed_days = set()
        for l in reversed(status):
            if "  FAILED " not in l:
                break
            failed_days.add(l[:10])
        if status and len(failed_days) >= 2 and "  FAILED " in status[-1]:
            why = ("Alfamart rejects the saved username/password -- update ALFAMART_UPASS in ~/.alfamart.env "
                   "(log in at b2b.alfamart.co.id by hand first to see whether the account needs a reset)"
                   if "Username atau Password Salah" in "\n".join(alog[-120:]) else
                   "see ~/Library/Logs/alfamart-daily.log (login / TOTP / portal problem)")
            problems.append(f"Alfamart daily pull has failed {len(failed_days)} days in a row (last: {status[-1][:19]}): {why}")
    except OSError:
        pass

    free_gb = shutil.disk_usage("/").free / 1024 ** 3
    if free_gb < 5:
        problems.append(f"Only {free_gb:.1f} GB of disk left on this Mac")

    stamp = datetime.datetime.now().strftime("%F %T")
    with open(LOG, "a") as f:
        f.write(f"{stamp}  {'OK' if not problems else str(len(problems)) + ' problem(s)'}\n")
        for p in problems:
            f.write(f"    - {p}\n")

    if not problems:
        if os.path.exists(ALERT_FILE):
            os.remove(ALERT_FILE)
        print("all pipelines fresh")
        return 0

    text = f"Pipeline alert {stamp}\n\n" + "\n\n".join(f"* {p}" for p in problems) + "\n"
    for path in (ALERT_FILE, os.path.expanduser("~/PIPELINE_ALERT.txt")):
        try:
            open(path, "w").write(text)
            break
        except OSError:
            continue
    first = problems[0].split(":")[0][:120]
    msg = f"{len(problems)} problem(s): {first}. Details: ~/Desktop/PIPELINE_ALERT.txt"
    subprocess.run(["osascript", "-e",
                    f'display notification "{msg}" with title "SOM pipelines need attention" sound name "Basso"'],
                   capture_output=True)
    print(text)
    return 1


def alert_cannot_run(exc):
    """2026-11-09: DNS was down 00:00-08:20 and the watchdog died with a traceback at 07:30 -- silent exactly when needed."""
    stamp = datetime.datetime.now().strftime("%F %T")
    text = (f"Pipeline alert {stamp}\n\n* The watchdog could not check the pipelines: {type(exc).__name__}: {str(exc)[:200]}\n"
            "  Most likely this Mac has no internet/DNS right now, so the nightly jobs probably failed too.\n")
    for path in (ALERT_FILE, os.path.expanduser("~/PIPELINE_ALERT.txt")):
        try:
            open(path, "w").write(text)
            break
        except OSError:
            continue
    with open(LOG, "a") as f:
        f.write(f"{stamp}  watchdog could not run: {type(exc).__name__}: {str(exc)[:200]}\n")
    subprocess.run(["osascript", "-e",
                    'display notification "The watchdog could not run -- probably no internet on this Mac. Details: ~/Desktop/PIPELINE_ALERT.txt" '
                    'with title "SOM pipelines need attention" sound name "Basso"'], capture_output=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 -- anything, incl. network errors from the GCS client
        alert_cannot_run(e)
        sys.exit(2)
