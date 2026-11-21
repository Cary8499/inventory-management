"""Calculate read-only replenishment advice using the active cafe catalog."""

import argparse
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json
from pathlib import Path
import re
import sqlite3
import sys

from inventory import InventoryError, csv_rows, decimal_quantity, quantity_in_base_unit, transaction


STRATEGIES = {
    "Continuous Review (ROP)": "rop",
    "Periodic Review (P-Model)": "periodic",
    "Visual Red Line": "red_line",
    "Visual Two-Bin": "two_bin",
}


def forecast_requirements(connection, menu_forecast):
    demand = defaultdict(Decimal)
    problems = {}
    for item, raw_quantity in menu_forecast.items():
        quantity = decimal_quantity(raw_quantity)
        rows = connection.execute(
            """SELECT r.*, m.unit AS base_unit FROM recipe r
               JOIN material m ON m.id = r.material_id WHERE r.item = ?""",
            (item,),
        ).fetchall()
        if not rows:
            raise InventoryError(f"No BOM for forecast menu item: {item}")
        for row in rows:
            material = row["material_id"]
            if not quantity:
                demand.setdefault(material, Decimal(0))
                continue
            try:
                demand[material] += quantity_in_base_unit(
                    quantity * Decimal(row["amount"]), row["unit"], row["base_unit"], material
                )
            except InventoryError as error:
                problems[material] = str(error)
    return demand, problems


def policy_days(value):
    match = re.fullmatch(r"(\d+)(?:\s*-\s*\d+)?\s+days?(?:\s+\(.*\))?", value.strip())
    return int(match[1]) if match else None


def evaluate_material(result, row, settings, daily, as_of):
    strategy = result["strategy"]
    pack = decimal_quantity(settings.get("pack_quantity", row.get("Pack Qty", "")))
    if not pack:
        raise InventoryError("Pack quantity must be positive")
    if result["on_hand"] is None:
        raise InventoryError("Opening stock missing")
    on_hand = Decimal(result["on_hand"])
    on_order = decimal_quantity(settings.get("on_order", 0))
    position = on_hand + on_order
    lead = decimal_quantity(settings.get("lead_time_days", row.get("Lead Time Days", "")))
    result.update(on_order=str(on_order), inventory_position=str(position))
    if daily is not None:
        result["daily_demand"] = str(daily)

    if strategy in {"rop", "periodic"}:
        if daily is None:
            raise InventoryError("Daily demand missing")
        safety = (decimal_quantity(settings["safety_stock"]) if "safety_stock" in settings
                  else daily * decimal_quantity(settings["safety_stock_days"]))
        if strategy == "rop":
            cycle = decimal_quantity(settings["order_cycle_days"])
            if not cycle:
                raise InventoryError("Order cycle must be positive")
            threshold = daily * lead + safety
            target = threshold + daily * cycle
            triggered = position <= threshold
            result["reorder_point"] = str(threshold)
        else:
            review_date = settings["next_review_date"]
            if not isinstance(review_date, str):
                raise InventoryError("Next review date must be a YYYY-MM-DD string")
            next_review = date.fromisoformat(review_date)
            review_days = decimal_quantity(settings["review_interval_days"])
            if not review_days:
                raise InventoryError("Review interval must be positive")
            target = daily * (lead + review_days) + safety
            triggered = as_of >= next_review and position < target
            result["next_review_date"] = next_review.isoformat()
            if as_of < next_review:
                result["status"] = "review_not_due"
    else:
        threshold = (decimal_quantity(settings["red_line_quantity"]) if strategy == "red_line"
                     else decimal_quantity(settings.get("bin_quantity", pack)))
        if not threshold:
            raise InventoryError("Visual trigger quantity must be positive")
        suggested_top_up = pack if strategy == "red_line" else threshold
        target = threshold + suggested_top_up
        triggered = on_hand <= threshold
        result["visual_trigger_quantity"] = str(threshold)

    result["target_quantity"] = str(target)
    if not triggered or position >= target:
        return
    packs = ((target - position) / pack).to_integral_value(rounding=ROUND_CEILING)
    shelf = settings.get("shelf_life_days", policy_days(row.get("Shelf Life", "")))
    if shelf is not None and daily is not None and daily > 0:
        shelf_demand = daily * decimal_quantity(shelf)
        expected_at_receipt = max(Decimal(0), position - daily * lead)
        cap = max(Decimal(0), shelf_demand - expected_at_receipt)
        allowed_packs = (cap / pack).to_integral_value(rounding=ROUND_FLOOR)
        if allowed_packs < packs:
            packs = allowed_packs
            result["shelf_life_limited"] = True
    if packs:
        result.update(status="reorder", order_packs=int(packs), order_quantity=str(packs * pack))
    else:
        result["status"] = "pack_exceeds_shelf_life_limit"


