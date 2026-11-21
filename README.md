# Cafe Inventory Management

Convert completed sales into raw-material requirements, deduct the quantities from SQLite inventory, and record the deductions. Custom cake orders follow a separate workflow. The project requires Python 3.8 or later and uses the standard library.

## Local demo

Run these commands from the repository directory with a fresh demo database.

```powershell
python inventory.py --db demo.sqlite3 init
python inventory.py --db demo.sqlite3 load-catalog examples/materials.csv examples/recipes.csv
python inventory.py --db demo.sqlite3 load-stock examples/opening-stock.csv
python inventory.py --db demo.sqlite3 post-sale examples/order.json
python inventory.py --db demo.sqlite3 stock
```

For real sales, initialize a separate database and pass the team's `cafe_raw_material_master.csv` and `cafe_recipe_bom.csv` to `load-catalog`. Import physical counts as `material_id,quantity` in the material's `Base Unit`. The `load-stock` command adds opening balances only. If a balance already exists for any row in the file, the import rolls back. Materials awaiting a physical count show a `null` balance.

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

## Catalog audit

| CSV pair | Materials | Menu items | BOM rows |
| --- | ---: | ---: | ---: |
| Team catalog (`cafe_raw_material_master.csv` and `cafe_recipe_bom.csv`) | 137 | 29 | 97 |
| Separate beverage catalog (`Raw Material Table/raw_materials_master.csv` and `drink_recipe_bom.csv`) | 13 | 12 | 34 |
| Repository demo (`examples/materials.csv` and `examples/recipes.csv`) | 4 | 2 | 5 |

All BOM material IDs resolve within their own catalog. Each pair has positive recipe quantities, unique material IDs, and unique menu-item/material combinations. The team BOM uses 52 of the 137 master records.

- **Lettuce (`RM-VG14`).** Ham & Cheese Sandwich uses 1 oz per serving, while inventory counts heads. Confirm usable ounces per head or align the units before posting this item. The other 21 unit differences in the team BOM are supported oz-to-lb conversions.
- **Ingredient choices.** Some recipe rows describe alternatives under a single material ID. For example, Nutella Croissant deducts dulce de leche, Bombon deducts dulce de leche even though the row also mentions condensed milk, and Ham & Cheese Sandwich deducts mozzarella even though the row also mentions Swiss. Confirm the ingredients actually used for these items and the bread or pastry options for the breakfast, ham, turkey, and chicken salad sandwiches. Deductions follow the material ID.
- **Source selection.** The separate beverage catalog uses different IDs and packaging rules. For example, its Espresso includes a 12 oz cup and lid, while the team catalog specifies a 4 oz cup. This project uses the team catalog's schema.
- **Source encoding.** The team material master reads as Windows-1252 and contains damaged punctuation in the notes for sliced ham, cilantro, and lettuce. The affected notes are outside the fields used for deductions.
