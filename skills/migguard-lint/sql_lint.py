#!/usr/bin/env python3
"""Lint SQL migration files for changes that lock tables, rewrite them or lose data.

  sql_lint.py db/migrations                      lint every .sql file under a folder
  sql_lint.py V3__add_col.sql --dialect mysql    lint one file as MySQL
  sql_lint.py db/migrations --table-size orders=5M --fail-on high

Every finding has a rule id (MG001...), a severity, why it matters and the safe alternative.
Python migrations (Django, Alembic) and Rails or Knex files are not parsed; the report lists
them as "not analyzed" and points at the command that prints their SQL. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

LEVELS = ["low", "medium", "high", "critical"]
RANK = {name: i for i, name in enumerate(LEVELS)}
DEFAULT_BIG_ROWS = 1_000_000
DEFAULT_SMALL_ROWS = 10_000


# --------------------------------------------------------------------------------------
# Rule catalog
# --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    id: str
    severity: str
    title: str
    why: str
    safe: str
    scales: bool = False   # severity moves with --table-size hints
    dialects: Tuple[str, ...] = ("postgres", "mysql")


RULES: Dict[str, Rule] = {r.id: r for r in [
    Rule("MG001", "high", "ADD COLUMN NOT NULL without a default",
         "On a table that already has rows PostgreSQL rejects the statement and the deploy fails. "
         "MySQL accepts it and fills an implicit zero value. Either way the old app version keeps "
         "inserting rows that do not set the column, and those inserts fail.",
         "Add the column as nullable (or with a constant DEFAULT), backfill in batches, then "
         "enforce NOT NULL with a validated CHECK constraint."),
    Rule("MG002", "high", "Column default or generated column forces a table rewrite",
         "A volatile default (random(), gen_random_uuid(), nextval through serial or identity) or "
         "a stored generated column is computed per row, so PostgreSQL rewrites the whole table "
         "under an ACCESS EXCLUSIVE lock. Constant and stable defaults ('USD', 0, now()) are "
         "metadata-only on PostgreSQL 11 and later.",
         "Add the column without the default, set the default for new rows with ALTER COLUMN SET "
         "DEFAULT, then backfill existing rows in batches.",
         scales=True, dialects=("postgres",)),
    Rule("MG003", "high", "CREATE INDEX without CONCURRENTLY",
         "A plain CREATE INDEX blocks every INSERT, UPDATE and DELETE on the table for the whole "
         "index build.",
         "Use CREATE INDEX CONCURRENTLY, outside a transaction block. If it fails it leaves an "
         "INVALID index: drop it and retry.",
         scales=True, dialects=("postgres",)),
    Rule("MG004", "high", "DROP COLUMN",
         "The data is gone for good, and application code that is still deployed (or that you "
         "roll back to) reads and writes the column, so those queries fail the moment the "
         "migration runs.",
         "Contract in two deploys: stop reading and writing the column, deploy, take a backup, "
         "then drop it in a later migration."),
    Rule("MG005", "critical", "DROP TABLE",
         "Every row is deleted and cannot be restored without a backup. Code that still queries "
         "the table starts failing immediately.",
         "Stop all reads and writes first, keep the table for a release (or rename it to "
         "<name>_deprecated), take a verified backup, then drop it in a later migration."),
    Rule("MG006", "high", "Rename of a column or table",
         "The rename is instant, but the running app still uses the old name, so every query "
         "that touches it fails until the new code is live, and fails again on rollback.",
         "Expand and contract: add the new name, dual-write, backfill, switch reads, then drop "
         "the old one. For a table, create a view under the old name while code migrates."),
    Rule("MG007", "high", "Column type change rewrites the table",
         "ALTER COLUMN ... TYPE rewrites the table and rebuilds its indexes under an ACCESS "
         "EXCLUSIVE lock unless the change is binary coercible (for example varchar(n) to "
         "text). MySQL MODIFY and CHANGE usually copy the table.",
         "Add a new column of the target type, dual-write, backfill in batches, switch reads, "
         "then drop the old column.",
         scales=True),
    Rule("MG008", "high", "FOREIGN KEY added without NOT VALID",
         "Adding the constraint validates every existing row while holding locks on both "
         "tables, which blocks writes for the duration of the scan.",
         "ADD CONSTRAINT ... NOT VALID, then VALIDATE CONSTRAINT in a separate statement; "
         "validation only takes a SHARE UPDATE EXCLUSIVE lock.",
         scales=True),
    Rule("MG009", "high", "CHECK constraint added without NOT VALID",
         "PostgreSQL scans the whole table under an ACCESS EXCLUSIVE lock to prove the "
         "constraint holds, so reads and writes both wait.",
         "ADD CONSTRAINT ... CHECK (...) NOT VALID, then VALIDATE CONSTRAINT separately.",
         scales=True, dialects=("postgres",)),
    Rule("MG010", "medium", "SET NOT NULL scans the whole table",
         "PostgreSQL scans every row under an ACCESS EXCLUSIVE lock to prove there are no NULLs. "
         "From PostgreSQL 12 the scan is skipped when a validated CHECK (col IS NOT NULL) "
         "already proves it.",
         "Add CHECK (col IS NOT NULL) NOT VALID, VALIDATE it, then SET NOT NULL (instant on 12+), "
         "then drop the helper constraint.",
         scales=True, dialects=("postgres",)),
    Rule("MG011", "critical", "TRUNCATE",
         "Deletes every row, takes an ACCESS EXCLUSIVE lock, and (with CASCADE) empties every "
         "table that references this one. The data is gone once the migration commits.",
         "Do not truncate in a migration. If the table really must be emptied, take a verified "
         "backup first and do it in a reviewed, one-off script."),
    Rule("MG012", "critical", "DELETE without WHERE",
         "Deletes every row in the table in one transaction: long locks, a huge WAL volume and "
         "no way back after commit.",
         "Add a WHERE clause and delete in batches, or take a backup and use a reviewed one-off "
         "script."),
    Rule("MG013", "high", "UPDATE without WHERE",
         "Rewrites every row in one transaction: row locks held until commit, table bloat, "
         "replication lag, and a rollback that takes as long as the update.",
         "Backfill in batches of a few thousand rows, committing between batches, outside the "
         "DDL transaction.",
         scales=True),
    Rule("MG014", "high", "Explicit table lock",
         "LOCK TABLE (default mode ACCESS EXCLUSIVE) blocks all reads and writes until the "
         "migration commits.",
         "Remove the lock. Each DDL statement already takes the lock it needs; use lock_timeout "
         "and retry instead of holding a lock open."),
    Rule("MG015", "high", "CONCURRENTLY inside a transaction block",
         "PostgreSQL refuses CREATE INDEX CONCURRENTLY and DROP INDEX CONCURRENTLY inside a "
         "transaction block, so the migration fails. Many runners (Flyway, Rails, Alembic, "
         "Django) wrap each file in a transaction by default.",
         "Put the statement in its own migration file with the runner's transaction switched "
         "off, and remove BEGIN/COMMIT around it.",
         dialects=("postgres",)),
    Rule("MG016", "medium", "No lock_timeout before locking DDL",
         "DDL waits for a lock behind any long transaction, and every query that arrives after "
         "it queues behind the DDL, so a short migration can stall the whole table.",
         "Start the migration with SET lock_timeout = '3s' (SET LOCAL inside a transaction) and "
         "retry on failure."),
    Rule("MG017", "medium", "MySQL ALTER without ALGORITHM and LOCK hints",
         "Without explicit hints MySQL silently picks COPY when it cannot do the change online, "
         "which blocks writes while it copies the table.",
         "Add ALGORITHM=INSTANT (or INPLACE) and LOCK=NONE so the statement fails fast instead "
         "of copying; use an online schema change tool when it fails.",
         dialects=("mysql",)),
    Rule("MG018", "high", "UNIQUE or PRIMARY KEY constraint built under an exclusive lock",
         "ADD CONSTRAINT ... UNIQUE builds its index while holding an ACCESS EXCLUSIVE lock, and "
         "the app starts failing on duplicate inserts the moment it exists.",
         "CREATE UNIQUE INDEX CONCURRENTLY first, then ADD CONSTRAINT ... UNIQUE USING INDEX; "
         "check for duplicates before you start.",
         scales=True, dialects=("postgres",)),
    Rule("MG019", "medium", "Enum value change",
         "ALTER TYPE ... ADD VALUE inside a transaction fails on PostgreSQL before 12, and on "
         "12 and later the new value cannot be used until the transaction commits. RENAME VALUE "
         "breaks any code that still sends the old value. Enum values cannot be removed.",
         "Run ADD VALUE in its own migration without a surrounding transaction, use the value in "
         "a later migration, and treat renames as expand and contract.",
         dialects=("postgres",)),
    Rule("MG020", "low", "DO block not analyzed",
         "The linter does not look inside anonymous code blocks, so DDL or deletes inside them "
         "are not checked.",
         "Review the block by hand, or move the statements out of it."),
    Rule("MG021", "medium", "Bulk UPDATE or DELETE on a large table",
         "Even with a WHERE clause, touching a large share of a big table in one transaction "
         "holds row locks, bloats the table and delays replicas.",
         "Run it in batches with a commit per batch, from a script or a background job.",
         scales=True),
    Rule("MG022", "high", "DROP INDEX on a foreign key column",
         "The index backs a foreign key. On PostgreSQL deletes and key updates on the parent "
         "table now scan the child table; MySQL refuses to drop an index a foreign key needs.",
         "Keep an index that starts with the foreign key column, or replace it in the same "
         "migration before dropping the old one."),
    Rule("MG023", "medium", "DROP INDEX without CONCURRENTLY",
         "DROP INDEX takes an ACCESS EXCLUSIVE lock on the table, waits behind running queries "
         "and blocks everything queued after it.",
         "Use DROP INDEX CONCURRENTLY, outside a transaction block.",
         dialects=("postgres",)),
    Rule("MG024", "high", "Table rewrite command (VACUUM FULL, CLUSTER, REINDEX)",
         "These commands rewrite the table or index while holding an ACCESS EXCLUSIVE lock "
         "(REINDEX without CONCURRENTLY blocks writes).",
         "Run maintenance outside the migration, use REINDEX CONCURRENTLY, or pg_repack.",
         scales=True, dialects=("postgres",)),
]}


# --------------------------------------------------------------------------------------
# SQL tokenizing helpers (kept identical to ddl_schema.py; tests compare the two)
# --------------------------------------------------------------------------------------

@dataclass
class Statement:
    index: int
    line: int      # 1-based line of the first significant character
    raw: str       # text since the previous terminator, comments included
    code: str      # comments removed, whitespace collapsed outside literals
    masked: str    # code with string and dollar-quoted literals emptied


DOLLAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")
DELIMITER_RE = re.compile(r"delimiter[ \t]+(\S+)[ \t]*(?:\r?\n|$)", re.I)
DOWN_MARKER_RE = re.compile(
    r"^[ \t]*--[ \t]*(?:\+goose[ \t]+down|\+migrate[ \t]+down|\+micrate[ \t]+down|migrate:down"
    r"|!down)\b.*$", re.I | re.M)


def strip_down_section(text: str) -> str:
    """Cut the `down` half of goose, sql-migrate and dbmate style files."""
    m = DOWN_MARKER_RE.search(text)
    return text[:m.start()] if m else text


def split_statements(sql: str, dialect: str = "postgres") -> List[Statement]:
    """Split SQL on terminators, honouring comments, quotes, dollar quoting and DELIMITER."""
    mysql = dialect == "mysql"
    n = len(sql)
    i = 0
    line = 1
    delim = ";"
    stmts: List[Statement] = []
    code: List[str] = []
    masked: List[str] = []
    state = {"raw_start": 0, "first_line": None}

    def add(c_text: str, m_text: str) -> None:
        if state["first_line"] is None:
            state["first_line"] = line
        code.append(c_text)
        masked.append(m_text)

    def space() -> None:
        if code and code[-1][-1:] != " ":
            code.append(" ")
        if masked and masked[-1][-1:] != " ":
            masked.append(" ")

    def finish(end: int, next_start: int) -> None:
        c_text = "".join(code).strip()
        m_text = "".join(masked).strip()
        if c_text:
            stmts.append(Statement(len(stmts), state["first_line"] or line,
                                   sql[state["raw_start"]:end].strip(), c_text, m_text))
        del code[:], masked[:]
        state["raw_start"] = next_start
        state["first_line"] = None

    while i < n:
        ch = sql[i]
        if ch in " \t\r\n":
            if ch == "\n":
                line += 1
            space()
            i += 1
            continue
        if not code:
            m = DELIMITER_RE.match(sql, i)
            if m and (i == 0 or sql[i - 1] == "\n"):
                delim = m.group(1)
                line += m.group(0).count("\n")
                i = m.end()
                state["raw_start"] = i
                continue
        if sql.startswith("--", i) or (mysql and ch == "#"):
            j = sql.find("\n", i)
            i = n if j == -1 else j
            space()
            continue
        if sql.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if sql.startswith("/*", j) and not mysql:
                    depth += 1
                    j += 2
                elif sql.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            line += sql.count("\n", i, j)
            i = j
            space()
            continue
        if ch == "'":
            escapes = mysql or (i > 0 and sql[i - 1] in "eE" and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] == "_")))
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if sql[j + 1:j + 2] == "'":
                        j += 2
                        continue
                    break
                if escapes and sql[j] == "\\":
                    j += 2
                    continue
                j += 1
            j = min(j + 1, n)
            add(sql[i:j], "''")
            line += sql.count("\n", i, j)
            i = j
            continue
        if ch in '"`':
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if sql[j + 1:j + 2] == ch:
                        j += 2
                        continue
                    break
                if mysql and ch == '"' and sql[j] == "\\":
                    j += 2
                    continue
                j += 1
            j = min(j + 1, n)
            add(sql[i:j], sql[i:j])
            line += sql.count("\n", i, j)
            i = j
            continue
        if ch == "$" and not mysql and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")):
            m = DOLLAR_RE.match(sql, i)
            if m:
                tag = m.group(0)
                end = sql.find(tag, m.end())
                end = n if end == -1 else end + len(tag)
                add(sql[i:end], "''")
                line += sql.count("\n", i, end)
                i = end
                continue
        if sql.startswith(delim, i):
            finish(i, i + len(delim))
            i += len(delim)
            continue
        add(ch, ch)
        i += 1
    finish(n, n)
    return stmts


def split_top(s: str, sep: str = ",") -> List[str]:
    """Split on `sep` outside parentheses and quotes; empty parts are dropped."""
    parts: List[str] = []
    cur: List[str] = []
    depth = 0
    quote = None
    i = 0
    while i < len(s):
        ch = s[i]
        if quote:
            cur.append(ch)
            if ch == quote:
                if s[i + 1:i + 2] == quote:
                    cur.append(quote)
                    i += 1
                else:
                    quote = None
        elif ch in "'\"`":
            quote = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur).strip())
    return [p for p in parts if p]


def top_level(s: str) -> str:
    """Blank out everything inside parentheses so regexes only see the top level."""
    out: List[str] = []
    depth = 0
    for ch in s:
        if ch == "(":
            depth += 1
            out.append("(" if depth == 1 else " ")
        elif ch == ")":
            depth = max(depth - 1, 0)
            out.append(")" if depth == 0 else " ")
        else:
            out.append(ch if depth == 0 else " ")
    return "".join(out)


def natural_key(text: str):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", text.lower())]


IDENT = r'(?:"(?:[^"]|"")+"|`[^`]+`|[A-Za-z_][\w$]*)'
QNAME = rf"{IDENT}(?:\s*\.\s*{IDENT})*"
IDENT_RE = re.compile(IDENT)


def norm_ident(token: str) -> str:
    token = token.strip()
    if token[:1] == '"' and token[-1:] == '"' and len(token) >= 2:
        return token[1:-1].replace('""', '"')
    if token[:1] == "`" and token[-1:] == "`" and len(token) >= 2:
        return token[1:-1].replace("``", "`")
    return token.lower()


def norm_qname(token: str) -> str:
    """Normalise a possibly schema-qualified name; the default schema is dropped."""
    parts = [norm_ident(p) for p in IDENT_RE.findall(token)]
    if len(parts) > 1 and parts[0] in ("public", "dbo"):
        parts = parts[1:]
    return ".".join(parts)


def ident_list(text: str) -> List[str]:
    """Column names from the inside of `(a, "B", c DESC)`."""
    out = []
    for part in split_top(text):
        part = part.strip()
        m = re.match(IDENT, part)
        if m and not part[m.end():].lstrip().startswith("("):
            out.append(norm_ident(m.group(0)))
        else:
            out.append(part)
    return out


# --------------------------------------------------------------------------------------
# File collection
# --------------------------------------------------------------------------------------

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build",
             "target", ".tox", ".mypy_cache", ".idea"}
OTHER_SUFFIXES = {".py", ".rb", ".js", ".ts", ".mjs", ".cjs"}
FRAMEWORKS = [
    ("Django migration", re.compile(r"from\s+django\.db\s+import[^\n]*migrations|migrations\.Migration"),
     "run `python manage.py sqlmigrate <app> <migration>` and lint that output"),
    ("Alembic migration", re.compile(r"from\s+alembic\s+import\s+op|^revision\s*=", re.M),
     "run `alembic upgrade <from>:<to> --sql` and lint that output"),
    ("Rails migration", re.compile(r"ActiveRecord::Migration"),
     "run it against a scratch database with statement logging on and lint the logged SQL"),
    ("Knex migration", re.compile(r"exports\.up\s*=|knex\.schema|export\s+(?:async\s+)?function\s+up\b"),
     "run `knex migrate:latest` against a scratch database with `--debug` and lint the SQL it prints"),
]
DOWN_NAME_RE = re.compile(r"(^|[._\-])(down|undo|rollback)($|[._\-])", re.I)


def is_down_file(path: Path) -> bool:
    stem = path.name[:-4] if path.name.lower().endswith(".sql") else path.stem
    return bool(DOWN_NAME_RE.search(stem)) or bool(re.match(r"U\d+__", path.name))


def framework_of(path: Path) -> Optional[Tuple[str, str]]:
    try:
        head = path.read_bytes()[:65536].decode("utf-8", "replace")
    except OSError:
        return None
    for label, rx, advice in FRAMEWORKS:
        if rx.search(head):
            return label, advice
    return None


def collect_files(paths: List[str], include_down: bool = False):
    """Return (sql_files, not_analyzed, missing). not_analyzed is [(path, reason)]."""
    sql: List[Path] = []
    other: List[Tuple[Path, str]] = []
    missing: List[str] = []
    skipped_down: List[Path] = []

    def consider(p: Path, explicit: bool) -> None:
        suffix = p.suffix.lower()
        if suffix == ".sql":
            if is_down_file(p) and not include_down and not explicit:
                skipped_down.append(p)
            else:
                sql.append(p)
        elif suffix in OTHER_SUFFIXES and p.name != "__init__.py":
            fw = framework_of(p)
            if fw:
                other.append((p, f"{fw[0]}: not parsed. To lint it, {fw[1]}."))
            elif explicit:
                other.append((p, "not a .sql file, not parsed."))
        elif explicit:
            other.append((p, "not a .sql file, not parsed."))

    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for name in sorted(files):
                    consider(Path(root) / name, False)
        elif p.is_file():
            consider(p, True)
        else:
            missing.append(raw)
    sql = sorted(set(sql), key=lambda x: natural_key(x.as_posix()))
    other = sorted(set(other), key=lambda x: natural_key(x[0].as_posix()))
    return sql, other, missing, sorted(set(skipped_down), key=lambda x: natural_key(x.as_posix()))


# --------------------------------------------------------------------------------------
# Linting
# --------------------------------------------------------------------------------------

@dataclass
class Options:
    dialect: str = "postgres"
    sizes: Dict[str, int] = field(default_factory=dict)
    big_rows: int = DEFAULT_BIG_ROWS
    small_rows: int = DEFAULT_SMALL_ROWS
    assume_transaction: bool = False
    ignore: Set[str] = field(default_factory=set)
    include_down: bool = False


@dataclass
class Hints:
    """What earlier migrations told us: index definitions and foreign key columns."""
    indexes: Dict[str, Tuple[str, List[str]]] = field(default_factory=dict)
    fk_cols: Dict[str, Set[str]] = field(default_factory=dict)
    touched: Set[str] = field(default_factory=set)


@dataclass
class Finding:
    rule: str
    severity: str
    title: str
    file: str
    line: int
    table: str
    statement: str
    detail: str
    why: str
    safe: str
    fix_sql: str
    size_note: str


VOLATILE_RE = re.compile(
    r"\b(random|gen_random_uuid|gen_random_bytes|uuid_generate_v\d\w*|clock_timestamp|timeofday|"
    r"nextval|setseed|txid_current)\s*\(", re.I)
IGNORE_RE = re.compile(r"migguard-ignore(-file)?:\s*((?:MG\d{3}[\s,]*)+)", re.I)
CONSTRAINT_STARTS = {"CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "INDEX", "KEY",
                     "FULLTEXT", "SPATIAL", "EXCLUDE", "PARTITION"}


def parse_size(text: str) -> int:
    m = re.fullmatch(r"(\d[\d_]*(?:\.\d+)?)\s*([kKmMbB]?)", text.strip())
    if not m:
        raise ValueError(f"cannot read a row count from {text!r} (use 5000000, 5_000_000, 500k, 5M, 1.2B)")
    mult = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}[m.group(2).lower()]
    return int(float(m.group(1).replace("_", "")) * mult)


def parse_sizes(items: List[str]) -> Dict[str, int]:
    sizes: Dict[str, int] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"--table-size expects name=rows, got {item!r}")
        name, rows = item.split("=", 1)
        sizes[norm_qname(name.strip())] = parse_size(rows)
    return sizes


def lookup_size(sizes: Dict[str, int], table: str) -> Optional[int]:
    if not table or not sizes:
        return None
    if table in sizes:
        return sizes[table]
    return sizes.get(table.split(".")[-1])


def bump(severity: str, delta: int) -> str:
    return LEVELS[max(0, min(len(LEVELS) - 1, RANK[severity] + delta))]


def excerpt(code: str, limit: int = 160) -> str:
    return code if len(code) <= limit else code[:limit - 3] + "..."


def fmt_rows(n: int) -> str:
    return f"{n:,}"


def first_group(rx: str, text: str, flags: int = re.I) -> Optional[str]:
    m = re.search(rx, text, flags)
    return m.group(1) if m else None


def lint_text(text: str, path: str = "<stdin>", opts: Optional[Options] = None,
              hints: Optional[Hints] = None) -> Tuple[List[Finding], int]:
    """Lint one file's text. Returns (findings, statement_count)."""
    opts = opts or Options()
    hints = hints or Hints()
    dialect = opts.dialect
    if not opts.include_down:
        text = strip_down_section(text)
    stmts = split_statements(text, dialect)
    findings: List[Finding] = []
    file_ignores: Set[str] = set()
    for m in IGNORE_RE.finditer(text):
        if m.group(1):
            file_ignores.update(r.upper() for r in re.findall(r"MG\d{3}", m.group(2), re.I))
    created: Set[str] = set()
    st = {"explicit_tx": False, "lock_timeout": False, "lock_flagged": False}

    def in_tx() -> bool:
        return st["explicit_tx"] or opts.assume_transaction

    def add(rule_id: str, stmt: Statement, table: str = "", detail: str = "", fix_sql: str = "",
            severity: Optional[str] = None) -> None:
        rule = RULES[rule_id]
        if dialect not in rule.dialects:
            return
        stmt_ignores = set()
        for m in IGNORE_RE.finditer(stmt.raw):
            if not m.group(1):
                stmt_ignores.update(r.upper() for r in re.findall(r"MG\d{3}", m.group(2), re.I))
        if rule_id in opts.ignore or rule_id in file_ignores or rule_id in stmt_ignores:
            return
        sev = severity or rule.severity
        note = ""
        rows = lookup_size(opts.sizes, table)
        if rows is not None and rule.scales:
            if rows >= opts.big_rows:
                sev = bump(sev, 1)
                note = f"`{table}` is about {fmt_rows(rows)} rows (from --table-size), so severity is raised."
            elif rows < opts.small_rows:
                sev = bump(sev, -1)
                note = f"`{table}` is about {fmt_rows(rows)} rows (from --table-size), so severity is lowered."
            else:
                note = f"`{table}` is about {fmt_rows(rows)} rows (from --table-size)."
        elif rows is not None:
            note = f"`{table}` is about {fmt_rows(rows)} rows (from --table-size)."
        findings.append(Finding(rule_id, sev, rule.title, path, stmt.line, table, excerpt(stmt.code),
                                detail, rule.why, rule.safe, fix_sql, note))

    def lock_check(stmt: Statement, table: str) -> None:
        if table:
            hints.touched.add(table)
        if st["lock_timeout"] or st["lock_flagged"]:
            return
        st["lock_flagged"] = True
        name = "lock_timeout" if dialect == "postgres" else "lock_wait_timeout"
        fix = ("SET lock_timeout = '3s';" if dialect == "postgres"
               else "SET SESSION lock_wait_timeout = 3;")
        add("MG016", stmt, table, f"This is the first statement in the file that takes a lock and "
            f"nothing sets {name} before it.", fix)

    for stmt in stmts:
        m = stmt.masked
        c = stmt.code
        up = m.upper()

        if re.match(r"(BEGIN|START\s+TRANSACTION)\b(?!\s+ATOMIC)", up):
            st["explicit_tx"] = True
            continue
        if re.match(r"(COMMIT|END|ROLLBACK|ABORT)\b", up):
            st["explicit_tx"] = False
            continue
        if re.match(r"SET\b", up):
            if re.search(r"\b(lock_timeout|lock_wait_timeout)\b", m, re.I):
                st["lock_timeout"] = True
            continue
        if re.match(r"SELECT\b", up) and re.search(r"set_config\s*\(\s*''", m, re.I) \
                and re.search(r"set_config\s*\(\s*'lock_timeout'", c, re.I):
            st["lock_timeout"] = True
            continue

        if re.match(r"CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY)\s+|UNLOGGED\s+)?TABLE\b", up):
            mt = re.match(rf"CREATE\s+(?:\w+\s+)*?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})", m, re.I)
            if mt:
                table = norm_qname(mt.group(1))
                created.add(table)
                observe_create_table(hints, table, m)
            continue

        if re.match(r"CREATE\s+(?:UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?INDEX\b", up):
            check_create_index(stmt, add, lock_check, created, hints, opts, in_tx)
            continue
        if re.match(r"DROP\s+INDEX\b", up):
            check_drop_index(stmt, add, lock_check, hints, opts, in_tx)
            continue
        if re.match(r"ALTER\s+TABLE\b", up):
            check_alter_table(stmt, add, lock_check, created, hints, opts, in_tx)
            continue
        if re.match(r"DROP\s+TABLE\b", up):
            names = re.sub(r"(?i)^DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?", "", m)
            names = re.sub(r"(?i)\s+(CASCADE|RESTRICT)\s*$", "", names)
            for part in split_top(names):
                table = norm_qname(part)
                if table in created:
                    continue
                add("MG005", stmt, table, f"Drops `{table}` and every row in it.",
                    f"-- stop all reads and writes first; in this release only park the table:\n"
                    f"ALTER TABLE {table} RENAME TO {table.split('.')[-1]}_deprecated;\n"
                    f"-- drop it in a later migration, after a verified backup")
                lock_check(stmt, table)
            continue
        if re.match(r"RENAME\s+TABLE\b", up) and dialect == "mysql":
            for part in split_top(re.sub(r"(?i)^RENAME\s+TABLE\s+", "", m)):
                pair = re.match(rf"({QNAME})\s+TO\s+({QNAME})", part, re.I)
                if pair:
                    old, new = norm_qname(pair.group(1)), norm_qname(pair.group(2))
                    add("MG006", stmt, old, f"Renames table `{old}` to `{new}`.",
                        f"CREATE VIEW {old} AS SELECT * FROM {new};  -- after the rename, while code migrates")
                    lock_check(stmt, old)
            continue
        if re.match(r"TRUNCATE\b", up):
            names = re.sub(r"(?i)^TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?", "", m)
            names = re.sub(r"(?i)\s+(RESTART|CONTINUE)\s+IDENTITY.*$|\s+(CASCADE|RESTRICT)\s*$", "", names)
            for part in split_top(names):
                table = norm_qname(part)
                if table in created:
                    continue
                cascade = " CASCADE also empties every table that references it." if re.search(r"\bCASCADE\b", up) else ""
                add("MG011", stmt, table, f"Empties `{table}`.{cascade}")
                lock_check(stmt, table)
            continue
        if re.match(r"DELETE\s+FROM\b", up):
            mt = re.match(rf"DELETE\s+FROM\s+(?:ONLY\s+)?({QNAME})", m, re.I)
            table = norm_qname(mt.group(1)) if mt else ""
            if table in created:
                continue
            top = top_level(m)
            no_where = not re.search(r"\bWHERE\b", top, re.I) or re.search(
                r"\bWHERE\s+(?:TRUE|1\s*=\s*1)\s*$", top, re.I)
            if no_where:
                add("MG012", stmt, table, f"Deletes every row in `{table}`.",
                    f"-- batch version, repeat until 0 rows are deleted:\nDELETE FROM {table} WHERE id IN "
                    f"(SELECT id FROM {table} WHERE <condition> ORDER BY id LIMIT 5000);")
            else:
                big = lookup_size(opts.sizes, table)
                if big is not None and big >= opts.big_rows:
                    add("MG021", stmt, table, f"Deletes from `{table}`, which is large.")
            continue
        if re.match(r"UPDATE\b", up):
            mt = re.match(rf"UPDATE\s+(?:ONLY\s+)?({QNAME})\s+(?:(?:AS\s+)?{IDENT}\s+)?SET\b", m, re.I)
            if not mt:
                mt = re.match(rf"UPDATE\s+(?:LOW_PRIORITY\s+|IGNORE\s+)*({QNAME})\s", m, re.I)
            table = norm_qname(mt.group(1)) if mt else ""
            if table in created:
                continue
            top = top_level(m)
            no_where = not re.search(r"\bWHERE\b", top, re.I) or re.search(
                r"\bWHERE\s+(?:TRUE|1\s*=\s*1)\s*$", top, re.I)
            if no_where:
                add("MG013", stmt, table, f"Updates every row in `{table}`.",
                    f"-- batch version, repeat until 0 rows are updated:\nUPDATE {table} SET <col> = <value> WHERE id IN "
                    f"(SELECT id FROM {table} WHERE <col> IS NULL ORDER BY id LIMIT 5000);")
            else:
                big = lookup_size(opts.sizes, table)
                if big is not None and big >= opts.big_rows:
                    add("MG021", stmt, table, f"Updates `{table}`, which is large.")
            continue
        if re.match(r"LOCK\s+TABLES?\b", up):
            mt = re.match(rf"LOCK\s+TABLES?\s+(?:ONLY\s+)?({QNAME})", m, re.I)
            table = norm_qname(mt.group(1)) if mt else ""
            mode = first_group(r"\bIN\s+(.+?)\s+MODE\b", m)
            severity = "medium" if mode and mode.upper() != "ACCESS EXCLUSIVE" and dialect == "postgres" else None
            add("MG014", stmt, table, f"Locks `{table}`" + (f" in {mode.upper()} mode." if mode else "."),
                severity=severity)
            continue
        if re.match(r"(VACUUM\s+(?:\(.*?\)\s*)?FULL|VACUUM\s*\(.*\bFULL\b.*?\)|CLUSTER\b|REINDEX\b)", up):
            if re.match(r"REINDEX\b", up) and re.search(r"\bCONCURRENTLY\b", up):
                continue
            mt = re.search(rf"(?:TABLE|VACUUM(?:\s*\([^)]*\))?(?:\s+FULL)?|CLUSTER)\s+(?:VERBOSE\s+)?({QNAME})\s*$", m, re.I)
            table = norm_qname(mt.group(1)) if mt and mt.group(1).upper() not in ("FULL", "VERBOSE") else ""
            add("MG024", stmt, table, "Rewrites the table or index under a blocking lock.")
            continue
        if re.match(r"ALTER\s+TYPE\b", up):
            if re.search(r"\bADD\s+VALUE\b", up) and in_tx():
                where = "your migration runner wraps the file in a transaction (--assume-transaction)" \
                    if not st["explicit_tx"] else "this file opens a transaction with BEGIN"
                add("MG019", stmt, "", f"ALTER TYPE ... ADD VALUE is inside a transaction because {where}.")
            if re.search(r"\bRENAME\s+VALUE\b", up):
                add("MG019", stmt, "", "RENAME VALUE breaks code that still sends the old value.",
                    severity="high")
            continue
        if re.match(r"DO\b", up) and "''" in m:
            add("MG020", stmt, "", "Anonymous DO block; its contents were not checked.")
            continue
    return findings, len(stmts)


