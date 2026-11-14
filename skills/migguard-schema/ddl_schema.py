#!/usr/bin/env python3
"""Replay DDL from migration files in filename order and snapshot the resulting schema.

  ddl_schema.py db/migrations                         markdown summary of the schema now
  ddl_schema.py db/migrations --json-out schema.json  machine-readable snapshot
  ddl_schema.py db/migrations --mermaid-out erd.mmd   Mermaid erDiagram
  ddl_schema.py db/migrations --until 0005            schema as of the first file matching 0005

Understands CREATE/ALTER/DROP TABLE, CREATE/DROP INDEX, RENAME, CREATE/ALTER/DROP TYPE (enums).
Anything else that could change the schema (views, functions, triggers, sequences, partitions,
unparsed ALTER actions) is listed under "not understood" instead of being guessed at.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build",
             "target", ".tox", ".mypy_cache", ".idea"}
DOWN_NAME_RE = re.compile(r"(^|[._\-])(down|undo|rollback)($|[._\-])", re.I)


# --------------------------------------------------------------------------------------
# SQL tokenizing helpers (kept identical to sql_lint.py; tests compare the two)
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
# Parsing helpers
# --------------------------------------------------------------------------------------

STOP_WORDS = {"NOT", "NULL", "DEFAULT", "PRIMARY", "UNIQUE", "REFERENCES", "CHECK", "CONSTRAINT",
              "GENERATED", "COLLATE", "AUTO_INCREMENT", "AUTOINCREMENT", "COMMENT", "ON", "AS",
              "CHARSET", "VISIBLE", "INVISIBLE", "STORED", "VIRTUAL", "IDENTITY"}
DEFAULT_STOP = {"NOT", "PRIMARY", "UNIQUE", "REFERENCES", "CHECK", "CONSTRAINT", "COLLATE",
                "GENERATED", "COMMENT", "AUTO_INCREMENT", "ON", "CHARSET", "VISIBLE", "INVISIBLE"}
TYPE_WORDS = {"PRECISION", "VARYING", "WITH", "WITHOUT", "TIME", "ZONE", "UNSIGNED", "SIGNED", "ZEROFILL",
              "YEAR", "MONTH", "DAY", "HOUR", "MINUTE", "SECOND", "TO", "LOCAL"}
SERIAL_TYPES = {"serial": "integer", "serial4": "integer", "bigserial": "bigint", "serial8": "bigint",
                "smallserial": "smallint", "serial2": "smallint"}
TYPE_ALIASES = {"int": "integer", "int4": "integer", "int8": "bigint", "int2": "smallint",
                "bool": "boolean", "decimal": "numeric", "float8": "double precision",
                "float4": "real", "character varying": "varchar", "character": "char",
                "timestamp with time zone": "timestamptz", "timestamp without time zone": "timestamp"}
IGNORED_RE = re.compile(
    r"(BEGIN|START\s+TRANSACTION|COMMIT|END|ROLLBACK|ABORT|SAVEPOINT|RELEASE|SET|RESET|SHOW|USE|"
    r"INSERT|UPDATE|DELETE|SELECT|COPY|MERGE|CALL|EXPLAIN|WITH|GRANT|REVOKE|ANALYZE|VACUUM|REINDEX|"
    r"CLUSTER|LOCK|TRUNCATE|COMMENT\s+ON|(?:CREATE|ALTER|DROP)\s+EXTENSION)\b", re.I)


def words(s: str) -> List[str]:
    """Whitespace tokens outside parentheses and quotes."""
    toks: List[str] = []
    cur: List[str] = []
    depth = 0
    quote = None
    for ch in s:
        if quote:
            cur.append(ch)
            if ch == quote:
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
        elif ch.isspace() and depth == 0:
            if cur:
                toks.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        toks.append("".join(cur))
    return toks


def take_paren(s: str) -> Tuple[str, str]:
    """If s starts with '(' return (inside, remainder); otherwise ('', s)."""
    s = s.lstrip()
    if not s.startswith("("):
        return "", s
    depth, quote = 0, None
    for i, ch in enumerate(s):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return s[1:i], s[i + 1:]
    return s[1:], ""


def norm_type(text: str) -> str:
    t = re.sub(r"\s+", " ", text.strip().lower())
    t = re.sub(r"\s*\(\s*", "(", t)
    t = re.sub(r"\s*,\s*", ",", t)
    t = re.sub(r"\s*\)", ")", t)
    t = re.sub(r"\s+\[", "[", t)
    m = re.match(r"(tinyint|smallint|mediumint|int|integer|bigint)\((\d+)\)(.*)$", t)
    if m and not (m.group(1) == "tinyint" and m.group(2) == "1"):
        t = m.group(1) + m.group(3)
    for long_name in sorted(TYPE_ALIASES, key=len, reverse=True):
        if t == long_name or t.startswith(long_name + "(") or t.startswith(long_name + " ") \
                or t.startswith(long_name + "["):
            t = TYPE_ALIASES[long_name] + t[len(long_name):]
            break
    return t


def index_name_part(column: str) -> str:
    """PostgreSQL names an unnamed index after its columns; an expression contributes its function name."""
    m = re.match(r"\w+", column)
    return m.group(0) if m else "expr"


def unquote_str(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text


def parse_references(tail: str) -> Optional[dict]:
    m = re.match(rf"\s*REFERENCES\s+({QNAME})\s*", tail, re.I)
    if not m:
        return None
    ref_table = norm_qname(m.group(1))
    inner, rest = take_paren(tail[m.end():])
    ref = {"ref_table": ref_table, "ref_columns": ident_list(inner) if inner else [],
           "on_delete": None, "on_update": None}
    actions = r"(CASCADE|RESTRICT|NO\s+ACTION|SET\s+NULL|SET\s+DEFAULT)"
    for key, word in (("on_delete", "DELETE"), ("on_update", "UPDATE")):
        mm = re.search(rf"\bON\s+{word}\s+{actions}", rest, re.I)
        if mm:
            ref[key] = re.sub(r"\s+", " ", mm.group(1).upper())
    if re.search(r"\bNOT\s+VALID\b", rest, re.I):
        ref["not_valid"] = True
    return ref


def parse_column(text: str) -> Tuple[Optional[dict], dict]:
    """Parse `name type options...`. Returns (column, extras) or (None, extras) when unreadable."""
    toks = words(text)
    extras: dict = {"pk": False, "unique": False, "ref": None, "checks": [], "unknown": [],
                    "constraint": None}
    if len(toks) < 1:
        return None, extras
    mname = re.match(IDENT, toks[0])
    if not mname:
        return None, extras
    name = norm_ident(mname.group(0))
    i = 1
    type_toks: List[str] = []
    while i < len(toks):
        up = toks[i].upper()
        if toks[i].startswith("(") and type_toks:
            type_toks[-1] += toks[i]
        elif up in STOP_WORDS:
            break
        elif up == "CHARACTER" and i + 1 < len(toks) and toks[i + 1].upper() == "SET":
            break
        elif type_toks and up.split("(")[0] not in TYPE_WORDS and not up.endswith("[]"):
            break
        else:
            type_toks.append(toks[i])
        i += 1
    col = {"name": name, "type": norm_type(" ".join(type_toks)) if type_toks else "", "nullable": True,
           "default": None}
    base = col["type"].split("(")[0]
    if base in SERIAL_TYPES:
        col["type"] = SERIAL_TYPES[base]
        col["generated"] = "serial"
        col["nullable"] = False
    constraint_name = None
    while i < len(toks):
        tok = toks[i]
        up = tok.upper()
        nxt = toks[i + 1].upper() if i + 1 < len(toks) else ""
        if up == "CONSTRAINT" and i + 1 < len(toks):
            constraint_name = norm_ident(toks[i + 1])
            i += 2
        elif up == "NOT" and nxt == "NULL":
            col["nullable"] = False
            i += 2
        elif up == "NULL":
            col["nullable"] = True
            i += 1
        elif up == "DEFAULT":
            i += 1
            expr: List[str] = []
            while i < len(toks) and toks[i].upper() not in DEFAULT_STOP:
                if toks[i].upper() == "NULL" and not expr:
                    i += 1
                    break
                expr.append(toks[i])
                i += 1
            col["default"] = " ".join(expr) if expr else None
        elif up == "PRIMARY" and nxt == "KEY":
            extras["pk"] = True
            extras["constraint"] = constraint_name
            col["nullable"] = False
            i += 2
        elif up == "UNIQUE":
            extras["unique"] = True
            extras["constraint"] = constraint_name
            i += 2 if nxt in ("KEY", "INDEX") else 1
        elif up == "REFERENCES":
            j = i + 1
            parts = [toks[j]] if j < len(toks) else []
            j += 1
            if j < len(toks) and toks[j].startswith("("):
                parts.append(toks[j])
                j += 1
            while j < len(toks):
                w = toks[j].upper()
                w2 = toks[j + 1].upper() if j + 1 < len(toks) else ""
                if w == "ON" and w2 in ("DELETE", "UPDATE") and j + 2 < len(toks):
                    take = 4 if toks[j + 2].upper() in ("SET", "NO") else 3
                    parts.extend(toks[j:j + take])
                    j += take
                elif w in ("MATCH", "INITIALLY") and j + 1 < len(toks):
                    parts.extend(toks[j:j + 2])
                    j += 2
                elif w == "DEFERRABLE":
                    parts.append(toks[j])
                    j += 1
                elif w == "NOT" and w2 in ("DEFERRABLE", "VALID"):
                    parts.extend(toks[j:j + 2])
                    j += 2
                else:
                    break
            extras["ref"] = parse_references("REFERENCES " + " ".join(parts))
            if extras["ref"] is not None:
                extras["ref"]["name"] = constraint_name
            i = j
        elif up == "CHECK" or up.startswith("CHECK("):
            if up == "CHECK" and i + 1 < len(toks):
                extras["checks"].append({"name": constraint_name, "expr": toks[i + 1].strip()[1:-1].strip()
                                         if toks[i + 1].startswith("(") else toks[i + 1]})
                i += 2
            else:
                extras["checks"].append({"name": constraint_name, "expr": tok[6:-1].strip()})
                i += 1
        elif up == "GENERATED":
            j = i + 1
            if j < len(toks) and toks[j].upper() == "BY":
                j += 2
            elif j < len(toks) and toks[j].upper() == "ALWAYS":
                j += 1
            if j < len(toks) and toks[j].upper() == "AS":
                j += 1
            if j < len(toks) and toks[j].upper().startswith("IDENTITY"):
                col["generated"] = "identity"
                col["nullable"] = False
                j += 1
                if j < len(toks) and toks[j].startswith("("):
                    j += 1
            else:
                col["generated"] = "stored"
                if j < len(toks) and toks[j].startswith("("):
                    col["generated_expr"] = toks[j][1:-1].strip()
                    j += 1
                if j < len(toks) and toks[j].upper() in ("STORED", "VIRTUAL"):
                    col["generated"] = toks[j].lower()
                    j += 1
            i = j
        elif up == "AS" and i + 1 < len(toks) and toks[i + 1].startswith("("):
            col["generated"] = "stored"
            col["generated_expr"] = toks[i + 1][1:-1].strip()
            i += 2
            if i < len(toks) and toks[i].upper() in ("STORED", "VIRTUAL"):
                col["generated"] = toks[i].lower()
                i += 1
        elif up in ("AUTO_INCREMENT", "AUTOINCREMENT"):
            col["generated"] = "auto_increment"
            col["nullable"] = False
            i += 1
        elif up == "ON" and nxt == "UPDATE":
            i += 3
        elif up in ("COLLATE", "COMMENT", "CHARSET"):
            i += 2
        elif up == "CHARACTER" and nxt == "SET":
            i += 3
        elif up in ("VISIBLE", "INVISIBLE", "ZEROFILL", "UNSIGNED", "STORED", "VIRTUAL"):
            i += 1
        else:
            extras["unknown"].append(tok)
            i += 1
    return col, extras


# --------------------------------------------------------------------------------------
# The schema model
# --------------------------------------------------------------------------------------

def new_table() -> dict:
    return {"columns": [], "primary_key": [], "pk_name": None, "unique": [], "indexes": [],
            "foreign_keys": [], "checks": []}


class Replay:
    def __init__(self, dialect: str = "postgres") -> None:
        self.dialect = dialect
        self.tables: Dict[str, dict] = {}
        self.enums: Dict[str, List[str]] = {}
        self.not_understood: List[dict] = []
        self.ignored: Dict[str, int] = {}
        self.counts = {"total": 0, "applied": 0, "ignored": 0, "not_understood": 0}
        self.file = ""
        self.stmt: Optional[Statement] = None

    # -- bookkeeping ----------------------------------------------------------------------
    def flag(self, reason: str) -> None:
        stmt = self.stmt
        self.not_understood.append({"file": self.file, "line": stmt.line, "reason": reason,
                                    "statement": stmt.code if len(stmt.code) <= 140 else stmt.code[:137] + "..."})

    def get(self, name: str) -> Optional[dict]:
        table = self.tables.get(name)
        if table is None:
            self.flag(f"table `{name}` is not defined by the migrations replayed (created elsewhere?)")
        return table

    # -- statements -----------------------------------------------------------------------
    def apply_file(self, file: str, text: str, include_down: bool = False) -> None:
        if not include_down:
            text = strip_down_section(text)
        self.file = file
        for stmt in split_statements(text, self.dialect):
            self.stmt = stmt
            self.counts["total"] += 1
            before = len(self.not_understood)
            handled = self.apply(stmt)
            if len(self.not_understood) > before:
                self.counts["not_understood"] += 1
            elif handled == "ignored":
                self.counts["ignored"] += 1
            else:
                self.counts["applied"] += 1

    def apply(self, stmt: Statement) -> str:
        m, up = stmt.masked, stmt.masked.upper()
        c = stmt.code
        if re.match(r"CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY)\s+|UNLOGGED\s+)?TABLE\b", up):
            if re.match(r"CREATE\s+(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY)\b", up):
                return self.ignore("CREATE TEMPORARY TABLE")
            return self.create_table(c)
        if re.match(r"DROP\s+TABLE\b", up):
            return self.drop_table(m)
        if re.match(r"ALTER\s+TABLE\b", up):
            return self.alter_table(c)
        if re.match(r"CREATE\s+(?:UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?INDEX\b", up):
            return self.create_index(c)
        if re.match(r"DROP\s+INDEX\b", up):
            return self.drop_index(m)
        if re.match(r"RENAME\s+TABLE\b", up):
            for part in split_top(re.sub(r"(?i)^RENAME\s+TABLE\s+", "", m)):
                pair = re.match(rf"({QNAME})\s+TO\s+({QNAME})", part, re.I)
                if pair:
                    self.rename_table(norm_qname(pair.group(1)), norm_qname(pair.group(2)))
            return "applied"
        if re.match(r"CREATE\s+TYPE\b", up):
            return self.create_type(c)
        if re.match(r"ALTER\s+TYPE\b", up):
            return self.alter_type(c)
        if re.match(r"DROP\s+TYPE\b", up):
            for part in split_top(re.sub(r"(?i)^DROP\s+TYPE\s+(?:IF\s+EXISTS\s+)?|\s+(CASCADE|RESTRICT)\s*$", "", m)):
                self.enums.pop(norm_qname(part), None)
            return "applied"
        if IGNORED_RE.match(up):
            kind = re.match(r"[A-Z]+(?:\s+(?:ON|TRANSACTION|EXTENSION))?", up)
            return self.ignore(kind.group(0) if kind else up.split()[0])
        mk = re.match(r"(?:CREATE|ALTER|DROP)\s+(?:OR\s+REPLACE\s+)?(?:UNIQUE\s+)?(?:MATERIALIZED\s+)?\w+", m, re.I)
        kind = re.sub(r"\s+", " ", mk.group(0)).upper() if mk else " ".join(up.split()[:2])
        self.flag(f"statement type not modeled ({kind})")
        return "flagged"

    def ignore(self, kind: str) -> str:
        kind = re.sub(r"\s+", " ", kind)
        self.ignored[kind] = self.ignored.get(kind, 0) + 1
        return "ignored"

    # -- tables ---------------------------------------------------------------------------
    def create_table(self, c: str) -> str:
        m = re.match(rf"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(IF\s+NOT\s+EXISTS\s+)?({QNAME})\s*(.*)$", c, re.I | re.S)
        if not m:
            self.flag("CREATE TABLE form not understood")
            return "flagged"
        name = norm_qname(m.group(2))
        rest = m.group(3)
        if name in self.tables:
            if m.group(1):
                return "applied"
            self.flag(f"table `{name}` already exists in the replay")
            return "flagged"
        if re.match(r"(?:PARTITION\s+OF|AS\b|LIKE\b)", rest, re.I) or not rest.lstrip().startswith("("):
            self.tables[name] = new_table()
            self.flag(f"CREATE TABLE `{name}` without a column list (AS SELECT, PARTITION OF or LIKE): "
                      "columns unknown")
            return "flagged"
        inner, tail = take_paren(rest)
        table = new_table()
        self.tables[name] = table
        for element in split_top(inner):
            self.add_element(name, table, element)
        if re.search(r"\b(PARTITION\s+BY|INHERITS)\b", tail, re.I):
            self.flag(f"`{name}` is partitioned or uses inheritance; partitions and inherited columns are not modeled")
        return "applied"

    def add_element(self, name: str, table: dict, element: str) -> None:
        m = re.match(rf"(?:CONSTRAINT\s+({IDENT})\s+)?(PRIMARY\s+KEY|UNIQUE(?:\s+(?:KEY|INDEX))?|FOREIGN\s+KEY|CHECK|"
                     rf"(?:FULLTEXT\s+|SPATIAL\s+)?(?:KEY|INDEX)|EXCLUDE|LIKE)\b\s*(.*)$", element, re.I | re.S)
        if m:
            self.add_table_constraint(name, table, norm_ident(m.group(1)) if m.group(1) else None,
                                      re.sub(r"\s+", " ", m.group(2).upper()), m.group(3))
            return
        col, extras = parse_column(element)
        if col is None:
            self.flag(f"column definition not understood: {element[:60]}")
            return
        if any(existing["name"] == col["name"] for existing in table["columns"]):
            self.flag(f"column `{col['name']}` already exists on `{name}`")
            return
        table["columns"].append(col)
        self.apply_column_extras(name, table, col, extras)

    def apply_column_extras(self, name: str, table: dict, col: dict, extras: dict) -> None:
        if extras["pk"]:
            table["primary_key"] = [col["name"]]
            table["pk_name"] = extras["constraint"]
        if extras["unique"]:
            table["unique"].append({"name": extras["constraint"] or f"{name.split('.')[-1]}_{col['name']}_key",
                                    "columns": [col["name"]]})
        if extras["ref"]:
            ref = extras["ref"]
            ref["columns"] = [col["name"]]
            ref["name"] = ref.get("name") or f"{name.split('.')[-1]}_{col['name']}_fkey"
            table["foreign_keys"].append(ref_to_fk(ref))
        for chk in extras["checks"]:
            table["checks"].append({"name": chk["name"] or f"{name.split('.')[-1]}_{col['name']}_check",
                                    "expr": chk["expr"]})
        if extras["unknown"]:
            self.flag(f"column `{col['name']}`: unrecognised options {' '.join(extras['unknown'])[:60]}")

    def add_table_constraint(self, name: str, table: dict, cname: Optional[str], kind: str, rest: str) -> None:
        short = name.split(".")[-1]
        if kind == "PRIMARY KEY":
            inner, _ = take_paren(rest)
            cols = ident_list(inner)
            table["primary_key"] = cols
            table["pk_name"] = cname
            for col in table["columns"]:
                if col["name"] in cols:
                    col["nullable"] = False
        elif kind.startswith("UNIQUE"):
            mm = re.match(rf"\s*(?:({IDENT})\s*)?(\(.*)$", rest, re.S)
            if not mm:
                return self.flag("UNIQUE constraint form not understood")
            inner, tail = take_paren(mm.group(2))
            cols = ident_list(inner)
            ent = {"name": cname or (norm_ident(mm.group(1)) if mm.group(1) else f"{short}_{'_'.join(cols)}_key"),
                   "columns": cols}
            if re.match(r"\s*USING\s+INDEX\b", rest, re.I):
                return self.flag("UNIQUE ... USING INDEX form not understood")
            table["unique"].append(ent)
        elif kind == "FOREIGN KEY":
            mm = re.match(rf"\s*(?:({IDENT})\s*)?(\(.*)$", rest, re.S)
            if not mm:
                return self.flag("FOREIGN KEY form not understood")
            inner, tail = take_paren(mm.group(2))
            cols = ident_list(inner)
            ref = parse_references(tail)
            if ref is None:
                return self.flag("FOREIGN KEY without REFERENCES not understood")
            ref["columns"] = cols
            ref["name"] = cname or (norm_ident(mm.group(1)) if mm.group(1) else f"{short}_{'_'.join(cols)}_fkey")
            table["foreign_keys"].append(ref_to_fk(ref))
        elif kind == "CHECK":
            inner, tail = take_paren(rest)
            chk = {"name": cname or f"{short}_check{len(table['checks']) + 1}", "expr": inner.strip()}
            if re.search(r"\bNOT\s+VALID\b", tail, re.I):
                chk["not_valid"] = True
            table["checks"].append(chk)
        elif kind.endswith("KEY") or kind.endswith("INDEX"):
            mm = re.match(rf"\s*(?:({IDENT})\s*)?(\(.*)$", rest, re.S)
            if not mm:
                return self.flag("index definition not understood")
            inner, _ = take_paren(mm.group(2))
            cols = ident_list(inner)
            table["indexes"].append({"name": norm_ident(mm.group(1)) if mm.group(1) else f"{short}_{cols[0]}_idx",
                                     "columns": cols, "unique": False, "method": None, "where": None})
        else:
            self.flag(f"table element {kind} is not modeled")

    def drop_table(self, m: str) -> str:
        body = re.sub(r"(?i)^DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?", "", m)
        cascade = bool(re.search(r"(?i)\bCASCADE\s*$", body))
        body = re.sub(r"(?i)\s+(CASCADE|RESTRICT)\s*$", "", body)
        for part in split_top(body):
            name = norm_qname(part)
            if name not in self.tables:
                if not re.match(r"(?i)^DROP\s+TABLE\s+IF\s+EXISTS", m):
                    self.flag(f"table `{name}` is not defined by the migrations replayed")
                continue
            del self.tables[name]
            if cascade:
                for other in self.tables.values():
                    other["foreign_keys"] = [fk for fk in other["foreign_keys"] if fk["ref_table"] != name]
        return "applied"

    def rename_table(self, old: str, new: str) -> None:
        if old not in self.tables:
            return self.flag(f"table `{old}` is not defined by the migrations replayed")
        rebuilt: Dict[str, dict] = {}
        for key, value in self.tables.items():
            rebuilt[new if key == old else key] = value
        self.tables = rebuilt
        for table in self.tables.values():
            for fk in table["foreign_keys"]:
                if fk["ref_table"] == old:
                    fk["ref_table"] = new

    def rename_column(self, name: str, table: dict, old: str, new: str) -> None:
        for col in table["columns"]:
            if col["name"] == old:
                col["name"] = new
                break
        else:
            return self.flag(f"column `{old}` not found on `{name}`")
        swap = lambda cols: [new if x == old else x for x in cols]  # noqa: E731
        table["primary_key"] = swap(table["primary_key"])
        for u in table["unique"]:
            u["columns"] = swap(u["columns"])
        for ix in table["indexes"]:
            ix["columns"] = swap(ix["columns"])
        for fk in table["foreign_keys"]:
            fk["columns"] = swap(fk["columns"])
        for other in self.tables.values():
            for fk in other["foreign_keys"]:
                if fk["ref_table"] == name:
                    fk["ref_columns"] = swap(fk["ref_columns"])

    def alter_table(self, c: str) -> str:
        m = re.match(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s*(.*)$", c, re.I | re.S)
        if not m:
            self.flag("ALTER TABLE form not understood")
            return "flagged"
        name = norm_qname(m.group(1))
        if name not in self.tables and re.match(r"(?i)ALTER\s+TABLE\s+IF\s+EXISTS", c):
            return "applied"
        table = self.get(name)
        if table is None:
            return "flagged"
        for action in split_top(m.group(2)):
            self.alter_action(name, table, action)
        return "applied"

    def alter_action(self, name: str, table: dict, a: str) -> None:
        au = a.upper()
        short = name.split(".")[-1]
        if re.match(r"(ALGORITHM|LOCK)\s*=", au) or re.match(
                r"(OWNER\s+TO|SET\s+SCHEMA|(ENABLE|DISABLE|FORCE|NO\s+FORCE)\s+(ROW\s+LEVEL\s+SECURITY|TRIGGER|RULE)|"
                r"SET\s+(LOGGED|UNLOGGED|TABLESPACE|\()|CLUSTER\s+ON|REPLICA\s+IDENTITY|VALIDATE\s+CONSTRAINT)", au):
            mv = re.match(rf"VALIDATE\s+CONSTRAINT\s+({IDENT})", a, re.I)
            if mv:
                cname = norm_ident(mv.group(1))
                for coll in (table["foreign_keys"], table["checks"]):
                    for ent in coll:
                        if ent.get("name") == cname:
                            ent.pop("not_valid", None)
            return
        if re.match(r"ADD\s+COLUMN\b", au) or (re.match(r"ADD\b", au) and not re.match(
                r"ADD\s+(CONSTRAINT|PRIMARY|FOREIGN|UNIQUE|CHECK|INDEX|KEY|FULLTEXT|SPATIAL|EXCLUDE|PARTITION)\b", au)):
            body = re.sub(r"(?i)^ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?", "", a)
            exists = re.match(r"(?i)^ADD\s+(?:COLUMN\s+)?IF\s+NOT\s+EXISTS", a)
            col, extras = parse_column(body)
            if col is None:
                return self.flag(f"ADD COLUMN not understood: {a[:60]}")
            if any(x["name"] == col["name"] for x in table["columns"]):
                if exists:
                    return
                return self.flag(f"column `{col['name']}` already exists on `{name}`")
            table["columns"].append(col)
            self.apply_column_extras(name, table, col, extras)
        elif re.match(r"ADD\b", au):
            mm = re.match(rf"ADD\s+(.*)$", a, re.I | re.S)
            body = mm.group(1)
            using = re.search(rf"\bUSING\s+INDEX\s+({IDENT})", body, re.I)
            mk = re.match(rf"(?:CONSTRAINT\s+({IDENT})\s+)?(PRIMARY\s+KEY|UNIQUE)\b", body, re.I)
            if using and mk:
                return self.add_using_index(name, table, mk, norm_ident(using.group(1)))
            mt = re.match(rf"(?:CONSTRAINT\s+({IDENT})\s+)?(PRIMARY\s+KEY|UNIQUE(?:\s+(?:KEY|INDEX))?|FOREIGN\s+KEY|CHECK|"
                          rf"(?:FULLTEXT\s+|SPATIAL\s+)?(?:KEY|INDEX)|EXCLUDE)\b\s*(.*)$", body, re.I | re.S)
            if not mt:
                return self.flag(f"ADD form not understood: {a[:60]}")
            self.add_table_constraint(name, table, norm_ident(mt.group(1)) if mt.group(1) else None,
                                      re.sub(r"\s+", " ", mt.group(2).upper()), mt.group(3))
        elif re.match(r"DROP\b", au):
            self.alter_drop(name, table, a, au)
        elif re.match(r"RENAME\b", au):
            mc = re.match(rf"RENAME\s+(?:COLUMN\s+)?({IDENT})\s+TO\s+({IDENT})", a, re.I)
            mt = re.match(rf"RENAME\s+(?:TO|AS)\s+({QNAME})", a, re.I)
            word = au.split()[1] if len(au.split()) > 1 else ""
            if mt and word in ("TO", "AS"):
                self.rename_table(name, norm_qname(mt.group(1)))
            elif word == "CONSTRAINT":
                mr = re.match(rf"RENAME\s+CONSTRAINT\s+({IDENT})\s+TO\s+({IDENT})", a, re.I)
                if not mr:
                    return self.flag(f"RENAME CONSTRAINT form not understood: {a[:60]}")
                old, new = norm_ident(mr.group(1)), norm_ident(mr.group(2))
                for coll in (table["unique"], table["foreign_keys"], table["checks"]):
                    for ent in coll:
                        if ent.get("name") == old:
                            ent["name"] = new
                if table["pk_name"] == old or old == f"{short}_pkey":
                    table["pk_name"] = new
            elif mc and word not in ("INDEX", "KEY"):
                self.rename_column(name, table, norm_ident(mc.group(1)), norm_ident(mc.group(2)))
            elif re.match(rf"RENAME\s+(INDEX|KEY)\s+({IDENT})\s+TO\s+({IDENT})", a, re.I):
                mr = re.match(rf"RENAME\s+(?:INDEX|KEY)\s+({IDENT})\s+TO\s+({IDENT})", a, re.I)
                old, new = norm_ident(mr.group(1)), norm_ident(mr.group(2))
                for ix in table["indexes"]:
                    if ix["name"] == old:
                        ix["name"] = new
            else:
                self.flag(f"RENAME form not understood: {a[:60]}")
        elif re.match(r"ALTER\b", au):
            self.alter_column(name, table, a)
        elif re.match(r"(MODIFY|CHANGE)\b", au):
            mc = re.match(rf"(MODIFY|CHANGE)\s+(?:COLUMN\s+)?(.*)$", a, re.I | re.S)
            body = mc.group(2)
            old = None
            if mc.group(1).upper() == "CHANGE":
                mo = re.match(rf"({IDENT})\s+(.*)$", body, re.S)
                if not mo:
                    return self.flag(f"CHANGE not understood: {a[:60]}")
                old, body = norm_ident(mo.group(1)), mo.group(2)
            col, extras = parse_column(body)
            if col is None:
                return self.flag(f"{mc.group(1).upper()} not understood: {a[:60]}")
            target = old or col["name"]
            idx = next((i for i, x in enumerate(table["columns"]) if x["name"] == target), None)
            if idx is None:
                return self.flag(f"column `{target}` not found on `{name}`")
            if old and old != col["name"]:
                self.rename_column(name, table, old, col["name"])
            table["columns"][idx] = col
            if extras["pk"]:
                table["primary_key"] = [col["name"]]
            if extras["unknown"]:
                self.flag(f"column `{col['name']}`: unrecognised options {' '.join(extras['unknown'])[:60]}")
        else:
            self.flag(f"ALTER TABLE action not understood: {a[:60]}")

    def add_using_index(self, name: str, table: dict, mk, index_name: str) -> None:
        for ix in table["indexes"]:
            if ix["name"] == index_name:
                table["indexes"].remove(ix)
                cname = norm_ident(mk.group(1)) if mk.group(1) else index_name
                if mk.group(2).upper().startswith("PRIMARY"):
                    table["primary_key"] = list(ix["columns"])
                    table["pk_name"] = cname
                    for col in table["columns"]:
                        if col["name"] in ix["columns"]:
                            col["nullable"] = False
                else:
                    table["unique"].append({"name": cname, "columns": list(ix["columns"])})
                return
        self.flag(f"index `{index_name}` named in USING INDEX was not found on `{name}`")

    def alter_drop(self, name: str, table: dict, a: str, au: str) -> None:
        short = name.split(".")[-1]
        if re.match(r"DROP\s+PRIMARY\s+KEY\b", au):
            table["primary_key"], table["pk_name"] = [], None
            return
        mf = re.match(rf"DROP\s+(?:FOREIGN\s+KEY|CONSTRAINT|CHECK)\s+(?:IF\s+EXISTS\s+)?({IDENT})", a, re.I)
        if mf:
            cname = norm_ident(mf.group(1))
            if table["pk_name"] == cname or cname == f"{short}_pkey":
                table["primary_key"], table["pk_name"] = [], None
                return
            for key in ("unique", "foreign_keys", "checks"):
                for ent in table[key]:
                    if ent.get("name") == cname:
                        table[key].remove(ent)
                        return
            if not re.search(r"\bIF\s+EXISTS\b", au):
                self.flag(f"constraint `{cname}` not found on `{name}`")
            return
        mi = re.match(rf"DROP\s+(?:INDEX|KEY)\s+({IDENT})", a, re.I)
        if mi:
            return self.remove_index(norm_ident(mi.group(1)), table, name)
        if re.match(r"DROP\s+(DEFAULT|NOT|EXPRESSION|IDENTITY)\b", au):
            return
        mc = re.match(rf"DROP\s+(?:COLUMN\s+)?(IF\s+EXISTS\s+)?({IDENT})", a, re.I)
        if not mc:
            return self.flag(f"DROP form not understood: {a[:60]}")
        col = norm_ident(mc.group(2))
        before = len(table["columns"])
        table["columns"] = [x for x in table["columns"] if x["name"] != col]
        if len(table["columns"]) == before:
            if not mc.group(1):
                self.flag(f"column `{col}` not found on `{name}`")
            return
        if col in table["primary_key"]:
            table["primary_key"], table["pk_name"] = [], None
        table["unique"] = [u for u in table["unique"] if col not in u["columns"]]
        table["indexes"] = [ix for ix in table["indexes"] if col not in ix["columns"]]
        table["foreign_keys"] = [fk for fk in table["foreign_keys"] if col not in fk["columns"]]
        table["checks"] = [ck for ck in table["checks"] if not re.search(rf"\b{re.escape(col)}\b", ck["expr"])]
        for other in self.tables.values():
            other["foreign_keys"] = [fk for fk in other["foreign_keys"]
                                     if not (fk["ref_table"] == name and col in fk["ref_columns"])]

    def alter_column(self, name: str, table: dict, a: str) -> None:
        m = re.match(rf"ALTER\s+(?:COLUMN\s+)?({IDENT})\s+(.*)$", a, re.I | re.S)
        if not m:
            return self.flag(f"ALTER COLUMN not understood: {a[:60]}")
        col_name, op = norm_ident(m.group(1)), m.group(2)
        col = next((x for x in table["columns"] if x["name"] == col_name), None)
        if col is None:
            return self.flag(f"column `{col_name}` not found on `{name}`")
        mt = re.match(r"(?:SET\s+DATA\s+)?TYPE\s+(.*?)(?:\s+(?:USING|COLLATE)\b.*)?$", op, re.I | re.S)
        if mt:
            col["type"] = norm_type(mt.group(1))
        elif re.match(r"SET\s+NOT\s+NULL\b", op, re.I):
            col["nullable"] = False
        elif re.match(r"DROP\s+NOT\s+NULL\b", op, re.I):
            col["nullable"] = True
            if col_name in table["primary_key"]:
                self.flag(f"DROP NOT NULL on primary key column `{col_name}`")
        elif re.match(r"SET\s+DEFAULT\b", op, re.I):
            col["default"] = re.sub(r"(?i)^SET\s+DEFAULT\s+", "", op).strip()
        elif re.match(r"DROP\s+DEFAULT\b", op, re.I):
            col["default"] = None
        elif re.match(r"(SET|DROP|ADD|RESTART)\b", op, re.I):
            self.flag(f"ALTER COLUMN option not modeled: {op[:60]}")
        else:
            self.flag(f"ALTER COLUMN not understood: {op[:60]}")

    # -- indexes --------------------------------------------------------------------------
    def create_index(self, c: str) -> str:
        m = re.match(rf"CREATE\s+(UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
                     rf"(?:({IDENT})\s+)?ON\s+(?:ONLY\s+)?({QNAME})\s*(.*)$", c, re.I | re.S)
        if not m:
            self.flag("CREATE INDEX form not understood")
            return "flagged"
        table_name = norm_qname(m.group(3))
        table = self.get(table_name)
        if table is None:
            return "flagged"
        rest = m.group(4)
        method = None
        mm = re.match(r"USING\s+(\w+)\s*(.*)$", rest, re.I | re.S)
        if mm:
            method, rest = mm.group(1).lower(), mm.group(2)
        inner, tail = take_paren(rest)
        if not inner:
            self.flag("CREATE INDEX without a column list")
            return "flagged"
        cols = ident_list(inner)
        where = None
        mw = re.search(r"\bWHERE\s+(.*?)\s*$", tail, re.I | re.S)
        if mw:
            where = mw.group(1).strip()
        include = re.search(r"\bINCLUDE\s*\(", tail, re.I)
        short = table_name.split(".")[-1]
        name = norm_ident(m.group(2)) if m.group(2) else f"{short}_{'_'.join(index_name_part(x) for x in cols)}_idx"
        if any(ix["name"] == name for ix in table["indexes"]) and re.search(r"IF\s+NOT\s+EXISTS", c, re.I):
            return "applied"
        table["indexes"].append({"name": name, "columns": cols, "unique": bool(m.group(1) and "UNIQUE" in m.group(1).upper()),
                                 "method": method, "where": where})
        if include:
            self.flag(f"index `{name}`: INCLUDE columns are not recorded")
        return "applied"

    def remove_index(self, name: str, table: Optional[dict] = None, table_name: str = "") -> None:
        tables = [table] if table is not None else list(self.tables.values())
        for t in tables:
            for ix in t["indexes"]:
                if ix["name"] == name:
                    t["indexes"].remove(ix)
                    return
            if self.dialect == "mysql":
                for u in t["unique"]:
                    if u["name"] == name:
                        t["unique"].remove(u)
                        return
        self.flag(f"index `{name}` not found in the replay")

    def drop_index(self, m: str) -> str:
        if self.dialect == "mysql":
            mm = re.match(rf"DROP\s+INDEX\s+({IDENT})\s+ON\s+({QNAME})", m, re.I)
            if mm:
                table = self.get(norm_qname(mm.group(2)))
                if table is not None:
                    self.remove_index(norm_ident(mm.group(1)), table, norm_qname(mm.group(2)))
                return "applied"
        body = re.sub(r"(?i)^DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?", "", m)
        body = re.sub(r"(?i)\s+(CASCADE|RESTRICT)\s*$", "", body)
        for part in split_top(body):
            name = norm_qname(part).split(".")[-1]
            found = any(ix["name"] == name for t in self.tables.values() for ix in t["indexes"])
            if found or not re.match(r"(?i)^DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?IF\s+EXISTS", m):
                self.remove_index(name)
        return "applied"

    # -- enums ----------------------------------------------------------------------------
    def create_type(self, c: str) -> str:
        m = re.match(rf"CREATE\s+TYPE\s+({QNAME})\s+AS\s+ENUM\s*\((.*)\)\s*$", c, re.I | re.S)
        if not m:
            self.flag("CREATE TYPE other than an enum is not modeled")
            return "flagged"
        self.enums[norm_qname(m.group(1))] = [unquote_str(v) for v in split_top(m.group(2))]
        return "applied"

    def alter_type(self, c: str) -> str:
        m = re.match(rf"ALTER\s+TYPE\s+({QNAME})\s+(.*)$", c, re.I | re.S)
        if not m:
            self.flag("ALTER TYPE form not understood")
            return "flagged"
        name, op = norm_qname(m.group(1)), m.group(2)
        values = self.enums.get(name)
        if values is None:
            self.flag(f"enum type `{name}` is not defined by the migrations replayed")
            return "flagged"
        add = re.match(r"ADD\s+VALUE\s+(?:IF\s+NOT\s+EXISTS\s+)?('(?:[^']|'')*')(?:\s+(BEFORE|AFTER)\s+('(?:[^']|'')*'))?\s*$", op, re.I)
        ren = re.match(r"RENAME\s+VALUE\s+('(?:[^']|'')*')\s+TO\s+('(?:[^']|'')*')\s*$", op, re.I)
        if add:
            value = unquote_str(add.group(1))
            if value in values:
                return "applied"
            if add.group(2):
                anchor = unquote_str(add.group(3))
                if anchor not in values:
                    self.flag(f"enum value '{anchor}' not found in `{name}`")
                    return "flagged"
                pos = values.index(anchor) + (1 if add.group(2).upper() == "AFTER" else 0)
                values.insert(pos, value)
            else:
                values.append(value)
        elif ren:
            old, new = unquote_str(ren.group(1)), unquote_str(ren.group(2))
            if old in values:
                values[values.index(old)] = new
            else:
                self.flag(f"enum value '{old}' not found in `{name}`")
                return "flagged"
        elif re.match(r"RENAME\s+TO\s+", op, re.I):
            self.enums[norm_qname(re.sub(r"(?i)^RENAME\s+TO\s+", "", op))] = self.enums.pop(name)
        elif re.match(r"OWNER\s+TO\b|SET\s+SCHEMA\b", op, re.I):
            return "ignored"
        else:
            self.flag(f"ALTER TYPE form not understood: {op[:60]}")
            return "flagged"
        return "applied"

    # -- result ---------------------------------------------------------------------------
    def snapshot(self, files: List[str]) -> dict:
        tables = {}
        for name in sorted(self.tables):
            t = self.tables[name]
            out = {"columns": t["columns"], "primary_key": t["primary_key"], "unique": t["unique"],
                   "indexes": t["indexes"], "foreign_keys": t["foreign_keys"], "checks": t["checks"]}
            if t["pk_name"]:
                out["pk_name"] = t["pk_name"]
            tables[name] = out
        return {"tool": "migguard ddl_schema", "dialect": self.dialect, "files": files, "tables": tables,
                "enums": {k: self.enums[k] for k in sorted(self.enums)},
                "statements": dict(self.counts), "ignored": {k: self.ignored[k] for k in sorted(self.ignored)},
                "not_understood": self.not_understood}


def ref_to_fk(ref: dict) -> dict:
    fk = {"name": ref["name"], "columns": ref["columns"], "ref_table": ref["ref_table"],
          "ref_columns": ref["ref_columns"], "on_delete": ref.get("on_delete"),
          "on_update": ref.get("on_update")}
    if ref.get("not_valid"):
        fk["not_valid"] = True
    return fk


# --------------------------------------------------------------------------------------
# Files and the top-level API
# --------------------------------------------------------------------------------------

def is_down_file(path: Path) -> bool:
    stem = path.name[:-4] if path.name.lower().endswith(".sql") else path.stem
    return bool(DOWN_NAME_RE.search(stem)) or bool(re.match(r"U\d+__", path.name))


def collect_sql_files(paths: List[str], include_down: bool = False) -> Tuple[List[Path], List[str]]:
    files: List[Path] = []
    explicit: List[Path] = []
    missing: List[str] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            for root, dirs, names in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fname in names:
                    if fname.lower().endswith(".sql"):
                        files.append(Path(root) / fname)
        elif p.is_file():
            files.append(p)
            explicit.append(p)
        else:
            missing.append(raw)
    files = [f for f in set(files) if include_down or f in explicit or not is_down_file(f)]
    return sorted(files, key=lambda x: natural_key(x.as_posix())), missing


def display_path(path: Path, base: Optional[Path]) -> str:
    try:
        return path.resolve().relative_to((base or Path.cwd()).resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def build_snapshot(paths: List[str], dialect: str = "postgres", until: Optional[str] = None,
                   include_down: bool = False, relative_to: Optional[str] = None) -> dict:
    """Replay every .sql file under `paths` in natural filename order and return the snapshot."""
    files, missing = collect_sql_files(paths, include_down)
    if missing:
        raise FileNotFoundError("not found: " + ", ".join(missing))
    if not files:
        raise ValueError("no .sql files found in: " + ", ".join(paths))
    base = Path(relative_to) if relative_to else None
    if until:
        names = [display_path(f, base) for f in files]
        hit = next((i for i, n in enumerate(names) if until.lower() in n.lower()), None)
        if hit is None:
            raise ValueError(f"--until {until!r} matches none of the migration files")
        files = files[:hit + 1]
    replay = Replay(dialect)
    used = []
    for f in files:
        name = display_path(f, base)
        used.append(name)
        replay.apply_file(name, f.read_bytes().decode("utf-8", "replace").lstrip("﻿"), include_down)
    return replay.snapshot(used)


def snapshot_from_sql(sql: str, dialect: str = "postgres", name: str = "<sql>") -> dict:
    replay = Replay(dialect)
    replay.apply_file(name, sql)
    return replay.snapshot([name])


# --------------------------------------------------------------------------------------
# Output: Mermaid and markdown
# --------------------------------------------------------------------------------------

def mm_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", text) or "_"


def mm_type(text: str) -> str:
    t = re.sub(r"[^A-Za-z0-9_\-\(\)\[\]]", "_", text or "unknown")
    return t if re.match(r"[A-Za-z]", t) else "t_" + t


def to_mermaid(snapshot: dict) -> str:
    tables = snapshot["tables"]
    lines = ["erDiagram"]
    for name in sorted(tables):
        t = tables[name]
        fk_cols = {c for fk in t["foreign_keys"] for c in fk["columns"]}
        uk_cols = {u["columns"][0] for u in t["unique"] if len(u["columns"]) == 1}
        uk_cols |= {ix["columns"][0] for ix in t["indexes"] if ix["unique"] and len(ix["columns"]) == 1}
        lines.append(f"    {mm_name(name)} {{")
        for col in t["columns"]:
            keys = []
            if col["name"] in t["primary_key"]:
                keys.append("PK")
            if col["name"] in fk_cols:
                keys.append("FK")
            if col["name"] in uk_cols and col["name"] not in t["primary_key"]:
                keys.append("UK")
            suffix = (" " + ", ".join(keys)) if keys else ""
            lines.append(f"        {mm_type(col['type'])} {mm_name(col['name'])}{suffix}")
        lines.append("    }")
    rels = []
    for name in sorted(tables):
        t = tables[name]
        nullable = {c["name"]: c["nullable"] for c in t["columns"]}
        for fk in t["foreign_keys"]:
            if fk["ref_table"] not in tables:
                continue
            one = (t["primary_key"] == fk["columns"] or any(u["columns"] == fk["columns"] for u in t["unique"]))
            optional = any(nullable.get(c, True) for c in fk["columns"])
            parent = "|o" if optional else "||"
            child = "o|" if one else "o{"
            label = ", ".join(fk["columns"])
            rels.append(f'    {mm_name(fk["ref_table"])} {parent}--{child} {mm_name(name)} : "{label}"')
    lines += sorted(set(rels))
    return "\n".join(lines) + "\n"


def code_cell(text: str) -> str:
    return "`" + text.replace("|", "\\|") + "`" if text else ""


def to_markdown(snapshot: dict) -> str:
    tables, st = snapshot["tables"], snapshot["statements"]
    out = ["# Schema snapshot", "",
           f"- Dialect: {snapshot['dialect']}",
           f"- Migration files replayed: {len(snapshot['files'])}"
           + (f" (last: `{snapshot['files'][-1]}`)" if snapshot["files"] else ""),
           f"- Tables: {len(tables)}" + (f", enum types: {len(snapshot['enums'])}" if snapshot["enums"] else ""),
           f"- Statements: {st['total']} ({st['applied']} applied, {st['ignored']} ignored as data or session "
           f"statements, {st['not_understood']} not understood)", ""]
    if tables:
        out += ["## Tables", "", "| Table | Columns | Primary key | Foreign keys | Indexes |", "|---|---:|---|---:|---:|"]
        for name in sorted(tables):
            t = tables[name]
            out.append(f"| `{name}` | {len(t['columns'])} | {', '.join(t['primary_key']) or '-'} | "
                       f"{len(t['foreign_keys'])} | {len(t['indexes']) + len(t['unique'])} |")
        out.append("")
    for name in sorted(tables):
        t = tables[name]
        out += [f"### `{name}`", "", "| Column | Type | Null | Default | Notes |", "|---|---|---|---|---|"]
        fk_cols = {c: fk for fk in t["foreign_keys"] for c in fk["columns"]}
        for col in t["columns"]:
            notes = []
            if col["name"] in t["primary_key"]:
                notes.append("primary key")
            if col["name"] in fk_cols:
                fk = fk_cols[col["name"]]
                notes.append(f"references `{fk['ref_table']}`" + (f" ({', '.join(fk['ref_columns'])})" if fk["ref_columns"] else ""))
            if col.get("generated"):
                notes.append(col["generated"])
            out.append(f"| `{col['name']}` | {code_cell(col['type'])} | {'yes' if col['nullable'] else 'no'} | "
                       f"{code_cell(col['default'] or '')} | {', '.join(notes)} |")
        out.append("")
        extra = []
        for u in t["unique"]:
            extra.append(f"- unique `{u['name']}` ({', '.join(u['columns'])})")
        for ix in t["indexes"]:
            kind = "unique index" if ix["unique"] else "index"
            where = f" where {ix['where']}" if ix.get("where") else ""
            extra.append(f"- {kind} `{ix['name']}` ({', '.join(ix['columns'])}){where}")
        for fk in t["foreign_keys"]:
            flags = " not validated" if fk.get("not_valid") else ""
            extra.append(f"- foreign key `{fk['name']}` ({', '.join(fk['columns'])}) -> "
                         f"`{fk['ref_table']}`{flags}" + (f", on delete {fk['on_delete'].lower()}" if fk.get("on_delete") else ""))
        for ck in t["checks"]:
            flags = " (not validated)" if ck.get("not_valid") else ""
            extra.append(f"- check `{ck['name']}`: `{ck['expr']}`{flags}")
        if extra:
            out += extra + [""]
    if snapshot["enums"]:
        out += ["## Enum types", ""]
        out += [f"- `{k}`: {', '.join(v)}" for k, v in snapshot["enums"].items()]
        out.append("")
    out += ["## Not understood", ""]
    if snapshot["not_understood"]:
        out += ["These statements could change the schema but were not applied. Check them by hand.", ""]
        for item in snapshot["not_understood"]:
            out.append(f"- `{item['file']}:{item['line']}`: {item['reason']}")
            out.append(f"  `{item['statement']}`")
    else:
        out.append("Nothing: every statement was applied or deliberately ignored.")
    out.append("")
    if snapshot["ignored"]:
        out += ["## Ignored on purpose", "",
                "Data and session statements that do not change structure: " +
                ", ".join(f"{k} ({v})" for k, v in snapshot["ignored"].items()) + ".", ""]
    return "\n".join(out).rstrip("\n") + "\n"


def write_text(path: str, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(text.encode("utf-8"))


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
    p = argparse.ArgumentParser(prog="ddl_schema.py", description=__doc__.split("\n\n")[0])
    p.add_argument("paths", nargs="+", help="migration files or folders, replayed in natural filename order")
    p.add_argument("--dialect", choices=["postgres", "mysql"], default="postgres")
    p.add_argument("--until", metavar="NAME", help="stop after the first file whose path contains NAME")
    p.add_argument("--include-down", action="store_true", help="also replay down/undo files and down sections")
    p.add_argument("--format", choices=["md", "json", "mermaid"], default="md", help="what to print (default md)")
    p.add_argument("--json", action="store_true", help="same as --format json")
    p.add_argument("-o", "--output", help="write the --format output here instead of stdout")
    p.add_argument("--json-out", help="also write the JSON snapshot here")
    p.add_argument("--mermaid-out", help="also write a Mermaid erDiagram here")
    p.add_argument("--md-out", help="also write the markdown summary here")
    p.add_argument("--relative-to", help="show file paths relative to this folder (default: current folder)")
    p.add_argument("--strict", action="store_true", help="exit 1 when any statement was not understood")
    args = p.parse_args(argv)
    try:
        snap = build_snapshot(args.paths, args.dialect, args.until, args.include_down, args.relative_to)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json_out:
        write_text(args.json_out, json.dumps(snap, indent=2, sort_keys=True) + "\n")
    if args.mermaid_out:
        write_text(args.mermaid_out, to_mermaid(snap))
    if args.md_out:
        write_text(args.md_out, to_markdown(snap))
    fmt = "json" if args.json else args.format
    text = (json.dumps(snap, indent=2, sort_keys=True) + "\n" if fmt == "json"
            else to_mermaid(snap) if fmt == "mermaid" else to_markdown(snap))
    if args.output:
        write_text(args.output, text)
    else:
        sys.stdout.write(text)
    return 1 if args.strict and snap["not_understood"] else 0


if __name__ == "__main__":
    sys.exit(main())