def plan_replenishment(database, materials_csv, settings, as_of):
    """Return advice in inventory units for each material in the supplied cafe master."""
    if not isinstance(settings, dict):
        raise InventoryError("Settings must be a JSON object")
    sections = {key: settings.get(key, {}) for key in ("defaults", "materials", "daily_menu_sales")}
    if any(not isinstance(section, dict) for section in sections.values()):
        raise InventoryError("defaults, materials, and daily_menu_sales must be JSON objects")
    rows = csv_rows(materials_csv)
    ids = [row["Material ID"].strip() for row in rows]
    if len(set(ids)) != len(ids):
        raise InventoryError("Duplicate material IDs in the master")
    overrides = sections["materials"]
    if any(not isinstance(override, dict) for override in overrides.values()):
        raise InventoryError("Each material override must be a JSON object")
    unknown = overrides.keys() - set(ids)
    if unknown:
        raise InventoryError(f"Unknown material overrides: {', '.join(sorted(unknown))}")
    with transaction(database) as connection:
        demand, problems = forecast_requirements(connection, sections["daily_menu_sales"])
        inventory = {row["id"]: row for row in connection.execute(
            """SELECT m.id, m.unit, s.quantity FROM material m
               LEFT JOIN stock s ON s.material_id = m.id"""
        )}
        results = []
        for material, row in zip(ids, rows):
            stock = inventory.get(material)
            policy = row.get("Recommended Inventory Policy", "").strip()
            parameters = {**sections["defaults"], **overrides.get(material, {})}
            strategy = parameters.get("strategy", STRATEGIES.get(policy))
            unit = row["Base Unit"].strip()
            result = {
                "material_id": material, "unit": unit, "strategy": strategy,
                "on_hand": stock["quantity"] if stock else None,
                "status": "no_reorder", "order_packs": 0, "order_quantity": "0",
            }
            try:
                if stock is None or stock["unit"] != unit:
                    raise InventoryError("Reload the catalog or migrate the inventory unit")
                if strategy not in STRATEGIES.values():
                    raise InventoryError(f"Unsupported or missing policy: {policy}")
                daily = demand.get(material)
                if "daily_demand" in parameters:
                    daily = decimal_quantity(parameters["daily_demand"])
                elif material in problems:
                    raise InventoryError(problems[material])
                evaluate_material(result, row, parameters, daily, as_of)
            except (ValueError, KeyError) as error:
                detail = f"Missing parameter: {error.args[0]}" if isinstance(error, KeyError) else str(error)
                result.update(status="needs_input", reason=detail)
            results.append(result)
    return {"as_of": as_of.isoformat(), "materials": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--materials", required=True)
    parser.add_argument("--settings", required=True)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    args = parser.parse_args()
    try:
        settings = json.loads(Path(args.settings).read_text(encoding="utf-8-sig"))
        print(json.dumps(plan_replenishment(args.db, args.materials, settings, args.as_of), indent=2))
    except (ValueError, OSError, KeyError, sqlite3.Error) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
