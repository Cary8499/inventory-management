"""Serve inventory balances and forecast-based replenishment evaluations."""

import argparse
import csv
from datetime import date
from decimal import Decimal
from functools import partial
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
import sqlite3

from inventory import InventoryError, decimal_quantity, required_text, transaction
from replenishment import STRATEGIES, configured_catalog, plan_replenishment
from stock_count import json_file
from supabase_catalog import SupabaseUnavailable, identifier, inventory_rows, planning_snapshot


def stock_snapshot(database, catalog):
    with transaction(database) as connection:
        balances = {row["id"]: row for row in connection.execute(
            """SELECT m.id, m.name, m.unit, s.quantity FROM material m
               LEFT JOIN stock s ON s.material_id = m.id"""
        )}
        rows = []
        for material_id, (material, _, strategy) in catalog.items():
            balance = balances.get(material_id)
            unit = material["Base Unit"].strip()
            if balance is None or balance["unit"] != unit:
                raise InventoryError(f"Reload the catalog or migrate the inventory unit for {material_id}")
            rows.append({"material_id": material_id, "name": balance["name"],
                         "unit": unit, "on_hand": balance["quantity"], "strategy": strategy})
        return {"materials": rows}


def weekly_demand(payload, settings):
    if not isinstance(payload, dict):
        raise InventoryError("Forecast must be a JSON object")
    week = required_text(payload.get("week_start"), "week_start")
    start = date.fromisoformat(week)
    if start.weekday() != 0:
        raise InventoryError("week_start must be a Monday")
    text = required_text(payload.get("forecast_csv"), "forecast_csv")
    reader = csv.DictReader(StringIO(text.lstrip("\ufeff")))
    if not {"week_start", "item", "forecast_qty"} <= set(reader.fieldnames or []):
        raise InventoryError("Forecast CSV requires week_start, item, and forecast_qty")
    mapping = settings.get("forecast_mapping", {})
    if not isinstance(mapping, dict):
        raise InventoryError("forecast_mapping must be an object")
    weekly = {}
    included = []
    excluded = []
    seen = set()
    for row in reader:
        if row["week_start"] != week:
            continue
        item = required_text(row["item"], "forecast item")
        if item in seen:
            raise InventoryError(f"Duplicate item for forecast week: {item}")
        seen.add(item)
        name = mapping.get(item, item)
        if name is None:
            excluded.append(item)
            continue
        name = required_text(name, "BOM item")
        weekly[name] = weekly.get(name, Decimal(0)) + decimal_quantity(row["forecast_qty"])
        included.append({"forecast_item": item, "bom_item": name})
    if not included:
        raise InventoryError("No in-scope forecast rows for the selected week")
    daily = {name: str((quantity / 7).quantize(Decimal("0.000000000001")))
             for name, quantity in weekly.items()}
    return start, daily, weekly, included, excluded


def evaluate_forecast(database, materials_csv, settings, payload):
    week, daily, weekly, included, excluded = weekly_demand(payload, settings)
    with transaction(database) as connection:
        bom = {row["item"] for row in connection.execute("SELECT DISTINCT item FROM recipe")}
    unknown = sorted(daily.keys() - bom)
    if unknown:
        raise InventoryError(f"Forecast items missing from BOM: {', '.join(unknown)}")
    result = plan_replenishment(
        database, materials_csv, {**settings, "daily_menu_sales": daily}, week,
        weekly_menu_sales=weekly,
    )
    return {**result, "week_start": week.isoformat(), "calendar_days": 7,
            "matched_items": included, "excluded_items": excluded,
            "alerts": [row for row in result["materials"] if row["status"] in
                       {"reorder", "pack_exceeds_shelf_life_limit"}]}


class InventoryHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, database, materials_csv, settings_file, token, **kwargs):
        self.database = database
        self.materials_csv = materials_csv
        self.settings_file = settings_file
        self.authorization = b"Bearer " + token.encode("utf-8")
        super().__init__(*args, **kwargs)

    timeout = 15

    def log_message(self, format, *args):
        pass

    def reply(self, code, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if code == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method):
        authorization = self.headers.get("Authorization", "").encode("utf-8")
        if not compare_digest(authorization, self.authorization):
            self.reply(401, {"error": "Valid bearer token required"})
            return
        endpoint = (method, self.path)
        if endpoint not in {("GET", "/v1/stock"), ("POST", "/v1/replenishment/evaluate")}:
            self.reply(404, {"error": "Unknown endpoint"})
            return
        try:
            settings = json_file(self.settings_file)
            if method == "GET":
                if self.database is None:
                    result = {"materials": [
                        {"material_id": identifier(row["unique_id"]), "name": row["ingredient_name"],
                         "unit": row["unit"], "on_hand": None if row["current_stock"] is None
                         else str(row["current_stock"]), "strategy": STRATEGIES.get(
                             row["replenishment_model"], row["replenishment_model"])}
                        for row in inventory_rows()
                    ]}
                else:
                    catalog, _ = configured_catalog(self.materials_csv, settings)
                    result = stock_snapshot(self.database, catalog)
            else:
                if self.headers.get_content_type() != "application/json":
                    self.reply(415, {"error": "Use application/json"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024 * 1024:
                    self.reply(413, {"error": "Supply a JSON body up to 1 MiB"})
                    return
                payload = json.loads(self.rfile.read(length))
                if self.database is None:
                    with planning_snapshot() as (database, materials_csv):
                        result = evaluate_forecast(database, materials_csv, settings, payload)
                else:
                    result = evaluate_forecast(self.database, self.materials_csv, settings, payload)
            self.reply(200, result)
        except SupabaseUnavailable as error:
            self.reply(503, {"error": str(error)})
        except (InventoryError, ValueError, csv.Error) as error:
            self.reply(422, {"error": str(error)})
        except (OSError, sqlite3.Error, KeyError):
            self.reply(503, {"error": "Inventory configuration or database is unavailable"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Explicitly use a local SQLite demo database")
    parser.add_argument("--materials", help="Material CSV for the local demo database")
    parser.add_argument("--settings", required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if bool(args.db) != bool(args.materials):
        parser.error("Use both --db and --materials for local mode, or neither for Supabase")
    token = os.environ.get("INVENTORY_API_TOKEN", "")
    if len(token) < 32 or not token.isascii() or any(char.isspace() for char in token):
        parser.error("Set INVENTORY_API_TOKEN to a random ASCII token of at least 32 characters")
    handler = partial(InventoryHandler, database=args.db, materials_csv=args.materials,
                      settings_file=args.settings, token=token)
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        print(f"Inventory API listening on http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
