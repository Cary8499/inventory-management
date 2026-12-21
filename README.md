# Cafe Inventory Management

Read shared cafe inventory, deduct completed sales, and plan replenishment with Supabase. The local workflow supports demos and physical counts in SQLite. The project requires Python 3.8 or later and uses the standard library.

## Current status (2026-12-17)

The team portal, maintained in a separate teammate repository, now runs the live inventory workflow inside the team Supabase project. This repository provides the replenishment planner, the forecast evaluation logic, and a local SQLite workflow for demos and testing.

| Workflow | Live implementation (portal, Supabase) | This repository |
| --- | --- | --- |
| Completed-sale deduction | Trigger `counter_orders_inventory` calls `inventory_apply_order` and records `sale`, `sale_undo`, and `skipped` entries in `inventory_ledger`. Enabled by `cafe_settings.inventory_deduct_on`, which is on. Verified with test order `TEST-INV-261217`. | Local SQLite deduction for demos. `supabase/post_completed_sale.sql` is superseded and should not be installed. |
| Physical counts | Portal count page (`inventory_api` action `count`) writes `Inventory.current_stock` and the ledger. | Local SQLite counts for demos. |
| Scanner | `stock_scan` writes `stock_products`. `stock_products.ingredient_id` holds the barcode mapping. | The `potato_api` adapter is kept for reference. The live portal uses `stock_scan` instead. |
| Online inventory service | Portal `inventory_api` | The Python HTTP API runs locally only and will not be deployed. |
| Replenishment planning | Not in the portal | `replenishment.py` and `POST /v1/replenishment/evaluate` read `Inventory` and `Recipes_top18`. Live `replenishment_model` codes (`ROP`, `P`, `REDLINE`, `TWOBIN`, `MTO`) are mapped to planner policies. |

Decisions as of 2026-12-17:

- Lettuce is counted by the head. Ham & Cheese Sandwich uses 0.0667 head per serving, an estimate of about 15 sandwiches per head.
- Opening balances come from one physical count of the 54 recipe ingredients, entered on the portal count page.
- All 18 forecast items match `Recipes_top18` through `forecast_item`. Other menu items have no BOM yet.
- Make-to-order (MTO) materials are labeled `made_to_order` by the planner.

## For teammates

Inventory operations are available through Python functions and CLI commands. The sales and scanner connectors call the upstream HTTPS APIs.

| What you need to do | Inventory interface | What to have ready |
| --- | --- | --- |
| Compare the live sales menu with the inventory BOM | `sales_sync.py check-menu` | New Sales read key and any confirmed menu-name mappings |
| Preview or post completed sales | `sales_sync.py orders --after VERSION [--apply]` | Opening balances and an agreed starting order version before applying |
| Submit a manual physical count | `stock_count.py manual COUNT_ID MATERIAL_ID QUANTITY UNIT` | Material ID, actual count, and inventory base unit |
| Preview and submit a scanner count | `stock_count.py scanner-preview`, then `stock_count.py submit` | Scanner read key, barcode-to-material mappings, and a verified physical count |
| Check replenishment | `replenishment.py` | Current stock, forecast, and policy settings for ROP materials |
| Read inventory and evaluate a weekly forecast | `GET /v1/stock` and `POST /v1/replenishment/evaluate` on a local API process | Bearer token. For live stock reads, use the portal's `inventory_api` |

### API quick reference

| Integration | Interface | Access |
| --- | --- | --- |
| New Sales | `POST /rest/v1/rpc/cafe_api` with the `menu` or `orders` action. Inventory matches completed orders against its BOM. | Supabase project origin, publishable key, and a read-only `ck_r_…` key from the sales project owner |
| Stock Scanner | `POST /rest/v1/rpc/potato_api` with the `product` action. Inventory prepares a count preview from the returned balances. The live portal records scans with `stock_scan` instead. | Supabase project origin, publishable key, and a read-only scanner API key |
| Local inventory | `inventory.post_sale(database, order_dict)`, `stock_count.post_count(database, materials_csv, settings, count)`, and `replenishment.plan_replenishment(database, materials_csv, settings, as_of)` | Local Python process and access to the inventory SQLite database |
| Inventory HTTP API | `GET /v1/stock` for balances and `POST /v1/replenishment/evaluate` for forecast-based alerts | Inventory API base URL and `Authorization: Bearer <token>` |

