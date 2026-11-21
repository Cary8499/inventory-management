# Cafe Inventory Management

Convert completed cafe sales into raw-material requirements, deduct the quantities from SQLite inventory, and record the deductions. The project requires Python 3.8 or later and uses the standard library.

## Local demo

Run these commands from the repository directory with a fresh demo database.

```powershell
python inventory.py --db demo.sqlite3 init
python inventory.py --db demo.sqlite3 load-catalog examples/materials.csv examples/recipes.csv
python inventory.py --db demo.sqlite3 load-stock examples/opening-stock.csv
python inventory.py --db demo.sqlite3 post-sale examples/order.json
python inventory.py --db demo.sqlite3 stock
```

For real sales, initialize a separate database and pass the team-maintained `cafe_raw_material_master.csv` and `cafe_recipe_bom.csv` to `load-catalog`. The cafe master retains materials used by the cafe menu, along with cafe supplies and ingredients awaiting recipe mapping. Import physical counts as `material_id,quantity` in the material's `Base Unit`. The `load-stock` command adds opening balances only. If a balance already exists for any row in the file, the import rolls back. Materials awaiting a physical count show a `null` balance.

## Sales integration

Submit one completed order at a time. Use `post-sale` with a JSON file path or `-` for standard input, or call `inventory.post_sale(database, order_dict)` from Python. See the [sample order](examples/order.json).

| Field | Contract |
| --- | --- |
| `source` | Stable identifier for the sales system |
| `order_id` | Stable string identifier, unique within the source |
| `lines[].menu_item` | Case-sensitive match to the BOM's `Menu Item Name`. Map sales SKUs to these names if the upstream system uses SKUs. |
| `lines[].quantity` | Positive integer number of units sold |

The response returns each material's `material_id`, `unit`, `deducted`, and `balance_after`. Quantities are decimal strings. An equivalent order sent again with the same source and ID returns the original result with `replayed: true`. Reusing the same key with different items or quantities returns an error. On failure, the CLI exits with code 1 and writes a JSON error to standard error. The Python function raises an exception.

## Data model and deduction rules

- `material` stores material IDs, names, and inventory units. `recipe` stores each menu item's materials, quantities per serving, and recipe units.
- `stock` stores current material balances. `sale` stores posted orders and deduction details by source and order ID.
- Multiply each recipe quantity by the number of units sold, convert to the inventory unit, and sum the requirements by material ID across the order. For weights, 16 oz equals 1 lb.
- A single SQLite write transaction checks for repeats and commits the order and deductions. An unknown menu item, missing opening balance, insufficient stock, or unsupported unit conversion rolls back the whole order.
- Refunds, cancellations, replenishment, and count adjustments are outside the completed-sales interface.

## Replenishment planning

After running the sales demo, run the planner against the same database. The four example materials demonstrate the four policies using illustrative assumptions.

```powershell
python replenishment.py --db demo.sqlite3 --materials examples/materials.csv --settings examples/replenishment.json --as-of 2026-11-22
```

The planner reads the active BOM and current stock from SQLite, and policy, pack size, lead time, and shelf life from the supplied cafe material master. It returns suggested quantities in base units and whole supplier packs for the materials in that master. It leaves inventory and purchase orders untouched. In Python, use `replenishment.plan_replenishment(database, materials_csv, settings, as_of)` with a `datetime.date` for `as_of`.

| Material policy | Trigger | Order-up-to quantity |
| --- | --- | --- |
| Continuous Review (ROP) | Inventory position at or below daily demand × lead time + safety stock | Reorder point + daily demand × order cycle |
| Periodic Review (P-Model) | Review date reached and inventory position below target | Daily demand × (lead time + review interval) + safety stock |
| Visual Red Line | On-hand stock at or below the configured red line | Red line + one supplier pack |
| Visual Two-Bin | On-hand stock at or below one bin | Two bins, with one supplier pack per bin by default |

Inventory position is on-hand stock plus the open purchase quantity entered as `on_order` (zero when omitted). Recommendations round up to whole packs. With a positive demand estimate and a known shelf life, the planner caps the recommendation at the number of packs expected to sell through before expiry, accounting for estimated stock at receipt. Shelf-life ranges use the lower bound. This calculation uses aggregate balances and a constant daily forecast. Batch expiry dates require separate tracking. When the cap rules out a full pack, the report returns `pack_exceeds_shelf_life_limit`.

### Update the inputs

- **Material master and BOM.** Run `load-catalog` with the revised CSV pair before planning. Pass the same material master to `--materials`. Existing stock and posted sales are kept. Material ID or base-unit changes require an explicit inventory migration. Policy-only edits in the master take effect the next time the planner reads it.
- **Sales forecast.** Set `daily_menu_sales` to expected daily units by exact BOM menu name. Include every applicable menu item for a complete forecast. The planner expands those rates through the BOM and sums shared materials. Use a per-material `daily_demand` override for supplies or when a direct forecast is available. Quantities use the material's base unit.
- **Policy parameters.** Set shared assumptions in `defaults` and individual overrides in `materials`, keyed by material ID. Configure `safety_stock_days` or a fixed `safety_stock`, `order_cycle_days` for ROP, and `review_interval_days` plus `next_review_date` for periodic review. Advance `next_review_date` after each completed review.
- **Visual policies and supplier terms.** Set `red_line_quantity` or override `bin_quantity`. The material master provides the default strategy and supplier terms. Override `strategy` using `rop`, `periodic`, `red_line`, or `two_bin`, or override `pack_quantity`, `lead_time_days`, and `shelf_life_days` per material.
- **Input gaps.** Missing counts, parameters, or required unit conversions produce `needs_input` with a reason for the affected material. A periodic item ahead of its review date returns `review_not_due`.

## Catalog audit

| CSV pair | Materials | Menu items | BOM rows |
| --- | ---: | ---: | ---: |
| Cafe catalog (`cafe_raw_material_master.csv` and `cafe_recipe_bom.csv`) | 131 | 29 | 97 |
| Separate beverage catalog (`Raw Material Table/raw_materials_master.csv` and `drink_recipe_bom.csv`) | 13 | 12 | 34 |
| Repository demo (`examples/materials.csv` and `examples/recipes.csv`) | 4 | 2 | 5 |

All BOM material IDs resolve within their own catalog. Each pair has positive recipe quantities, unique material IDs, and unique menu-item/material combinations. The cafe BOM uses 52 of the 131 master records.

- **Lettuce (`RM-VG14`).** Ham & Cheese Sandwich uses 1 oz per serving, while inventory counts heads. Confirm usable ounces per head or align the units before posting this item. The other 21 unit differences in the team BOM are supported oz-to-lb conversions.
- **Ingredient choices.** Some recipe rows describe alternatives under a single material ID. For example, Nutella Croissant deducts dulce de leche, Bombon deducts dulce de leche even though the row also mentions condensed milk, and Ham & Cheese Sandwich deducts mozzarella even though the row also mentions Swiss. Confirm the ingredients actually used for these items and the bread or pastry options for the breakfast, ham, turkey, and chicken salad sandwiches. Deductions follow the material ID.
- **Source selection.** The separate beverage catalog uses different IDs and packaging rules. For example, its Espresso includes a 12 oz cup and lid, while the team catalog specifies a 4 oz cup. This project uses the team catalog's schema.
