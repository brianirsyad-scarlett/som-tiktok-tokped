#!/bin/bash
# Nightly TikTok product-traffic export (Seller Center > Product analytics > By product), meant to run
# from launchd (com.salesops.product-traffic-daily). One xlsx per day for the last 2 finished days (+ any
# days passed via PRODUCT_TRAFFIC_ARGS), uploaded to
#   gs://bucket_som/sales_marketplace/tiktok/product_traffic/Products/
# then Product_Traffic.csv is rebuilt for the BigQuery external table. Exit non-zero if any day failed.
set -uo pipefail

DIR="$HOME/tokopedia-automation"
PY="/Library/Frameworks/Python.framework/Versions/3.14/bin/python3"
ENV_FILE="$HOME/.tokopedia.env"
LOCK="/tmp/product_traffic_daily.lock"

cd "$DIR" || exit 1
# shellcheck disable=SC1090
[[ -f "$ENV_FILE" ]] && { set -a; source "$ENV_FILE"; set +a; }

if ! mkdir "$LOCK" 2>/dev/null; then
    echo "$(date '+%F %T')  previous product-traffic run still active ($LOCK) -- skipping"
    exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT

# One Chrome on the shared profile at a time (8GB Mac): wait for the other TikTok jobs.
waited=0
while { [[ -d /tmp/tokped_daily.lock ]] || [[ -d /tmp/tiktok_build_from_gcs.lock ]] || [[ -d /tmp/tiktok_pipeline_check.lock ]] || [[ -d /tmp/affiliate_daily.lock ]]; } && [[ $waited -lt 150 ]]; do
    [[ $waited -eq 0 ]] && echo "$(date '+%F %T')  another TikTok job is running -- waiting (up to 150 min)"
    sleep 60; waited=$((waited + 1))
done

echo "===== $(date '+%F %T')  starting product-traffic export ====="
# shellcheck disable=SC2086
"$PY" -u product_traffic_export.py ${PRODUCT_TRAFFIC_ARGS:-}
rc=$?

find "$DIR/product_traffic_exports" -maxdepth 1 -type f -name '*.xlsx' -mtime +14 -delete 2>/dev/null

if [[ $rc -eq 0 ]]; then
    echo "===== $(date '+%F %T')  product-traffic export done (OK) ====="
else
    echo "===== $(date '+%F %T')  product-traffic export done (FAILED rc=$rc) ====="
fi
exit $rc
