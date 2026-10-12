import os
import re
import warnings
import csv
import tempfile

import pandas as pd
from google.cloud import storage

warnings.filterwarnings("ignore")


# ============================================================
# GCP CONFIG
# ============================================================

PROJECT_ID = "datawarehouse-490008"

BUCKET_NAME = "bucket_som"

SOURCE_PREFIX = (
    "sales_parquet/"
    "raw/"
    "online/"
    "tiktok/"
    "affiliate/"
    "Video/"
)

OUTPUT_BLOB = (
    "sales_parquet/"
    "raw/"
    "online/"
    "affiliate/"
    "Video.csv"
)


# ============================================================
# KOLOM YANG AKAN DIAMBIL
# ============================================================

columns_to_keep = [
    "Video title",
    "Video ID",
    "Post date",
    "Video link",
    "Creator name",
    "Product name",
    "Product ID",
    "Creator video-attributed GMV",
    "Video-attributed orders",
    "AOV",
    "Avg. GMV per customer",
    "Video-attributed items sold",
    "Refunds",
    "Items refunded",
    "Est. commission",
]


# ============================================================
# GET FILE DATE
# ============================================================

def get_file_date(filename):

    match = re.search(
        r"(\d{8})(?:-(\d{8}))?",
        filename
    )

    if not match:
        return "Unknown Date"

    start_date = match.group(1)
    end_date = match.group(2)

    start_formatted = (
        f"{start_date[:4]}-"
        f"{start_date[4:6]}-"
        f"{start_date[6:]}"
    )

    if end_date and start_date != end_date:

        end_formatted = (
            f"{end_date[:4]}-"
            f"{end_date[4:6]}-"
            f"{end_date[6:]}"
        )

        return (
            f"{start_formatted} "
            f"to "
            f"{end_formatted}"
        )

    return start_formatted


# ============================================================
# CLEAN ID
# ============================================================

def clean_id(value):

    if pd.isna(value):
        return ""

    value = str(value).strip()

    if value == "":
        return ""

    # Remove CR / LF / TAB
    value = re.sub(
        r"[\r\n\t]+",
        "",
        value
    )

    # Handle numeric ID seperti:
    # 123456789.0
    if re.fullmatch(
        r"\d+\.0",
        value
    ):
        value = value[:-2]

    # Warning jika ID masuk scientific notation
    if re.fullmatch(
        r"[+-]?\d+(?:\.\d+)?[eE][+-]\d+",
        value
    ):
        print(
            f"⚠ WARNING: ID terbaca "
            f"sebagai scientific notation: {value}"
        )

    return value


# ============================================================
# CLEAN TEXT
# ============================================================

def clean_text(value):

    if pd.isna(value):
        return ""

    value = str(value)

    value = re.sub(
        r"[\r\n\t]+",
        " ",
        value
    )

    return value.strip()


# ============================================================
# CLEAN NUMBER
# ============================================================

def clean_number(value):

    if pd.isna(value):
        return ""

    if isinstance(
        value,
        (int, float)
    ):

        if pd.isna(value):
            return ""

        return value

    value = str(value).strip()

    if value == "":
        return ""

    # Remove comma
    value = value.replace(
        ",",
        ""
    )

    return value


# ============================================================
# PROCESS 1 XLSX FILE
# ============================================================

