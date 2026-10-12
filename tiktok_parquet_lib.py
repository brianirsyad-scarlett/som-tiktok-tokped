import gc
import pandas as pd
import glob
import os
import re
import pyarrow as pa
import pyarrow.parquet as pq
from datetime import datetime

# Confirmed 2026-09-29: holding all ~637 CSVs as string-dtype DataFrames in
# memory at once before one giant pd.concat was getting the whole process
# SIGKILL'd (exit 137) by macOS under memory pressure on this 8GB machine --
# twice in one night. Processing in batches and streaming each batch straight
# to disk via a single ParquetWriter keeps peak memory to about one batch's
# worth, regardless of total file count.
BATCH_SIZE = 40

# ============================================================
# CONFIGURATION
# ============================================================
TIKTOK_FOLDER = r"/Users/salesops/Library/CloudStorage/OneDrive-PT.OptoLumbungSejahtera/SOM/Anchanto Report/E-Commerce Data/TikTok"
OUTPUT_PARQUET = r"/Users/salesops/Library/CloudStorage/OneDrive-PT.OptoLumbungSejahtera/SOM/Anchanto Report/E-Commerce Data/TikTok.parquet"

EXPECTED_COLUMNS = [
    "Order ID", "Order Status", "Order Substatus", "Cancelation/Return Type",
    "Normal or Pre-order", "SKU ID", "Seller SKU", "Product Name", "Variation",
    "Quantity", "Sku Quantity of return", "SKU Unit Original Price",
    "SKU Subtotal Before Discount", "SKU Platform Discount", "SKU Seller Discount",
    "SKU Subtotal After Discount", "Shipping Fee After Discount", "Original Shipping Fee",
    "Shipping Fee Seller Discount", "Shipping Fee Platform Discount", "Distance Shipping Fee",
    "Distance Fee", "Order Refund Amount", "Payment platform discount", "Buyer Service Fee",
    "Handling Fee", "Shipping Insurance", "Item Insurance", "Order Amount",
    "Created Time", "Paid Time", "RTS Time", "Shipped Time", "Delivered Time",
    "Cancelled Time", "Cancel By", "Cancel Reason", "Fulfillment Type", "Warehouse Name",
    "Tracking ID", "Delivery Option", "Shipping Provider Name", "Buyer Message",
    "Buyer Username", "Recipient", "Phone #", "Zipcode", "Country", "Province",
    "Regency and City", "Districts", "Villages", "Detail Address",
    "Additional address information", "Payment Method", "Weight(kg)", "Product Category",
    "Package ID", "Purchase Channel", "Seller Note", "Checked Status",
    "Checked Marked by", "Tokopedia Invoice Number"
]

DATETIME_COLUMNS = [
    "Created Time", "Paid Time", "RTS Time", "Shipped Time", "Delivered Time", "Cancelled Time"
]

NUMERIC_COLUMNS = [
    "Quantity", "Sku Quantity of return", "SKU Unit Original Price", "SKU Subtotal Before Discount",
    "SKU Platform Discount", "SKU Seller Discount", "SKU Subtotal After Discount",
    "Shipping Fee After Discount", "Original Shipping Fee", "Shipping Fee Seller Discount",
    "Shipping Fee Platform Discount", "Distance Shipping Fee", "Distance Fee", "Order Refund Amount",
    "Payment platform discount", "Buyer Service Fee", "Handling Fee", "Shipping Insurance",
    "Item Insurance", "Order Amount", "Weight(kg)"
]

# ============================================================
# HELPER FUNCTIONS
# ============================================================
def strip_dataframe(df):
    """Strip all string cells (works with any pandas version)."""
    for col in df.columns:
        if df[col].dtype == 'object':
            df[col] = df[col].astype(str).str.strip()
    return df

def normalise_column_names(df):
    """Map common variations to expected column names."""
    rename_map = {}
    for expected in EXPECTED_COLUMNS:
        # Remove spaces for comparison
        norm_expected = expected.replace(" ", "").lower()
        for actual in df.columns:
            norm_actual = actual.replace(" ", "").lower()
            if norm_actual == norm_expected:
                rename_map[actual] = expected
                break
    return df.rename(columns=rename_map)

def clean_datetime_robust(series, col_name):
    """
    Convert string to datetime. Tries multiple formats.
    Prints sample if conversion fails for many rows.
    """
    # First strip whitespace
    series = series.str.strip()
    
    # Common formats for your data
    formats = [
        "%d/%m/%Y %H:%M:%S",   # 31/12/2024 23:59:59
        "%d/%m/%Y %H:%M",      # 31/12/2024 23:59
        "%Y-%m-%d %H:%M:%S",   # 2024-12-31 23:59:59
        "%Y-%m-%d %H:%M",      # 2024-12-31 23:59
    ]
    
    # Try each format
    for fmt in formats:
        try:
            result = pd.to_datetime(series, format=fmt, errors='coerce')
            if result.notna().sum() > 0:
                return result
        except:
            continue
    
    # Fallback: let pandas guess (dayfirst=True for dd/mm)
    result = pd.to_datetime(series, errors='coerce', dayfirst=True)
    
    # Warn if many NaT
    null_pct = result.isna().sum() / len(result) * 100
    if null_pct > 50:
        print(f"  Warning: {null_pct:.1f}% NaT in {col_name}. Sample values: {series.head(3).tolist()}")
    return result

