"""StockLint engine: local, zero-dependency inventory count auditor.

Reads CSV/TSV stock sheets (book quantity vs physical count) and reports
variance (overage and shortage kept separate, never netted), negative
stock, duplicate SKU+location+batch keys, missing unit/location, stock
below safety level, stale/dead stock and expiring batches.
Read-only: this module never writes files.
"""
from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

MAX_ABS = Decimal("1000000000000")  # 1e12: beyond this is a data error, not stock

ALIASES = {
    "sku": {"sku", "编码", "商品编码", "货号", "物料编码", "条码", "item code", "code"},
    "name": {"品名", "商品名称", "名称", "物料名称", "name", "product"},
    "spec": {"规格", "规格型号", "型号", "spec"},
    "unit": {"单位", "计量单位", "unit"},
    "location": {"库位", "货位", "货位编码", "仓库", "库房", "location", "warehouse"},
    "batch": {"批次", "批号", "批次号", "batch", "lot"},
    "book": {"账面数量", "账面库存", "系统库存", "账面数", "库存数量", "book", "system qty", "on hand"},
    "counted": {"实盘数量", "实盘数", "盘点数量", "实物数量", "counted", "physical qty", "count"},
    "cost": {"成本单价", "单价", "成本价", "unit cost", "cost"},
    "safety": {"安全库存", "最低库存", "安全存量", "safety stock", "min stock"},
    "last_move": {"最后出入库", "最近变动日期", "最后变动", "最近出入库日期", "last movement", "last move"},
    "expiry": {"到期日", "有效期至", "效期", "过期日期", "expiry", "expiry date"},
    "note": {"备注", "note", "remark"},
}
HEADER_MAP = {alias: key for key, aliases in ALIASES.items() for alias in aliases}
FALLBACK = ["sku", "name", "spec", "unit", "location", "batch", "book", "counted", "cost"]


@dataclass
class Issue:
    level: str  # error | warning | info
    code: str
    message: str
    row: int | None = None


@dataclass
class Line:
    row: int
    raw: dict  # original header -> original cell text (unknown columns kept)
    sku: str = ""
    name: str = ""
    spec: str = ""
    unit: str = ""
    location: str = ""
    batch: str = ""
    book: Decimal | None = None
    counted: Decimal | None = None
    cost: Decimal | None = None
    safety: Decimal | None = None
    last_move: date | None = None
    expiry: date | None = None
    note: str = ""

    @property
    def variance(self) -> Decimal | None:
        if self.book is None or self.counted is None:
            return None
        return self.counted - self.book

    @property
    def label(self) -> str:
        return self.sku or self.name or f"第{self.row}行"


@dataclass
class Report:
    source: str = ""
    lines: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    headers: list = field(default_factory=list)
    summary: dict = field(default_factory=dict)

    @property
    def errors(self):
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self):
        return [i for i in self.issues if i.level == "warning"]

    @property
    def score(self) -> int:
        # Per-code caps keep one repeated problem from zeroing the score.
        deduct = {"error": 8, "warning": 3, "info": 0}
        per_code = Counter()
        total = 0
        for issue in self.issues:
            if per_code[issue.code] >= 24:
                continue
            step = min(deduct[issue.level], 24 - per_code[issue.code])
            per_code[issue.code] += step
            total += step
        return max(0, 100 - total)


def _norm_header(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip().lower()


def _clean_number(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").strip()
    s = s.replace(",", "").replace("，", "").replace("¥", "").replace("￥", "")
    s = s.replace(" ", "").replace("\u00a0", "")
    if s.startswith("(") and s.endswith(")"):  # accounting negative
        s = "-" + s[1:-1]
    return s


def parse_decimal(text, *, row, label, issues) -> Decimal | None:
    s = _clean_number("" if text is None else str(text))
    if s in ("", "-", "--", "无"):
        return None
    try:
        value = Decimal(s)
    except InvalidOperation:
        issues.append(Issue("error", "bad_number", f"第{row}行{label}不是数字：{text!r}", row))
        return None
    if not value.is_finite():
        issues.append(Issue("error", "bad_number", f"第{row}行{label}不是有限数字：{text!r}", row))
        return None
    if abs(value) > MAX_ABS:
        issues.append(Issue("error", "huge_number",
                            f"第{row}行{label}数值异常大（{value}），疑似录入错误，已拒绝纳入计算", row))
        return None
    return value


def parse_date(text, *, row, label, issues) -> date | None:
    s = unicodedata.normalize("NFKC", "" if text is None else str(text)).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    issues.append(Issue("warning", "bad_date", f"第{row}行{label}日期读不出：{text!r}", row))
    return None


def decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_text(text: str):
    """Return (headers, lines, parse_issues)."""
    issues: list[Issue] = []
    sample = text[:4096]
    delimiter = "\t" if sample.count("\t") > sample.count(",") else ","
    if delimiter == "," and sample.count(";") > sample.count(","):
        delimiter = ";"
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter)]
    rows = [r for r in rows if any((c or "").strip() for c in r)]
    if not rows:
        return [], [], [Issue("error", "empty", "文件是空的，没有可检查的数据行")]
    first = [_norm_header(c) for c in rows[0]]
    has_header = any(h in HEADER_MAP for h in first)
    if has_header:
        headers = [(c or "").strip() or f"列{i+1}" for i, c in enumerate(rows[0])]
        keys = [HEADER_MAP.get(h) for h in first]
        data_rows, start = rows[1:], 2
    else:
        headers = FALLBACK[: max(len(r) for r in rows)]
        keys = list(headers)
        data_rows, start = rows, 1
    lines = []
    for offset, cells in enumerate(data_rows):
        row_no = start + offset
        cells = list(cells) + [""] * (len(headers) - len(cells))
        raw = {headers[i]: (cells[i] or "").strip() for i in range(len(headers))}
        values = {}
        for i, key in enumerate(keys):
            if key and key not in values:
                values[key] = (cells[i] or "").strip()
        line = Line(row=row_no, raw=raw)
        for key in ("sku", "name", "spec", "unit", "location", "batch", "note"):
            setattr(line, key, values.get(key, ""))
        for key, label in (("book", "账面数量"), ("counted", "实盘数量"),
                           ("cost", "成本单价"), ("safety", "安全库存")):
            setattr(line, key, parse_decimal(values.get(key, ""), row=row_no, label=label, issues=issues))
        line.last_move = parse_date(values.get("last_move", ""), row=row_no, label="最后出入库", issues=issues)
        line.expiry = parse_date(values.get("expiry", ""), row=row_no, label="到期日", issues=issues)
        lines.append(line)
    return headers, lines, issues


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f") if value == value.to_integral() else format(value, "f")


