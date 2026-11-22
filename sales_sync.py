"""Preview or import completed orders from the new-sales API."""

import argparse
from contextlib import nullcontext
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from inventory import InventoryError, post_sale, quantity_in_base_unit, required_text, transaction
from supabase_catalog import planning_snapshot, post_shared_sale


SOURCE = "new-sales"
PENDING = {"New", "Preparing", "Ready"}


def read_api(action, **options):
    origin = os.environ.get("NEW_SALES_URL", "").rstrip("/")
    public_key = os.environ.get("NEW_SALES_PUBLISHABLE_KEY")
    read_key = os.environ.get("NEW_SALES_READ_KEY", "")
    url = urlsplit(origin)
    if (url.scheme != "https" or not url.hostname or url.netloc != url.hostname
            or url.path or url.query or url.fragment or not public_key
            or not read_key.startswith("ck_r_")):
        raise InventoryError("Set NEW_SALES_URL, NEW_SALES_PUBLISHABLE_KEY, and a ck_r_ read key")
    request = Request(
        origin + "/rest/v1/rpc/cafe_api",
        data=json.dumps({"payload": {"key": read_key, "action": action, **options}}).encode("utf-8"),
        headers={"apikey": public_key, "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=15) as response:
            result = json.load(response)
    except (URLError, TimeoutError, ValueError):
        raise InventoryError("Could not read the new-sales API") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise InventoryError("The new-sales API rejected the request. Verify the read key and endpoint.")
    return result


def bom_names(database):
    with transaction(database) as connection:
        recipes = {}
        for row in connection.execute(
            """SELECT r.*, m.unit AS base_unit FROM recipe r
               JOIN material m ON m.id = r.material_id"""
        ):
            if row["item"] not in recipes:
                recipes[row["item"]] = None
            try:
                quantity_in_base_unit(Decimal(row["amount"]), row["unit"], row["base_unit"], row["material_id"])
            except InventoryError as error:
                recipes[row["item"]] = str(error)
        return recipes


def match_name(item, mapping, recipes):
    name = mapping.get(item, item)
    if name not in recipes:
        raise InventoryError(f"No inventory BOM match for {item}. Configure an exact mapping.")
    if recipes[name]:
        raise InventoryError(f"{name}: {recipes[name]}")
    return name


def order_payload(order, mapping, recipes):
    lines = order.get("items")
    if not isinstance(lines, list) or not lines:
        raise InventoryError("Completed order has no detailed items")
    normalized = []
    for line in lines:
        if not isinstance(line, dict):
            raise InventoryError("Invalid order item")
        item = required_text(line.get("item"), "item")
        if str(line.get("note") or "").strip():
            raise InventoryError(f"Review the item note for {item} before posting this order")
        quantity = line.get("qty")
        if type(quantity) is not int or quantity <= 0:
            raise InventoryError(f"Invalid quantity for {item}")
        normalized.append({"menu_item": match_name(item, mapping, recipes), "quantity": quantity})
    return {"source": SOURCE, "order_id": order["id"], "lines": normalized}


def page_orders(page, after):
    if not isinstance(page, dict) or page.get("ok") is not True:
        raise InventoryError("Expected a successful new-sales order response")
    orders, next_after, more = page.get("orders"), page.get("nextAfter"), page.get("more")
    if not isinstance(orders, list) or type(next_after) is not int or type(more) is not bool:
        raise InventoryError("Invalid new-sales order page")
    previous = after
    seen = set()
    for order in orders:
        if not isinstance(order, dict):
            raise InventoryError("Invalid new-sales order")
        version = order.get("version")
        identity = required_text(order.get("id"), "order ID")
        if (type(version) is not int or version <= previous or version > next_after
                or identity != order["id"] or identity in seen):
            raise InventoryError("Invalid order ID or version sequence")
        seen.add(identity)
        previous = version
    if (next_after < after or (orders and previous != next_after)
            or (more and not orders)):
        raise InventoryError("Invalid new-sales pagination cursor")
    return orders, next_after, more


def process_page(database, page, after, mapping, apply=False, shared=False):
    orders, next_after, more = page_orders(page, after)
    recipes = bom_names(database)
    with transaction(database) as connection:
        posted = set() if shared else {row["order_id"] for row in connection.execute(
            "SELECT order_id FROM sale WHERE source = ?", (SOURCE,)
        )}
    results = []
    cursor = after
    for order in orders:
        identity, status = order["id"], order.get("status")
        row = {"order_id": identity, "version": order["version"]}
        try:
            if status in PENDING or status == "Cancelled":
                if identity in posted:
                    raise InventoryError("Previously posted order changed status. Reconcile the original deduction.")
                if shared and apply:
                    post_shared_sale(identity, status, [])
                row["status"] = "skipped"
                row["sales_status"] = status
            elif status == "Completed":
                payload = order_payload(order, mapping, recipes)
                row["lines"] = payload["lines"]
                if apply:
                    if shared:
                        row.update(post_shared_sale(identity, status, payload["lines"]))
                    else:
                        result = post_sale(database, payload)
                        row.update(status="replayed" if result["replayed"] else "posted",
                                   movements=result["movements"])
                else:
                    row["status"] = "matched"
            else:
                raise InventoryError("Unknown order status")
        except InventoryError as error:
            row.update(status="needs_review", reason=str(error))
        results.append(row)
        if row["status"] == "needs_review" and apply:
            break
        cursor = order["version"]
    blocked = apply and bool(results) and results[-1]["status"] == "needs_review"
    return {"mode": "apply" if apply else "preview", "after": after,
            "next_after": cursor if blocked else next_after, "more": more or blocked,
            "blocked": blocked, "orders": results}


def check_menu(database, response, mapping):
    recipes = bom_names(database)
    results = []
    for item in response["items"]:
        name = required_text(item.get("item"), "item")
        try:
            results.append({"item": name, "bom_item": match_name(name, mapping, recipes),
                            "status": "matched"})
        except InventoryError as error:
            results.append({"item": name, "status": "needs_review", "reason": str(error)})
    return {"items": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Use a local SQLite database. Omit for shared Supabase.")
    parser.add_argument("--mapping", help="JSON object mapping exact sales names to inventory BOM names")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-menu")
    orders = commands.add_parser("orders")
    orders.add_argument("--after", type=int, required=True)
    orders.add_argument("--file", help="Use a saved new-sales API page")
    orders.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        mapping = json.loads(Path(args.mapping).read_text(encoding="utf-8-sig")) if args.mapping else {}
        if not isinstance(mapping, dict) or any(not isinstance(value, str) for value in mapping.values()):
            raise InventoryError("Mapping must be a JSON object with string values")
        with (nullcontext((args.db, None)) if args.db else planning_snapshot()) as (database, _):
            if args.command == "check-menu":
                result = check_menu(database, read_api("menu"), mapping)
            else:
                if args.after < 0:
                    raise InventoryError("--after must be nonnegative")
                page = (json.loads(Path(args.file).read_text(encoding="utf-8-sig")) if args.file
                        else read_api("orders", after=args.after, detail=True, limit=100))
                result = process_page(database, page, args.after, mapping, args.apply, shared=not args.db)
        print(json.dumps(result, indent=2))
        return int(result.get("blocked", False))
    except (ValueError, OSError, KeyError, sqlite3.Error) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
