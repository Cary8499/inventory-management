BEGIN;

CREATE SCHEMA IF NOT EXISTS cafe_inventory_internal;
CREATE TABLE IF NOT EXISTS cafe_inventory_internal.sales (
    order_id text PRIMARY KEY,
    items jsonb NOT NULL,
    movements jsonb NOT NULL
);
REVOKE ALL ON SCHEMA cafe_inventory_internal FROM PUBLIC;
ALTER TABLE cafe_inventory_internal.sales ENABLE ROW LEVEL SECURITY;

CREATE OR REPLACE FUNCTION public.cafe_inventory_post_sale(
    p_order_id text, p_status text, p_lines jsonb DEFAULT '[]'::jsonb
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
    sale cafe_inventory_internal.sales%ROWTYPE;
    items jsonb;
    line record;
    material record;
    balance numeric;
    inventory_unit text;
    saved_balance numeric;
    movements jsonb := '[]'::jsonb;
BEGIN
    IF nullif(btrim(p_order_id), '') IS NULL OR p_status IS NULL
       OR p_status NOT IN ('New', 'Preparing', 'Ready', 'Cancelled', 'Completed') THEN
        RAISE EXCEPTION 'Invalid sales order ID or status';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('cafe-inventory:' || p_order_id, 0));
    SELECT * INTO sale FROM cafe_inventory_internal.sales WHERE order_id = p_order_id;
    IF p_status <> 'Completed' THEN
        IF sale.order_id IS NOT NULL THEN
            RAISE EXCEPTION 'Previously posted order changed status. Reconcile the original deduction.';
        END IF;
        RETURN jsonb_build_object('status', 'skipped');
    END IF;

    IF jsonb_typeof(p_lines) IS DISTINCT FROM 'array' OR jsonb_array_length(p_lines) = 0 THEN
        RAISE EXCEPTION 'Completed order requires item lines';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(p_lines) AS x(menu_item text, quantity numeric)
        WHERE nullif(btrim(menu_item), '') IS NULL OR quantity IS NULL
           OR quantity < 1 OR quantity > 1000000000 OR quantity <> trunc(quantity)
    ) THEN
        RAISE EXCEPTION 'Each item requires a name and a positive integer quantity';
    END IF;
    SELECT jsonb_object_agg(menu_item, quantity) INTO items
    FROM (
        SELECT menu_item, sum(quantity) AS quantity
        FROM jsonb_to_recordset(p_lines) AS x(menu_item text, quantity numeric)
        GROUP BY menu_item
    ) q;
    IF sale.order_id IS NOT NULL THEN
        IF sale.items IS DISTINCT FROM items THEN
            RAISE EXCEPTION 'Order ID already posted with different items or quantities';
        END IF;
        RETURN jsonb_build_object('status', 'replayed', 'movements', sale.movements);
    END IF;

    FOR line IN SELECT key AS name FROM jsonb_each(items)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM public."Recipes_top18" WHERE item_name = line.name) THEN
            RAISE EXCEPTION 'No BOM for menu item: %', line.name;
        END IF;
    END LOOP;

    FOR material IN
        SELECT r.ingredient_id::text AS id,
               sum((f.value::numeric) * r.qty_per_item::numeric * CASE
                   WHEN btrim(r.usage_unit::text) = btrim(i.unit::text) THEN 1
                   WHEN btrim(r.usage_unit::text) = 'oz' AND btrim(i.unit::text) = 'lb' THEN 0.0625
                   WHEN btrim(r.usage_unit::text) = 'lb' AND btrim(i.unit::text) = 'oz' THEN 16
               END) AS required,
               bool_or(i.unique_id IS NULL OR r.qty_per_item IS NULL OR r.qty_per_item::numeric <= 0
                   OR r.usage_unit IS NULL OR i.unit IS NULL OR NOT (
                       btrim(r.usage_unit::text) = btrim(i.unit::text)
                       OR (btrim(r.usage_unit::text) = 'oz' AND btrim(i.unit::text) = 'lb')
                       OR (btrim(r.usage_unit::text) = 'lb' AND btrim(i.unit::text) = 'oz')
                   )) AS invalid
        FROM jsonb_each_text(items) f
        JOIN public."Recipes_top18" r ON r.item_name = f.key
        LEFT JOIN public."Inventory" i ON i.unique_id::text = r.ingredient_id::text
        GROUP BY r.ingredient_id::text
        ORDER BY r.ingredient_id::text
    LOOP
        IF material.invalid OR material.required IS NULL THEN
            RAISE EXCEPTION 'Missing material, invalid quantity or unsupported unit: %', material.id;
        END IF;
        SELECT current_stock::numeric, unit::text INTO STRICT balance, inventory_unit FROM public."Inventory"
        WHERE unique_id::text = material.id FOR UPDATE;
        IF balance IS NULL OR balance < material.required THEN
            RAISE EXCEPTION 'Missing or insufficient stock for %', material.id;
        END IF;
        UPDATE public."Inventory" SET current_stock = balance - material.required
        WHERE unique_id::text = material.id
        RETURNING current_stock::numeric INTO STRICT saved_balance;
        IF saved_balance IS DISTINCT FROM balance - material.required THEN
            RAISE EXCEPTION 'Inventory balance cannot represent the required precision for %', material.id;
        END IF;
        movements := movements || jsonb_build_array(jsonb_build_object(
            'material_id', material.id, 'unit', inventory_unit,
            'deducted', material.required::text, 'balance_after', saved_balance::text
        ));
    END LOOP;
    INSERT INTO cafe_inventory_internal.sales (order_id, items, movements) VALUES (p_order_id, items, movements);
    RETURN jsonb_build_object('status', 'posted', 'movements', movements);
END
$function$;

REVOKE ALL ON FUNCTION public.cafe_inventory_post_sale(text, text, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.cafe_inventory_post_sale(text, text, jsonb) TO service_role;
COMMIT;
