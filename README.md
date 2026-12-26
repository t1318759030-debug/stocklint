# StockLint 库存盘点体检

纯本地、零依赖的库存盘点体检小工具：盘点表填完后给它一份 CSV/TSV，它把**盘盈和盘亏分开算**（绝不拿净额抵消掩盖甲多乙少），算行准确率与盈亏金额，挑出负库存、未盘行、同编码同库位同批次重复、缺单位/库位、低于安全库存、呆滞库存、临期/过期批次，并给出健康分和复盘清单。**默认只读、不联网、不上传、不改原文件**；报告与复盘清单只写新文件，拒绝覆盖任何已有文件（含符号链接与原文件本身）。

A local-first, zero-dependency inventory-count auditor for CSV/TSV: overage and shortage reported separately (never netted), count accuracy rate, variance value, negative stock, uncounted rows, duplicate SKU+location+batch, missing unit/location, below-safety-stock, stale stock and expiring batches — with a health score and a recount list. Read-only by default; exact Decimal math.

## 为什么不用 ERP/WMS 或 Excel 公式

- ERP/WMS 功能全，但要上系统、迁数据、培训仓管；中小仓库和销售手里的库存往往就是一张 Excel 导出表，为盘一次点上系统不现实。
- Excel 公式模板能算盘盈盘亏，但公式容易被改坏、复制错行，负库存、呆滞、临期、安全库存还要再手工筛，换个人就换一套口径。
- StockLint 只做一件事：一条命令出中文体检报告，先看清差异在哪、值多少钱、哪几行要复盘，再决定调账；它不替你调账、不改库存数据。

## 安装与使用

需要 Python ≥ 3.10，无第三方依赖。

```bash
git clone https://github.com/t1318759030-debug/stocklint
cd stocklint
python -m stocklint 盘点表.csv
python -m stocklint 盘点表.csv --as-of 2026-12-26 --format md -o 体检报告.md
python -m stocklint 盘点表.csv --plan 复盘清单.csv   # 只出差异/未盘/负库存/重复行，原列全保留
python -m stocklint 盘点表.csv --stale-days 90 --expiry-days 60
```

表头自动识别中英文（编码/品名/规格/单位/库位/批次/账面数量/实盘数量/成本单价/安全库存/最后出入库/到期日，sku/name/unit/location/batch/book/counted/cost），无表头按「编码,品名,规格,单位,库位,批次,账面数量,实盘数量,成本单价」顺序读；GBK 编码、千分位逗号、全角数字都能读。未知业务列（如供应商备注）在复盘清单里原样保留。

试一下自带示例（虚构数据）：

```bash
python -m stocklint examples/demo.csv --as-of 2026-12-26   # 盘盈盘亏/负库存/重复/呆滞/临期，健康分 55
python -m stocklint examples/clean.csv --as-of 2026-12-26  # 账实相符，健康分 100
```

## 检查项

| 级别 | 内容 |
|---|---|
| 错误 | 盘亏、账面/实盘负数、缺账面数量、既没编码也没品名、同编码同库位同批次重复行、已过期仍有库存、非数字/非有限/异常大数值 |
| 警告 | 盘盈、未盘（缺实盘数量）、缺单位、缺库位、低于安全库存、呆滞（默认 >180 天没出入库）、临期（默认 ≤30 天）、同编码多个计量单位、差异行缺成本单价算不出金额 |
| 提示 | 同编码散在多个库位（盘点别漏） |

汇总给出：行数、编码数、已盘行数、账实一致行数与行准确率、盘盈数量/金额、盘亏数量/金额、净额、账面库存金额。健康分 0–100（错误每条扣 8、警告每条扣 3，同类问题扣分封顶 24）。退出码：0 无错误，1 有错误（`--fail-on warning` 时有警告也为 1），2 用法或文件错误。

## 边界

只查账实差异与完整性，不判断差异原因、不做调账、不替代盲盘和复盘流程；成本单价口径（移动加权/最近进价）由你的表决定，StockLint 只按表内单价复算金额。

## License

MIT
