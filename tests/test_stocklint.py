import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stocklint.cli import main, render_json, render_md, render_text
from stocklint.engine import audit_bytes, recount_rows

AS_OF = date(2026, 12, 26)
DEMO = (Path(__file__).resolve().parents[1] / "examples" / "demo.csv").read_bytes()
CLEAN = (Path(__file__).resolve().parents[1] / "examples" / "clean.csv").read_bytes()


def audit(data, **kw):
    kw.setdefault("as_of", AS_OF)
    return audit_bytes(data if isinstance(data, bytes) else data.encode(), **kw)


def codes(rep):
    return [i.code for i in rep.issues]


class StockLintTests(unittest.TestCase):
    def test_demo_findings_and_separate_over_short(self):
        rep = audit(DEMO)
        c = codes(rep)
        for expected in ("variance", "negative_book", "not_counted",
                         "missing_location", "duplicate_key", "stale_stock",
                         "below_safety", "expiring"):
            self.assertIn(expected, c)
        # 盘盈 5 / 盘亏 4 分开算，净额不能掩盖差异
        self.assertEqual(rep.summary["overage_qty"], "5")
        self.assertEqual(rep.summary["shortage_qty"], "4")
        self.assertEqual(rep.summary["overage_amount"], "400.00")
        self.assertEqual(rep.summary["shortage_amount"], "200.00")
        self.assertEqual(rep.summary["accuracy_rate"], 60.0)
        self.assertLess(rep.score, 100)

    def test_clean_scores_100(self):
        rep = audit(CLEAN)
        self.assertEqual(rep.issues, [])
        self.assertEqual(rep.score, 100)

    def test_english_headers_and_tsv(self):
        text = "sku\tname\tunit\tlocation\tbook\tcounted\tcost\nX1\tWidget\tpcs\tA1\t10\t9\t2.5\n"
        rep = audit(text)
        self.assertIn("variance", codes(rep))
        self.assertEqual(rep.summary["shortage_amount"], "2.50")

    def test_gbk_and_fullwidth_numbers(self):
        text = "编码,品名,单位,库位,账面数量,实盘数量,成本单价\nX1,示例,件,A1,１００,１００,５\n"
        rep = audit(text.encode("gbk"))
        self.assertEqual(rep.issues, [])

    def test_huge_and_nonfinite_numbers_rejected_not_crash(self):
        text = ("编码,品名,单位,库位,账面数量,实盘数量,成本单价\n"
                "X1,示例,件,A1,99999999999999999,1,5\n"
                "X2,示例,件,A2,NaN,1,5\n"
                "X3,示例,件,A3,10,Infinity,5\n")
        rep = audit(text)
        self.assertIn("huge_number", codes(rep))
        self.assertEqual(codes(rep).count("bad_number"), 2)

    def test_expired_and_multi_unit(self):
        text = ("编码,品名,单位,库位,批次,账面数量,实盘数量,成本单价,到期日\n"
                "X1,示例,箱,A1,B1,10,10,5,2026-01-01\n"
                "X1,示例,件,A2,B2,3,3,5,\n")
        rep = audit(text)
        self.assertIn("expired", codes(rep))
        self.assertIn("multi_unit", codes(rep))
        self.assertIn("multi_location", codes(rep))

    def test_recount_plan_preserves_unknown_columns(self):
        rep = audit(DEMO)
        headers, rows = recount_rows(rep)
        self.assertIn("供应商备注", headers)
        self.assertEqual(headers[-4:], ["差异数量", "差异金额", "复盘原因", "复盘人"])
        flat = [cell for row in rows for cell in row]
        self.assertIn("虚构供应商甲", flat)
        # 账实一致且已盘的行不进复盘清单（A004/A005 不进）
        self.assertNotIn("A004", flat)
        self.assertIn("A001", flat)

    def test_renderers(self):
        rep = audit(DEMO)
        self.assertIn("健康分", render_text(rep))
        self.assertIn("| 级别 |", render_md(rep))
        payload = json.loads(render_json(rep))
        self.assertEqual(payload["tool"], "stocklint")
        self.assertEqual(payload["summary"]["rows"], 6)

    def test_cli_refuses_overwrite_and_same_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.csv"
            src.write_bytes(CLEAN)
            out = Path(tmp) / "report.md"
            out.write_text("已有内容", encoding="utf-8")
            self.assertEqual(main([str(src), "-o", str(out)]), 2)
            self.assertEqual(out.read_text(encoding="utf-8"), "已有内容")
            self.assertEqual(main([str(src), "-o", str(src)]), 2)
            same = Path(tmp) / "same.csv"
            self.assertEqual(main([str(src), "-o", str(same), "--plan", str(same)]), 2)
            self.assertFalse(same.exists())

    def test_cli_refuses_symlink_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.csv"
            src.write_bytes(CLEAN)
            target = Path(tmp) / "target.md"
            target.write_text("别动我", encoding="utf-8")
            link = Path(tmp) / "link.md"
            os.symlink(target, link)
            self.assertEqual(main([str(src), "-o", str(link)]), 2)
            self.assertEqual(target.read_text(encoding="utf-8"), "别动我")

    def test_cli_plan_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "demo.csv"
            src.write_bytes(DEMO)
            plan = Path(tmp) / "复盘清单.csv"
            self.assertEqual(main([str(src), "--as-of", "2026-12-26", "--plan", str(plan)]), 1)
            self.assertIn("差异数量", plan.read_text(encoding="utf-8"))
            clean = Path(tmp) / "clean.csv"
            clean.write_bytes(CLEAN)
            self.assertEqual(main([str(clean), "--as-of", "2026-12-26"]), 0)
            self.assertEqual(main([str(Path(tmp) / "不存在.csv")]), 2)


if __name__ == "__main__":
    unittest.main()
