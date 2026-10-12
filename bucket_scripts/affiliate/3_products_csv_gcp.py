import os
import re
import warnings
import csv
import tempfile

import pandas as pd
from google.cloud import storage

warnings.filterwarnings("ignore")

PROJECT_ID = "datawarehouse-490008"
BUCKET_NAME = "bucket_som"

SOURCE_PREFIX = "sales_parquet/raw/online/tiktok/affiliate/Products/"
OUTPUT_BLOB = "sales_parquet/raw/online/tiktok/affiliate/Products.csv"

columns_to_keep = [
    "Product name",
    "Product ID",
    "Product category",
    "Creator-attributed GMV",
    "Refunds",
    "Creator-attributed items sold",
    "Items refunded",
    "Attributed orders",
    "Avg. daily customers",
    "Avg. daily creators with sales",
    "Avg. daily creators posted content",
    "Avg. daily videos with sales",
    "Avg. daily LIVE streams with sales",
    "Videos",
    "LIVE streams",
    "Est. commission",
    "Samples shipped",
]

# ============================================================
# FALLBACK COLUMN MAPPING
# Jika kolom output utama kosong, isi dari kolom alternatif.
# Jika kolom utama tidak ada, buat dari kolom alternatif.
# ============================================================
fallback_columns = {
    "Avg. daily customers": "Customers",
    "Avg. daily creators with sales": "Creators with sales",
    "Avg. daily creators posted content": "Creators posted content",
    "Avg. daily LIVE streams with sales": "LIVE streams with sales",
    "Avg. daily videos with sales": "Videos with sales",
}


def get_file_date(filename):
    match = re.search(r"(\d{8})(?:-(\d{8}))?", filename)
    if not match:
        return "Unknown Date"

    start_date = match.group(1)
    end_date = match.group(2)
    start_formatted = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"

    if end_date and start_date != end_date:
        end_formatted = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}"
        return f"{start_formatted} to {end_formatted}"

    return start_formatted


def clean_product_id(value):
    if pd.isna(value):
        return ""

    value = str(value).strip()
    if value == "":
        return ""

    value = re.sub(r"[\r\n\t]+", "", value)

    if re.fullmatch(r"\d+\.0", value):
        value = value[:-2]

    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?[eE][+-]?\d+", value):
        print(f"⚠ WARNING: Product ID scientific notation: {value}")

    return value


def clean_text(value):
    if pd.isna(value):
        return ""
    return re.sub(r"[\r\n\t]+", " ", str(value)).strip()


def clean_number(value):
    if pd.isna(value):
        return ""

    if isinstance(value, (int, float)):
        return "" if pd.isna(value) else value

    value = str(value).strip()
    if value == "":
        return ""

    return value.replace(",", "")