See the [New Sales API](https://github.com/abhishekroushan1441/new-sales/blob/main/API.md) and [Stock Scanner API](https://github.com/abhishekroushan1441/stock-scanner#api) for upstream request and response formats. Keep read keys in local environment variables. Use the [local demo](#local-demo) to try the inventory workflow with sample data.

## Forecast and dashboard integration

### Shared Supabase data

The inventory HTTP API defaults to the team's Supabase project. Stock comes from `public."Inventory"`. Forecast evaluation joins `public."Recipes_top18".ingredient_id` to `public."Inventory".unique_id` and reads the recipe amount from `qty_per_item` in `usage_unit`. Configure inventory overrides by `unique_id` in shared mode. Forecast coverage follows `Recipes_top18`.

Set `TEAM_SUPABASE_URL` to the team Supabase HTTPS origin and `TEAM_SUPABASE_PUBLISHABLE_KEY` in the server environment. If table reads require a signed-in Supabase user, also set `TEAM_SUPABASE_USER_ACCESS_TOKEN` to that user's valid access token. Both tables must be visible to that identity. A table with no visible rows returns HTTP 503. The teammate-facing `INVENTORY_API_TOKEN` is separate.

```powershell
python inventory_api.py --settings local/supabase-replenishment.json
```

The settings file uses the same format as the [local example](examples/replenishment.json). For shelf life expressed as a range, set `shelf_life_days` in the server's per-material overrides if the team has agreed on a planning value. The API uses exact whole-day values when available and leaves range text intact in Supabase.

The shared connection reads inventory and recipes. The portal posts completed-sale deductions and physical counts to the shared database (see [Current status](#current-status-2026-12-17)). This repository's count submissions use the local SQLite workflow.

The forecasting project writes a weekly [forecast CSV](https://github.com/santiagovelasquezchang/bakery-demand-forecasting/blob/main/src/run_forecast.py). The dashboard or forecast job can read current cafe inventory and submit that CSV to evaluate replenishment using the same inventory database and BOM.

| Endpoint | Input | Output |
| --- | --- | --- |
| `GET /v1/stock` | Bearer token | Active materials with `material_id`, `name`, `unit`, `on_hand`, and `strategy`. A missing physical count appears as `null`. |
| `POST /v1/replenishment/evaluate` | Bearer token and JSON body with `week_start` and `forecast_csv` | All evaluated materials and an `alerts` array for ROP recommendations and shelf-life constraints |

Pass a Monday in `week_start` and the file contents in `forecast_csv`. The API reads `week_start`, `item`, and `forecast_qty`, using the point forecast for the selected week. It divides weekly totals by seven to get an average rate per calendar day, in line with lead times measured in calendar days. It then expands menu rates through the active BOM. Demand is limited to the forecast's item coverage plus any configured material-level demand overrides. Configure an optional `forecast_mapping` object in the server settings to map each source item to an exact BOM item or to `null` for an explicitly excluded item. Unmapped names absent from the BOM return HTTP 422.

The forecast call returns alerts for the caller to display. Each material covered by the forecast includes `forecast_consumption` and, when a current count is available, `projected_on_hand` calculated as current stock minus forecast consumption. These projections leave stock and purchase orders untouched so that later completed sales are deducted only once. Periodic review alerts still come from submitting physical counts. Red-line and two-bin checks remain staff workflows.

After the [local demo](#local-demo), set `INVENTORY_API_TOKEN` to a securely generated token of at least 32 ASCII characters and start the API:

```powershell
python inventory_api.py --db demo.sqlite3 --materials examples/materials.csv --settings examples/replenishment.json
```

In another PowerShell session with the same token:

```powershell
$headers = @{ Authorization = "Bearer $env:INVENTORY_API_TOKEN" }
$base = 'http://127.0.0.1:8765'
Invoke-RestMethod "$base/v1/stock" -Headers $headers
$body = @{ week_start = '2026-11-23'; forecast_csv = (Get-Content -Raw examples/forecast.csv) } | ConvertTo-Json
Invoke-RestMethod "$base/v1/replenishment/evaluate" -Method Post -Headers $headers -ContentType 'application/json' -Body $body
```

The server listens on loopback and is intended for local use. The team decided not to deploy it. The portal's `inventory_api` is the online inventory service. Keep the token in the calling process.

## Sales integration

Submit one completed order at a time. Use `post-sale` with a JSON file path or `-` for standard input, or call `inventory.post_sale(database, order_dict)` from Python. See the [sample order](examples/order.json).

| Field | Contract |
| --- | --- |
| `source` | Stable identifier for the sales system |
| `order_id` | Stable string identifier, unique within the source |
| `lines[].menu_item` | Case-sensitive match to the BOM's `Menu Item Name`. Map sales SKUs to these names if the upstream system uses SKUs. |
| `lines[].quantity` | Positive integer number of units sold |

The response returns each material's `material_id`, `unit`, `deducted`, and `balance_after`. Quantities are decimal strings. An equivalent order sent again with the same source and ID returns the original result with `replayed: true`. Reusing the same key with different items or quantities returns an error. On failure, the CLI exits with code 1 and writes a JSON error to standard error. The Python function raises an exception.

### New Sales connector

The [New Sales API](https://github.com/abhishekroushan1441/new-sales/blob/main/API.md) supplies order IDs, statuses, versions, and item quantities. The connector reads those fields and uses this inventory database's active BOM for deductions. It processes `Completed` orders only. A cancelled or reopened order that was previously posted requires manual reconciliation.

Set `NEW_SALES_URL` to the Supabase HTTPS origin, `NEW_SALES_PUBLISHABLE_KEY` to the public connection key, and `NEW_SALES_READ_KEY` to the `ck_r_…` key issued by the sales project owner. Keep the read key in the local environment. Run the menu comparison before importing live orders.

```powershell
python sales_sync.py --db local/inventory.sqlite3 check-menu
python sales_sync.py --db demo.sqlite3 orders --after 0 --file examples/new-sales-orders.json
```

Exact menu names match automatically. Supply `--mapping local/sales-mapping.json` before the subcommand to map an upstream name to an exact BOM name, for example `{"Hot Latte": "Latte (Hot)"}` once the team confirms the equivalence. Orders with item notes require review because a note may change ingredients. Unsupported BOM unit conversions are also flagged.

Without `--file`, the `orders` command reads one live API page. Without `--apply`, it previews name and BOM-unit matching. To post a page, run with `--apply` and record the returned `next_after` for the next run. Use the same starting version if you lose an apply result. Order IDs prevent duplicate deductions. When `blocked` is true, the cursor stops before the earliest unresolved order. Resolve that order before advancing. Preview cursors are for browsing and must not replace the apply cursor. If `more` is true after a successful apply, repeat with the returned version.

Agree on a starting version with the sales team when establishing opening balances. Version zero replays the full visible history and is appropriate for the demo. A stock count may already reflect earlier sales.

#### Deduct sales in shared Supabase (superseded)

> The portal's `inventory_apply_order` trigger now deducts completed sales in the team project. Do not install this function. The section below documents the earlier design.

[The SQL function](supabase/post_completed_sale.sql) was designed for the SQL Editor. It uses `Recipes_top18` to calculate recipe demand, updates `Inventory.current_stock`, and saves a deduction record in the same transaction. It locks affected inventory rows, rejects insufficient stock or unsupported units, and deduplicates by the sales order ID. A status change for a posted order requires reconciliation. The function is callable by the server role.

Use the shared read configuration above for menu and recipe matching. Set `TEAM_SUPABASE_SERVER_KEY` to a server-side Supabase secret key in the sales sync job for applying orders. Preview first, then run with `--apply` from the agreed starting version:

```powershell
python sales_sync.py orders --after VERSION
python sales_sync.py orders --after VERSION --apply
```

Without `--db`, the sales connector uses the shared project. Pass `--db` to use the local workflow. The shared ledger starts empty, so confirm the opening cutoff before applying historical orders, including any sales previously recorded locally.

## Periodic physical counts

Run `init` once against an existing database to add the count history table. The example below records 5 cups and returns a low-stock alert because the configured threshold is 8.

```powershell
python inventory.py --db demo.sqlite3 init
python stock_count.py --db demo.sqlite3 --materials examples/materials.csv --settings examples/replenishment.json manual review-001 RM-ES03 5 piece
```

The counted quantity replaces the stored balance, including a count of zero. Subsequent sales deduct from the updated balance. A periodic count generates an entry in the response's `alerts` array only when the counted quantity is strictly below `count_threshold`. A missing threshold is recorded as `threshold_missing`. Count results and alerts are saved in SQLite. For a multi-material manual count, use `submit` with a JSON object containing `source: "manual"`, a stable `count_id`, and a `lines` array of `material_id`, `quantity`, and `unit`. Retrying the same source, ID, and count data returns the saved result.

### Stock Scanner integration

[Stock Scanner](https://github.com/abhishekroushan1441/stock-scanner) exposes product balances through its Supabase `potato_api` endpoint. The adapter reads the `product` action with a read-only scanner key. It uses a [barcode mapping](examples/scanner-mapping.json) to match products to active material IDs and convert each scanner unit into the material's inventory unit. Include every barcode contributing to the counted total for a material. Replace the example barcode and keep the real mapping under `local/`.

Configure `STOCK_SCANNER_URL` with the Supabase HTTPS origin, `STOCK_SCANNER_PUBLISHABLE_KEY` with its publishable key and `STOCK_SCANNER_READ_KEY` with a read-only key issued by the scanner admin. Set them outside the repository.

```powershell
python stock_count.py --db demo.sqlite3 --materials examples/materials.csv --settings examples/replenishment.json scanner-preview review-002 local/scanner-mapping.json | Set-Content -Encoding utf8 local/review-002.json
python stock_count.py --db demo.sqlite3 --materials examples/materials.csv --settings examples/replenishment.json submit local/review-002.json
```

Review the preview before running `submit`. Scanner balances are running totals from stock movements. Confirm that the mapped totals reflect the full physical count, including opened packs where applicable. Use a manual count for materials that cannot be tallied reliably in the scanner. Coordinate the count with sales and apply it promptly. Submission rejects a batch if a local balance differs from the preview. The scanner workflow is a staff-initiated import.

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

## Replenishment planning

After running the sales demo, run the planner against the same database. The example uses illustrative assumptions.

```powershell
python replenishment.py --db demo.sqlite3 --materials examples/materials.csv --settings examples/replenishment.json --as-of 2026-11-22
```

The planner reads the active BOM and current stock from SQLite, and policy, pack size, lead time, and shelf life from the supplied cafe material master. For continuous review, it returns suggested quantities in base units and whole supplier packs. In Python, use `replenishment.plan_replenishment(database, materials_csv, settings, as_of)` with a `datetime.date` for `as_of`.

| Material policy | Trigger | Order-up-to quantity |
| --- | --- | --- |
| Continuous Review (ROP) | Inventory position at or below daily demand × lead time + safety stock | Reorder point + daily demand × order cycle |
| Periodic Review (P-Model) | Staff submits a physical count below the configured threshold | Staff reviews the low-stock alert |
| Visual Red Line | Staff checks the shelf marker | Managed on site |
| Visual Two-Bin | Staff checks the reserve bin | Managed on site |
| Make to Order (MTO) | Ordered when needed | Labeled `made_to_order` |

Inventory position is on-hand stock plus the open purchase quantity entered as `on_order` (zero when omitted). Recommendations round up to whole packs. With a positive demand estimate and a known shelf life, the planner caps the recommendation at the number of packs expected to sell through before expiry, accounting for estimated stock at receipt. Shelf-life ranges use the lower bound. This calculation uses aggregate balances and a constant daily forecast. Batch expiry dates require separate tracking. When the cap rules out a full pack, the report returns `pack_exceeds_shelf_life_limit`.

### Update the inputs

- **Material master and BOM.** Run `load-catalog` with the revised CSV pair before planning. Pass the same material master to `--materials`. Existing stock and posted sales are kept. Material ID or base-unit changes require an explicit inventory migration. Policy-only edits in the master take effect the next time the planner reads it.
- **Sales forecast.** Set `daily_menu_sales` to expected daily units by exact BOM menu name. Include every applicable menu item for a complete forecast. The planner expands those rates through the BOM and sums shared materials. Use a per-material `daily_demand` override for supplies or when a direct forecast is available. Quantities use the material's base unit.
- **Policy parameters.** Set shared assumptions in `defaults` and individual overrides in `materials`, keyed by material ID. Configure `safety_stock_days` or a fixed `safety_stock` and `order_cycle_days` for ROP. Set `count_threshold` in each periodic material's base unit.
- **Policy overrides and supplier terms.** Override `strategy` using `rop`, `periodic`, `red_line`, `two_bin`, or `mto`. Override `pack_quantity`, `lead_time_days`, and `shelf_life_days` as supplier terms change.
- **Input gaps.** Missing counts, parameters, or required unit conversions produce `needs_input` for ROP. The planner labels periodic items `check_on_physical_count` and visual items `employee_visual_check`.

## Data model and deduction rules

- `material` stores material IDs, names, and inventory units. `recipe` stores each menu item's materials, quantities per serving, and recipe units.
- `stock` stores current material balances. `sale` stores posted orders and deduction details by source and order ID.
- `stock_count` stores submitted count batches, prior balances, and the alerts returned at submission.
- Multiply each recipe quantity by the number of units sold, convert to the inventory unit, and sum the requirements by material ID across the order. For weights, 16 oz equals 1 lb.
- A single SQLite write transaction checks for repeats and commits the order and deductions. An unknown menu item, missing opening balance, insufficient stock, or unsupported unit conversion rolls back the whole order.
- Refunds and cancellations are outside the completed-sales interface. Physical counts use the separate workflow below.

## Catalog audit

| CSV pair | Materials | Menu items | BOM rows |
| --- | ---: | ---: | ---: |
| Cafe catalog (`cafe_raw_material_master.csv` and `cafe_recipe_bom.csv`) | 131 | 29 | 97 |
| Separate beverage catalog (`Raw Material Table/raw_materials_master.csv` and `drink_recipe_bom.csv`) | 13 | 12 | 34 |
| Repository demo (`examples/materials.csv` and `examples/recipes.csv`) | 4 | 2 | 5 |

All BOM material IDs resolve within their own catalog. Each pair has positive recipe quantities, unique material IDs, and unique menu-item/material combinations. The cafe BOM uses 52 of the 131 master records.

- **Lettuce (`RM-VG14`).** Resolved on 2026-12-17. The shared `Recipes_top18` uses 0.0667 head per Ham & Cheese Sandwich, matching the inventory unit. The CSV BOM above still lists 1 oz. The other 21 unit differences in the team BOM are supported oz-to-lb conversions.
- **Ingredient choices.** Some recipe rows describe alternatives under a single material ID. For example, Nutella Croissant deducts dulce de leche, Bombon deducts dulce de leche even though the row also mentions condensed milk, and Ham & Cheese Sandwich deducts mozzarella even though the row also mentions Swiss. Confirm the ingredients actually used for these items and the bread or pastry options for the breakfast, ham, turkey, and chicken salad sandwiches. Deductions follow the material ID.
- **Source selection.** The separate beverage catalog uses different IDs and packaging rules. For example, its Espresso includes a 12 oz cup and lid, while the team catalog specifies a 4 oz cup. This project uses the team catalog's schema.
