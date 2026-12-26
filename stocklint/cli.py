"""StockLint CLI. Read-only by default; outputs refuse to overwrite."""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
from datetime import date
from pathlib import Path

from . import __version__
from .engine import audit_bytes, recount_rows

LEVEL_LABEL = {"error": "错误", "warning": "警告", "info": "提示"}


def render_text(report) -> str:
    s = report.summary
    out = [f"StockLint 库存盘点体检：{report.source or '（未命名）'}",
           f"健康分 {report.score}/100，错误 {len(report.errors)}，警告 {len(report.warnings)}",
           f"共 {s['rows']} 行、{s['skus']} 个编码，已盘 {s['counted_rows']} 行，"
           f"账实一致 {s['exact_rows']} 行" + (f"（行准确率 {s['accuracy_rate']}%）" if s["accuracy_rate"] is not None else ""),
           f"盘盈 {s['overage_qty']}（{s['overage_amount']} 元），盘亏 {s['shortage_qty']}（{s['shortage_amount']} 元），"
           f"净额 {s['net_amount']} 元，账面库存金额 {s['book_value']} 元（盘盈盘亏分开算，不抵消）"]
    if not report.issues:
        out.append("没有发现问题，账实相符。")
    for issue in report.issues:
        out.append(f"[{LEVEL_LABEL[issue.level]}] {issue.message}")
    return "\n".join(out) + "\n"


def render_md(report) -> str:
    s = report.summary
    lines = [f"# StockLint 库存盘点体检报告", "",
             f"- 文件：{report.source or '（未命名）'}",
             f"- 健康分：**{report.score}/100**（错误 {len(report.errors)}，警告 {len(report.warnings)}）",
             f"- 行数 {s['rows']}，编码 {s['skus']} 个，已盘 {s['counted_rows']} 行，账实一致 {s['exact_rows']} 行"
             + (f"，行准确率 {s['accuracy_rate']}%" if s["accuracy_rate"] is not None else ""),
             f"- 盘盈 {s['overage_qty']}（{s['overage_amount']} 元）；盘亏 {s['shortage_qty']}（{s['shortage_amount']} 元）；净额 {s['net_amount']} 元",
             f"- 账面库存金额 {s['book_value']} 元", ""]
    if report.issues:
        lines += ["| 级别 | 问题 |", "|---|---|"]
        for issue in report.issues:
            lines.append(f"| {LEVEL_LABEL[issue.level]} | {issue.message.replace('|', '｜')} |")
    else:
        lines.append("没有发现问题，账实相符。")
    return "\n".join(lines) + "\n"


def render_json(report) -> str:
    payload = {
        "tool": "stocklint", "version": __version__, "source": report.source,
        "score": report.score, "summary": report.summary,
        "issues": [{"level": i.level, "code": i.code, "message": i.message, "row": i.row}
                   for i in report.issues],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.abspath(a) == os.path.abspath(b)


def write_new_file(path: Path, content: str, *, source: Path, others=()) -> None:
    """Exclusive-create write: refuse any existing file (incl. symlinks),
    the source file, or another output pointing at the same place.
    On failure, remove the partial file we created."""
    if os.path.lexists(path):
        raise FileExistsError(f"输出文件已存在，拒绝覆盖：{path}")
    if _same_file(path, source) or any(_same_file(path, o) for o in others):
        raise FileExistsError(f"输出与原文件或另一输出指向同一文件，拒绝写入：{path}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="stocklint", description="StockLint 库存盘点体检（纯本地、零依赖、默认只读）")
    parser.add_argument("file", help="库存/盘点表 CSV 或 TSV")
    parser.add_argument("--format", choices=("text", "md", "json"), default="text")
    parser.add_argument("-o", "--output", help="报告写入新文件（拒绝覆盖已有文件）")
    parser.add_argument("--plan", help="复盘清单写入新 CSV（差异/未盘/负库存/重复行，原列保留）")
    parser.add_argument("--as-of", help="盘点日期 YYYY-MM-DD（默认今天，用于库龄/效期）")
    parser.add_argument("--stale-days", type=int, default=180, help="超过多少天没出入库算呆滞（默认 180）")
    parser.add_argument("--expiry-days", type=int, default=30, help="到期前多少天算临期（默认 30）")
    parser.add_argument("--fail-on", choices=("error", "warning", "never"), default="error")
    parser.add_argument("--version", action="version", version=f"stocklint {__version__}")
    args = parser.parse_args(argv)

    if args.stale_days < 0 or args.expiry_days < 0:
        print("天数不能为负", file=sys.stderr)
        return 2
    as_of = None
    if args.as_of:
        try:
            as_of = date.fromisoformat(args.as_of)
        except ValueError:
            print(f"盘点日期读不出：{args.as_of!r}（要 YYYY-MM-DD）", file=sys.stderr)
            return 2
    source = Path(args.file)
    try:
        data = source.read_bytes()
    except OSError as exc:
        print(f"读不了文件：{exc}", file=sys.stderr)
        return 2
    outputs = [Path(p) for p in (args.output, args.plan) if p]
    if len(outputs) == 2 and _same_file(outputs[0], outputs[1]):
        print("报告与复盘清单不能写到同一个文件", file=sys.stderr)
        return 2
    for out in outputs:
        if os.path.lexists(out):
            print(f"输出文件已存在，拒绝覆盖：{out}", file=sys.stderr)
            return 2
        if _same_file(out, source):
            print("输出不能是原文件本身", file=sys.stderr)
            return 2

    report = audit_bytes(data, source=str(source), as_of=as_of,
                         stale_days=args.stale_days, expiry_days=args.expiry_days)
    rendered = {"text": render_text, "md": render_md, "json": render_json}[args.format](report)
    try:
        if args.output:
            write_new_file(Path(args.output), rendered, source=source,
                           others=[Path(args.plan)] if args.plan else [])
        else:
            sys.stdout.write(rendered)
        if args.plan:
            headers, rows = recount_rows(report)
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(headers)
            writer.writerows(rows)
            write_new_file(Path(args.plan), buf.getvalue(), source=source,
                           others=[Path(args.output)] if args.output else [])
    except (OSError, FileExistsError) as exc:
        print(f"写不了输出：{exc}", file=sys.stderr)
        return 2
    if args.fail_on == "error" and report.errors:
        return 1
    if args.fail_on == "warning" and (report.errors or report.warnings):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
