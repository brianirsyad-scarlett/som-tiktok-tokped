#!/bin/bash
# Daily TikTok Affiliate Center export (4 report types x last N finalized days),
# meant to run from launchd (com.salesops.affiliate-daily). Reuses the saved Chrome
# session (browser_profile/) like run_tokped_daily.sh; uploads every downloaded xlsx to
#   gs://bucket_som/sales_parquet/raw/online/tiktok/affiliate/<Creator|Products|Video|Live>/
# The in-bucket 1-4_*_csv_gcp.py scripts then rebuild Creator.csv etc. for BigQuery.
# Exit code is non-zero when anything was queued but never downloaded/uploaded.
set -uo pipefail

DIR="$HOME/tokopedia-automation"
PY="/Library/Frameworks/Python.framework/Versions/3.14/bin/python3"
ENV_FILE="$HOME/.tokopedia.env"
LOCK="/tmp/affiliate_daily.lock"
DAYS_BACK="${AFFILIATE_DAYS_BACK:-7}"     # re-export window; the last 2 days are never finalized yet

cd "$DIR" || exit 1
# shellcheck disable=SC1090
[[ -f "$ENV_FILE" ]] && { set -a; source "$ENV_FILE"; set +a; }

if ! mkdir "$LOCK" 2>/dev/null; then
    echo "$(date '+%F %T')  previous affiliate run still active ($LOCK) -- skipping"
    exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

# 8GB Mac: don't run Chrome next to the TikTok export / GCS parquet build (OOM kills seen 2026-09-29).
waited=0
while { [[ -d /tmp/tokped_daily.lock ]] || [[ -d /tmp/tiktok_build_from_gcs.lock ]] || [[ -d /tmp/tiktok_pipeline_check.lock ]]; } && [[ $waited -lt 40 ]]; do
    [[ $waited -eq 0 ]] && echo "$(date '+%F %T')  TikTok export/build running -- waiting (up to 40 min)"
    sleep 60; waited=$((waited + 1))
done

echo "===== $(date '+%F %T')  starting affiliate export (days-back=$DAYS_BACK) ====="
"$PY" -u affiliate_export.py --days-back "$DAYS_BACK" --download-timeout 5400   # 90 min cap, a stuck run must not sit for hours
rc=$?

# local copies are only a safety net (GCS is the archive)
find "$DIR/affiliate_exports" -type f -name '*.xlsx' -mtime +14 -delete 2>/dev/null

if [[ $rc -eq 0 ]]; then
    echo "===== $(date '+%F %T')  affiliate export done (OK) ====="
else
    echo "===== $(date '+%F %T')  affiliate export done (FAILED rc=$rc) ====="
fi
exit $rc