def process_one_csv(filepath):
    # Read as string to avoid type inference
    df = pd.read_csv(filepath, dtype=str, encoding='utf-8', low_memory=False)
    
    # Strip all whitespace from every cell
    df = strip_dataframe(df)
    
    # Normalise column names (handles "CreatedTime" -> "Created Time")
    df = normalise_column_names(df)
    
    # Keep every expected column, filling in any this particular file is
    # missing with an empty string -- guarantees the same schema across
    # every file so batches can be streamed to one ParquetWriter (see
    # BATCH_SIZE note above) instead of needing one big concat that infers
    # the union of columns after the fact.
    for col in EXPECTED_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    df = df[EXPECTED_COLUMNS]
    
    # Convert datetime columns
    for col in DATETIME_COLUMNS:
        if col in df.columns:
            df[col] = clean_datetime_robust(df[col], col)
    
    # Convert numeric columns
    for col in NUMERIC_COLUMNS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0).astype('int64')
    
    # Ensure remaining text columns are strings and trimmed
    text_cols = [c for c in df.columns if c not in DATETIME_COLUMNS and c not in NUMERIC_COLUMNS]
    for col in text_cols:
        df[col] = df[col].fillna('').astype(str).str.strip()
    
    # Explicitly trim Order ID (just to be safe)
    if "Order ID" in df.columns:
        df["Order ID"] = df["Order ID"].astype(str).str.strip()
    
    # Add File Date from filename
    def extract_file_date(fname):
        base = os.path.splitext(os.path.basename(fname))[0]
        match = re.search(r'(\d{4})_(\d{2})', base)
        if match:
            year, month = match.groups()
            return pd.Timestamp(f"{year}-{month}-01").date()
        return pd.Timestamp.fromtimestamp(os.path.getmtime(fname)).date()
    
    df["File Date"] = extract_file_date(filepath)
    return df

# ============================================================
# MAIN
# ============================================================
def main():
    print("=" * 70)
    print("TikTok CSV to Parquet Converter (Fixed Version)")
    print("=" * 70)

    csv_files = glob.glob(os.path.join(TIKTOK_FOLDER, "*.csv"))
    csv_files = [f for f in csv_files if "$" not in os.path.basename(f)]
    print(f"Found {len(csv_files)} CSV files.")

    # An empty CSV means a day's copy failed (e.g. OneDrive still syncing). Building
    # anyway would publish a parquet with whole days missing (2026-09-29: 35 days),
    # so stop and keep the previous parquet instead.
    empty = [os.path.basename(f) for f in csv_files if os.path.getsize(f) == 0]
    if empty:
        print(f"ABORT: {len(empty)} empty CSV file(s), parquet NOT rebuilt: {', '.join(sorted(empty)[:10])}")
        return

    final_cols = EXPECTED_COLUMNS + ["File Date"]
    tmp_output = OUTPUT_PARQUET + ".tmp"
    writer = None
    total_rows = 0

    try:
        batch = []
        for i, file in enumerate(csv_files, 1):
            print(f"Processing {i}/{len(csv_files)}: {os.path.basename(file)}", end='\r')
            try:
                df = process_one_csv(file)
                if not df.empty:
                    batch.append(df)
            except Exception as e:
                print(f"\nError in {os.path.basename(file)}: {e}")

            is_last_file = (i == len(csv_files))
            if batch and (len(batch) >= BATCH_SIZE or is_last_file):
                combined = pd.concat(batch, ignore_index=True)[final_cols]
                table = pa.Table.from_pandas(combined, preserve_index=False)
                if writer is None:
                    writer = pq.ParquetWriter(tmp_output, table.schema, compression="zstd")
                writer.write_table(table)
                total_rows += len(combined)
                batch = []
                del combined, table
                gc.collect()
    finally:
        if writer is not None:
            writer.close()

    if total_rows == 0:
        print("\nNo data loaded. Aborting.")
        if os.path.exists(tmp_output):
            os.remove(tmp_output)
        return

    os.makedirs(os.path.dirname(OUTPUT_PARQUET), exist_ok=True)
    os.replace(tmp_output, OUTPUT_PARQUET)

    file_size = os.path.getsize(OUTPUT_PARQUET) / (1024**3)
    print(f"\n\n✅ Done! Parquet size: {file_size:.2f} GB, rows: {total_rows:,}")

if __name__ == "__main__":
    main()