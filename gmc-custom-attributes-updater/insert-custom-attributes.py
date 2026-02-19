"""
Update custom attributes via Content API using GET + INSERT (no Merchant API, no supplemental feed).

CSV format (output.csv): itemSku, subAccountId, platformCommissionPercentage,
  boostCommissionPercentage, gmcCommissionPercentage.

Maps three custom attributes:
  - "youtube affiliate commision"     <- gmcCommissionPercentage
  - "youtube affiliate platform commission" <- platformCommissionPercentage
  - "youtube affiliate seller commission"   <- boostCommissionPercentage

Process: custombatch GET (full product) → merge our 3 custom attributes → custombatch INSERT.
No existing product field is removed or replaced except:
  - customAttributes: only our three names are added/updated; other custom attributes are preserved.
  - Read-only fields (source, id) are stripped before INSERT as required by the API.
"""
import pandas as pd
from google.oauth2 import service_account
from googleapiclient.discovery import build

# --- CONFIGURATION ---
SERVICE_ACCOUNT_FILE = "service_account.json"
CSV_FILE = "data_testing.csv"

# CSV columns expected
CSV_COLUMNS = [
    "itemSku",
    "subAccountId",
    "platformCommissionPercentage",
    "boostCommissionPercentage",
    "gmcCommissionPercentage",
]
# Custom attribute name -> CSV column name
ATTRIBUTE_TO_COLUMN = [
    ("youtube affiliate commision", "gmcCommissionPercentage"),
    ("youtube affiliate platform commission", "platformCommissionPercentage"),
    ("youtube affiliate seller commission", "boostCommissionPercentage"),
]

CHANNEL = "online"
CONTENT_LANGUAGE = "id"
FEED_LABEL = "ID"

# Products per batch (Content API: recommended max 1000, hard max 50000)
BATCH_SIZE = 1000
# CSV read chunk size (rows per chunk) to avoid loading full file into memory
CSV_CHUNK_SIZE = 1000