def observe_create_table(hints: Hints, table: str, masked: str) -> None:
    start = masked.find("(")
    if start == -1:
        return
    depth, end = 0, len(masked)
    for i in range(start, len(masked)):
        depth += masked[i] == "("
        depth -= masked[i] == ")"
        if depth == 0:
            end = i
            break
    for elem in split_top(masked[start + 1:end]):
        fk = re.search(r"FOREIGN\s+KEY\s*\(([^)]*)\)", elem, re.I)
        if fk:
            hints.fk_cols.setdefault(table, set()).update(ident_list(fk.group(1)))
        elif re.search(r"\bREFERENCES\b", elem, re.I) and not re.match(r"(CONSTRAINT|FOREIGN)\b", elem, re.I):
            mcol = re.match(IDENT, elem)
            if mcol:
                hints.fk_cols.setdefault(table, set()).add(norm_ident(mcol.group(0)))


def check_create_index(stmt, add, lock_check, created, hints, opts, in_tx) -> None:
    m, c, dialect = stmt.masked, stmt.code, opts.dialect
    mt = re.match(
        rf"CREATE\s+(UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?INDEX\s+(CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
        rf"(?:({IDENT})\s+)?ON\s+(?:ONLY\s+)?({QNAME})\s*(?:USING\s+\w+\s*)?\(([^)]*(?:\([^)]*\)[^)]*)*)\)",
        m, re.I)
    if not mt:
        return
    unique = bool(mt.group(1) and mt.group(1).strip().upper() == "UNIQUE")
    concurrently = bool(mt.group(2))
    name = norm_ident(mt.group(3)) if mt.group(3) else ""
    table = norm_qname(mt.group(4))
    cols = ident_list(mt.group(5))
    if name:
        hints.indexes[name] = (table, cols)
    is_new = table in created
    if dialect == "postgres":
        if concurrently and in_tx():
            add("MG015", stmt, table, "CREATE INDEX CONCURRENTLY runs inside a transaction block here.",
                f"-- move to its own migration file, without a transaction:\n{c.rstrip(';')};")
        elif not concurrently and not is_new:
            fixed = re.sub(r"(?i)^(CREATE\s+(?:UNIQUE\s+)?INDEX)\s+", r"\1 CONCURRENTLY ", c, count=1)
            kind = "a unique index" if unique else "an index"
            add("MG003", stmt, table, f"Builds {kind} on `{table}` and blocks writes until it finishes.",
                fixed.rstrip(";") + ";")
        if not concurrently and not is_new:
            lock_check(stmt, table)
    else:
        if not is_new:
            check_mysql_hints(stmt, add, table, c)
            lock_check(stmt, table)