def process_xlsx(blob):
    filename = os.path.basename(blob.name)
    print(f"\nProcessing: {filename}")

    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as f:
        temp_path = f.name

    try:
        print("  ↓ Downloading from GCS...")
        blob.download_to_filename(temp_path)

        print("  ↓ Reading Excel...")
        df = pd.read_excel(
            temp_path,
            dtype={"Product ID": str},
        )

        df.columns = df.columns.astype(str).str.strip()

        # ========================================================
        # APPLY FALLBACK COLUMNS
        # ========================================================
        for target_col, fallback_col in fallback_columns.items():

            # Case 1:
            # Target column does not exist.
            # Create it from fallback column if available.
            if target_col not in df.columns:
                if fallback_col in df.columns:
                    df[target_col] = df[fallback_col]
                    print(
                        f"  → {target_col} tidak ditemukan, "
                        f"menggunakan {fallback_col}"
                    )
                else:
                    df[target_col] = ""
                    print(
                        f"  ⚠ {target_col} dan {fallback_col} "
                        f"tidak ditemukan"
                    )

            # Case 2:
            # Target column exists.
            # Only fill blank/null values from fallback column.
            elif fallback_col in df.columns:
                empty_mask = (
                    df[target_col].isna()
                    | df[target_col].astype(str).str.strip().eq("")
                )

                filled_count = int(empty_mask.sum())

                if filled_count > 0:
                    df.loc[empty_mask, target_col] = df.loc[
                        empty_mask, fallback_col
                    ]

                    print(
                        f"  → {target_col}: "
                        f"{filled_count:,} kosong diisi dari "
                        f"{fallback_col}"
                    )

        # ========================================================
        # CHECK REQUIRED OUTPUT COLUMNS
        # ========================================================
        missing_columns = [
            col for col in columns_to_keep
            if col not in df.columns
        ]

        if missing_columns:
            print(
                "  ⚠ Missing columns: "
                + ", ".join(missing_columns)
            )

        for col in missing_columns:
            df[col] = ""

        df = df[columns_to_keep].copy()

        before_rows = len(df)

        df["Product name"] = (
            df["Product name"]
            .fillna("")
            .astype(str)
            .str.strip()
        )

        df = df[df["Product name"] != ""].copy()
        skipped = before_rows - len(df)

        if skipped:
            print(
                f"  → Skipped {skipped:,} row(s) "
                f"karena Product name kosong"
            )

        df["Product ID"] = df["Product ID"].apply(clean_product_id)

        for col in ["Product name", "Product category"]:
            df[col] = df[col].apply(clean_text)

        for col in [
            "Creator-attributed GMV",
            "Refunds",
            "Creator-attributed items sold",
            "Items refunded",
            "Attributed orders",
            "Avg. daily customers",
            "Avg. daily creators with sales",
            "Avg. daily creators posted content",
            "Avg. daily videos with sales",
            "Avg. daily LIVE streams with sales",
            "Videos",
            "LIVE streams",
            "Est. commission",
            "Samples shipped",
        ]:
            df[col] = df[col].apply(clean_number)

        df.insert(0, "File_Date", get_file_date(filename))

        for col in df.columns:
            if (
                pd.api.types.is_object_dtype(df[col])
                or pd.api.types.is_string_dtype(df[col])
            ):
                df[col] = df[col].astype(str).replace(
                    r"[\r\n\t]+", " ", regex=True
                )

        print(f"  ✓ Loaded: {len(df):,} rows")
        return df, skipped

    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def main():
    print("=" * 70)
    print("TIKTOK PRODUCTS - GCS PROCESSING")
    print("=" * 70)

    client = storage.Client(project=PROJECT_ID)
    bucket = client.bucket(BUCKET_NAME)

    print(f"\nReading: gs://{BUCKET_NAME}/{SOURCE_PREFIX}")

    blobs = [
        b
        for b in client.list_blobs(
            BUCKET_NAME,
            prefix=SOURCE_PREFIX,
        )
        if b.name.lower().endswith(".xlsx")
    ]
    blobs.sort(key=lambda x: x.name)

    if not blobs:
        print("No XLSX files found.")
        return

    print(f"Found {len(blobs):,} Excel file(s).")

    frames = []
    total_skipped = 0

    for blob in blobs:
        try:
            df, skipped = process_xlsx(blob)
            frames.append(df)
            total_skipped += skipped
        except Exception as e:
            print(f"✗ Error processing {blob.name}: {e}")

    if not frames:
        print("No data could be retrieved.")
        return

    print("\nMerging files...")
    combined = pd.concat(frames, ignore_index=True)
    combined = combined[["File_Date"] + columns_to_keep]

    combined["Product ID"] = (
        combined["Product ID"]
        .astype("string")
        .fillna("")
        .apply(clean_product_id)
        .astype(str)
    )

    target_product_id = "1736755585903592824"
    matches = combined[
        combined["Product ID"].astype(str).str.strip() == target_product_id
    ]

    if len(matches):
        print(
            f"✓ Product ID {target_product_id} FOUND "
            f"({len(matches):,} row(s))"
        )
    else:
        print(
            f"⚠ Product ID {target_product_id} NOT FOUND"
        )

    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f:
        local_output = f.name

    try:
        print("Writing temporary CSV...")
        combined.to_csv(
            local_output,
            index=False,
            encoding="utf-8-sig",
            quoting=csv.QUOTE_NONNUMERIC,
        )

        print(
            f"Uploading to gs://{BUCKET_NAME}/{OUTPUT_BLOB}..."
        )
        output_blob = bucket.blob(OUTPUT_BLOB)
        output_blob.chunk_size = 100 * 1024 * 1024

        output_blob.upload_from_filename(
            local_output,
            content_type="text/csv",
            timeout=1800,
        )

        print("\n" + "=" * 70)
        print("🎉 SUCCESS!")
        print("=" * 70)
        print(f"Total files processed : {len(blobs):,}")
        print(f"Total rows exported   : {len(combined):,}")
        print(f"Total rows skipped    : {total_skipped:,}")
        print(f"Total columns         : {len(combined.columns):,}")
        print(f"Output                : gs://{BUCKET_NAME}/{OUTPUT_BLOB}")
        print("=" * 70)

    except Exception as e:
        print("\n✗ Upload failed:")
        print(e)
        print(f"CSV sementara tetap disimpan: {local_output}")
        raise
    else:
        os.remove(local_output)


if __name__ == "__main__":
    main()