def format_percent_value(value) -> str:
    """Format a numeric value as '.1f%' (e.g. 4.3 -> '4.3%'). Handles NaN/empty."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "0.0%"
    s = str(value).strip()
    if not s:
        return "0.0%"
    try:
        return f"{float(s):.1f}%"
    except (ValueError, TypeError):
        return "0.0%"

def get_credentials():
    return service_account.Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE)


def content_rest_id(item_sku: str) -> str:
    """Content API productId: channel:contentLanguage:feedLabel:itemSku"""
    return f"{CHANNEL}:{CONTENT_LANGUAGE}:{FEED_LABEL}:{item_sku}"


# Read-only fields returned by GET that must not be sent on INSERT
READ_ONLY_FIELDS = {"source", "id"}


def strip_read_only_fields(product_data: dict) -> dict:
    """Remove only read-only fields so INSERT accepts the body. All other fields are preserved."""
    return {key: value for key, value in product_data.items() if key not in READ_ONLY_FIELDS}


def merge_custom_attributes(
    existing_custom_attributes: list, updates_by_name: dict, attribute_names: list
) -> list:
    """
    Merge updates into existing custom attributes. Preserves any custom attribute
    not in attribute_names; adds/overwrites only the ones we manage.
    Returns list of {"name": str, "value": str} for INSERT.
    """
    by_name = {}
    for item in existing_custom_attributes or []:
        name = item.get("name")
        if name is not None:
            by_name[name] = item.get("value", "")
    for attr_name in attribute_names:
        if attr_name in updates_by_name:
            by_name[attr_name] = updates_by_name[attr_name]
    return [{"name": name, "value": value} for name, value in by_name.items()]


def main():
    # Validate CSV columns on first row
    csv_header_sample = pd.read_csv(CSV_FILE, nrows=1)
    missing_columns = [col for col in CSV_COLUMNS if col not in csv_header_sample.columns]
    if missing_columns:
        print(f"CSV must have columns: {CSV_COLUMNS}. Missing: {missing_columns}")
        return

    credentials = get_credentials()
    content_api_service = build("content", "v2.1", credentials=credentials)

    total_success_count = 0
    total_error_count = 0
    total_skipped_rows = 0
    batch_index = 0

    print(f"Reading CSV in chunks of {CSV_CHUNK_SIZE} rows...")
    print(f"Attribute mapping: {[attr_name for attr_name, _ in ATTRIBUTE_TO_COLUMN]}")

    for csv_rows_chunk in pd.read_csv(CSV_FILE, chunksize=CSV_CHUNK_SIZE):
        # Build tasks: (merchant_id, product_rest_id, custom_attribute_values_by_name)
        batch_tasks = []
        for _, row in csv_rows_chunk.iterrows():
            item_sku = str(row["itemSku"]).strip() if pd.notna(row.get("itemSku")) else ""
            sub_account_id = row.get("subAccountId")
            if not item_sku or pd.isna(sub_account_id):
                total_skipped_rows += 1
                continue
            merchant_id = str(int(sub_account_id)) if sub_account_id is not None else ""
            if not merchant_id:
                total_skipped_rows += 1
                continue
            product_rest_id = content_rest_id(item_sku)
            custom_attribute_values_by_name = {
                attr_name: format_percent_value(row.get(column_name))
                for attr_name, column_name in ATTRIBUTE_TO_COLUMN
            }
            batch_tasks.append((merchant_id, product_rest_id, custom_attribute_values_by_name))

        if not batch_tasks:
            continue

        batch_index += 1

        # Batch GET: fetch current product data for each task
        get_batch_entries = [
            {
                "batchId": task_index,
                "merchantId": merchant_id,
                "method": "get",
                "productId": product_rest_id,
            }
            for task_index, (merchant_id, product_rest_id, _) in enumerate(batch_tasks)
        ]
        get_batch_response = content_api_service.products().custombatch(
            body={"entries": get_batch_entries}
        ).execute()

        # Build INSERT entries: preserve all product fields from GET; only update our custom attributes
        insert_batch_entries = []
        managed_attribute_names = [attr_name for attr_name, _ in ATTRIBUTE_TO_COLUMN]
        for batch_response_entry in get_batch_response.get("entries", []):
            batch_entry_id = batch_response_entry.get("batchId")
            if "errors" in batch_response_entry and batch_response_entry["errors"]:
                total_error_count += 1
                continue
            product_data = batch_response_entry.get("product")
            if not product_data or batch_entry_id >= len(batch_tasks):
                total_error_count += 1
                continue
            _merchant_id, _product_rest_id, custom_attribute_values_by_name = batch_tasks[
                batch_entry_id
            ]
            # Merge our three attributes into existing customAttributes; do not remove others
            product_data["customAttributes"] = merge_custom_attributes(
                product_data.get("customAttributes"),
                custom_attribute_values_by_name,
                managed_attribute_names,
            )
            # Remove only read-only fields; all other product fields unchanged
            product_body_for_insert = strip_read_only_fields(product_data)
            insert_batch_entries.append({
                "batchId": batch_entry_id,
                "merchantId": batch_tasks[batch_entry_id][0],
                "method": "insert",
                "product": product_body_for_insert,
            })

        if not insert_batch_entries:
            print(f"  Batch {batch_index}: no products to insert (all GET failed)")
            continue

        # Batch INSERT: send updated products back to Content API
        insert_batch_response = content_api_service.products().custombatch(
            body={"entries": insert_batch_entries}
        ).execute()
        batch_success_count = 0
        batch_error_count = 0
        for insert_response_entry in insert_batch_response.get("entries", []):
            if "errors" in insert_response_entry and insert_response_entry["errors"]:
                batch_error_count += 1
            else:
                batch_success_count += 1
        total_success_count += batch_success_count
        total_error_count += batch_error_count
        print(f"  Batch {batch_index}: {batch_success_count} OK, {batch_error_count} errors")

    print(
        f"Done. Total OK: {total_success_count}, Total errors: {total_error_count}, "
        f"Skipped: {total_skipped_rows}"
    )


if __name__ == "__main__":
    main()