def audit(lines, parse_issues=(), *, source="", headers=(), as_of=None,
          stale_days=180, expiry_days=30) -> Report:
    as_of = as_of or date.today()
    report = Report(source=source, lines=list(lines), headers=list(headers))
    issues = list(parse_issues)

    key_rows = defaultdict(list)
    sku_units = defaultdict(set)
    sku_locations = defaultdict(set)
    for ln in lines:
        if ln.sku:
            key_rows[(ln.sku, ln.location, ln.batch)].append(ln)
            if ln.unit:
                sku_units[ln.sku].add(ln.unit)
            if ln.location:
                sku_locations[ln.sku].add(ln.location)
        if not ln.sku and not ln.name:
            issues.append(Issue("error", "missing_identity", f"第{ln.row}行既没编码也没品名，无法核对", ln.row))
        if ln.book is None:
            issues.append(Issue("error", "missing_book", f"第{ln.row}行（{ln.label}）缺账面数量", ln.row))
        elif ln.book < 0:
            issues.append(Issue("error", "negative_book",
                                f"第{ln.row}行（{ln.label}）账面库存为负数 {_fmt(ln.book)}，多半是出库未入库或录入错误", ln.row))
        if ln.counted is not None and ln.counted < 0:
            issues.append(Issue("error", "negative_counted",
                                f"第{ln.row}行（{ln.label}）实盘数量为负数 {_fmt(ln.counted)}，实物不可能为负", ln.row))
        if ln.cost is not None and ln.cost < 0:
            issues.append(Issue("error", "negative_cost", f"第{ln.row}行（{ln.label}）成本单价为负数", ln.row))
        if ln.counted is None and ln.book is not None:
            issues.append(Issue("warning", "not_counted", f"第{ln.row}行（{ln.label}）还没有实盘数量（未盘）", ln.row))
        var = ln.variance
        if var is not None and var != 0:
            kind = "盘盈" if var > 0 else "盘亏"
            amount = ""
            if ln.cost is not None:
                amount = f"，盈亏金额 {_fmt((var * ln.cost).quantize(Decimal('0.01')))} 元"
            else:
                issues.append(Issue("warning", "variance_no_cost",
                                    f"第{ln.row}行（{ln.label}）有差异但缺成本单价，算不出盈亏金额", ln.row))
            level = "error" if var < 0 else "warning"
            issues.append(Issue(level, "variance",
                                f"第{ln.row}行（{ln.label}）{kind} {_fmt(abs(var))}{ln.unit}（账面 {_fmt(ln.book)}，实盘 {_fmt(ln.counted)}）{amount}",
                                ln.row))
        if not ln.unit:
            issues.append(Issue("warning", "missing_unit", f"第{ln.row}行（{ln.label}）缺计量单位，整箱/单件容易混", ln.row))
        if not ln.location:
            issues.append(Issue("warning", "missing_location", f"第{ln.row}行（{ln.label}）缺库位，找货和复盘都难", ln.row))
        on_hand = ln.counted if ln.counted is not None else ln.book
        if ln.safety is not None and on_hand is not None and on_hand < ln.safety:
            issues.append(Issue("warning", "below_safety",
                                f"第{ln.row}行（{ln.label}）现有 {_fmt(on_hand)}{ln.unit} 低于安全库存 {_fmt(ln.safety)}{ln.unit}，该补货了", ln.row))
        if on_hand is not None and on_hand > 0 and ln.last_move is not None:
            age = (as_of - ln.last_move).days
            if age > stale_days:
                value = f"，占用资金约 {_fmt((on_hand * ln.cost).quantize(Decimal('0.01')))} 元" if ln.cost else ""
                issues.append(Issue("warning", "stale_stock",
                                    f"第{ln.row}行（{ln.label}）已 {age} 天没出入库（>{stale_days} 天），疑似呆滞{value}", ln.row))
            elif age < 0:
                issues.append(Issue("warning", "future_move",
                                    f"第{ln.row}行（{ln.label}）最后出入库日期 {ln.last_move} 在未来", ln.row))
        if ln.expiry is not None and (on_hand or 0) > 0:
            left = (ln.expiry - as_of).days
            if left < 0:
                issues.append(Issue("error", "expired",
                                    f"第{ln.row}行（{ln.label}）已过期 {-left} 天（到期 {ln.expiry}），还有库存 {_fmt(on_hand)}{ln.unit}", ln.row))
            elif left <= expiry_days:
                issues.append(Issue("warning", "expiring",
                                    f"第{ln.row}行（{ln.label}）还有 {left} 天到期（{ln.expiry}），先出这批", ln.row))

    for (sku, location, batch), group in key_rows.items():
        if len(group) > 1:
            rows = "、".join(str(g.row) for g in group)
            issues.append(Issue("error", "duplicate_key",
                                f"编码 {sku} 在库位「{location or '未填'}」批次「{batch or '未填'}」出现 {len(group)} 行（第{rows}行），同一货位同一批次应合并为一行"))
    for sku, units in sku_units.items():
        if len(units) > 1:
            issues.append(Issue("warning", "multi_unit",
                                f"编码 {sku} 用了多个计量单位：{'、'.join(sorted(units))}，数量不能直接相加"))
    for sku, locations in sku_locations.items():
        if len(locations) > 1:
            issues.append(Issue("info", "multi_location",
                                f"编码 {sku} 散在 {len(locations)} 个库位：{'、'.join(sorted(locations))}，盘点别漏"))

    counted_lines = [ln for ln in lines if ln.variance is not None]
    exact = [ln for ln in counted_lines if ln.variance == 0]
    over_qty = sum((ln.variance for ln in counted_lines if ln.variance > 0), Decimal(0))
    short_qty = sum((-ln.variance for ln in counted_lines if ln.variance < 0), Decimal(0))
    over_amt = sum((ln.variance * ln.cost for ln in counted_lines
                    if ln.variance > 0 and ln.cost is not None), Decimal(0))
    short_amt = sum((-ln.variance * ln.cost for ln in counted_lines
                     if ln.variance < 0 and ln.cost is not None), Decimal(0))
    report.summary = {
        "rows": len(lines),
        "skus": len({ln.sku for ln in lines if ln.sku}),
        "counted_rows": len(counted_lines),
        "exact_rows": len(exact),
        "accuracy_rate": (round(len(exact) * 100 / len(counted_lines), 1) if counted_lines else None),
        "overage_qty": _fmt(over_qty),
        "shortage_qty": _fmt(short_qty),
        "overage_amount": format(over_amt.quantize(Decimal("0.01")),"f"),
        "shortage_amount": format(short_amt.quantize(Decimal("0.01")),"f"),
        "net_amount": format((over_amt - short_amt).quantize(Decimal("0.01")),"f"),
        "book_value": _fmt(sum((ln.book * ln.cost for ln in lines
                                if ln.book is not None and ln.cost is not None), Decimal(0)).quantize(Decimal("0.01"))),
        "as_of": as_of.isoformat(),
    }
    report.issues = issues
    return report


