"""Record physical counts and prepare count previews from Potato Scan."""

import argparse
from collections import defaultdict
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from inventory import InventoryError, decimal_quantity, required_text, transaction
from replenishment import configured_catalog


def json_file(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"), parse_float=Decimal)


def current_stock(connection, material_id, unit):
    row = connection.execute(
        """SELECT m.unit, s.quantity FROM material m
           LEFT JOIN stock s ON s.material_id = m.id WHERE m.id = ?""",
        (material_id,),
    ).fetchone()
    if row is None or row["unit"] != unit:
        raise InventoryError(f"Load the catalog and verify the inventory unit for {material_id}")
    return row["quantity"]


def count_quantity(value):
    return format(decimal_quantity(value).normalize(), "f")


def post_count(database, materials_csv, settings, count):
    """Replace counted balances and record low-stock alerts in one transaction."""
    catalog, _ = configured_catalog(materials_csv, settings)
    if not isinstance(count, dict):
        raise InventoryError("Count must be a JSON object")
    source = required_text(count.get("source"), "source")
    if source not in {"manual", "stock-scanner"}:
        raise InventoryError("source must be manual or stock-scanner")
    count_id = required_text(count.get("count_id"), "count_id")
    raw_lines = count.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise InventoryError("lines must be a nonempty array")
    lines = {}
    for line in raw_lines:
        if not isinstance(line, dict):
            raise InventoryError("Each count line must be an object")
        material_id = required_text(line.get("material_id"), "material_id")
        if material_id in lines:
            raise InventoryError(f"Duplicate count for {material_id}")
        entry = {"unit": required_text(line.get("unit"), "unit"),
                 "quantity": count_quantity(line.get("quantity"))}
        if source == "stock-scanner" and "expected_quantity" not in line:
            raise InventoryError("Scanner counts require an expected_quantity from a preview")
        if "expected_quantity" in line:
            expected = line["expected_quantity"]
            if expected is not None and not isinstance(expected, str):
                raise InventoryError("expected_quantity must be the balance string from the preview or null")
            entry["expected_quantity"] = expected
        lines[material_id] = entry
    payload = json.dumps(lines, sort_keys=True)

    with transaction(database) as connection:
        previous = connection.execute(
            "SELECT payload, result FROM stock_count WHERE source = ? AND count_id = ?",
            (source, count_id),
        ).fetchone()
        if previous:
            if previous["payload"] != payload:
                raise InventoryError("Count ID already posted with different data")
            return {**json.loads(previous["result"]), "replayed": True}

        balances = []
        alerts = []
        for material_id, line in sorted(lines.items()):
            if material_id not in catalog:
                raise InventoryError(f"Unknown active material: {material_id}")
            row, parameters, strategy = catalog[material_id]
            unit = line["unit"]
            if unit != row["Base Unit"].strip():
                raise InventoryError(f"Count must use the base unit for {material_id}")
            before = current_stock(connection, material_id, unit)
            if "expected_quantity" in line and before != line["expected_quantity"]:
                raise InventoryError(f"Stock changed since preview for {material_id}. Count again.")
            quantity = line["quantity"]
            connection.execute(
                """INSERT INTO stock VALUES (?, ?)
                   ON CONFLICT(material_id) DO UPDATE SET quantity = excluded.quantity""",
                (material_id, quantity),
            )
            balance = {"material_id": material_id, "unit": unit,
                       "previous_quantity": before, "counted_quantity": quantity}
            if strategy == "periodic":
                if "count_threshold" not in parameters:
                    balance["alert_status"] = "threshold_missing"
                else:
                    threshold = count_quantity(parameters["count_threshold"])
                    low = Decimal(quantity) < Decimal(threshold)
                    balance.update(count_threshold=threshold,
                                   alert_status="below_threshold" if low else "at_or_above_threshold")
                    if low:
                        alerts.append({"material_id": material_id, "unit": unit,
                                       "counted_quantity": quantity, "threshold": threshold})
            balances.append(balance)
        result = {"source": source, "count_id": count_id, "balances": balances, "alerts": alerts}
        connection.execute(
            "INSERT INTO stock_count (source, count_id, payload, result) VALUES (?, ?, ?, ?)",
            (source, count_id, payload, json.dumps(result)),
        )
        return {**result, "replayed": False}


def scanner_product(barcode):
    url = os.environ.get("STOCK_SCANNER_URL", "").rstrip("/")
    publishable_key = os.environ.get("STOCK_SCANNER_PUBLISHABLE_KEY")
    api_key = os.environ.get("STOCK_SCANNER_READ_KEY")
    endpoint = urlsplit(url)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username
            or endpoint.password or endpoint.path or endpoint.query or endpoint.fragment
            or not publishable_key or not api_key):
        raise InventoryError("Set the scanner HTTPS origin, publishable key, and read-only API key")
    payload = {"payload": {"key": api_key, "action": "product", "barcode": barcode}}
    request = Request(
        url + "/rest/v1/rpc/potato_api", data=json.dumps(payload).encode("utf-8"),
        headers={"apikey": publishable_key, "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=15) as response:
            result = json.load(response, parse_float=Decimal)
    except (URLError, TimeoutError, ValueError):
        raise InventoryError(f"Could not read stock-scanner product {barcode}") from None
    if (not isinstance(result, dict) or result.get("ok") is not True
            or not isinstance(result.get("item"), dict)):
        raise InventoryError(f"Stock scanner rejected product lookup for {barcode}")
    return result["item"]


def preview_scanner_count(database, materials_csv, settings, count_id, mapping):
    """Translate confirmed scanner stock totals into an unapplied count document."""
    catalog, _ = configured_catalog(materials_csv, settings)
    if not isinstance(mapping, dict) or not mapping:
        raise InventoryError("Scanner mapping must be a nonempty object keyed by barcode")
    products = []
    mapped = {}
    for barcode, entry in mapping.items():
        if not isinstance(entry, dict):
            raise InventoryError("Each scanner mapping must be an object")
        material_id = required_text(entry.get("material_id"), "material_id")
        if material_id not in catalog:
            raise InventoryError(f"Unknown active material: {material_id}")
        factor = decimal_quantity(entry.get("base_units_per_scanner_unit"))
        if not factor:
            raise InventoryError(f"Scanner conversion factor must be positive for {barcode}")
        mapped[barcode] = (material_id, factor)
    lines = {}
    with transaction(database) as connection:
        for material_id, _ in mapped.values():
            unit = catalog[material_id][0]["Base Unit"].strip()
            lines[material_id] = {"material_id": material_id, "unit": unit,
                                  "expected_quantity": current_stock(connection, material_id, unit)}
    totals = defaultdict(Decimal)
    canonical_barcodes = set()
    for barcode, (material_id, factor) in mapped.items():
        item = scanner_product(barcode)
        canonical = required_text(item.get("barcode"), "scanner barcode")
        if canonical in canonical_barcodes:
            raise InventoryError(f"Duplicate scanner product in mapping: {canonical}")
        canonical_barcodes.add(canonical)
        on_hand = decimal_quantity(item.get("on_hand"))
        totals[material_id] += on_hand * factor
        products.append({"barcode": canonical, "material_id": material_id,
                         "scanner_on_hand": str(on_hand), "updated_at": item.get("updated_at")})
    for material_id, line in lines.items():
        line["quantity"] = count_quantity(totals[material_id])
    return {"source": "stock-scanner", "count_id": count_id,
            "lines": list(lines.values()), "scanner_products": products}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--materials", required=True)
    parser.add_argument("--settings", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    manual = commands.add_parser("manual", help="Submit a staff-entered count")
    manual.add_argument("count_id")
    manual.add_argument("material_id")
    manual.add_argument("quantity")
    manual.add_argument("unit")
    commands.add_parser("submit", help="Submit a reviewed JSON count").add_argument("file")
    scanner = commands.add_parser("scanner-preview", help="Read scanner totals without updating stock")
    scanner.add_argument("count_id")
    scanner.add_argument("mapping")
    args = parser.parse_args()
    try:
        settings = json_file(args.settings)
        if args.command == "scanner-preview":
            result = preview_scanner_count(
                args.db, args.materials, settings, args.count_id, json_file(args.mapping)
            )
        else:
            count = json_file(args.file) if args.command == "submit" else {
                "source": "manual", "count_id": args.count_id, "lines": [
                    {"material_id": args.material_id, "quantity": args.quantity, "unit": args.unit}
                ],
            }
            result = post_count(args.db, args.materials, settings, count)
        print(json.dumps(result, indent=2))
    except (ValueError, OSError, KeyError, sqlite3.Error) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
