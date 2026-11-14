"""Tests for skills/migguard-lint/sql_lint.py."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from _load import load

lint = load("migguard-lint", "sql_lint")


def run(sql, dialect="postgres", sizes=None, assume_tx=False, ignore=(), hints=None):
    opts = lint.Options(dialect=dialect, sizes=lint.parse_sizes(sizes or []),
                        assume_transaction=assume_tx, ignore=set(ignore))
    findings, _ = lint.lint_text(sql, "t.sql", opts, hints)
    return findings


def rules(sql, **kw):
    return [f.rule for f in run(sql, **kw)]


def only(sql, rule, **kw):
    found = [f for f in run(sql, **kw) if f.rule == rule]
    assert found, f"{rule} not raised for: {sql}"
    return found[0]


LOCK = "SET lock_timeout = '3s';\n"


class SplitterTests(unittest.TestCase):
    def codes(self, sql, dialect="postgres"):
        return [s.code for s in lint.split_statements(sql, dialect)]

    def test_basic_split_and_trailing_statement(self):
        self.assertEqual(self.codes("SELECT 1; SELECT 2"), ["SELECT 1", "SELECT 2"])

    def test_semicolon_inside_single_quotes(self):
        self.assertEqual(self.codes("INSERT INTO t VALUES ('a;b'); SELECT 1;"),
                         ["INSERT INTO t VALUES ('a;b')", "SELECT 1"])

    def test_doubled_quote_escape(self):
        self.assertEqual(len(self.codes("SELECT 'it''s; fine'; SELECT 2;")), 2)

    def test_semicolon_in_line_comment(self):
        self.assertEqual(self.codes("SELECT 1 -- done; really\n; SELECT 2;"), ["SELECT 1", "SELECT 2"])

    def test_semicolon_in_block_comment_and_nesting(self):
        self.assertEqual(self.codes("SELECT /* a; /* nested; */ still; */ 1; SELECT 2;"), ["SELECT 1", "SELECT 2"])

    def test_mysql_block_comments_do_not_nest(self):
        out = self.codes("SELECT /* a /* b */ 1; SELECT 2;", "mysql")
        self.assertEqual(out, ["SELECT 1", "SELECT 2"])

    def test_double_quoted_identifier_with_semicolon(self):
        self.assertEqual(self.codes('SELECT "a;b" FROM t; SELECT 2;'), ['SELECT "a;b" FROM t', "SELECT 2"])

    def test_dollar_quoting(self):
        sql = "CREATE FUNCTION f() RETURNS void AS $$ BEGIN PERFORM 1; PERFORM 2; END $$ LANGUAGE plpgsql; SELECT 1;"
        out = self.codes(sql)
        self.assertEqual(len(out), 2)
        self.assertTrue(out[0].endswith("LANGUAGE plpgsql"))

    def test_tagged_dollar_quoting(self):
        sql = "DO $body$ BEGIN EXECUTE 'a;b'; END $body$; SELECT 1;"
        self.assertEqual(len(self.codes(sql)), 2)

    def test_dollar_parameter_is_not_a_quote(self):
        self.assertEqual(len(self.codes("PREPARE p AS SELECT $1; SELECT $2;")), 2)

    def test_postgres_backslash_only_in_e_strings(self):
        self.assertEqual(len(self.codes("SELECT 'a\\'; SELECT 2;")), 2)
        self.assertEqual(len(self.codes("SELECT E'a\\'b;'; SELECT 2;")), 2)

    def test_mysql_backslash_escapes(self):
        self.assertEqual(len(self.codes("SELECT 'a\\'b;c'; SELECT 2;", "mysql")), 2)

    def test_mysql_hash_comment(self):
        self.assertEqual(self.codes("SELECT 1; # drop table x;\nSELECT 2;", "mysql"), ["SELECT 1", "SELECT 2"])

    def test_delimiter_command(self):
        sql = "DELIMITER //\nCREATE PROCEDURE p() BEGIN SELECT 1; SELECT 2; END//\nDELIMITER ;\nSELECT 3;"
        out = self.codes(sql, "mysql")
        self.assertEqual(len(out), 2)
        self.assertIn("SELECT 1; SELECT 2;", out[0])

    def test_line_numbers_point_at_first_real_token(self):
        stmts = lint.split_statements("-- header\n\n/* x\ny */\nSELECT 1;\n\nSELECT\n 2;")
        self.assertEqual([s.line for s in stmts], [5, 7])

    def test_empty_and_comment_only_chunks_are_dropped(self):
        self.assertEqual(self.codes(";;-- nothing\n;/* x */;"), [])

    def test_masked_hides_literals_but_code_keeps_them(self):
        stmt = lint.split_statements("UPDATE t SET a = 'DROP TABLE x' WHERE b = $$ ; $$;")[0]
        self.assertNotIn("DROP", stmt.masked)
        self.assertIn("DROP TABLE x", stmt.code)

    def test_raw_keeps_leading_comments(self):
        stmt = lint.split_statements("SELECT 1;\n-- migguard-ignore: MG003\nCREATE INDEX i ON t (a);")[1]
        self.assertIn("migguard-ignore", stmt.raw)
        self.assertNotIn("migguard-ignore", stmt.code)

    def test_whitespace_collapsed_outside_literals(self):
        self.assertEqual(self.codes("SELECT   a,\n\t b  FROM  t;"), ["SELECT a, b FROM t"])
        self.assertEqual(self.codes("SELECT 'a   b';"), ["SELECT 'a   b'"])

    def test_split_top_and_top_level(self):
        self.assertEqual(lint.split_top("a int, b numeric(10,2), c text DEFAULT 'x,y'"),
                         ["a int", "b numeric(10,2)", "c text DEFAULT 'x,y'"])
        self.assertNotIn("WHERE", lint.top_level("DELETE FROM t USING (SELECT 1 WHERE true) x"))

    def test_strip_down_section(self):
        self.assertEqual(lint.strip_down_section("A;\n-- +goose Down\nB;"), "A;\n")
        self.assertEqual(lint.strip_down_section("A;\n-- migrate:down\nB;"), "A;\n")
        self.assertEqual(lint.strip_down_section("A;"), "A;")

    def test_natural_sort(self):
        names = ["V10__a.sql", "V2__b.sql", "V1__c.sql"]
        self.assertEqual(sorted(names, key=lint.natural_key), ["V1__c.sql", "V2__b.sql", "V10__a.sql"])

    def test_identifier_helpers(self):
        self.assertEqual(lint.norm_qname('"Public"."Users"'), "Public.Users")
        self.assertEqual(lint.norm_qname("public.Users"), "users")
        self.assertEqual(lint.norm_qname("`db`.`T`"), "db.T")
        self.assertEqual(lint.ident_list('a, "B" DESC, lower(c)'), ["a", "B", "lower(c)"])


class AddColumnRuleTests(unittest.TestCase):
    def test_mg001_not_null_without_default(self):
        f = only(LOCK + "ALTER TABLE users ADD COLUMN age int NOT NULL;", "MG001")
        self.assertEqual(f.table, "users")
        self.assertEqual(f.severity, "high")
        self.assertIn("SET NOT NULL", f.fix_sql)

    def test_mg001_not_raised_with_default_or_nullable(self):
        self.assertNotIn("MG001", rules(LOCK + "ALTER TABLE users ADD COLUMN age int NOT NULL DEFAULT 0;"))
        self.assertNotIn("MG001", rules(LOCK + "ALTER TABLE users ADD COLUMN age int;"))

    def test_mg001_default_null_does_not_count_as_default(self):
        self.assertIn("MG001", rules(LOCK + "ALTER TABLE users ADD COLUMN age int NOT NULL DEFAULT NULL;"))

    def test_mg001_if_not_exists_and_quoted_names(self):
        f = only(LOCK + 'ALTER TABLE "public"."Users" ADD COLUMN IF NOT EXISTS "Age" int NOT NULL;', "MG001")
        self.assertEqual(f.table, "Users")

    def test_mg001_mysql_is_medium(self):
        self.assertEqual(only("ALTER TABLE users ADD COLUMN age INT NOT NULL, ALGORITHM=INSTANT;", "MG001",
                              dialect="mysql").severity, "medium")

    def test_mg002_volatile_defaults(self):
        for default in ("gen_random_uuid()", "random()", "clock_timestamp()", "nextval('s')",
                        "uuid_generate_v4()"):
            with self.subTest(default=default):
                sql = LOCK + f"ALTER TABLE t ADD COLUMN c text NOT NULL DEFAULT {default};"
                self.assertIn("MG002", rules(sql))
                self.assertNotIn("MG001", rules(sql))

    def test_mg002_serial_identity_and_generated(self):
        self.assertIn("MG002", rules(LOCK + "ALTER TABLE t ADD COLUMN n bigserial;"))
        self.assertIn("MG002", rules(LOCK + "ALTER TABLE t ADD COLUMN n bigint GENERATED ALWAYS AS IDENTITY;"))
        self.assertIn("MG002", rules(LOCK + "ALTER TABLE t ADD COLUMN n int GENERATED ALWAYS AS (a + b) STORED;"))

    def test_mg002_stable_defaults_are_fine(self):
        for default in ("now()", "'USD'", "0", "current_timestamp", "'{}'::jsonb", "true"):
            with self.subTest(default=default):
                self.assertEqual(rules(LOCK + f"ALTER TABLE t ADD COLUMN c text NOT NULL DEFAULT {default};"), [])

    def test_mg002_not_for_mysql(self):
        self.assertNotIn("MG002", rules("ALTER TABLE t ADD COLUMN c text NOT NULL DEFAULT random(), ALGORITHM=INPLACE, LOCK=NONE;",
                                        dialect="mysql"))

    def test_multiple_actions_in_one_statement(self):
        found = rules(LOCK + "ALTER TABLE t ADD COLUMN a int NOT NULL, ADD COLUMN b uuid DEFAULT gen_random_uuid();")
        self.assertEqual(sorted(found), ["MG001", "MG002"])

    def test_inline_references_and_unique(self):
        sql = LOCK + "ALTER TABLE t ADD COLUMN owner_id bigint REFERENCES users (id);"
        self.assertEqual(only(sql, "MG008").severity, "medium")
        self.assertIn("NOT VALID", only(sql, "MG008").fix_sql)
        self.assertIn("MG018", rules(LOCK + "ALTER TABLE t ADD COLUMN slug text UNIQUE;"))

    def test_new_table_in_same_file_is_exempt(self):
        sql = "CREATE TABLE t (id int);\nALTER TABLE t ADD COLUMN a int NOT NULL;\nCREATE INDEX i ON t (a);"
        self.assertEqual(rules(sql), [])


class IndexRuleTests(unittest.TestCase):
    def test_mg003_index_without_concurrently(self):
        f = only(LOCK + "CREATE INDEX idx ON orders (customer_id);", "MG003")
        self.assertIn("CREATE INDEX CONCURRENTLY idx ON orders", f.fix_sql)
        self.assertEqual(f.table, "orders")

    def test_mg003_unique_index_and_schema_and_if_not_exists(self):
        f = only(LOCK + "CREATE UNIQUE INDEX IF NOT EXISTS u ON public.orders USING btree (a, b) WHERE a > 0;", "MG003")
        self.assertIn("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS", f.fix_sql)

    def test_mg003_concurrently_is_fine(self):
        self.assertEqual(rules(LOCK + "CREATE INDEX CONCURRENTLY idx ON orders (a);"), [])

    def test_mg003_not_for_mysql_but_mg017(self):
        found = rules("CREATE INDEX idx ON orders (a);", dialect="mysql")
        self.assertNotIn("MG003", found)
        self.assertIn("MG017", found)

    def test_mg015_concurrently_in_explicit_transaction(self):
        sql = LOCK + "BEGIN;\nCREATE INDEX CONCURRENTLY idx ON orders (a);\nCOMMIT;"
        self.assertIn("MG015", rules(sql))

    def test_mg015_after_commit_is_fine(self):
        sql = LOCK + "BEGIN;\nSELECT 1;\nCOMMIT;\nCREATE INDEX CONCURRENTLY idx ON orders (a);"
        self.assertNotIn("MG015", rules(sql))

    def test_mg015_assume_transaction(self):
        sql = LOCK + "CREATE INDEX CONCURRENTLY idx ON orders (a);"
        self.assertNotIn("MG015", rules(sql))
        self.assertIn("MG015", rules(sql, assume_tx=True))

    def test_mg015_drop_index_concurrently_in_tx(self):
        self.assertIn("MG015", rules(LOCK + "BEGIN;\nDROP INDEX CONCURRENTLY idx;\nCOMMIT;"))

    def test_mg023_drop_index_without_concurrently(self):
        f = only(LOCK + "DROP INDEX idx_orders_a;", "MG023")
        self.assertIn("DROP INDEX CONCURRENTLY", f.fix_sql)
        self.assertNotIn("MG023", rules(LOCK + "DROP INDEX CONCURRENTLY idx_orders_a;"))

    def test_mg022_drop_index_on_fk_column_across_statements(self):
        sql = ("CREATE TABLE orders (id int, customer_id int REFERENCES customers (id));\n"
               "CREATE INDEX idx_orders_customer ON orders (customer_id);\n" + LOCK +
               "DROP INDEX CONCURRENTLY idx_orders_customer;")
        f = only(sql, "MG022")
        self.assertEqual(f.table, "orders")
        self.assertEqual(f.severity, "high")

    def test_mg022_table_level_foreign_key_and_alter_fk(self):
        sql = ("CREATE TABLE a (id int, b_id int, FOREIGN KEY (b_id) REFERENCES b (id));\n"
               "CREATE INDEX a_b ON a (b_id);\nDROP INDEX CONCURRENTLY a_b;")
        self.assertIn("MG022", rules(sql))
        sql = ("ALTER TABLE a ADD CONSTRAINT fk FOREIGN KEY (b_id) REFERENCES b (id) NOT VALID;\n"
               "CREATE INDEX CONCURRENTLY a_b ON a (b_id);\nDROP INDEX CONCURRENTLY a_b;")
        self.assertIn("MG022", rules(LOCK + sql))

    def test_mg022_not_raised_for_non_fk_index(self):
        sql = ("CREATE TABLE a (id int, b_id int REFERENCES b (id), note text);\n"
               "CREATE INDEX a_note ON a (note);\nDROP INDEX CONCURRENTLY a_note;")
        self.assertNotIn("MG022", rules(sql))

    def test_mg022_unknown_fk_looking_index_is_medium(self):
        f = only("DROP INDEX CONCURRENTLY idx_orders_customer_id;", "MG022")
        self.assertEqual(f.severity, "medium")
        self.assertIn("not defined", f.detail)

    def test_mg022_unknown_ordinary_index_is_quiet(self):
        self.assertNotIn("MG022", rules("DROP INDEX CONCURRENTLY idx_orders_note;"))

    def test_mg022_mysql(self):
        sql = ("CREATE TABLE a (id int, b_id int, FOREIGN KEY (b_id) REFERENCES b (id));\n"
               "CREATE INDEX a_b ON a (b_id);\nDROP INDEX a_b ON a;")
        self.assertIn("MG022", rules(sql, dialect="mysql"))


class DestructiveRuleTests(unittest.TestCase):
    def test_mg004_drop_column(self):
        f = only(LOCK + "ALTER TABLE users DROP COLUMN legacy_flag;", "MG004")
        self.assertIn("legacy_flag", f.detail)
        self.assertIn("ALTER TABLE users DROP COLUMN legacy_flag", f.fix_sql)

    def test_mg004_variants(self):
        self.assertIn("MG004", rules(LOCK + "ALTER TABLE users DROP COLUMN IF EXISTS x CASCADE;"))
        self.assertIn("MG004", rules("ALTER TABLE users DROP x, ALGORITHM=INPLACE, LOCK=NONE;", dialect="mysql"))

    def test_mg004_not_for_drop_constraint_default_or_index(self):
        for stmt in ("ALTER TABLE users DROP CONSTRAINT c;", "ALTER TABLE users ALTER COLUMN a DROP DEFAULT;",
                     "ALTER TABLE users ALTER COLUMN a DROP NOT NULL;"):
            with self.subTest(stmt=stmt):
                self.assertNotIn("MG004", rules(LOCK + stmt))
        self.assertNotIn("MG004", rules("ALTER TABLE t DROP INDEX i, ALGORITHM=INPLACE, LOCK=NONE;", dialect="mysql"))

    def test_mg005_drop_table(self):
        f = only(LOCK + "DROP TABLE IF EXISTS legacy_orders;", "MG005")
        self.assertEqual(f.severity, "critical")
        self.assertEqual(f.table, "legacy_orders")

    def test_mg005_multiple_tables_and_cascade(self):
        found = [f.table for f in run(LOCK + "DROP TABLE a, public.b CASCADE;") if f.rule == "MG005"]
        self.assertEqual(found, ["a", "b"])

    def test_mg005_table_created_in_same_file_is_exempt(self):
        self.assertEqual(rules("CREATE TABLE tmp (id int);\nDROP TABLE tmp;"), [])

    def test_mg011_truncate(self):
        self.assertEqual(only(LOCK + "TRUNCATE TABLE a, b RESTART IDENTITY CASCADE;", "MG011").severity, "critical")
        self.assertEqual(rules(LOCK + "TRUNCATE a;"), ["MG011"])

    def test_mg012_delete_without_where(self):
        self.assertIn("MG012", rules("DELETE FROM sessions;"))
        self.assertIn("MG012", rules("DELETE FROM sessions WHERE true;"))
        self.assertIn("MG012", rules("DELETE FROM sessions WHERE 1 = 1;"))
        self.assertNotIn("MG012", rules("DELETE FROM sessions WHERE expires_at < now();"))

    def test_mg012_where_inside_subquery_does_not_count(self):
        self.assertIn("MG012", rules("DELETE FROM a USING (SELECT id FROM b WHERE x) s;"))

    def test_mg013_update_without_where(self):
        self.assertIn("MG013", rules("UPDATE users SET plan = 'free';"))
        self.assertNotIn("MG013", rules("UPDATE users SET plan = 'free' WHERE plan IS NULL;"))
        self.assertIn("MG013", rules("UPDATE ONLY public.users u SET plan = 'free';"))

    def test_keywords_in_comments_and_strings_do_not_trigger(self):
        sql = "-- DROP TABLE users;\n/* TRUNCATE users; */\nINSERT INTO notes VALUES ('DELETE FROM users; DROP TABLE x');"
        self.assertEqual(rules(sql), [])

    def test_mg014_lock_table(self):
        self.assertEqual(only("LOCK TABLE users;", "MG014").severity, "high")
        self.assertEqual(only("LOCK TABLE users IN SHARE MODE;", "MG014").severity, "medium")
        self.assertIn("MG014", rules("LOCK TABLES users WRITE;", dialect="mysql"))

    def test_mg024_rewrite_commands(self):
        for sql in ("VACUUM FULL orders;", "CLUSTER orders USING idx;", "REINDEX TABLE orders;"):
            with self.subTest(sql=sql):
                self.assertIn("MG024", rules(sql))
        self.assertNotIn("MG024", rules("REINDEX TABLE CONCURRENTLY orders;"))
        self.assertNotIn("MG024", rules("VACUUM orders;"))

    def test_mg020_do_block(self):
        f = only("DO $$ BEGIN DELETE FROM users; END $$;", "MG020")
        self.assertEqual(f.severity, "low")
        self.assertNotIn("MG012", rules("DO $$ BEGIN DELETE FROM users; END $$;"))


class RewriteRuleTests(unittest.TestCase):
    def test_mg006_rename_column_and_table(self):
        f = only(LOCK + "ALTER TABLE users RENAME COLUMN name TO full_name;", "MG006")
        self.assertIn("`name`", f.detail)
        self.assertIn("MG006", rules(LOCK + "ALTER TABLE users RENAME name TO full_name;"))
        f = only(LOCK + "ALTER TABLE users RENAME TO members;", "MG006")
        self.assertIn("CREATE VIEW users", f.fix_sql)

    def test_mg006_not_for_constraint_or_index_rename(self):
        self.assertNotIn("MG006", rules(LOCK + "ALTER TABLE users RENAME CONSTRAINT a TO b;"))
        self.assertNotIn("MG006", rules(LOCK + "ALTER INDEX a RENAME TO b;"))

    def test_mg006_mysql_rename_table_and_change(self):
        self.assertIn("MG006", rules("RENAME TABLE users TO members;", dialect="mysql"))
        found = rules("ALTER TABLE t CHANGE COLUMN a b INT, ALGORITHM=INPLACE, LOCK=NONE;", dialect="mysql")
        self.assertIn("MG006", found)
        self.assertIn("MG007", found)
        found = rules("ALTER TABLE t CHANGE COLUMN a a BIGINT, ALGORITHM=INPLACE, LOCK=NONE;", dialect="mysql")
        self.assertNotIn("MG006", found)

    def test_mg007_alter_column_type(self):
        self.assertEqual(only(LOCK + "ALTER TABLE t ALTER COLUMN n TYPE bigint;", "MG007").severity, "high")
        self.assertIn("MG007", rules(LOCK + "ALTER TABLE t ALTER n SET DATA TYPE numeric(12,2);"))

    def test_mg007_text_target_is_medium_and_using_is_high(self):
        self.assertEqual(only(LOCK + "ALTER TABLE t ALTER COLUMN n TYPE text;", "MG007").severity, "medium")
        f = only(LOCK + "ALTER TABLE t ALTER COLUMN n TYPE text USING n::text;", "MG007")
        self.assertEqual(f.severity, "high")
        self.assertIn("USING", f.detail)

    def test_mg007_mysql_modify(self):
        f = rules("ALTER TABLE t MODIFY COLUMN n BIGINT NOT NULL, ALGORITHM=INPLACE, LOCK=NONE;", dialect="mysql")
        self.assertIn("MG007", f)

    def test_mg008_foreign_key(self):
        sql = LOCK + "ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (customer_id) REFERENCES customers (id);"
        f = only(sql, "MG008")
        self.assertIn("NOT VALID", f.fix_sql)
        self.assertIn("VALIDATE CONSTRAINT fk", f.fix_sql)

    def test_mg008_not_valid_is_fine(self):
        sql = (LOCK + "ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (customer_id) REFERENCES customers (id) NOT VALID;\n"
               "ALTER TABLE orders VALIDATE CONSTRAINT fk;")
        self.assertEqual(rules(sql), [])

    def test_mg008_unnamed_foreign_key(self):
        self.assertIn("MG008", rules(LOCK + "ALTER TABLE orders ADD FOREIGN KEY (c) REFERENCES t (id);"))

    def test_mg009_check_constraint(self):
        sql = LOCK + "ALTER TABLE orders ADD CONSTRAINT pos CHECK (total > 0);"
        self.assertIn("(total > 0) NOT VALID", only(sql, "MG009").fix_sql)
        self.assertNotIn("MG009", rules(LOCK + "ALTER TABLE orders ADD CONSTRAINT pos CHECK (total > 0) NOT VALID;"))

    def test_mg010_set_not_null(self):
        f = only(LOCK + "ALTER TABLE users ALTER COLUMN email SET NOT NULL;", "MG010")
        self.assertEqual(f.severity, "medium")
        self.assertIn("NOT VALID", f.fix_sql)

    def test_mg018_unique_and_primary_key(self):
        f = only(LOCK + "ALTER TABLE users ADD CONSTRAINT users_email_key UNIQUE (email);", "MG018")
        self.assertIn("CREATE UNIQUE INDEX CONCURRENTLY users_email_key ON users (email)", f.fix_sql)
        self.assertIn("UNIQUE USING INDEX users_email_key", f.fix_sql)
        self.assertIn("MG018", rules(LOCK + "ALTER TABLE users ADD UNIQUE (a, b);"))
        self.assertIn("MG018", rules(LOCK + "ALTER TABLE users ADD PRIMARY KEY (id);"))

    def test_mg018_using_index_is_the_safe_form(self):
        sql = LOCK + "ALTER TABLE users ADD CONSTRAINT u UNIQUE USING INDEX users_email_idx;"
        self.assertEqual(rules(sql), [])

    def test_mg019_enum_values(self):
        sql = "ALTER TYPE status ADD VALUE 'archived';"
        self.assertEqual(rules(sql), [])
        self.assertIn("MG019", rules("BEGIN;\n" + sql + "\nCOMMIT;"))
        self.assertIn("MG019", rules(sql, assume_tx=True))
        f = only("ALTER TYPE status RENAME VALUE 'a' TO 'b';", "MG019")
        self.assertEqual(f.severity, "high")

    def test_mg017_mysql_hints(self):
        f = only("ALTER TABLE t ADD COLUMN a INT;", "MG017", dialect="mysql")
        self.assertIn("ALGORITHM=INPLACE", f.fix_sql)
        self.assertEqual(rules("ALTER TABLE t ADD COLUMN a INT, ALGORITHM=INSTANT;", dialect="mysql")
                         .count("MG017"), 0)
        self.assertEqual(rules("ALTER TABLE t ADD COLUMN a INT, ALGORITHM=INPLACE, LOCK=NONE;", dialect="mysql")
                         .count("MG017"), 0)
        self.assertEqual(only("ALTER TABLE t ADD COLUMN a INT, ALGORITHM=INPLACE;", "MG017", dialect="mysql").severity,
                         "medium")
        self.assertEqual(only("ALTER TABLE t ADD COLUMN a INT, ALGORITHM=COPY;", "MG017", dialect="mysql").severity,
                         "high")

    def test_mg017_not_raised_on_postgres(self):
        self.assertNotIn("MG017", rules(LOCK + "ALTER TABLE t ADD COLUMN a INT;"))


class LockTimeoutTests(unittest.TestCase):
    def test_mg016_once_per_file_on_first_locking_statement(self):
        sql = "ALTER TABLE a ADD COLUMN x int;\nALTER TABLE b ADD COLUMN y int;"
        found = [f for f in run(sql) if f.rule == "MG016"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].line, 1)

    def test_mg016_satisfied_by_set_forms(self):
        for setter in ("SET lock_timeout = '3s';", "SET LOCAL lock_timeout TO 3000;",
                       "SET SESSION lock_timeout = 0;", "SELECT set_config('lock_timeout', '3s', true);"):
            with self.subTest(setter=setter):
                self.assertEqual(rules(setter + "\nALTER TABLE a ADD COLUMN x int;"), [])

    def test_mg016_set_after_the_ddl_is_too_late(self):
        self.assertIn("MG016", rules("ALTER TABLE a ADD COLUMN x int;\nSET lock_timeout = '3s';"))

    def test_mg016_not_for_new_tables_or_concurrent_index(self):
        self.assertEqual(rules("CREATE TABLE a (id int);"), [])
        self.assertEqual(rules("CREATE INDEX CONCURRENTLY i ON a (x);"), [])

    def test_mg016_mysql_uses_lock_wait_timeout(self):
        sql = "ALTER TABLE t ADD COLUMN a INT, ALGORITHM=INSTANT;"
        self.assertIn("MG016", rules(sql, dialect="mysql"))
        self.assertNotIn("MG016", rules("SET SESSION lock_wait_timeout = 3;\n" + sql, dialect="mysql"))


class SeverityScalingTests(unittest.TestCase):
    SQL = LOCK + "CREATE INDEX idx ON orders (a);"

    def test_unknown_size_keeps_base_severity(self):
        self.assertEqual(only(self.SQL, "MG003").severity, "high")

    def test_big_table_raises_and_explains(self):
        f = only(self.SQL, "MG003", sizes=["orders=5000000"])
        self.assertEqual(f.severity, "critical")
        self.assertIn("5,000,000", f.size_note)
        self.assertIn("raised", f.size_note)

    def test_small_table_lowers(self):
        f = only(self.SQL, "MG003", sizes=["orders=500"])
        self.assertEqual(f.severity, "medium")
        self.assertIn("lowered", f.size_note)

    def test_medium_table_unchanged_but_noted(self):
        f = only(self.SQL, "MG003", sizes=["orders=100k"])
        self.assertEqual(f.severity, "high")
        self.assertIn("100,000", f.size_note)

    def test_cannot_exceed_critical_or_drop_below_low(self):
        self.assertEqual(only("ALTER TABLE orders ADD CONSTRAINT u UNIQUE (a);", "MG018", sizes=["orders=9B"]).severity,
                         "critical")
        self.assertEqual(only(LOCK + "ALTER TABLE t ALTER COLUMN n TYPE text;", "MG007", sizes=["t=1"]).severity,
                         "low")

    def test_set_not_null_medium_becomes_high_on_big_table(self):
        sql = LOCK + "ALTER TABLE users ALTER COLUMN a SET NOT NULL;"
        self.assertEqual(only(sql, "MG010").severity, "medium")
        self.assertEqual(only(sql, "MG010", sizes=["users=20M"]).severity, "high")

    def test_rules_that_do_not_scale_ignore_size(self):
        self.assertEqual(only(LOCK + "DROP TABLE users;", "MG005", sizes=["users=5"]).severity, "critical")
        self.assertEqual(only(LOCK + "ALTER TABLE users DROP COLUMN a;", "MG004", sizes=["users=5M"]).severity, "high")

    def test_schema_qualified_and_case_insensitive_lookup(self):
        f = only(LOCK + "CREATE INDEX idx ON public.Orders (a);", "MG003", sizes=["ORDERS=5M"])
        self.assertEqual(f.severity, "critical")
        f = only(LOCK + "CREATE INDEX idx ON billing.orders (a);", "MG003", sizes=["orders=5M"])
        self.assertEqual(f.severity, "critical")

    def test_mg021_only_with_a_big_size_hint(self):
        sql = "UPDATE orders SET a = 1 WHERE b IS NULL;"
        self.assertEqual(rules(sql), [])
        self.assertEqual(rules(sql, sizes=["orders=100"]), [])
        f = only(sql, "MG021", sizes=["orders=50M"])
        self.assertEqual(f.severity, "high")
        self.assertIn("MG021", rules("DELETE FROM orders WHERE old;", sizes=["orders=5M"]))

    def test_mg013_scales(self):
        self.assertEqual(only("UPDATE orders SET a = 1;", "MG013", sizes=["orders=5M"]).severity, "critical")

    def test_parse_size_forms(self):
        for text, value in {"5000000": 5_000_000, "5_000_000": 5_000_000, "500k": 500_000, "5M": 5_000_000,
                            "1.5m": 1_500_000, "2B": 2_000_000_000, "12": 12}.items():
            self.assertEqual(lint.parse_size(text), value, text)
        for bad in ("lots", "5x", "", "-3"):
            with self.assertRaises(ValueError):
                lint.parse_size(bad)

    def test_parse_sizes_requires_name_equals_rows(self):
        self.assertEqual(lint.parse_sizes(["Public.Users=2M"]), {"users": 2_000_000})
        with self.assertRaises(ValueError):
            lint.parse_sizes(["users"])


class SuppressionTests(unittest.TestCase):
    def test_statement_ignore_comment(self):
        sql = LOCK + "-- migguard-ignore: MG003 table is empty in prod\nCREATE INDEX i ON t (a);"
        self.assertEqual(rules(sql), [])

    def test_statement_ignore_only_affects_that_statement(self):
        sql = (LOCK + "-- migguard-ignore: MG003\nCREATE INDEX i ON t (a);\nCREATE INDEX j ON t (b);")
        self.assertEqual(rules(sql), ["MG003"])

    def test_multiple_ids_in_one_comment(self):
        sql = LOCK + "-- migguard-ignore: MG001, MG002\nALTER TABLE t ADD COLUMN a int NOT NULL;"
        self.assertEqual(rules(sql), [])

    def test_file_wide_ignore(self):
        sql = "-- migguard-ignore-file: MG016\nALTER TABLE t ADD COLUMN a int;"
        self.assertEqual(rules(sql), [])

    def test_ignore_option(self):
        self.assertEqual(rules("ALTER TABLE t ADD COLUMN a int;", ignore=["MG016"]), [])


class CatalogTests(unittest.TestCase):
    TRIGGERS = {
        "MG001": "ALTER TABLE t ADD COLUMN a int NOT NULL;",
        "MG002": "ALTER TABLE t ADD COLUMN a uuid DEFAULT gen_random_uuid();",
        "MG003": "CREATE INDEX i ON t (a);",
        "MG004": "ALTER TABLE t DROP COLUMN a;",
        "MG005": "DROP TABLE t;",
        "MG006": "ALTER TABLE t RENAME COLUMN a TO b;",
        "MG007": "ALTER TABLE t ALTER COLUMN a TYPE bigint;",
        "MG008": "ALTER TABLE t ADD CONSTRAINT f FOREIGN KEY (a) REFERENCES u (id);",
        "MG009": "ALTER TABLE t ADD CONSTRAINT c CHECK (a > 0);",
        "MG010": "ALTER TABLE t ALTER COLUMN a SET NOT NULL;",
        "MG011": "TRUNCATE t;",
        "MG012": "DELETE FROM t;",
        "MG013": "UPDATE t SET a = 1;",
        "MG014": "LOCK TABLE t;",
        "MG015": "BEGIN; CREATE INDEX CONCURRENTLY i ON t (a); COMMIT;",
        "MG016": "ALTER TABLE t ADD COLUMN a int;",
        "MG018": "ALTER TABLE t ADD UNIQUE (a);",
        "MG019": "ALTER TYPE s RENAME VALUE 'a' TO 'b';",
        "MG020": "DO $$ BEGIN NULL; END $$;",
        "MG022": "DROP INDEX CONCURRENTLY t_fk_idx;",
        "MG023": "DROP INDEX i;",
        "MG024": "VACUUM FULL t;",
    }

    def test_ids_are_contiguous_and_documented(self):
        ids = list(lint.RULES)
        self.assertEqual(ids, [f"MG{i:03d}" for i in range(1, len(ids) + 1)])
        for rule in lint.RULES.values():
            with self.subTest(rule=rule.id):
                self.assertIn(rule.severity, lint.LEVELS)
                self.assertGreater(len(rule.why), 40)
                self.assertGreater(len(rule.safe), 40)
                self.assertTrue(rule.title)

    def test_every_postgres_rule_can_be_triggered(self):
        for rule_id, sql in self.TRIGGERS.items():
            with self.subTest(rule=rule_id):
                self.assertIn(rule_id, rules(sql), sql)
        postgres_rules = {r.id for r in lint.RULES.values() if "postgres" in r.dialects} - {"MG021"}
        self.assertEqual(postgres_rules, set(self.TRIGGERS))

    def test_mysql_only_rule_triggers(self):
        self.assertIn("MG017", rules("ALTER TABLE t ADD COLUMN a INT;", dialect="mysql"))
        self.assertEqual({r.id for r in lint.RULES.values() if r.dialects == ("mysql",)}, {"MG017"})

    def test_postgres_only_rules_stay_quiet_on_mysql(self):
        for rule_id in ("MG002", "MG003", "MG009", "MG010", "MG015", "MG018", "MG019", "MG023", "MG024"):
            with self.subTest(rule=rule_id):
                self.assertNotIn(rule_id, rules(self.TRIGGERS[rule_id], dialect="mysql"))

    def test_findings_carry_explanation_fields(self):
        f = only("DROP TABLE t;", "MG005")
        for field_name in ("why", "safe", "statement", "title", "detail"):
            self.assertTrue(getattr(f, field_name), field_name)
        self.assertEqual((f.file, f.line), ("t.sql", 1))


class FileCollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, rel, text="SELECT 1;"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def test_directory_is_walked_in_natural_order(self):
        for name in ("V10__c.sql", "V2__b.sql", "V1__a.sql"):
            self.write("db/migration/" + name)
        files, other, missing, down = lint.collect_files([str(self.root)])
        self.assertEqual([f.name for f in files], ["V1__a.sql", "V2__b.sql", "V10__c.sql"])
        self.assertEqual((other, missing, down), ([], [], []))

    def test_prisma_and_rails_style_sql_is_picked_up(self):
        self.write("prisma/migrations/20240101000000_init/migration.sql")
        self.write("db/structure.sql")
        files, *_ = lint.collect_files([str(self.root)])
        self.assertEqual(len(files), 2)

    def test_django_and_alembic_python_migrations_are_reported_not_parsed(self):
        self.write("app/migrations/0001_initial.py",
                   "from django.db import migrations\n\nclass Migration(migrations.Migration):\n    operations = []\n")
        self.write("alembic/versions/abc_add.py", "from alembic import op\nrevision = 'abc'\n\ndef upgrade():\n    pass\n")
        self.write("app/migrations/__init__.py", "")
        self.write("app/models.py", "x = 1\n")
        files, other, _, _ = lint.collect_files([str(self.root)])
        self.assertEqual(files, [])
        reasons = {p.name: why for p, why in other}
        self.assertEqual(set(reasons), {"0001_initial.py", "abc_add.py"})
        self.assertIn("sqlmigrate", reasons["0001_initial.py"])
        self.assertIn("--sql", reasons["abc_add.py"])

    def test_rails_and_knex_files_are_reported(self):
        self.write("db/migrate/1_x.rb", "class X < ActiveRecord::Migration[7.0]\nend\n")
        self.write("migrations/1_x.js", "exports.up = function (knex) { return knex.schema.dropTable('x'); };\n")
        _, other, _, _ = lint.collect_files([str(self.root)])
        self.assertEqual(sorted(p.name for p, _ in other), ["1_x.js", "1_x.rb"])

    def test_explicit_non_sql_file_is_reported(self):
        path = self.write("notes.txt", "hello")
        _, other, _, _ = lint.collect_files([str(path)])
        self.assertEqual(len(other), 1)

    def test_down_files_are_skipped_unless_asked(self):
        self.write("V1__a.sql")
        self.write("V1__a.down.sql")
        self.write("U1__a.sql")
        self.write("down.sql")
        self.write("rollback_orders.sql")
        files, _, _, skipped = lint.collect_files([str(self.root)])
        self.assertEqual([f.name for f in files], ["V1__a.sql"])
        self.assertEqual(len(skipped), 4)
        files, _, _, skipped = lint.collect_files([str(self.root)], include_down=True)
        self.assertEqual(len(files), 5)

    def test_explicitly_named_down_file_is_linted(self):
        path = self.write("down.sql", "DROP TABLE users;")
        files, _, _, skipped = lint.collect_files([str(path)])
        self.assertEqual((len(files), skipped), (1, []))

    def test_missing_path_and_skipped_directories(self):
        self.write("node_modules/pkg/x.sql")
        self.write(".git/hooks/y.sql")
        self.write("a.sql")
        files, _, missing, _ = lint.collect_files([str(self.root), str(self.root / "nope")])
        self.assertEqual([f.name for f in files], ["a.sql"])
        self.assertEqual(len(missing), 1)

    def test_down_section_inside_goose_file_is_not_linted(self):
        text = "-- +goose Up\nCREATE TABLE a (id int);\n-- +goose Down\nDROP TABLE b;\n"
        self.assertEqual([f.rule for f in lint.lint_text(text, "x.sql")[0]], [])
        opts = lint.Options(include_down=True)
        self.assertEqual([f.rule for f in lint.lint_text(text, "x.sql", opts)[0]], ["MG005", "MG016"])

    def test_run_lint_orders_files_and_shares_hints(self):
        self.write("0001_a.sql", "CREATE TABLE a (id int, b_id int REFERENCES b (id));\nCREATE INDEX a_b ON a (b_id);\n")
        self.write("0002_b.sql", "SET lock_timeout = '3s';\nDROP INDEX CONCURRENTLY a_b;\n")
        result = lint.run_lint([str(self.root)], lint.Options(), str(self.root))
        self.assertEqual(result["files"], ["0001_a.sql", "0002_b.sql"])
        self.assertEqual([f["rule"] for f in result["findings"]], ["MG022"])
        self.assertEqual(result["findings"][0]["file"], "0002_b.sql")

    def test_utf8_bom_is_ignored(self):
        path = self.write("a.sql")
        path.write_bytes(b"\xef\xbb\xbfDELETE FROM t;")
        result = lint.run_lint([str(path)], lint.Options(), str(self.root))
        self.assertEqual([f["rule"] for f in result["findings"]], ["MG012"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "0001_a.sql").write_text("SET lock_timeout = '3s';\nALTER TABLE users ADD COLUMN a int NOT NULL;\n"
                                              "CREATE INDEX i ON users (a);\n", encoding="utf-8")

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = lint.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def test_markdown_report(self):
        code, out, _ = self.call(self.root, "--relative-to", self.root)
        self.assertEqual(code, 0)
        self.assertIn("# Migration lint report", out)
        self.assertIn("| high | MG001 | 0001_a.sql | 2 | `users` |", out)
        self.assertIn("**Safe alternative.**", out)
        self.assertIn("Tables locked or rewritten with no size hint: `users`", out)

    def test_json_report_shape(self):
        code, out, _ = self.call(self.root, "--json", "--table-size", "users=5M", "--relative-to", self.root)
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data["dialect"], "postgres")
        self.assertEqual(data["files"], ["0001_a.sql"])
        self.assertEqual(data["table_sizes"], {"users": 5_000_000})
        self.assertEqual(data["tables_without_size"], [])
        self.assertEqual(data["summary"]["critical"], 1)
        keys = {"rule", "severity", "title", "file", "line", "table", "statement", "detail", "why", "safe",
                "fix_sql", "size_note"}
        self.assertTrue(all(keys == set(f) for f in data["findings"]))

    def test_fail_on_exit_codes(self):
        self.assertEqual(self.call(self.root, "--fail-on", "high")[0], 1)
        self.assertEqual(self.call(self.root, "--fail-on", "critical")[0], 0)
        self.assertEqual(self.call(self.root, "--fail-on", "critical", "--table-size", "users=9M")[0], 1)
        self.assertEqual(self.call(self.root, "--fail-on", "never")[0], 0)
        self.assertEqual(self.call(self.root, "--fail-on", "low", "--ignore", "MG001", "--ignore", "MG003")[0], 0)

    def test_errors_exit_2(self):
        self.assertEqual(self.call()[0], 2)
        code, _, err = self.call(self.root / "empty")
        self.assertEqual(code, 2)
        empty = self.root / "emptydir"
        empty.mkdir()
        self.assertEqual(self.call(empty)[0], 2)
        self.assertEqual(self.call(self.root, "--table-size", "bad")[0], 2)
        self.assertEqual(self.call(self.root, "--ignore", "MG999")[0], 2)

    def test_python_only_folder_still_reports_not_analyzed(self):
        folder = self.root / "py"
        folder.mkdir()
        (folder / "0001.py").write_text("from django.db import migrations\n", encoding="utf-8")
        code, out, _ = self.call(folder, "--relative-to", self.root)
        self.assertEqual(code, 0)
        self.assertIn("## Not analyzed", out)
        self.assertIn("sqlmigrate", out)

    def test_output_file_and_lf_endings(self):
        target = self.root / "out" / "report.md"
        code, out, _ = self.call(self.root / "0001_a.sql", "-o", target)
        self.assertEqual((code, out), (0, ""))
        data = target.read_bytes()
        self.assertNotIn(b"\r\n", data)
        self.assertTrue(data.startswith(b"# Migration lint report"))

    def test_mysql_dialect_flag(self):
        sql = self.root / "my.sql"
        sql.write_text("ALTER TABLE t ADD COLUMN a INT;\n", encoding="utf-8")
        _, out, _ = self.call(sql, "--dialect", "mysql", "--json")
        self.assertIn("MG017", [f["rule"] for f in json.loads(out)["findings"]])

    def test_assume_transaction_flag(self):
        sql = self.root / "c.sql"
        sql.write_text("SET lock_timeout = '3s';\nCREATE INDEX CONCURRENTLY i ON t (a);\n", encoding="utf-8")
        self.assertEqual(json.loads(self.call(sql, "--json")[1])["findings"], [])
        found = json.loads(self.call(sql, "--json", "--assume-transaction")[1])["findings"]
        self.assertEqual([f["rule"] for f in found], ["MG015"])

    def test_stdin(self):
        with mock.patch("sys.stdin", io.StringIO("DROP TABLE users;")):
            code, out, _ = self.call("-", "--json")
        data = json.loads(out)
        self.assertEqual(data["files"], ["<stdin>"])
        self.assertIn("MG005", [f["rule"] for f in data["findings"]])

    def test_list_rules(self):
        _, out, _ = self.call("--list-rules")
        self.assertIn("| MG001 |", out)
        _, out, _ = self.call("--list-rules", "--json")
        self.assertEqual(len(json.loads(out)), len(lint.RULES))

    def test_clean_file_says_no_findings(self):
        sql = self.root / "ok.sql"
        sql.write_text("CREATE TABLE a (id int);\n", encoding="utf-8")
        _, out, _ = self.call(sql)
        self.assertIn("No findings.", out)

    def test_output_is_deterministic(self):
        first = self.call(self.root, "--relative-to", self.root)[1]
        second = self.call(self.root, "--relative-to", self.root)[1]
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
