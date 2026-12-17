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
    "Make to Order (MTO)": "mto",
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


def evaluate_rop(result, row, settings, daily):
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
    if daily is None:
        raise InventoryError("Daily demand missing")
    safety = (decimal_quantity(settings["safety_stock"]) if "safety_stock" in settings
              else daily * decimal_quantity(settings["safety_stock_days"]))
    cycle = decimal_quantity(settings["order_cycle_days"])
    if not cycle:
        raise InventoryError("Order cycle must be positive")
    threshold = daily * lead + safety
    target = threshold + daily * cycle
    result.update(daily_demand=str(daily), reorder_point=str(threshold), target_quantity=str(target))
    if position > threshold or position >= target:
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


def configured_catalog(materials_csv, settings):
    if not isinstance(settings, dict):
        raise InventoryError("Settings must be a JSON object")
    sections = {key: settings.get(key, {}) for key in ("defaults", "materials", "daily_menu_sales")}
    if any(not isinstance(section, dict) for section in sections.values()):
        raise InventoryError("defaults, materials, and daily_menu_sales must be JSON objects")
    rows = csv_rows(materials_csv)
    catalog = {row["Material ID"].strip(): row for row in rows}
    if len(catalog) != len(rows):
        raise InventoryError("Duplicate material IDs in the master")
    overrides = sections["materials"]
    if any(not isinstance(override, dict) for override in overrides.values()):
        raise InventoryError("Each material override must be a JSON object")
    unknown = overrides.keys() - catalog.keys()
    if unknown:
        raise InventoryError(f"Unknown material overrides: {', '.join(sorted(unknown))}")
    configured = {}
    for material, row in catalog.items():
        params = {**sections["defaults"], **overrides.get(material, {})}
        policy = row.get("Recommended Inventory Policy", "").strip()
        strategy = params.get("strategy", STRATEGIES.get(policy))
        configured[material] = (row, params, strategy)
    return configured, sections["daily_menu_sales"]


def plan_replenishment(database, materials_csv, settings, as_of, weekly_menu_sales=None):
    """Return ROP advice and identify materials assigned to physical checks."""
    catalog, menu_forecast = configured_catalog(materials_csv, settings)
    with transaction(database) as connection:
        demand, problems = forecast_requirements(connection, menu_forecast)
        weekly_demand, weekly_problems = ({}, {}) if weekly_menu_sales is None else (
            forecast_requirements(connection, weekly_menu_sales)
        )
        inventory = {row["id"]: row for row in connection.execute(
            """SELECT m.id, m.unit, s.quantity FROM material m
               LEFT JOIN stock s ON s.material_id = m.id"""
        )}
        results = []
        for material, (row, parameters, strategy) in catalog.items():
            stock = inventory.get(material)
            unit = row["Base Unit"].strip()
            result = {
                "material_id": material, "unit": unit, "strategy": strategy,
                "on_hand": stock["quantity"] if stock else None,
                "status": "no_reorder", "order_packs": 0, "order_quantity": "0",
            }
            if material in weekly_problems:
                result["projection_error"] = weekly_problems[material]
            elif material in weekly_demand:
                consumption = weekly_demand[material]
                result["forecast_consumption"] = str(consumption)
                if result["on_hand"] is not None:
                    result["projected_on_hand"] = str(Decimal(result["on_hand"]) - consumption)
            try:
                if stock is None or stock["unit"] != unit:
                    raise InventoryError("Reload the catalog or migrate the inventory unit")
                if strategy == "periodic":
                    result["status"] = "check_on_physical_count"
                elif strategy in {"red_line", "two_bin"}:
                    result["status"] = "employee_visual_check"
                elif strategy == "mto":
                    result["status"] = "made_to_order"
                elif strategy == "rop":
                    daily = demand.get(material)
                    if "daily_demand" in parameters:
                        daily = decimal_quantity(parameters["daily_demand"])
                    elif material in problems:
                        raise InventoryError(problems[material])
                    evaluate_rop(result, row, parameters, daily)
                else:
                    raise InventoryError("Unsupported or missing inventory policy")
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