def audit_bytes(data: bytes, *, source="", **kw) -> Report:
    headers, lines, parse_issues = parse_text(decode_bytes(data))
    return audit(lines, parse_issues, source=source, headers=headers, **kw)


def recount_rows(report: Report):
    """Rows needing a recount: variance / not counted / negative / duplicate.

    Original columns (including unknown business columns) are preserved
    verbatim; variance fields and blank review columns are appended.
    """
    dup_rows = set()
    groups = defaultdict(list)
    for ln in report.lines:
        if ln.sku:
            groups[(ln.sku, ln.location, ln.batch)].append(ln)
    for group in groups.values():
        if len(group) > 1:
            dup_rows.update(g.row for g in group)
    extra = ["差异数量", "差异金额", "复盘原因", "复盘人"]
    rows = []
    for ln in report.lines:
        var = ln.variance
        needs = (var not in (None, Decimal(0)) or ln.counted is None
                 or (ln.book is not None and ln.book < 0) or ln.row in dup_rows)
        if not needs:
            continue
        row = [ln.raw.get(h, "") for h in report.headers]
        amount = ""
        if var is not None and ln.cost is not None:
            amount = _fmt((var * ln.cost).quantize(Decimal("0.01")))
        row += ["" if var is None else _fmt(var), amount, "", ""]
        rows.append(row)
    return report.headers + extra, rows
