# Scripts that live inside the GCS bucket

Read-only snapshots (copied 2026-10-12) of scripts that run from `gs://bucket_som/`, not from this Mac.
The bucket copy is the source of truth -- if you change it there, refresh the snapshot here.

- `affiliate/1-4_*_csv_gcp.py` (from `.../raw/online/tiktok/affiliate/`): rebuild `Creator.csv`, `Live.csv`,
  `Products.csv`, `Video.csv` from every per-day xlsx in the matching folder; BigQuery external tables
  `raw_online_marketplace_tiktok_affiliate_*` read those CSVs.
- `product_traffic/5_product_traffic_csv_gcp.py` (from `gs://bucket_som/sales_marketplace/tiktok/product_traffic/`):
  builds `Product_Traffic.csv`. Still on the old `sales_marketplace/` path.