def check_mysql_hints(stmt, add, table: str, code: str, actions_ok: bool = True) -> None:
    m = stmt.masked
    algo = first_group(r"\bALGORITHM\s*=?\s*(\w+)", m)
    lock = first_group(r"\bLOCK\s*=?\s*(\w+)", m)
    base = code.rstrip(";")
    if algo and algo.upper() == "COPY":
        add("MG017", stmt, table, "ALGORITHM=COPY copies the whole table and blocks writes while it runs.",
            "-- use ALGORITHM=INPLACE, LOCK=NONE, or an online schema change tool such as gh-ost",
            severity="high")
    elif not algo:
        add("MG017", stmt, table, "No ALGORITHM clause, so MySQL may fall back to a blocking table copy.",
            f"{base}, ALGORITHM=INPLACE, LOCK=NONE;")
    elif not lock and algo.upper() != "INSTANT":
        add("MG017", stmt, table, f"ALGORITHM={algo.upper()} without a LOCK clause.",
            f"{base}, LOCK=NONE;")


def check_drop_index(stmt, add, lock_check, hints, opts, in_tx) -> None:
    m, dialect = stmt.masked, opts.dialect
    if dialect == "postgres":
        concurrently = bool(re.search(r"^DROP\s+INDEX\s+CONCURRENTLY\b", m, re.I))
        names_part = re.sub(r"(?i)^DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?", "", m)
        names_part = re.sub(r"(?i)\s+(CASCADE|RESTRICT)\s*$", "", names_part)
        names = [norm_qname(p).split(".")[-1] for p in split_top(names_part)]
        table = ""
        for name in names:
            known = hints.indexes.get(name)
            if known:
                table = known[0]
        if concurrently and in_tx():
            add("MG015", stmt, table, "DROP INDEX CONCURRENTLY runs inside a transaction block here.")
        elif not concurrently:
            add("MG023", stmt, table, "Drops " + ", ".join(f"`{n}`" for n in names) + " under a blocking lock.",
                re.sub(r"(?i)^DROP\s+INDEX\s+", "DROP INDEX CONCURRENTLY ", stmt.code, count=1).rstrip(";") + ";")
            lock_check(stmt, table)
        for name in names:
            check_fk_index(stmt, add, hints, name)
    else:
        mt = re.match(rf"DROP\s+INDEX\s+({IDENT})\s+ON\s+({QNAME})", m, re.I)
        if mt:
            name, table = norm_ident(mt.group(1)), norm_qname(mt.group(2))
            check_mysql_hints(stmt, add, table, stmt.code)
            lock_check(stmt, table)
            check_fk_index(stmt, add, hints, name)


