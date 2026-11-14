"""Tests for skills/migguard-diff/schema_diff.py."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from _load import load

diff = load("migguard-diff", "schema_diff")
ddl = load("migguard-schema", "ddl_schema")

BASE = """
CREATE TYPE status AS ENUM ('a', 'b');
CREATE TABLE users (
    id bigint PRIMARY KEY,
    email text NOT NULL,
    name varchar(50),
    age integer,
    score numeric(10,2) NOT NULL DEFAULT 0
);
CREATE TABLE posts (id bigint PRIMARY KEY, author_id bigint NOT NULL, title text);
"""


def changes(old_sql, new_sql):
    return diff.diff_snapshots(ddl.snapshot_from_sql(old_sql), ddl.snapshot_from_sql(new_sql))


def of_kind(found, kind):
    return [c for c in found if c["kind"] == kind]


def one(old_extra, new_extra, kind, base=BASE):
    """Apply different extra SQL to the same base schema and return the single change of `kind`."""
    found = changes(base + old_extra, base + new_extra)
    hits = of_kind(found, kind)
    assert len(hits) == 1, (kind, [c["kind"] for c in found])
    return hits[0]


class ColumnChangeTests(unittest.TestCase):
    def test_added_nullable_column_is_safe(self):
        c = one("", "ALTER TABLE users ADD COLUMN bio text;", "column_added")
        self.assertEqual((c["class"], c["object"]), ("additive-safe", "users.bio"))

    def test_added_not_null_with_default_is_safe(self):
        c = one("", "ALTER TABLE users ADD COLUMN plan text NOT NULL DEFAULT 'free';", "column_added")
        self.assertEqual(c["class"], "additive-safe")
        self.assertIn("with a default", c["detail"])

    def test_added_serial_column_counts_as_having_a_default(self):
        c = one("", "ALTER TABLE users ADD COLUMN seq bigserial;", "column_added")
        self.assertEqual(c["class"], "additive-safe")

    def test_added_not_null_without_default_is_breaking(self):
        c = one("", "ALTER TABLE users ADD COLUMN plan text NOT NULL;", "column_added")
        self.assertEqual(c["class"], "breaking")
        self.assertIn("must now set it", c["detail"])
        self.assertEqual(c["column"], "")

    def test_removed_column_is_breaking(self):
        c = one("", "ALTER TABLE users DROP COLUMN age;", "column_removed")
        self.assertEqual((c["class"], c["object"]), ("breaking", "users.age"))
        self.assertIn("later release", c["advice"])

    def test_nullable_to_not_null_is_breaking(self):
        c = one("", "ALTER TABLE users ALTER COLUMN name SET NOT NULL;", "not_null_added")
        self.assertEqual(c["class"], "breaking")

    def test_not_null_to_nullable_is_safe(self):
        c = one("", "ALTER TABLE users ALTER COLUMN email DROP NOT NULL;", "not_null_dropped")
        self.assertEqual(c["class"], "additive-safe")

    def test_default_added_changed_removed(self):
        self.assertEqual(one("", "ALTER TABLE users ALTER COLUMN age SET DEFAULT 1;", "default_added")["class"],
                         "additive-safe")
        self.assertEqual(one("", "ALTER TABLE users ALTER COLUMN score SET DEFAULT 5;", "default_changed")["class"],
                         "expand-contract")
        self.assertEqual(one("", "ALTER TABLE users ALTER COLUMN score DROP DEFAULT;", "default_removed")["class"],
                         "breaking")
        removed = one("ALTER TABLE users ALTER COLUMN age SET DEFAULT 1;", "", "default_removed")
        self.assertEqual(removed["class"], "expand-contract")

    def test_no_changes_means_empty_diff(self):
        self.assertEqual(changes(BASE, BASE), [])
        self.assertEqual(diff.verdict_of([]), "no changes")


class TypeChangeTests(unittest.TestCase):
    CASES = [
        ("integer", "integer", "same"),
        ("integer", "bigint", "widened"),
        ("smallint", "integer", "widened"),
        ("bigint", "integer", "changed"),
        ("integer", "text", "changed"),
        ("varchar(50)", "varchar(100)", "widened_free"),
        ("varchar(50)", "varchar(10)", "changed"),
        ("varchar(50)", "varchar", "widened_free"),
        ("varchar(50)", "text", "widened_free"),
        ("text", "varchar(50)", "changed"),
        ("char(2)", "char(5)", "widened"),
        ("char(2)", "text", "widened"),
        ("numeric(10,2)", "numeric(12,2)", "widened"),
        ("numeric(10,2)", "numeric(8,2)", "changed"),
        ("numeric(10,2)", "numeric(10,4)", "changed"),
        ("numeric(10,2)", "numeric", "widened"),
        ("real", "double precision", "widened"),
        ("timestamp(3)", "timestamp(6)", "widened"),
        ("timestamp", "timestamptz", "changed"),
        ("text[]", "text", "changed"),
        ("integer[]", "bigint[]", "widened"),
        ("uuid", "text", "changed"),
        ("tinyint", "bigint", "widened"),
    ]

    def test_classification_table(self):
        for old, new, expected in self.CASES:
            with self.subTest(old=old, new=new):
                self.assertEqual(diff.classify_type_change(old, new), expected)

    def test_widening_free_is_safe_and_integer_widening_needs_expand_contract(self):
        c = one("", "ALTER TABLE users ALTER COLUMN name TYPE varchar(200);", "type_widened")
        self.assertEqual(c["class"], "additive-safe")
        c = one("", "ALTER TABLE users ALTER COLUMN age TYPE bigint;", "type_widened")
        self.assertEqual(c["class"], "expand-contract")
        self.assertIn("widening", c["detail"])

    def test_narrowing_is_breaking(self):
        c = one("", "ALTER TABLE users ALTER COLUMN name TYPE varchar(10);", "type_changed")
        self.assertEqual(c["class"], "breaking")
        c = one("", "ALTER TABLE users ALTER COLUMN age TYPE text;", "type_changed")
        self.assertEqual(c["class"], "breaking")


class RenameDetectionTests(unittest.TestCase):
    def test_column_rename_is_detected_as_one_breaking_change(self):
        found = changes(BASE, BASE + "ALTER TABLE users RENAME COLUMN email TO email_address;")
        self.assertEqual([c["kind"] for c in found], ["column_renamed"])
        self.assertEqual(found[0]["object"], "users.email")
        self.assertIn("`email_address`", found[0]["detail"])
        self.assertEqual(found[0]["class"], "breaking")

    def test_rename_with_widening_is_still_a_rename(self):
        found = changes(BASE, BASE + "ALTER TABLE users RENAME COLUMN age TO years;\nALTER TABLE users ALTER COLUMN years TYPE bigint;")
        self.assertEqual([c["kind"] for c in found], ["column_renamed"])
        self.assertIn("type integer -> bigint", found[0]["detail"])

    def test_unrelated_drop_and_add_with_different_types_is_not_a_rename(self):
        found = changes(BASE, BASE + "ALTER TABLE users DROP COLUMN age;\nALTER TABLE users ADD COLUMN born date;")
        self.assertEqual(sorted(c["kind"] for c in found), ["column_added", "column_removed"])

    def test_ambiguous_pairs_are_not_guessed(self):
        old = BASE + "ALTER TABLE users ADD COLUMN a1 integer;"
        new = BASE + "ALTER TABLE users DROP COLUMN age;\nALTER TABLE users DROP COLUMN a1;\n" \
                     "ALTER TABLE users ADD COLUMN b1 integer;\nALTER TABLE users ADD COLUMN b2 integer;"
        found = changes(old, new)
        self.assertNotIn("column_renamed", [c["kind"] for c in found])
        self.assertEqual(len(of_kind(found, "column_removed")), 2)

    def test_table_rename_is_detected_by_identical_columns(self):
        found = changes(BASE, BASE.replace("CREATE TABLE posts", "CREATE TABLE articles"))
        self.assertEqual([c["kind"] for c in found], ["table_renamed"])
        self.assertEqual(found[0]["class"], "breaking")

    def test_table_replaced_by_different_table_is_remove_plus_add(self):
        found = changes(BASE, BASE + "DROP TABLE posts;\nCREATE TABLE tags (id int);")
        self.assertEqual(sorted(c["kind"] for c in found), ["table_added", "table_removed"])


class TableAndConstraintTests(unittest.TestCase):
    def test_table_added_and_removed(self):
        c = of_kind(changes(BASE, BASE + "CREATE TABLE tags (id int, name text NOT NULL);"), "table_added")[0]
        self.assertEqual((c["class"], c["table"]), ("additive-safe", "tags"))
        c = of_kind(changes(BASE + "CREATE TABLE tags (id int, name text);", BASE), "table_removed")[0]
        self.assertEqual(c["class"], "breaking")

    def test_new_unique_constraint_and_unique_index_are_breaking(self):
        c = one("", "ALTER TABLE users ADD CONSTRAINT u UNIQUE (email);", "unique_added")
        self.assertEqual((c["class"], c["column"]), ("breaking", "email"))
        c = one("", "CREATE UNIQUE INDEX u ON users (email);", "unique_added")
        self.assertEqual(c["class"], "breaking")

    def test_unique_constraint_replaced_by_equal_unique_index_is_no_change(self):
        found = changes(BASE + "ALTER TABLE users ADD CONSTRAINT u UNIQUE (email);",
                        BASE + "CREATE UNIQUE INDEX other_name ON users (email);")
        self.assertEqual(found, [])

    def test_unique_removed_needs_expand_contract(self):
        c = one("ALTER TABLE users ADD UNIQUE (email);", "", "unique_removed")
        self.assertEqual(c["class"], "expand-contract")
        self.assertIn("ON CONFLICT", c["advice"])

    def test_plain_index_added_and_removed_are_safe(self):
        self.assertEqual(one("", "CREATE INDEX i ON users (name);", "index_added")["class"], "additive-safe")
        self.assertEqual(one("CREATE INDEX i ON users (name);", "", "index_removed")["class"], "additive-safe")

    def test_index_rename_only_is_no_change(self):
        self.assertEqual(changes(BASE + "CREATE INDEX a ON users (name);", BASE + "CREATE INDEX b ON users (name);"), [])

    def test_foreign_key_added_is_breaking_removed_is_safe(self):
        sql = "ALTER TABLE posts ADD CONSTRAINT fk FOREIGN KEY (author_id) REFERENCES users (id);"
        c = one("", sql, "fk_added")
        self.assertEqual((c["class"], c["column"]), ("breaking", "author_id"))
        self.assertEqual(one(sql, "", "fk_removed")["class"], "additive-safe")

    def test_check_constraint_added_is_breaking(self):
        sql = "ALTER TABLE users ADD CONSTRAINT c CHECK (age >= 0);"
        self.assertEqual(one("", sql, "check_added")["class"], "breaking")
        self.assertEqual(one(sql, "", "check_removed")["class"], "additive-safe")

    def test_primary_key_change_is_breaking(self):
        c = one("", "ALTER TABLE users DROP CONSTRAINT users_pkey;\nALTER TABLE users ADD PRIMARY KEY (email);", "pk_changed")
        self.assertEqual(c["class"], "breaking")
        self.assertIn("(id) -> (email)", c["detail"])

    def test_enum_changes(self):
        found = changes(BASE, BASE.replace("('a', 'b')", "('a', 'b', 'c')"))
        self.assertEqual([(c["kind"], c["class"]) for c in found], [("enum_value_added", "additive-safe")])
        found = changes(BASE, BASE.replace("('a', 'b')", "('a')"))
        self.assertEqual([(c["kind"], c["class"]) for c in found], [("enum_value_removed", "breaking")])
        found = changes(BASE, BASE + "CREATE TYPE size AS ENUM ('s');")
        self.assertEqual(found[0]["kind"], "enum_added")
        found = changes(BASE + "CREATE TYPE size AS ENUM ('s');", BASE)
        self.assertEqual((found[0]["kind"], found[0]["class"]), ("enum_removed", "breaking"))

    def test_changes_to_new_tables_are_not_itemised(self):
        found = changes(BASE, BASE + "CREATE TABLE t (id int PRIMARY KEY, x text UNIQUE NOT NULL);")
        self.assertEqual([c["kind"] for c in found], ["table_added"])

    def test_every_kind_has_advice(self):
        for kind in ("table_added", "column_added_required", "type_widened_free", "enum_value_removed"):
            self.assertTrue(diff.ADVICE[kind])

    def test_ordering_puts_breaking_first_and_is_stable(self):
        found = changes(BASE, BASE + "ALTER TABLE users ADD COLUMN bio text;\nALTER TABLE users DROP COLUMN age;\n"
                        "CREATE TABLE tags (id int);")
        ranks = [diff.RANK[c["class"]] for c in found]
        self.assertEqual(ranks, sorted(ranks, reverse=True))
        self.assertEqual(found, changes(BASE, BASE + "ALTER TABLE users ADD COLUMN bio text;\nALTER TABLE users DROP COLUMN age;\n"
                                        "CREATE TABLE tags (id int);"))

    def test_verdicts(self):
        self.assertEqual(diff.verdict_of(changes(BASE, BASE + "CREATE TABLE tags (id int);")), "additive-safe")
        self.assertEqual(diff.verdict_of(changes(BASE, BASE + "ALTER TABLE users ALTER COLUMN age TYPE bigint;")),
                         "needs expand/contract")
        self.assertEqual(diff.verdict_of(changes(BASE, BASE + "ALTER TABLE users DROP COLUMN age;")), "breaking")


class UsageGrepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.write("svc/orders.py", "def f(order):\n    return order.total_cents + order.tax\n"
                                    "sql = 'SELECT total_cents FROM orders'\n")
        self.write("svc/models.py", "class Order(Base):\n    __tablename__ = 'orders'\n    totalCents = Column(Integer)\n")
        self.write("web/unrelated.js", "const total_cents = 5;\n")
        self.write("web/cart.ts", "const q = `SELECT 1 FROM orders`; // order_items too\nlet totalCents = 1;\n")
        self.write("node_modules/dep/x.js", "orders total_cents\n")
        self.write("assets/logo.bin", "orders\0total_cents")
        self.write("docs/readme.txt", "orders total_cents\n")

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def change(self, table="orders", column="total_cents", cls="breaking", kind="column_removed"):
        return {"class": cls, "kind": kind, "table": table, "column": column, "object": f"{table}.{column}",
                "detail": "", "advice": ""}

    def usage(self, changes, **kw):
        return diff.grep_usage(str(self.root), changes, relative_to=str(self.root), **kw)

    def hits(self, result, target):
        return [(h["file"], h["line"], h["match"]) for r in result if r["target"] == target for h in r["hits"]]

    def test_column_hits_only_in_files_that_mention_the_table(self):
        result = self.usage([self.change()])
        found = self.hits(result, "orders.total_cents")
        self.assertIn(("svc/orders.py", 2, "column"), found)
        self.assertIn(("svc/orders.py", 3, "column"), found)
        self.assertIn(("svc/models.py", 3, "column"), found)
        self.assertIn(("web/cart.ts", 2, "column"), found)
        self.assertNotIn("web/unrelated.js", {f for f, _, _ in found})

    def test_any_file_mode_includes_unrelated_files(self):
        found = self.hits(self.usage([self.change()], any_file=True), "orders.total_cents")
        self.assertIn(("web/unrelated.js", 1, "column"), found)

    def test_table_level_target_finds_table_and_model_guess(self):
        found = self.hits(self.usage([self.change(column="", kind="table_removed")]), "orders")
        self.assertIn(("svc/orders.py", 3, "table"), found)
        self.assertIn(("svc/models.py", 1, "model guess"), found)
        self.assertIn(("svc/models.py", 2, "table"), found)
        self.assertNotIn("web/unrelated.js", {f for f, _, _ in found})

    def test_vendor_dirs_binaries_and_unlisted_extensions_are_skipped(self):
        files = {h["file"] for r in self.usage([self.change(column="")]) for h in r["hits"]}
        self.assertNotIn("node_modules/dep/x.js", files)
        self.assertNotIn("assets/logo.bin", files)
        self.assertNotIn("docs/readme.txt", files)
        found = {h["file"] for r in self.usage([self.change(column="")], exts={".txt"}) for h in r["hits"]}
        self.assertEqual(found, {"docs/readme.txt"})

    def test_exclude_dir(self):
        files = {h["file"] for r in self.usage([self.change(column="")], exclude_dirs={"web"}) for h in r["hits"]}
        self.assertFalse(any(f.startswith("web/") for f in files))

    def test_safe_changes_are_skipped_unless_asked(self):
        safe = self.change(cls="additive-safe", kind="column_added")
        self.assertEqual(self.usage([safe]), [])
        self.assertEqual(len(self.usage([safe], include_safe=True)), 1)

    def test_max_hits_truncates(self):
        result = self.usage([self.change()], max_hits=2)
        self.assertEqual(len(result[0]["hits"]), 2)
        self.assertTrue(result[0]["truncated"])

    def test_comma_joined_columns_become_separate_targets(self):
        c = self.change(column="total_cents,tax", kind="unique_added")
        self.assertEqual([r["target"] for r in self.usage([c])], ["orders.tax", "orders.total_cents"])

    def test_snake_and_camel_variants(self):
        found = self.hits(self.usage([self.change()]), "orders.total_cents")
        self.assertIn(("web/cart.ts", 2, "column"), found)

    def test_missing_folder_raises(self):
        with self.assertRaises(FileNotFoundError):
            diff.grep_usage(str(self.root / "nope"), [])

    def test_name_helpers(self):
        self.assertEqual(diff.singular("categories"), "category")
        self.assertEqual(diff.singular("addresses"), "address")
        self.assertEqual(diff.singular("orders"), "order")
        self.assertEqual(diff.singular("status"), "status")
        self.assertEqual(diff.camel("order_items", True), "OrderItems")
        self.assertEqual(diff.camel("total_cents", False), "totalCents")

    def test_word_boundaries(self):
        self.write("svc/other.py", "reorders = 1\norders_archive = 2\n")
        files = {h["file"] for r in self.usage([self.change(column="")]) for h in r["hits"]}
        self.assertNotIn("svc/other.py", files)


class LoadingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "m").mkdir()
        (self.root / "m" / "0001_a.sql").write_text("CREATE TABLE a (x int);\n", encoding="utf-8")
        (self.root / "m" / "0002_b.sql").write_text("ALTER TABLE a ADD COLUMN y int NOT NULL;\n", encoding="utf-8")

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = diff.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def test_folder_with_until_flags(self):
        m = self.root / "m"
        code, out, _ = self.call(m, m, "--old-until", "0001", "--json", "--relative-to", self.root)
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data["old"], "m (until 0001)")
        self.assertEqual(data["new"], "m")
        self.assertEqual(data["verdict"], "breaking")
        self.assertEqual([c["kind"] for c in data["changes"]], ["column_added"])

    def test_json_snapshots(self):
        old = ddl.snapshot_from_sql("CREATE TABLE a (x int);")
        new = ddl.snapshot_from_sql("CREATE TABLE a (x int, y text);")
        (self.root / "old.json").write_text(json.dumps(old), encoding="utf-8")
        (self.root / "new.json").write_text(json.dumps(new), encoding="utf-8")
        code, out, _ = self.call(self.root / "old.json", self.root / "new.json", "--json")
        data = json.loads(out)
        self.assertEqual(data["verdict"], "additive-safe")
        self.assertEqual(data["summary"], {"additive-safe": 1, "expand-contract": 0, "breaking": 0})

    def test_mix_of_snapshot_and_folder(self):
        old = ddl.snapshot_from_sql("CREATE TABLE a (x int);")
        (self.root / "old.json").write_text(json.dumps(old), encoding="utf-8")
        code, out, _ = self.call(self.root / "old.json", self.root / "m", "--json")
        self.assertEqual([c["kind"] for c in json.loads(out)["changes"]], ["column_added"])

    def test_snapshot_without_tables_is_rejected(self):
        (self.root / "bad.json").write_text("{}", encoding="utf-8")
        code, _, err = self.call(self.root / "bad.json", self.root / "m")
        self.assertEqual(code, 2)
        self.assertIn("not a ddl_schema.py snapshot", err)

    def test_malformed_json_and_missing_paths_exit_2(self):
        (self.root / "bad.json").write_text("{nope", encoding="utf-8")
        self.assertEqual(self.call(self.root / "bad.json", self.root / "m")[0], 2)
        self.assertEqual(self.call(self.root / "m", self.root / "missing")[0], 2)
        self.assertEqual(self.call(self.root / "m", self.root / "m", "--grep-usage", self.root / "missing")[0], 2)
        self.assertEqual(self.call(self.root / "m", self.root / "m", "--new-until", "zzz")[0], 2)

    def test_fail_on(self):
        m = self.root / "m"
        self.assertEqual(self.call(m, m, "--old-until", "0001", "--fail-on", "breaking")[0], 1)
        self.assertEqual(self.call(m, m, "--old-until", "0001", "--fail-on", "expand-contract")[0], 1)
        self.assertEqual(self.call(m, m, "--old-until", "0001", "--fail-on", "never")[0], 0)
        self.assertEqual(self.call(m, m, "--fail-on", "breaking")[0], 0)

    def test_markdown_report_with_usage(self):
        src = self.root / "src"
        src.mkdir()
        (src / "app.py").write_text("sql = 'INSERT INTO a (x) VALUES (1)'\n", encoding="utf-8")
        m = self.root / "m"
        code, out, _ = self.call(m, m, "--old-until", "0001", "--grep-usage", src, "--relative-to", self.root)
        self.assertEqual(code, 0)
        self.assertIn("# Schema diff", out)
        self.assertIn("- Verdict: **breaking** (1 breaking)", out)
        self.assertIn("| 1 | breaking | `a.y` |", out)
        self.assertIn("## Code that references the affected objects", out)
        self.assertIn("`src/app.py:1` (table)", out)
        self.assertIn("a miss is not proof it is safe", out)

    def test_no_changes_report(self):
        m = self.root / "m"
        code, out, _ = self.call(m, m)
        self.assertIn("No schema changes.", out)
        self.assertIn("- Verdict: **no changes**", out)

    def test_output_file_is_lf_and_deterministic(self):
        m = self.root / "m"
        target = self.root / "out" / "d.md"
        self.call(m, m, "--old-until", "0001", "-o", target, "--relative-to", self.root)
        first = target.read_bytes()
        self.assertNotIn(b"\r\n", first)
        self.call(m, m, "--old-until", "0001", "-o", target, "--relative-to", self.root)
        self.assertEqual(first, target.read_bytes())

    def test_ddl_schema_missing_gives_a_clear_error(self):
        original = diff.load_ddl_schema
        try:
            def boom():
                raise ValueError("ddl_schema.py (skills/migguard-schema) is needed")
            diff.load_ddl_schema = boom
            code, _, err = self.call(self.root / "m", self.root / "m")
        finally:
            diff.load_ddl_schema = original
        self.assertEqual(code, 2)
        self.assertIn("is needed", err)

    def test_mysql_dialect_for_folders(self):
        folder = self.root / "my"
        folder.mkdir()
        (folder / "0001.sql").write_text("CREATE TABLE `a` (`x` int);\n", encoding="utf-8")
        (folder / "0002.sql").write_text("ALTER TABLE `a` ADD COLUMN `y` int;\n", encoding="utf-8")
        code, out, _ = self.call(folder, folder, "--old-until", "0001", "--dialect", "mysql", "--json")
        self.assertEqual([c["kind"] for c in json.loads(out)["changes"]], ["column_added"])


if __name__ == "__main__":
    unittest.main()