def process_xlsx_file(blob):

    filename = os.path.basename(
        blob.name
    )

    print()
    print(
        f"Processing: {filename}"
    )

    # --------------------------------------------------------
    # FILE DATE
    # --------------------------------------------------------

    date_value = get_file_date(
        filename
    )

    # --------------------------------------------------------
    # CREATE TEMPORARY XLSX
    # --------------------------------------------------------

    with tempfile.NamedTemporaryFile(
        suffix=".xlsx",
        delete=False
    ) as temp_file:

        temp_path = temp_file.name

    try:

        # ----------------------------------------------------
        # DOWNLOAD FROM GCS
        # ----------------------------------------------------

        print(
            "  ↓ Downloading from GCS..."
        )

        blob.download_to_filename(
            temp_path
        )

        # ----------------------------------------------------
        # READ EXCEL
        # ----------------------------------------------------

        print(
            "  ↓ Reading Excel..."
        )

        df = pd.read_excel(
            temp_path,
            dtype={
                "Video ID": str,
                "Product ID": str,
            }
        )

        # ----------------------------------------------------
        # CLEAN COLUMN NAMES
        # ----------------------------------------------------

        df.columns = (
            df.columns
            .astype(str)
            .str.strip()
        )

        # ----------------------------------------------------
        # CHECK MISSING COLUMNS
        # ----------------------------------------------------

        missing_columns = [
            col
            for col in columns_to_keep
            if col not in df.columns
        ]

        if missing_columns:

            print(
                "  ⚠ Missing columns: "
                + ", ".join(
                    missing_columns
                )
            )

        # ----------------------------------------------------
        # CREATE MISSING COLUMNS
        # ----------------------------------------------------

        for col in missing_columns:

            df[col] = ""

        # ----------------------------------------------------
        # SELECT REQUIRED COLUMNS
        # ----------------------------------------------------

        df = df[
            columns_to_keep
        ].copy()

        # ----------------------------------------------------
        # CLEAN VIDEO ID
        # ----------------------------------------------------

        df["Video ID"] = (
            df["Video ID"]
            .apply(clean_id)
            .astype(str)
        )

        # ----------------------------------------------------
        # CLEAN PRODUCT ID
        # ----------------------------------------------------

        df["Product ID"] = (
            df["Product ID"]
            .apply(clean_id)
            .astype(str)
        )

        # ----------------------------------------------------
        # REMOVE EMPTY PRODUCT ID
        # ----------------------------------------------------

        before_rows = len(df)

        df["Product ID"] = (
            df["Product ID"]
            .fillna("")
            .astype(str)
            .str.strip()
        )

        df = df[
            df["Product ID"] != ""
        ].copy()

        skipped_rows = (
            before_rows
            - len(df)
        )

        if skipped_rows > 0:

            print(
                f"  → Skipped "
                f"{skipped_rows:,} row(s) "
                f"karena Product ID kosong"
            )

        # ----------------------------------------------------
        # CLEAN TEXT COLUMNS
        # ----------------------------------------------------

        text_columns = [
            "Video title",
            "Video ID",
            "Video link",
            "Creator name",
            "Product name",
            "Product ID",
        ]

        for col in text_columns:

            df[col] = (
                df[col]
                .apply(clean_text)
            )

        # ----------------------------------------------------
        # CLEAN NUMERIC COLUMNS
        # ----------------------------------------------------

        numeric_columns = [
            "Creator video-attributed GMV",
            "Video-attributed orders",
            "AOV",
            "Avg. GMV per customer",
            "Video-attributed items sold",
            "Refunds",
            "Items refunded",
            "Est. commission",
        ]

        for col in numeric_columns:

            df[col] = (
                df[col]
                .apply(clean_number)
            )

        # ----------------------------------------------------
        # CLEAN POST DATE
        # ----------------------------------------------------

        df["Post date"] = (
            df["Post date"]
            .apply(clean_text)
        )

        # ----------------------------------------------------
        # INSERT FILE DATE
        # ----------------------------------------------------

        df.insert(
            0,
            "File_Date",
            date_value
        )

        # ----------------------------------------------------
        # FINAL CLEANUP
        # ----------------------------------------------------

        for col in df.columns:

            if (
                pd.api.types.is_object_dtype(
                    df[col]
                )
                or
                pd.api.types.is_string_dtype(
                    df[col]
                )
            ):

                df[col] = (
                    df[col]
                    .astype(str)
                    .replace(
                        r"[\r\n\t]+",
                        " ",
                        regex=True
                    )
                )

        # ----------------------------------------------------
        # RESULT
        # ----------------------------------------------------

        print(
            f"  ✓ Loaded: "
            f"{len(df):,} rows"
        )

        return df, skipped_rows

    finally:

        # ----------------------------------------------------
        # DELETE TEMP XLSX
        # ----------------------------------------------------

        if os.path.exists(
            temp_path
        ):

            os.remove(
                temp_path
            )