def check_fk_index(stmt, add, hints: Hints, name: str) -> None:
    known = hints.indexes.get(name)
    if known:
        table, cols = known
        if cols and cols[0] in hints.fk_cols.get(table, set()):
            add("MG022", stmt, table, f"`{name}` starts with `{cols[0]}`, which is a foreign key column of "
                f"`{table}`.")
    elif re.search(r"(fk|fkey|foreign|_id(?:_idx|_index)?$|^idx_.*_id$)", name, re.I):
        add("MG022", stmt, "", f"`{name}` is not defined in the scanned migrations and its name suggests a "
            "foreign key index; confirm it does not back one before dropping it.", severity="medium")


def check_alter_table(stmt, add, lock_check, created, hints, opts, in_tx) -> None:
    m, c, dialect = stmt.masked, stmt.code, opts.dialect
    head = re.match(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s*(.*)$", m, re.I | re.S)
    if not head:
        return
    table = norm_qname(head.group(1))
    rest = head.group(2)
    code_head = re.match(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s*(.*)$", c, re.I | re.S)
    code_rest = code_head.group(2) if code_head else rest
    if table in created:
        return
    actions = split_top(rest)
    code_actions = split_top(code_rest)
    if len(code_actions) != len(actions):
        code_actions = actions
    locking = False
    for a, ca in zip(actions, code_actions):
        au = a.upper()
        if re.match(r"(ALGORITHM|LOCK)\s*=", au):
            continue
        locking = True
        if re.match(r"ADD\b", au) and not re.match(r"ADD\s+(?:CONSTRAINT|PRIMARY|FOREIGN|UNIQUE|CHECK|INDEX|KEY|FULLTEXT|SPATIAL|EXCLUDE|PARTITION)\b", au) \
                or re.match(r"ADD\s+COLUMN\b", au):
            check_add_column(stmt, add, hints, table, a, ca, dialect == "mysql")
        elif re.match(r"ADD\b", au):
            check_add_constraint(stmt, add, hints, table, a, ca, dialect)
        elif re.match(r"DROP\b", au):
            mt = re.match(rf"DROP\s+(?:COLUMN\s+)?(?:IF\s+EXISTS\s+)?({IDENT})", a, re.I)
            word = au.split()[1] if len(au.split()) > 1 else ""
            if re.match(r"DROP\s+(INDEX|KEY)\b", au) and dialect == "mysql":
                mi = re.match(rf"DROP\s+(?:INDEX|KEY)\s+({IDENT})", a, re.I)
                if mi:
                    check_fk_index(stmt, add, hints, norm_ident(mi.group(1)))
            elif word not in ("CONSTRAINT", "INDEX", "KEY", "PRIMARY", "FOREIGN", "CHECK", "PARTITION",
                              "DEFAULT", "NOT", "EXPRESSION", "IDENTITY") and mt:
                col = norm_ident(mt.group(1))
                add("MG004", stmt, table, f"Drops column `{col}` from `{table}`.",
                    f"-- first stop reading and writing `{col}` in the app, deploy, take a backup;\n"
                    f"-- then, in a later migration:\nALTER TABLE {table} DROP COLUMN {col};")
        elif re.match(r"RENAME\b", au):
            mc = re.match(rf"RENAME\s+(?:COLUMN\s+)?({IDENT})\s+TO\s+({IDENT})", a, re.I)
            mtbl = re.match(rf"RENAME\s+(?:TO|AS)\s+({QNAME})", a, re.I)
            word = au.split()[1] if len(au.split()) > 1 else ""
            if mtbl and word in ("TO", "AS"):
                new = norm_qname(mtbl.group(1))
                add("MG006", stmt, table, f"Renames table `{table}` to `{new}`.",
                    f"-- after the rename, keep the old name working while code migrates:\n"
                    f"CREATE VIEW {table} AS SELECT * FROM {new};")
            elif mc and word not in ("CONSTRAINT", "INDEX", "KEY"):
                old, new = norm_ident(mc.group(1)), norm_ident(mc.group(2))
                add("MG006", stmt, table, f"Renames column `{old}` to `{new}` on `{table}`.",
                    f"ALTER TABLE {table} ADD COLUMN {new} <type>;\n"
                    f"-- dual-write {old} and {new} from the app, backfill in batches, switch reads,\n"
                    f"-- then drop {old} in a later release.")
        elif re.match(r"ALTER\b", au) and dialect == "postgres":
            check_alter_column(stmt, add, table, a, ca)
        elif re.match(r"(MODIFY|CHANGE)\b", au) and dialect == "mysql":
            mc = re.match(rf"CHANGE\s+(?:COLUMN\s+)?({IDENT})\s+({IDENT})", a, re.I)
            if mc and norm_ident(mc.group(1)) != norm_ident(mc.group(2)):
                add("MG006", stmt, table, f"CHANGE renames `{norm_ident(mc.group(1))}` to "
                    f"`{norm_ident(mc.group(2))}`.")
            add("MG007", stmt, table, f"{au.split()[0]} rewrites `{table}` (usually ALGORITHM=COPY).",
                f"-- add a new column of the target type, dual-write, backfill, switch reads, drop the old one")
    if locking:
        if dialect == "mysql":
            check_mysql_hints(stmt, add, table, c)
        lock_check(stmt, table)


def check_add_column(stmt, add, hints, table: str, a: str, ca: str, mysql: bool = False) -> None:
    mt = re.match(rf"ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?({IDENT})\s*(.*)$", a, re.I | re.S)
    if not mt:
        return
    col = norm_ident(mt.group(1))
    rest = mt.group(2)
    mc = re.match(rf"ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?{IDENT}\s*(.*)$", ca, re.I | re.S)
    code_rest = mc.group(1) if mc else rest
    type_word = (rest.split() or [""])[0].lower()
    type_text = re.split(r"(?i)\s+(?:NOT\s+NULL|NULL|DEFAULT|CONSTRAINT|REFERENCES|UNIQUE|PRIMARY|CHECK|GENERATED|COLLATE)\b",
                         code_rest, maxsplit=1)[0].strip() or "<type>"
    has_not_null = bool(re.search(r"\bNOT\s+NULL\b", rest, re.I)) or bool(re.search(r"\bPRIMARY\s+KEY\b", rest, re.I))
    default_m = re.search(r"\bDEFAULT\s+(.*)$", rest, re.I)
    has_default = bool(default_m) and not re.match(r"NULL\b", default_m.group(1), re.I)
    serial = type_word in ("serial", "bigserial", "smallserial", "serial2", "serial4", "serial8")
    identity = bool(re.search(r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)\s+AS\s+IDENTITY\b", rest, re.I))
    generated = bool(re.search(r"\b(?:GENERATED\s+ALWAYS\s+)?AS\s*\(.*\)\s*STORED\b", rest, re.I))
    volatile = bool(default_m and VOLATILE_RE.search(default_m.group(1)))
    autoinc = bool(re.search(r"\bAUTO_INCREMENT\b", rest, re.I))
    if serial or identity or generated or volatile:
        why = ("serial or identity columns draw from a sequence for every row" if serial or identity
               else "a stored generated column is computed for every row" if generated
               else "its default is a volatile function")
        add("MG002", stmt, table, f"Adding `{col}` rewrites `{table}` because {why}.",
            f"ALTER TABLE {table} ADD COLUMN {col} {type_text};\n"
            f"ALTER TABLE {table} ALTER COLUMN {col} SET DEFAULT <expression>;\n"
            f"-- then backfill existing rows in batches")
    elif has_not_null and not has_default and not autoinc:
        add("MG001", stmt, table, f"Adds NOT NULL column `{col}` to `{table}` with no default.",
            f"ALTER TABLE {table} ADD COLUMN {col} {type_text};\n"
            f"-- backfill {col} in batches, then:\n"
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_{col}_nn CHECK ({col} IS NOT NULL) NOT VALID;\n"
            f"ALTER TABLE {table} VALIDATE CONSTRAINT {table}_{col}_nn;\n"
            f"ALTER TABLE {table} ALTER COLUMN {col} SET NOT NULL;\n"
            f"ALTER TABLE {table} DROP CONSTRAINT {table}_{col}_nn;",
            severity="medium" if mysql else None)
    ref = re.search(rf"\bREFERENCES\s+({QNAME})\s*(?:\(([^)]*)\))?", rest, re.I)
    if ref:
        hints.fk_cols.setdefault(table, set()).add(col)
        target = norm_qname(ref.group(1))
        tcols = ref.group(2) or "id"
        add("MG008", stmt, table, f"Adding `{col}` with an inline REFERENCES validates a new foreign key on `{table}`.",
            f"ALTER TABLE {table} ADD COLUMN {col} {type_text};\n"
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_{col}_fkey FOREIGN KEY ({col}) "
            f"REFERENCES {target} ({tcols.strip()}) NOT VALID;\n"
            f"ALTER TABLE {table} VALIDATE CONSTRAINT {table}_{col}_fkey;", severity="medium")
    if re.search(r"\b(UNIQUE|PRIMARY\s+KEY)\b", rest, re.I):
        add("MG018", stmt, table, f"Inline UNIQUE or PRIMARY KEY on new column `{col}` builds an index under a lock.",
            f"CREATE UNIQUE INDEX CONCURRENTLY {table}_{col}_key ON {table} ({col});\n"
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_{col}_key UNIQUE USING INDEX {table}_{col}_key;")


def check_add_constraint(stmt, add, hints, table: str, a: str, ca: str, dialect: str) -> None:
    au = a.upper()
    name_m = re.match(rf"ADD\s+CONSTRAINT\s+({IDENT})", a, re.I)
    cname = norm_ident(name_m.group(1)) if name_m else ""
    not_valid = bool(re.search(r"\bNOT\s+VALID\b", au))
    if re.search(r"\bFOREIGN\s+KEY\b", au):
        fk = re.search(r"FOREIGN\s+KEY\s*(?:\w+\s*)?\(([^)]*)\)\s*REFERENCES\s+(" + QNAME + r")\s*(?:\(([^)]*)\))?", a, re.I)
        cols = ident_list(fk.group(1)) if fk else []
        hints.fk_cols.setdefault(table, set()).update(cols)
        if dialect == "mysql" or not not_valid:
            colsql = ", ".join(cols) or "<cols>"
            target = norm_qname(fk.group(2)) if fk else "<table>"
            tcols = fk.group(3).strip() if fk and fk.group(3) else "id"
            nm = cname or f"{table}_{'_'.join(cols) or 'col'}_fkey"
            add("MG008", stmt, table, f"Adds foreign key ({colsql}) on `{table}` and validates every row now.",
                f"ALTER TABLE {table} ADD CONSTRAINT {nm} FOREIGN KEY ({colsql}) REFERENCES {target} ({tcols}) NOT VALID;\n"
                f"ALTER TABLE {table} VALIDATE CONSTRAINT {nm};" if dialect == "postgres"
                else "-- run with an online schema change tool, or SET foreign_key_checks=0 for the session "
                     "and verify the data yourself")
    elif re.match(r"ADD\s+(?:CONSTRAINT\s+\S+\s+)?CHECK\b", au) and dialect == "postgres":
        if not not_valid:
            expr = re.search(r"CHECK\s*(\(.*\))", ca, re.I | re.S)
            nm = cname or f"{table}_check"
            add("MG009", stmt, table, f"Adds a CHECK constraint to `{table}` and validates every row now.",
                f"ALTER TABLE {table} ADD CONSTRAINT {nm} CHECK {expr.group(1) if expr else '(<condition>)'} NOT VALID;\n"
                f"ALTER TABLE {table} VALIDATE CONSTRAINT {nm};")
    elif re.search(r"\b(UNIQUE|PRIMARY\s+KEY)\b", au) and dialect == "postgres":
        if not re.search(r"\bUSING\s+INDEX\b", au):
            kind = "PRIMARY KEY" if "PRIMARY" in au else "UNIQUE"
            cols = re.search(r"(?:UNIQUE|PRIMARY\s+KEY)\s*\(([^)]*)\)", a, re.I)
            collist = ", ".join(ident_list(cols.group(1))) if cols else "<cols>"
            nm = cname or f"{table}_{collist.replace(', ', '_')}_{'pkey' if kind == 'PRIMARY KEY' else 'key'}"
            add("MG018", stmt, table, f"Adds a {kind} constraint on ({collist}) by building its index under a lock.",
                f"CREATE UNIQUE INDEX CONCURRENTLY {nm} ON {table} ({collist});\n"
                f"ALTER TABLE {table} ADD CONSTRAINT {nm} {kind} USING INDEX {nm};")


def check_alter_column(stmt, add, table: str, a: str, ca: str) -> None:
    mt = re.match(rf"ALTER\s+(?:COLUMN\s+)?({IDENT})\s+(?:SET\s+DATA\s+)?TYPE\s+(.*)$", ca, re.I | re.S)
    if mt:
        col = norm_ident(mt.group(1))
        new_type = re.split(r"(?i)\s+USING\b", mt.group(2), maxsplit=1)[0].strip()
        using = bool(re.search(r"\bUSING\b", a, re.I))
        severity = "medium" if re.match(r"(?i)(text|varchar)\s*$", new_type) else None
        note = " A USING clause always forces a rewrite." if using else ""
        if severity and not using:
            note = " If the column is already varchar this is binary coercible and skips the rewrite."
        add("MG007", stmt, table, f"Changes `{col}` on `{table}` to {new_type}.{note}",
            f"ALTER TABLE {table} ADD COLUMN {col}_new {new_type};\n"
            f"-- dual-write {col} and {col}_new, backfill in batches, switch reads, then drop {col}",
            severity="high" if using else severity)
        return
    mn = re.match(rf"ALTER\s+(?:COLUMN\s+)?({IDENT})\s+SET\s+NOT\s+NULL\b", a, re.I)
    if mn:
        col = norm_ident(mn.group(1))
        add("MG010", stmt, table, f"Sets `{col}` NOT NULL on `{table}`, scanning every row.",
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_{col}_nn CHECK ({col} IS NOT NULL) NOT VALID;\n"
            f"ALTER TABLE {table} VALIDATE CONSTRAINT {table}_{col}_nn;\n"
            f"ALTER TABLE {table} ALTER COLUMN {col} SET NOT NULL;  -- instant on PostgreSQL 12+\n"
            f"ALTER TABLE {table} DROP CONSTRAINT {table}_{col}_nn;")


# --------------------------------------------------------------------------------------
# Running over files and rendering
# --------------------------------------------------------------------------------------

def display_path(path: Path, base: Optional[Path]) -> str:
    try:
        return path.resolve().relative_to((base or Path.cwd()).resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def run_lint(paths: List[str], opts: Options, relative_to: Optional[str] = None) -> dict:
    sql_files, other, missing, skipped_down = collect_files(paths, opts.include_down)
    base = Path(relative_to) if relative_to else None
    hints = Hints()
    findings: List[Finding] = []
    statements = 0
    for path in sql_files:
        text = path.read_bytes().decode("utf-8", "replace").lstrip("﻿")
        found, count = lint_text(text, display_path(path, base), opts, hints)
        findings.extend(found)
        statements += count
    counts = {level: sum(1 for f in findings if f.severity == level) for level in reversed(LEVELS)}
    return {
        "tool": "migguard sql_lint",
        "dialect": opts.dialect,
        "files": [display_path(p, base) for p in sql_files],
        "statements": statements,
        "summary": counts,
        "findings": [f.__dict__ for f in findings],
        "not_analyzed": [{"file": display_path(p, base), "reason": why} for p, why in other],
        "skipped_down_files": [display_path(p, base) for p in skipped_down],
        "missing": missing,
        "table_sizes": {k: opts.sizes[k] for k in sorted(opts.sizes)},
        "tables_without_size": sorted(t for t in hints.touched if lookup_size(opts.sizes, t) is None),
    }


def render_markdown(result: dict) -> str:
    findings = result["findings"]
    total = len(findings)
    s = result["summary"]
    parts = [f"{s[level]} {level}" for level in reversed(LEVELS) if s[level]]
    out = ["# Migration lint report", "",
           f"- Dialect: {result['dialect']}",
           f"- Files linted: {len(result['files'])} ({result['statements']} statements)",
           f"- Findings: {total}" + (f" ({', '.join(parts)})" if parts else "")]
    if result["table_sizes"]:
        out.append("- Table sizes given: " + ", ".join(f"{k}={fmt_rows(v)}" for k, v in result["table_sizes"].items()))
    if result["tables_without_size"]:
        out.append("- Tables locked or rewritten with no size hint: " +
                   ", ".join(f"`{t}`" for t in result["tables_without_size"]) +
                   " (pass `--table-size name=rows` so severity can reflect them)")
    out.append("")
    if findings:
        out += ["## Summary", "", "| Severity | Rule | File | Line | Table | Problem |", "|---|---|---|---:|---|---|"]
        for f in findings:
            table = f"`{f['table']}`" if f["table"] else ""
            out.append(f"| {f['severity']} | {f['rule']} | {f['file']} | {f['line']} | {table} | {f['title']} |")
        out += ["", "## Details", ""]
        for f in findings:
            out += [f"### {f['rule']} {f['title']} ({f['severity']})", "",
                    f"`{f['file']}:{f['line']}`" + (f", table `{f['table']}`" if f["table"] else ""), "",
                    "```sql", f["statement"], "```", ""]
            if f["detail"]:
                out += [f["detail"], ""]
            if f["size_note"]:
                out += [f["size_note"], ""]
            out += [f"**Why it matters.** {f['why']}", "", f"**Safe alternative.** {f['safe']}", ""]
            if f["fix_sql"]:
                out += ["```sql", f["fix_sql"], "```", ""]
    else:
        out += ["No findings.", ""]
    if result["not_analyzed"]:
        out += ["## Not analyzed", ""]
        out += [f"- `{n['file']}`: {n['reason']}" for n in result["not_analyzed"]]
        out.append("")
    if result["skipped_down_files"]:
        out += ["## Skipped down migrations", "",
                "Pass `--include-down` to lint them too.", ""]
        out += [f"- `{p}`" for p in result["skipped_down_files"]]
        out.append("")
    if result["missing"]:
        out += ["## Not found", ""] + [f"- `{p}`" for p in result["missing"]] + [""]
    return "\n".join(out).rstrip("\n") + "\n"


def render_rules(fmt: str) -> str:
    if fmt == "json":
        return json.dumps([dict(r.__dict__, dialects=list(r.dialects)) for r in RULES.values()],
                          indent=2, sort_keys=True) + "\n"
    out = ["| Rule | Severity | Dialects | Title |", "|---|---|---|---|"]
    for r in RULES.values():
        out.append(f"| {r.id} | {r.severity}{' (scales with size)' if r.scales else ''} | {', '.join(r.dialects)} | {r.title} |")
    return "\n".join(out) + "\n"


def exit_code(result: dict, fail_on: str) -> int:
    if fail_on == "never":
        return 0
    threshold = RANK[fail_on]
    return 1 if any(RANK[f["severity"]] >= threshold for f in result["findings"]) else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sql_lint.py", description=__doc__.split("\n\n")[0])
    p.add_argument("paths", nargs="*", help="SQL files or folders; '-' reads stdin")
    p.add_argument("--dialect", choices=["postgres", "mysql"], default="postgres")
    p.add_argument("--table-size", action="append", default=[], metavar="NAME=ROWS",
                   help="row count hint, repeatable: users=5000000, orders=500k, events=2M")
    p.add_argument("--big-table-rows", type=int, default=DEFAULT_BIG_ROWS,
                   help=f"rows at or above which severity is raised (default {DEFAULT_BIG_ROWS:,})")
    p.add_argument("--small-table-rows", type=int, default=DEFAULT_SMALL_ROWS,
                   help=f"rows below which severity is lowered (default {DEFAULT_SMALL_ROWS:,})")
    p.add_argument("--assume-transaction", action="store_true",
                   help="treat each file as wrapped in a transaction (Flyway, Rails, Alembic and Django do this)")
    p.add_argument("--fail-on", choices=LEVELS + ["never"], default="never",
                   help="exit 1 when a finding at this severity or worse exists (default never)")
    p.add_argument("--ignore", action="append", default=[], metavar="RULE", help="skip a rule id, repeatable")
    p.add_argument("--include-down", action="store_true", help="also lint down/undo files and down sections")
    p.add_argument("--format", choices=["md", "json"], default="md")
    p.add_argument("--json", action="store_true", help="same as --format json")
    p.add_argument("-o", "--output", help="write the report here instead of stdout")
    p.add_argument("--relative-to", help="show file paths relative to this folder (default: current folder)")
    p.add_argument("--list-rules", action="store_true", help="print the rule catalog and exit")
    return p


def use_utf8_stdout() -> None:
    """Reports contain SQL text; keep Windows consoles with a legacy code page from failing on it."""
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def main(argv=None) -> int:
    use_utf8_stdout()
    args = build_parser().parse_args(argv)
    fmt = "json" if args.json else args.format
    if args.list_rules:
        sys.stdout.write(render_rules(fmt))
        return 0
    if not args.paths:
        print("error: give at least one SQL file or folder", file=sys.stderr)
        return 2
    try:
        sizes = parse_sizes(args.table_size)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    ignore = {r.upper() for r in args.ignore}
    unknown = sorted(r for r in ignore if r not in RULES)
    if unknown:
        print(f"error: unknown rule id(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    opts = Options(args.dialect, sizes, args.big_table_rows, args.small_table_rows,
                   args.assume_transaction, ignore, args.include_down)
    if args.paths == ["-"]:
        text = sys.stdin.read()
        hints = Hints()
        found, count = lint_text(text, "<stdin>", opts, hints)
        counts = {level: sum(1 for f in found if f.severity == level) for level in reversed(LEVELS)}
        result = {"tool": "migguard sql_lint", "dialect": opts.dialect, "files": ["<stdin>"],
                  "statements": count, "summary": counts, "findings": [f.__dict__ for f in found],
                  "not_analyzed": [], "skipped_down_files": [], "missing": [],
                  "table_sizes": {k: sizes[k] for k in sorted(sizes)},
                  "tables_without_size": sorted(t for t in hints.touched if lookup_size(sizes, t) is None)}
    else:
        result = run_lint(args.paths, opts, args.relative_to)
        if not result["files"] and not result["not_analyzed"]:
            print("error: no .sql files found in: " + ", ".join(args.paths), file=sys.stderr)
            return 2
    text_out = (json.dumps(result, indent=2, sort_keys=True) + "\n" if fmt == "json"
                else render_markdown(result))
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_bytes(text_out.encode("utf-8"))
    else:
        sys.stdout.write(text_out)
    return exit_code(result, args.fail_on)


if __name__ == "__main__":
    sys.exit(main())
