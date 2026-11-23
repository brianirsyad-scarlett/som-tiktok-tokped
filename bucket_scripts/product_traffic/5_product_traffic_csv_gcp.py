import os
import re
import sys
import csv
import tempfile
import warnings

import openpyxl
from google.cloud import storage

warnings.filterwarnings("ignore")

PROJECT_ID = "datawarehouse-490008"
BUCKET_NAME = "bucket_som"

# Seller Center > Analytics > Product analytics > Detail > By product > Export
# One file per day, named Product_Analysis_YYYYMMDD-YYYYMMDD.xlsx
SOURCE_PREFIX = os.environ.get("PRODUCT_TRAFFIC_SOURCE_PREFIX", "sales_marketplace/tiktok/product_traffic/Products/")
OUTPUT_BLOB = "sales_marketplace/tiktok/product_traffic/Product_Traffic.csv"

# Export layout: row 1 "Analysis date", row 3 channel group, row 4 metric, data from row 5
GROUP_ROW = 2
METRIC_ROW = 3
DATA_START_ROW = 4

GROUP_PREFIX = {
    None: "",
    "All": "all_",
    "Seller LIVE": "seller_live_",
    "Seller video": "seller_video_",
    "Affiliate": "affiliate_",
    "Seller product card": "product_card_",
}

# (group, metric, output column, type)  type: text | rp | int | pct
COLUMNS = []


def snake(text):
    text = text.lower().replace("%", "pct").replace("&", "and")
    text = re.sub(r"[^a-z0-9]+", "_", text)
    return text.strip("_")


def build_columns(groups, metrics):
    columns = []
    for group, metric in zip(groups, metrics):
        if metric is None:
            continue
        group = group or None
        name = GROUP_PREFIX.get(group, snake(group or "") + "_") + snake(metric)
        if metric in ("Product Name", "GMV range"):
            kind = "text"
        elif metric == "Product ID":
            kind = "id"
        elif re.search(r"GMV|AOV|Tax|Shipping fees|Refunds$|value", metric):
            kind = "rp"
        elif re.search(r"CTR|rate|CTOR", metric):
            kind = "pct"
        else:
            kind = "int"
        columns.append((group, metric, name, kind))
    return columns


def get_file_date(filename):
    match = re.search(r"(\d{8})(?:-(\d{8}))?", filename)
    if not match:
        return ""
    start_date = match.group(1)
    return f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"


def clean_value(value, kind):
    if value is None:
        return ""
    value = re.sub(r"[\r\n\t]+", " ", str(value)).strip()
    if value in ("", "-", "--"):
        return ""
    if kind in ("text", "id"):
        if kind == "id" and re.fullmatch(r"\d+\.0", value):
            value = value[:-2]
        return value
    if kind == "rp":
        negative = value.startswith("-")
        digits = re.sub(r"[^0-9]", "", value)
        if digits == "":
            return ""
        return -int(digits) if negative else int(digits)
    if kind == "pct":
        number = value.rstrip("%").replace(",", "")
        try:
            return round(float(number) / 100, 6)
        except ValueError:
            return ""
    try:
        return int(float(value.replace(",", "")))
    except ValueError:
        return ""


def read_export(path, filename):
    ws = openpyxl.load_workbook(path).active
    rows = [list(r) for r in ws.iter_rows(values_only=True)]

    if len(rows) <= METRIC_ROW:
        print("  → Empty export (no products), skipped")
        return []

    columns = build_columns(rows[GROUP_ROW], rows[METRIC_ROW])
    by_key = {(g, m): i for i, (g, m, _, _) in enumerate(columns)}

    missing = [c[2] for c in COLUMNS if (c[0], c[1]) not in by_key]
    if missing:
        print("  ⚠ Missing columns: " + ", ".join(missing))
    extra = [c[2] for c in columns if (c[0], c[1]) not in {(x[0], x[1]) for x in COLUMNS}]
    if extra:
        print("  ⚠ New columns not in schema (ignored): " + ", ".join(extra))

    file_date = get_file_date(filename)
    out = []
    for row in rows[DATA_START_ROW:]:
        record = [file_date]
        for group, metric, _, kind in COLUMNS:
            i = by_key.get((group, metric))
            record.append(clean_value(row[i], kind) if i is not None and i < len(row) else "")
        if record[2] == "":  # no Product ID
            continue
        out.append(record)
    print(f"  ✓ Loaded: {len(out):,} rows")
    return out


def main():
    global COLUMNS
    local_dir = sys.argv[1] if len(sys.argv) > 1 else None

    print("=" * 70)
    print("TIKTOK PRODUCT TRAFFIC - GCS PROCESSING")
    print("=" * 70)

    client = None
    if local_dir:
        files = sorted(
            os.path.join(local_dir, f) for f in os.listdir(local_dir)
            if f.lower().endswith(".xlsx")
        )
        sources = [(f, os.path.basename(f)) for f in files]
        print(f"\nReading local folder: {local_dir}")
    else:
        client = storage.Client(project=PROJECT_ID)
        blobs = sorted(
            (b for b in client.list_blobs(BUCKET_NAME, prefix=SOURCE_PREFIX)
             if b.name.lower().endswith(".xlsx")),
            key=lambda b: b.name,
        )
        sources = [(b, os.path.basename(b.name)) for b in blobs]
        print(f"\nReading: gs://{BUCKET_NAME}/{SOURCE_PREFIX}")

    if not sources:
        print("No XLSX files found.")
        return

    print(f"Found {len(sources):,} Excel file(s).")

    all_rows = []
    for source, filename in sources:
        print(f"\nProcessing: {filename}")
        temp_path = None
        try:
            if client:
                with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as f:
                    temp_path = f.name
                source.download_to_filename(temp_path)
                path = temp_path
            else:
                path = source

            if not COLUMNS:
                ws = openpyxl.load_workbook(path).active
                rows = [list(r) for r in ws.iter_rows(min_row=1, max_row=METRIC_ROW + 1, values_only=True)]
                if len(rows) > METRIC_ROW:
                    COLUMNS = build_columns(rows[GROUP_ROW], rows[METRIC_ROW])

            all_rows.extend(read_export(path, filename))
        except Exception as e:
            print(f"✗ Error processing {filename}: {e}")
        finally:
            if temp_path and os.path.exists(temp_path):
                os.remove(temp_path)

    if not all_rows:
        print("No data could be retrieved.")
        return

    header = ["File_Date"] + [c[2] for c in COLUMNS]

    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False, mode="w", newline="", encoding="utf-8") as f:
        local_output = f.name
        writer = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(header)
        writer.writerows(all_rows)

    if client:
        print(f"\nUploading to gs://{BUCKET_NAME}/{OUTPUT_BLOB}...")
        blob = client.bucket(BUCKET_NAME).blob(OUTPUT_BLOB)
        blob.chunk_size = 100 * 1024 * 1024
        blob.upload_from_filename(local_output, content_type="text/csv", timeout=1800)
        os.remove(local_output)
        output = f"gs://{BUCKET_NAME}/{OUTPUT_BLOB}"
    else:
        output = os.path.join(local_dir, "Product_Traffic.csv")
        os.replace(local_output, output)

    print("\n" + "=" * 70)
    print("🎉 SUCCESS!")
    print("=" * 70)
    print(f"Total files processed : {len(sources):,}")
    print(f"Total rows exported   : {len(all_rows):,}")
    print(f"Total columns         : {len(header):,}")
    print(f"Output                : {output}")
    print("=" * 70)


if __name__ == "__main__":
    main()
