"""Read the shared inventory and BOM for a replenishment evaluation."""

from contextlib import contextmanager
import csv
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from inventory import InventoryError, initialize, load_catalog, load_opening_stock


INVENTORY_COLUMNS = (
    "unique_id,ingredient_name,unit,current_stock,shelf_life_text,shelf_life_days,"
    "pack_qty,lead_time_days,replenishment_model"
)
RECIPE_COLUMNS = "item_name,ingredient_id,qty_per_item,usage_unit"
POLICIES = {
    "rop": "Continuous Review (ROP)",
    "periodic": "Periodic Review (P-Model)",
    "red_line": "Visual Red Line",
    "two_bin": "Visual Two-Bin",
    "mto": "Make to Order (MTO)",
}
# Codes stored in the live Inventory.replenishment_model column.
POLICY_CODES = {"ROP": "rop", "P": "periodic", "REDLINE": "red_line", "TWOBIN": "two_bin", "MTO": "mto"}


def policy_label(value):
    code = (value or "").strip()
    key = POLICY_CODES.get(code.upper(), code.lower())
    return POLICIES.get(key, code)


class SupabaseUnavailable(OSError):
    pass


def supabase_origin():
    origin = os.environ.get("TEAM_SUPABASE_URL", "").rstrip("/")
    if not origin.startswith("https://"):
        raise SupabaseUnavailable("Set TEAM_SUPABASE_URL to the team Supabase HTTPS origin")
    return origin


def read_table(table, columns, order):
    key = os.environ.get("TEAM_SUPABASE_PUBLISHABLE_KEY")
    token = os.environ.get("TEAM_SUPABASE_USER_ACCESS_TOKEN")
    if not key:
        raise SupabaseUnavailable("Set TEAM_SUPABASE_PUBLISHABLE_KEY")
    origin = supabase_origin()
    headers = {"apikey": key, "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    rows = []
    while True:
        query = urlencode({"select": columns, "order": order, "limit": 200, "offset": len(rows)})
        try:
            with urlopen(Request(f"{origin}/rest/v1/{table}?{query}", headers=headers), timeout=15) as reply:
                page = json.load(reply, parse_float=Decimal)
        except (URLError, OSError, ValueError):
            raise SupabaseUnavailable(f"Unable to read Supabase table {table}") from None
        if not isinstance(page, list):
            raise SupabaseUnavailable(f"Unexpected response from Supabase table {table}")
        if not page:
            break
        rows.extend(page)
    if not rows:
        raise SupabaseUnavailable(f"No visible rows in Supabase {table}. Check table data and read permissions.")
    return rows


def identifier(value):
    if value is None or not str(value).strip():
        raise InventoryError("A shared record is missing an inventory ID")
    return str(value).strip()


def inventory_rows():
    return read_table("Inventory", INVENTORY_COLUMNS, "unique_id")


def post_shared_sale(order_id, status, lines):
    key = os.environ.get("TEAM_SUPABASE_SERVER_KEY", "")
    if not key.startswith("sb_secret_"):
        raise InventoryError("Configure TEAM_SUPABASE_SERVER_KEY in the sales sync backend")
    try:
        origin = supabase_origin()
    except SupabaseUnavailable as error:
        raise InventoryError(str(error)) from None
    payload = {"p_order_id": order_id, "p_status": status, "p_lines": lines}
    request = Request(
        f"{origin}/rest/v1/rpc/cafe_inventory_post_sale",
        data=json.dumps(payload).encode("utf-8"),
        headers={"apikey": key, "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=15) as reply:
            result = json.load(reply)
    except HTTPError as error:
        try:
            detail = json.load(error)
        except ValueError:
            detail = {}
        if isinstance(detail, dict) and detail.get("code") == "P0001":
            raise InventoryError(detail.get("message", "Shared inventory rejected the order")) from None
        raise InventoryError("Shared write failed. Check the SQL function and backend permissions.") from None
    except (URLError, OSError, ValueError):
        raise InventoryError("Shared write result unavailable. Retry with the same order ID.") from None
    if not isinstance(result, dict) or result.get("status") not in {"posted", "replayed", "skipped"}:
        raise InventoryError("Unexpected shared write result. Retry with the same order ID.")
    return result


def write_csv(path, headers, rows):
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(headers)
        writer.writerows(rows)


def shelf_days(row):
    text = (row["shelf_life_text"] or "").strip()
    if text:
        return text if re.fullmatch(r"\d+ days?", text) else ""
    days = row["shelf_life_days"]
    return f"{days} days" if days is not None else ""


@contextmanager
def planning_snapshot():
    inventory = inventory_rows()
    recipes = read_table("Recipes_top18", RECIPE_COLUMNS, "item_name,ingredient_id,usage_unit,qty_per_item")
    materials = []
    stock = []
    for row in inventory:
        material_id = identifier(row["unique_id"])
        policy = row["replenishment_model"]
        materials.append((material_id, row["ingredient_name"], row["unit"], row["pack_qty"],
                          row["lead_time_days"], shelf_days(row), policy_label(policy)))
        if row["current_stock"] is not None:
            stock.append((material_id, row["current_stock"]))
    if len({row[0] for row in materials}) != len(materials):
        raise SupabaseUnavailable("Duplicate unique_id in Supabase Inventory")
    lines = [(row["item_name"], identifier(row["ingredient_id"]), row["qty_per_item"], row["usage_unit"])
             for row in recipes]
    missing = sorted({row[1] for row in lines} - {row[0] for row in materials})
    if missing:
        raise SupabaseUnavailable("Recipes_top18 ingredient_id values missing from Inventory: " + ", ".join(missing))

    with TemporaryDirectory(prefix="cafe-planning-") as directory:
        root = Path(directory)
        db, master, bom, counts = (root / name for name in ("snapshot.db", "materials.csv", "bom.csv", "stock.csv"))
        write_csv(master, ("Material ID", "Item Name", "Base Unit", "Pack Qty", "Lead Time Days",
                           "Shelf Life", "Recommended Inventory Policy"), materials)
        write_csv(bom, ("Menu Item Name", "Material ID", "Usage Amount", "Unit"), lines)
        write_csv(counts, ("material_id", "quantity"), stock)
        initialize(db)
        load_catalog(db, master, bom)
        load_opening_stock(db, counts)
        yield db, master
