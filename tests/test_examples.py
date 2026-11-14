"""The bundled demo: committed outputs must be exactly what the scripts produce (examples/regenerate.py)."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from _load import ROOT, load, load_path

regen = load_path(ROOT / "examples" / "regenerate.py", "regenerate_under_test")
lint = load("migguard-lint", "sql_lint")
OUTPUT = ROOT / "examples" / "output"
MIGRATIONS = ROOT / "examples" / "migrations"
EXPECTED = ["diff-report.md", "erd.mmd", "lint-report.md", "schema.json", "schema.md"]


class DeterminismTests(unittest.TestCase):
    def test_regenerating_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            written = regen.generate(Path(tmp))
            self.assertEqual(written, EXPECTED)
            self.assertEqual(regen.compare(OUTPUT, Path(tmp)), [])

    def test_committed_outputs_are_exactly_the_expected_files(self):
        found = sorted(p.relative_to(OUTPUT).as_posix() for p in OUTPUT.rglob("*") if p.is_file())
        self.assertEqual(found, EXPECTED)

    def test_check_mode(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(regen.main(["--check"]), 0)
        self.assertIn("up to date", out.getvalue())

    def test_compare_reports_differences(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            (Path(a) / "x.txt").write_text("1", encoding="utf-8")
            (Path(b) / "x.txt").write_text("2", encoding="utf-8")
            (Path(b) / "y.txt").write_text("2", encoding="utf-8")
            self.assertEqual(regen.compare(Path(a), Path(b)), ["y.txt: not committed", "x.txt: content differs"])

    def test_outputs_use_lf(self):
        for name in EXPECTED:
            with self.subTest(file=name):
                self.assertNotIn(b"\r\n", (OUTPUT / name).read_bytes())

    def test_outputs_do_not_contain_machine_specific_paths(self):
        for name in EXPECTED:
            text = (OUTPUT / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                self.assertNotIn(str(ROOT), text)
                self.assertNotIn("C:\\", text)
                self.assertNotIn("\\", text.replace("\\|", ""), "paths in outputs use forward slashes")


class FixtureTests(unittest.TestCase):
    def test_eight_ordered_migrations(self):
        names = [p.name for p in sorted(MIGRATIONS.glob("*.sql"))]
        self.assertEqual(len(names), 8)
        self.assertEqual([n[:4] for n in names], [f"{i:04d}" for i in range(1, 9)])

    def test_lint_flags_the_dangerous_files_and_passes_the_safe_ones(self):
        opts = lint.Options(sizes=lint.parse_sizes(["orders=5M", "customers=2M"]))
        result = lint.run_lint([str(MIGRATIONS)], opts, str(ROOT))
        by_file = {}
        for f in result["findings"]:
            by_file.setdefault(Path(f["file"]).name, set()).add(f["rule"])
        self.assertEqual(by_file["0004_add_shipping_columns.sql"], {"MG001", "MG002", "MG003", "MG016"})
        self.assertEqual(by_file["0006_rename_total.sql"], {"MG006", "MG007", "MG016"})
        self.assertEqual(by_file["0007_split_customer_name.sql"], {"MG004", "MG013", "MG016", "MG018"})
        self.assertEqual(by_file["0008_require_display_name.sql"], {"MG010"})
        for safe in ("0001_create_customers.sql", "0002_create_orders.sql", "0003_index_orders_customer.sql",
                     "0005_add_notes_and_item_fk.sql"):
            self.assertNotIn(safe, by_file)

    def test_snapshot_matches_the_fixture(self):
        data = json.loads((OUTPUT / "schema.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(data["tables"]), ["customers", "order_items", "orders"])
        self.assertEqual(data["not_understood"], [])
        self.assertEqual(data["enums"], {"order_status": ["pending", "paid", "shipped"]})
        orders = {c["name"]: c for c in data["tables"]["orders"]["columns"]}
        self.assertIn("amount_cents", orders)
        self.assertNotIn("total_cents", orders)
        self.assertEqual(orders["amount_cents"]["type"], "bigint")

    def test_diff_report_has_all_classes_the_readme_relies_on(self):
        text = (OUTPUT / "diff-report.md").read_text(encoding="utf-8")
        self.assertIn("| breaking |", text)
        self.assertIn("| additive-safe |", text)
        self.assertIn("examples/app/dashboard.js", text)

    def test_example_app_is_valid_python_and_stays_fictional(self):
        compile((ROOT / "examples" / "app" / "orders_service.py").read_text(encoding="utf-8"), "orders_service.py", "exec")
        for path in (ROOT / "examples").rglob("*"):
            if path.is_file() and path.suffix in {".sql", ".py", ".js", ".md", ".json", ".mmd"}:
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"(?i)postgres(ql)?://|mysql://|password\s*=", path.name)


if __name__ == "__main__":
    unittest.main()
