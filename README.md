# Cafe Inventory Management

将已完成销售的订单展开成原材料用量，在 SQLite 中扣减库存并保存扣料记录。适用于 the cafe；定制蛋糕订单属于独立工作流。只需 Python 3.8+，无需安装第三方依赖。

## 本地演示

在项目目录运行以下命令。示例 CSV 可随仓库直接使用。

```powershell
python inventory.py --db demo.sqlite3 init
python inventory.py --db demo.sqlite3 load-catalog examples/materials.csv examples/recipes.csv
python inventory.py --db demo.sqlite3 load-stock examples/opening-stock.csv
python inventory.py --db demo.sqlite3 post-sale examples/order.json
python inventory.py --db demo.sqlite3 stock
```

示例期初量仅用于演示。接入实际订单时，初始化单独的数据库，用工作区根目录的 `cafe_raw_material_master.csv` 和 `cafe_recipe_bom.csv` 替换示例目录文件。把盘点结果按 `material_id,quantity` 导入，数量使用原材料主表的 `Base Unit`。`load-stock` 只插入新材料的期初余额，遇到已经存在的余额会回滚整次导入。未盘点的材料在库存查询中显示 `null`。

## 销售系统对接

销售端每次传入一笔已完成订单，通过命令行 `post-sale`（文件路径或 `-` 读取标准输入），或在 Python 中调用 `inventory.post_sale(database, order_dict)`。请求格式见 [示例订单](examples/order.json)。

| 字段 | 约定 |
| --- | --- |
| `source` | 固定的销售系统标识 |
| `order_id` | 同一来源内稳定且唯一的订单编号，字符串 |
| `lines[].menu_item` | 与 BOM 中的 `Menu Item Name` 一致，区分大小写。若销售端使用 SKU，在对接层建立 SKU 到 BOM 名称的映射 |
| `lines[].quantity` | 件数，正整数 |

成功响应包含每种材料的 `material_id`、`unit`、`deducted` 和 `balance_after`。两个数量字段均为十进制字符串。以相同来源和订单号重发等价订单时，返回首次入账结果，`replayed` 为 `true`。同号订单的商品或数量发生变化时，返回错误。CLI 失败时退出码为 1，错误 JSON 写入标准错误；Python 调用把异常交给调用方处理。

## 数据模型与扣料规则

- `material` 保存原料编号、名称和库存单位。 `recipe` 保存菜单品项所用的材料、单份用量及配方单位。
- `stock` 保存每种材料的当前余额。 `sale` 按来源和订单号保存已入账的订单与扣料明细。
- 单份材料用量乘以销售件数，换算成该材料的库存单位，再汇总同一订单中所有品项的材料用量。重量盎司和磅按 16:1 换算。
- 整笔订单在一个 SQLite 写事务中提交。未知品项、缺期初库存、库存不足或缺少单位换算会回滚整笔扣料。写事务串行处理，重发检查与扣料在同一个事务内完成。
- 当前 Ham & Cheese Sandwich 的生菜（`RM-VG14`）配方用 `oz`，材料主表用 `head`。请确认一颗生菜的实际可用重量，或统一配方与库存单位，然后重试相关订单。
- 当前接口只接收已完成销售。退款、取消、补货和盘点调整需要各自的库存业务规则。