# ============================================================
# MAIN
# ============================================================

def combine_gcs_xlsx_to_csv():

    print("=" * 70)
    print(
        "TIKTOK VIDEO - GCS PROCESSING"
    )
    print("=" * 70)

    # ========================================================
    # CONNECT TO GCS
    # ========================================================

    print()
    print(
        "Connecting to GCS..."
    )

    storage_client = storage.Client(
        project=PROJECT_ID
    )

    bucket = storage_client.bucket(
        BUCKET_NAME
    )

    # ========================================================
    # LIST FILES
    # ========================================================

    print()
    print(
        "Reading:"
    )

    print(
        f"gs://{BUCKET_NAME}/"
        f"{SOURCE_PREFIX}"
    )

    blobs = list(
        storage_client.list_blobs(
            BUCKET_NAME,
            prefix=SOURCE_PREFIX
        )
    )

    # ========================================================
    # ONLY XLSX
    # ========================================================

    xlsx_blobs = [
        blob
        for blob in blobs
        if blob.name.lower().endswith(
            ".xlsx"
        )
    ]

    if not xlsx_blobs:

        print()
        print(
            "No XLSX files found."
        )

        return

    # ========================================================
    # SORT FILES
    # ========================================================

    xlsx_blobs.sort(
        key=lambda x: x.name
    )

    print()
    print(
        f"Found "
        f"{len(xlsx_blobs):,} "
        f"Excel file(s)."
    )

    # ========================================================
    # PROCESS
    # ========================================================

    all_dataframes = []

    total_skipped_rows = 0

    for blob in xlsx_blobs:

        try:

            df, skipped_rows = (
                process_xlsx_file(
                    blob
                )
            )

            all_dataframes.append(
                df
            )

            total_skipped_rows += (
                skipped_rows
            )

        except Exception as e:

            print()
            print(
                f"✗ Error processing:"
            )

            print(
                blob.name
            )

            print(
                f"  {e}"
            )

    # ========================================================
    # CHECK RESULT
    # ========================================================

    if not all_dataframes:

        print()
        print(
            "No data could be retrieved."
        )

        return

    # ========================================================
    # MERGE
    # ========================================================

    print()
    print(
        "Merging files..."
    )

    combined_df = pd.concat(
        all_dataframes,
        ignore_index=True
    )

    # ========================================================
    # FINAL COLUMN ORDER
    # ========================================================

    final_columns = (
        ["File_Date"]
        + columns_to_keep
    )

    combined_df = (
        combined_df[
            final_columns
        ]
    )

    # ========================================================
    # FINAL ID CLEANING
    # ========================================================

    combined_df["Video ID"] = (
        combined_df["Video ID"]
        .apply(clean_id)
        .astype(str)
    )

    combined_df["Product ID"] = (
        combined_df["Product ID"]
        .apply(clean_id)
        .astype(str)
    )

    # ========================================================
    # DIAGNOSTIC ID
    # ========================================================

    target_id = (
        "1736755585903592824"
    )

    # --------------------------------------------------------
    # CHECK VIDEO ID
    # --------------------------------------------------------

    video_matches = (
        combined_df[
            combined_df["Video ID"]
            .astype(str)
            .str.strip()
            == target_id
        ]
    )

    if len(video_matches) > 0:

        print(
            f"✓ Video ID "
            f"{target_id} FOUND "
            f"({len(video_matches):,} row(s))"
        )

    else:

        print(
            f"⚠ Video ID "
            f"{target_id} NOT FOUND"
        )

    # --------------------------------------------------------
    # CHECK PRODUCT ID
    # --------------------------------------------------------

    product_matches = (
        combined_df[
            combined_df["Product ID"]
            .astype(str)
            .str.strip()
            == target_id
        ]
    )

    if len(product_matches) > 0:

        print(
            f"✓ Product ID "
            f"{target_id} FOUND "
            f"({len(product_matches):,} row(s))"
        )

    else:

        print(
            f"⚠ Product ID "
            f"{target_id} NOT FOUND"
        )

    # ========================================================
    # CREATE TEMPORARY CSV
    # ========================================================

    with tempfile.NamedTemporaryFile(
        suffix=".csv",
        delete=False
    ) as temp_file:

        local_output = (
            temp_file.name
        )

    print()
    print(
        "Writing temporary CSV..."
    )

    combined_df.to_csv(
        local_output,
        index=False,
        encoding="utf-8-sig",
        quoting=csv.QUOTE_NONNUMERIC
    )

    # ========================================================
    # CHECK LOCAL FILE SIZE
    # ========================================================

    file_size_bytes = (
        os.path.getsize(
            local_output
        )
    )

    file_size_gb = (
        file_size_bytes
        / 1024
        / 1024
        / 1024
    )

    file_size_mb = (
        file_size_bytes
        / 1024
        / 1024
    )

    print()
    print(
        f"Temporary CSV size: "
        f"{file_size_mb:,.2f} MB "
        f"({file_size_gb:,.2f} GB)"
    )

    # ========================================================
    # UPLOAD TO GCS
    # ========================================================

    print()
    print(
        "Uploading result to GCS..."
    )

    print(
        f"Destination:"
    )

    print(
        f"gs://{BUCKET_NAME}/"
        f"{OUTPUT_BLOB}"
    )

    output_blob = bucket.blob(
        OUTPUT_BLOB
    )

    # --------------------------------------------------------
    # IMPORTANT:
    # Use resumable upload
    # Chunk size = 100 MB
    # Timeout = 30 minutes
    # --------------------------------------------------------

    output_blob.chunk_size = (
        100 * 1024 * 1024
    )

    try:

        output_blob.upload_from_filename(
            local_output,
            content_type="text/csv",
            timeout=1800
        )

        # ====================================================
        # UPLOAD SUCCESS
        # ====================================================

        print()
        print(
            "✓ Upload berhasil!"
        )

        # ----------------------------------------------------
        # DELETE LOCAL TEMP CSV
        # ONLY AFTER SUCCESS
        # ----------------------------------------------------

        if os.path.exists(
            local_output
        ):

            os.remove(
                local_output
            )

        print()
        print("=" * 70)
        print(
            "🎉 SUCCESS!"
        )
        print("=" * 70)

        print(
            f"Total files processed : "
            f"{len(xlsx_blobs):,}"
        )

        print(
            f"Total rows exported   : "
            f"{len(combined_df):,}"
        )

        print(
            f"Total rows skipped    : "
            f"{total_skipped_rows:,}"
        )

        print(
            f"Total columns         : "
            f"{len(combined_df.columns):,}"
        )

        print(
            "ID columns as STRING  : "
            "Video ID, Product ID"
        )

        print(
            f"Output size           : "
            f"{file_size_gb:,.2f} GB"
        )

        print()
        print(
            "Output:"
        )

        print(
            f"gs://{BUCKET_NAME}/"
            f"{OUTPUT_BLOB}"
        )

        print("=" * 70)

    except Exception as e:

        # ====================================================
        # UPLOAD FAILED
        # ====================================================

        print()
        print(
            "✗ Upload GCS gagal!"
        )

        print()
        print(
            "Error:"
        )

        print(e)

        print()
        print(
            "IMPORTANT:"
        )

        print(
            "CSV hasil processing "
            "TIDAK dihapus."
        )

        print()
        print(
            f"Temporary CSV:"
        )

        print(
            local_output
        )

        print()
        print(
            "Jadi kamu tidak perlu "
            "processing ulang semua XLSX "
            "kalau hanya masalah upload."
        )

        raise


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":

    combine_gcs_xlsx_to_csv()
