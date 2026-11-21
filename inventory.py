"""SQLite inventory and fulfillment for the cafe."""

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS material (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, unit TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recipe (
    item TEXT NOT NULL, material_id TEXT NOT NULL REFERENCES material(id),
    amount TEXT NOT NULL, unit TEXT NOT NULL, PRIMARY KEY (item, material_id)
);
CREATE TABLE IF NOT EXISTS stock (
    material_id TEXT PRIMARY KEY REFERENCES material(id), quantity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sale (
    source TEXT NOT NULL, order_id TEXT NOT NULL, payload TEXT NOT NULL,
    result TEXT NOT NULL, posted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source, order_id)
);
CREATE TABLE IF NOT EXISTS stock_count (
    source TEXT NOT NULL, count_id TEXT NOT NULL, payload TEXT NOT NULL,
    result TEXT NOT NULL, posted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source, count_id)
);
"""


class InventoryError(ValueError):
    pass


@contextmanager
def transaction(database):
    connection = sqlite3.connect(database, timeout=15, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        with connection, localcontext() as context:
            context.prec = 50
            yield connection
    finally:
        connection.close()


def initialize(database):
    with transaction(database) as connection:
        for statement in SCHEMA.strip().rstrip(";").split(";"):
            connection.execute(statement)


def csv_rows(path):
    content = Path(path).read_bytes()
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        decoded = content.decode("cp1252")
    return list(csv.DictReader(decoded.splitlines(keepends=True)))


def decimal_quantity(value):
    try:
        quantity = Decimal(str(value))
    except InvalidOperation as error:
        raise InventoryError("Invalid material quantity") from error
    if (not quantity.is_finite() or quantity < 0 or quantity > 10**15
            or quantity.as_tuple().exponent < -12):
        raise InventoryError("Quantity must be nonnegative, at most 10^15, with up to 12 decimal places")
    return quantity


def load_catalog(database, materials_csv, recipes_csv):
    materials = csv_rows(materials_csv)
    recipes = csv_rows(recipes_csv)
    with transaction(database) as connection:
        for row in materials:
            material_id = row["Material ID"].strip()
            unit = row["Base Unit"].strip()
            existing = connection.execute(
                "SELECT unit FROM material WHERE id = ?", (material_id,)
            ).fetchone()
            if existing and existing["unit"] != unit:
                raise InventoryError(f"Base unit change requires migration: {material_id}")
            connection.execute(
                """INSERT INTO material VALUES (?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET name = excluded.name""",
                (material_id, row["Item Name"].strip(), unit),
            )
        connection.execute("DELETE FROM recipe")
        for row in recipes:
            amount = decimal_quantity(row["Usage Amount"])
            if not amount:
                raise InventoryError("Recipe amount must be positive")
            connection.execute(
                "INSERT INTO recipe VALUES (?, ?, ?, ?)",
                (row["Menu Item Name"].strip(), row["Material ID"].strip(),
                 str(amount), row["Unit"].strip()),
            )
    return {"material_rows": len(materials), "recipe_rows": len(recipes)}


def load_opening_stock(database, stock_csv):
    rows = csv_rows(stock_csv)
    with transaction(database) as connection:
        for row in rows:
            connection.execute(
                "INSERT INTO stock VALUES (?, ?)",
                (row["material_id"].strip(), str(decimal_quantity(row["quantity"]))),
            )
    return {"stock_rows": len(rows)}


def quantity_in_base_unit(amount, unit, base_unit, material_id):
    if unit == base_unit:
        return amount
    if (unit, base_unit) == ("oz", "lb"):
        return amount / 16
    if (unit, base_unit) == ("lb", "oz"):
        return amount * 16
    raise InventoryError(f"Unsupported unit conversion for {material_id}: {unit} to {base_unit}")


def required_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise InventoryError(f"{field} must be a nonempty string")
    return value.strip()


def post_sale(database, order):
    if not isinstance(order, dict):
        raise InventoryError("Order must be a JSON object")
    source = required_text(order.get("source"), "source")
    order_id = required_text(order.get("order_id"), "order_id")
    lines = order.get("lines")
    if not isinstance(lines, list) or not lines:
        raise InventoryError("lines must be a nonempty array")
    items = Counter()
    for line in lines:
        if not isinstance(line, dict):
            raise InventoryError("Each line must be an object")
        item = required_text(line.get("menu_item"), "menu_item")
        quantity = line.get("quantity")
        if type(quantity) is not int or quantity <= 0:
            raise InventoryError("Order quantities must be positive integers")
        items[item] += quantity
        if items[item] > 10**9:
            raise InventoryError("Total units per menu item exceed 10^9")
    payload = json.dumps(dict(items), sort_keys=True)
    with transaction(database) as connection:
        previous = connection.execute(
            "SELECT payload, result FROM sale WHERE source = ? AND order_id = ?",
            (source, order_id),
        ).fetchone()
        if previous:
            if previous["payload"] != payload:
                raise InventoryError("Order ID already posted with different items or quantities")
            return {**json.loads(previous["result"]), "replayed": True}

        demand = Counter()
        units = {}
        for item, count in items.items():
            recipe = connection.execute(
                """SELECT r.*, m.unit AS base_unit FROM recipe r
                   JOIN material m ON m.id = r.material_id WHERE r.item = ?""",
                (item,),
            ).fetchall()
            if not recipe:
                raise InventoryError(f"No BOM for menu item: {item}")
            for row in recipe:
                material_id = row["material_id"]
                units[material_id] = row["base_unit"]
                demand[material_id] += quantity_in_base_unit(
                    Decimal(row["amount"]) * count, row["unit"],
                    row["base_unit"], material_id,
                )
        movements = []
        for material_id, required in sorted(demand.items()):
            stock = connection.execute(
                "SELECT quantity FROM stock WHERE material_id = ?", (material_id,)
            ).fetchone()
            if stock is None:
                raise InventoryError(f"Opening stock missing for {material_id}")
            remaining = Decimal(stock["quantity"]) - required
            if remaining < 0:
                raise InventoryError(
                    f"Insufficient stock for {material_id}: "
                    f"need {required}, have {stock['quantity']} {units[material_id]}"
                )
            connection.execute(
                "UPDATE stock SET quantity = ? WHERE material_id = ?",
                (str(remaining), material_id),
            )
            movements.append({
                "material_id": material_id, "unit": units[material_id],
                "deducted": str(required), "balance_after": str(remaining),
            })
        result = {"source": source, "order_id": order_id, "movements": movements}
        connection.execute(
            "INSERT INTO sale (source, order_id, payload, result) VALUES (?, ?, ?, ?)",
            (source, order_id, payload, json.dumps(result)),
        )
        return {**result, "replayed": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="inventory.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    catalog = commands.add_parser("load-catalog")
    catalog.add_argument("materials")
    catalog.add_argument("recipes")
    commands.add_parser("load-stock").add_argument("csv")
    commands.add_parser("post-sale").add_argument("json", help="Order file or - for stdin")
    commands.add_parser("stock")
    args = parser.parse_args()
    try:
        if args.command == "init":
            initialize(args.db)
            result = {"initialized": True}
        elif args.command == "load-catalog":
            result = load_catalog(args.db, args.materials, args.recipes)
        elif args.command == "load-stock":
            result = load_opening_stock(args.db, args.csv)
        elif args.command == "post-sale":
            raw = sys.stdin.read() if args.json == "-" else Path(args.json).read_text(encoding="utf-8-sig")
            result = post_sale(args.db, json.loads(raw))
        else:
            with transaction(args.db) as connection:
                result = [dict(row) for row in connection.execute(
                    """SELECT m.id AS material_id, m.name, m.unit, s.quantity
                       FROM material m LEFT JOIN stock s ON s.material_id = m.id
                       ORDER BY m.id"""
                )]
    except (ValueError, OSError, KeyError, sqlite3.Error) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
