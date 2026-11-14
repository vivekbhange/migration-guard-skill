#!/usr/bin/env python3
"""Diff two schemas and say which changes break application code that is already running.

  schema_diff.py old.json new.json                       two snapshots from ddl_schema.py
  schema_diff.py db/migrations db/migrations --old-until 0005
                                                         what the migrations after 0005 change
  schema_diff.py old.json new.json --grep-usage src/     also list file:line hits in app code

Each change is classed as:
  additive-safe    running code keeps working (new table, new nullable column, new index ...)
  expand-contract  needs a multi-step rollout (type widening, changed default, dropped unique ...)
  breaking         running code can fail (dropped or renamed column, new NOT NULL, new unique ...)

A folder or .sql file is replayed with ddl_schema.py from the sibling migguard-schema skill.
Standard library only.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

CLASSES = ["additive-safe", "expand-contract", "breaking"]
RANK = {name: i for i, name in enumerate(CLASSES)}
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build",
             "target", ".tox", ".mypy_cache", ".idea"}
DEFAULT_EXTS = {".py", ".rb", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".go", ".php", ".cs",
                ".rs", ".scala", ".ex", ".exs", ".erb", ".sql", ".prisma", ".graphql", ".yml", ".yaml",
                ".swift", ".dart", ".vue", ".svelte"}
MAX_FILE_BYTES = 1_000_000

ADVICE = {
    "table_added": "Nothing to do.",
    "table_removed": "Stop all reads and writes first, deploy, back up, then drop in a later release (migguard-plan, migguard-rollback).",
    "table_renamed": "Expand/contract: new table or view, dual-write, switch reads, drop the old name later (migguard-plan).",
    "column_added": "Safe for old code. Check the lock cost with migguard-lint.",
    "column_added_required": "Add it nullable (or with a default), backfill in batches, enforce NOT NULL last (migguard-plan).",
    "column_removed": "Stop reading and writing it, deploy, back up, drop in a later release (migguard-plan).",
    "column_renamed": "Expand/contract: add the new column, dual-write, backfill, switch reads, drop the old one (migguard-plan).",
    "type_widened": "Old code still works; the ALTER may rewrite the table, so check it with migguard-lint.",
    "type_widened_free": "Old code still works and the ALTER skips the table rewrite on PostgreSQL.",
    "type_changed": "Add a new column of the new type, dual-write, backfill, switch reads, drop the old one (migguard-plan).",
    "not_null_added": "Backfill, add CHECK (col IS NOT NULL) NOT VALID, validate, then SET NOT NULL (migguard-plan).",
    "not_null_dropped": "Old code is unaffected; new readers must expect NULL.",
    "default_added": "Old code is unaffected.",
    "default_changed": "Inserts that omit the column now get a different value; confirm that is intended.",
    "default_removed": "Inserts that omit the column now get NULL (or fail on NOT NULL); update the app first.",
    "pk_changed": "Old code may rely on the old key; plan it as expand/contract with a unique index first (migguard-plan).",
    "unique_added": "Existing duplicates fail the migration and old code that inserts duplicates starts failing; dedupe first, build the index concurrently (migguard-plan).",
    "unique_removed": "Code that upserts with ON CONFLICT on these columns breaks; keep the index until it is gone.",
    "index_added": "Safe for old code. Build it concurrently (migguard-lint).",
    "index_removed": "Queries that relied on it may slow down; check plans before dropping.",
    "fk_added": "Rows that violate it fail the migration and old code that writes orphans starts failing; add NOT VALID, clean up, validate (migguard-plan).",
    "fk_removed": "Old code is unaffected; nothing enforces the relationship any more.",
    "check_added": "Old code that writes violating rows starts failing; add NOT VALID, clean up, validate.",
    "check_removed": "Old code is unaffected.",
    "enum_added": "Nothing to do.",
    "enum_removed": "Code that reads or writes this type breaks.",
    "enum_value_added": "Old code is unaffected; new code can send the new value after the migration commits.",
    "enum_value_removed": "Rows and code that use the value break; migrate the data first.",
}


# --------------------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------------------

def load_ddl_schema():
    path = Path(__file__).resolve().parent.parent / "migguard-schema" / "ddl_schema.py"
    if not path.exists():
        raise ValueError("ddl_schema.py (skills/migguard-schema) is needed to read migration folders; "
                         "install the whole pack or pass snapshot JSON files instead")
    spec = importlib.util.spec_from_file_location("ddl_schema_for_diff", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["ddl_schema_for_diff"] = module
    spec.loader.exec_module(module)
    return module


def label_path(path: str, base: Optional[str]) -> str:
    try:
        return Path(path).resolve().relative_to(Path(base or os.getcwd()).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def load_state(arg: str, dialect: str, until: Optional[str], include_down: bool,
               relative_to: Optional[str]) -> dict:
    p = Path(arg)
    if p.is_file() and p.suffix.lower() == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "tables" not in data:
            raise ValueError(f"{arg} is not a ddl_schema.py snapshot (no 'tables' key)")
        return data
    if not p.exists():
        raise FileNotFoundError(f"not found: {arg}")
    return load_ddl_schema().build_snapshot([arg], dialect, until, include_down, relative_to)


# --------------------------------------------------------------------------------------
# Type comparison
# --------------------------------------------------------------------------------------

INT_ORDER = ["tinyint", "smallint", "mediumint", "integer", "bigint"]
TYPE_RE = re.compile(r"^([a-z ]+?)(?:\(([\d, ]+)\))?(\[\])?$")


def split_type(t: str) -> Tuple[str, List[int], str]:
    m = TYPE_RE.match((t or "").strip().lower())
    if not m:
        return (t or "").lower(), [], ""
    params = [int(x) for x in re.findall(r"\d+", m.group(2) or "")]
    return m.group(1).strip(), params, m.group(3) or ""


def classify_type_change(old: str, new: str) -> str:
    """Return 'same', 'widened_free', 'widened' or 'changed'."""
    if old == new:
        return "same"
    ob, op, oa = split_type(old)
    nb, np, na = split_type(new)
    if oa != na:
        return "changed"
    if ob == nb:
        if ob in ("varchar", "char", "bit", "varbinary", "binary"):
            if not np:
                return "widened_free" if ob == "varchar" else "widened"
            if op and np and np[0] >= op[0]:
                return "widened_free" if ob == "varchar" else "widened"
            return "changed"
        if ob == "numeric":
            if len(op) == 2 and len(np) == 2 and np[1] >= op[1] and np[0] - np[1] >= op[0] - op[1]:
                return "widened"
            if not np and op:
                return "widened"
            return "changed"
        if ob in ("timestamp", "timestamptz", "time", "timetz"):
            return "widened" if np and op and np[0] >= op[0] else "changed"
        return "changed"
    if ob in INT_ORDER and nb in INT_ORDER:
        return "widened" if INT_ORDER.index(nb) > INT_ORDER.index(ob) else "changed"
    if ob in ("varchar", "char") and nb == "text":
        return "widened_free" if ob == "varchar" else "widened"
    if ob == "real" and nb == "double precision":
        return "widened"
    return "changed"


def compatible(old: str, new: str) -> bool:
    return classify_type_change(old, new) in ("same", "widened", "widened_free")


# --------------------------------------------------------------------------------------
# Diff
# --------------------------------------------------------------------------------------

def change(cls: str, kind: str, table: str, obj: str, detail: str, column: str = "",
           advice_key: Optional[str] = None) -> dict:
    return {"class": cls, "kind": kind, "table": table, "column": column, "object": obj,
            "detail": detail, "advice": ADVICE[advice_key or kind]}


def unique_sets(t: dict) -> Dict[tuple, str]:
    out: Dict[tuple, str] = {}
    for u in t.get("unique", []):
        out[(tuple(u["columns"]), "")] = u["name"]
    for ix in t.get("indexes", []):
        if ix.get("unique"):
            out[(tuple(ix["columns"]), ix.get("where") or "")] = ix["name"]
    return out


def plain_indexes(t: dict) -> Dict[tuple, str]:
    return {(tuple(ix["columns"]), ix.get("method") or "", ix.get("where") or ""): ix["name"]
            for ix in t.get("indexes", []) if not ix.get("unique")}


def fk_sig(fk: dict) -> tuple:
    return (tuple(fk["columns"]), fk["ref_table"], tuple(fk.get("ref_columns") or []))


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def diff_snapshots(old: dict, new: dict) -> List[dict]:
    changes: List[dict] = []
    ot, nt = old.get("tables", {}), new.get("tables", {})
    removed = sorted(set(ot) - set(nt))
    added = sorted(set(nt) - set(ot))

    # possible table renames: identical column names and types
    renamed: Dict[str, str] = {}
    for r in removed:
        sig = [(c["name"], c["type"]) for c in ot[r]["columns"]]
        matches = [a for a in added if [(c["name"], c["type"]) for c in nt[a]["columns"]] == sig and sig]
        if len(matches) == 1 and a_unclaimed(matches[0], renamed):
            renamed[r] = matches[0]
    for r, a in sorted(renamed.items()):
        changes.append(change("breaking", "table_renamed", r, r,
                              f"table `{r}` is gone and `{a}` has the same columns (possible rename)"))
    for r in removed:
        if r not in renamed:
            changes.append(change("breaking", "table_removed", r, r, f"table `{r}` was removed"))
    for a in added:
        if a not in renamed.values():
            changes.append(change("additive-safe", "table_added", a, a,
                                  f"new table `{a}` with {len(nt[a]['columns'])} columns"))

    for name in sorted(set(ot) & set(nt)):
        diff_table(name, ot[name], nt[name], changes)

    oe, ne = old.get("enums", {}), new.get("enums", {})
    for name in sorted(set(ne) - set(oe)):
        changes.append(change("additive-safe", "enum_added", "", name, f"new enum type `{name}`"))
    for name in sorted(set(oe) - set(ne)):
        changes.append(change("breaking", "enum_removed", "", name, f"enum type `{name}` was removed"))
    for name in sorted(set(oe) & set(ne)):
        for v in ne[name]:
            if v not in oe[name]:
                changes.append(change("additive-safe", "enum_value_added", "", f"{name}.{v}",
                                      f"enum `{name}` gained value '{v}'"))
        for v in oe[name]:
            if v not in ne[name]:
                changes.append(change("breaking", "enum_value_removed", "", f"{name}.{v}",
                                      f"enum `{name}` lost value '{v}' (or it was renamed)"))
    changes.sort(key=lambda c: (-RANK[c["class"]], c["table"], c["object"], c["kind"]))
    return changes


def a_unclaimed(candidate: str, renamed: Dict[str, str]) -> bool:
    return candidate not in renamed.values()


def diff_table(name: str, o: dict, n: dict, changes: List[dict]) -> None:
    ocols = {c["name"]: c for c in o["columns"]}
    ncols = {c["name"]: c for c in n["columns"]}
    gone = [c for c in o["columns"] if c["name"] not in ncols]
    new = [c for c in n["columns"] if c["name"] not in ocols]
    paired: Dict[str, str] = {}
    for g in gone:
        cands = [c for c in new if compatible(g["type"], c["type"])]
        back = [x for x in gone if compatible(x["type"], cands[0]["type"])] if len(cands) == 1 else []
        if len(cands) == 1 and len(back) == 1 and cands[0]["name"] not in paired.values():
            paired[g["name"]] = cands[0]["name"]
    for old_name, new_name in sorted(paired.items()):
        ot_, nt_ = ocols[old_name]["type"], ncols[new_name]["type"]
        extra = "" if ot_ == nt_ else f", type {ot_} -> {nt_}"
        changes.append(change("breaking", "column_renamed", name, f"{name}.{old_name}",
                              f"column `{old_name}` is gone and `{new_name}` was added with a compatible type "
                              f"(possible rename{extra})", old_name))
    for g in gone:
        if g["name"] not in paired:
            changes.append(change("breaking", "column_removed", name, f"{name}.{g['name']}",
                                  f"column `{g['name']}` ({g['type']}) was removed", g["name"]))
    for c in new:
        if c["name"] in paired.values():
            continue
        required = (not c["nullable"]) and c.get("default") is None and not c.get("generated")
        if required:
            changes.append(change("breaking", "column_added", name, f"{name}.{c['name']}",
                                  f"new column `{c['name']}` ({c['type']}) is NOT NULL with no default; "
                                  "every code path that inserts into the table must now set it",
                                  "", "column_added_required"))
        else:
            how = "nullable" if c["nullable"] else "NOT NULL with a default"
            changes.append(change("additive-safe", "column_added", name, f"{name}.{c['name']}",
                                  f"new column `{c['name']}` ({c['type']}, {how})", c["name"]))
    for cname in [c["name"] for c in o["columns"] if c["name"] in ncols]:
        oc, nc = ocols[cname], ncols[cname]
        obj = f"{name}.{cname}"
        kind = classify_type_change(oc["type"], nc["type"])
        if kind == "widened_free":
            changes.append(change("additive-safe", "type_widened", name, obj,
                                  f"type {oc['type']} -> {nc['type']}", cname, "type_widened_free"))
        elif kind == "widened":
            changes.append(change("expand-contract", "type_widened", name, obj,
                                  f"type {oc['type']} -> {nc['type']} (widening)", cname))
        elif kind == "changed":
            changes.append(change("breaking", "type_changed", name, obj,
                                  f"type {oc['type']} -> {nc['type']} (narrowing or incompatible)", cname))
        if oc["nullable"] and not nc["nullable"]:
            changes.append(change("breaking", "not_null_added", name, obj,
                                  f"`{cname}` is now NOT NULL", cname))
        elif not oc["nullable"] and nc["nullable"]:
            changes.append(change("additive-safe", "not_null_dropped", name, obj,
                                  f"`{cname}` is now nullable", cname))
        od, nd = oc.get("default"), nc.get("default")
        if od is None and nd is not None:
            changes.append(change("additive-safe", "default_added", name, obj,
                                  f"default added: {nd}", cname))
        elif od is not None and nd is None:
            cls = "breaking" if not nc["nullable"] else "expand-contract"
            changes.append(change(cls, "default_removed", name, obj, f"default removed (was {od})", cname))
        elif od != nd:
            changes.append(change("expand-contract", "default_changed", name, obj,
                                  f"default {od} -> {nd}", cname))
    if o["primary_key"] != n["primary_key"]:
        changes.append(change("breaking", "pk_changed", name, f"{name} primary key",
                              f"primary key ({', '.join(o['primary_key']) or 'none'}) -> "
                              f"({', '.join(n['primary_key']) or 'none'})",
                              ",".join(sorted(set(o["primary_key"]) | set(n["primary_key"])))))
    ou, nu = unique_sets(o), unique_sets(n)
    for sig in sorted(set(nu) - set(ou)):
        changes.append(change("breaking", "unique_added", name, f"{name}({', '.join(sig[0])})",
                              f"new unique constraint or index `{nu[sig]}` on ({', '.join(sig[0])})",
                              ",".join(sig[0])))
    for sig in sorted(set(ou) - set(nu)):
        changes.append(change("expand-contract", "unique_removed", name, f"{name}({', '.join(sig[0])})",
                              f"unique constraint or index `{ou[sig]}` on ({', '.join(sig[0])}) was removed",
                              ",".join(sig[0])))
    oi, ni = plain_indexes(o), plain_indexes(n)
    for sig in sorted(set(ni) - set(oi)):
        changes.append(change("additive-safe", "index_added", name, f"{name}({', '.join(sig[0])})",
                              f"new index `{ni[sig]}` on ({', '.join(sig[0])})"))
    for sig in sorted(set(oi) - set(ni)):
        changes.append(change("additive-safe", "index_removed", name, f"{name}({', '.join(sig[0])})",
                              f"index `{oi[sig]}` on ({', '.join(sig[0])}) was removed"))
    ofk = {fk_sig(f): f for f in o["foreign_keys"]}
    nfk = {fk_sig(f): f for f in n["foreign_keys"]}
    for sig in sorted(set(nfk) - set(ofk)):
        changes.append(change("breaking", "fk_added", name, f"{name}({', '.join(sig[0])})",
                              f"new foreign key `{nfk[sig]['name']}` from ({', '.join(sig[0])}) to `{sig[1]}`",
                              ",".join(sig[0])))
    for sig in sorted(set(ofk) - set(nfk)):
        changes.append(change("additive-safe", "fk_removed", name, f"{name}({', '.join(sig[0])})",
                              f"foreign key `{ofk[sig]['name']}` to `{sig[1]}` was removed"))
    och = {squash(c["expr"]): c for c in o["checks"]}
    nch = {squash(c["expr"]): c for c in n["checks"]}
    for expr in sorted(set(nch) - set(och)):
        changes.append(change("breaking", "check_added", name, f"{name} check",
                              f"new check constraint `{nch[expr]['name']}`: {expr}"))
    for expr in sorted(set(och) - set(nch)):
        changes.append(change("additive-safe", "check_removed", name, f"{name} check",
                              f"check constraint `{och[expr]['name']}` was removed: {expr}"))


def verdict_of(changes: List[dict]) -> str:
    if not changes:
        return "no changes"
    worst = max(RANK[c["class"]] for c in changes)
    return {2: "breaking", 1: "needs expand/contract", 0: "additive-safe"}[worst]


# --------------------------------------------------------------------------------------
# Usage grep
# --------------------------------------------------------------------------------------

def singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "ches", "shes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 3:
        return word[:-1]
    return word


def camel(snake: str, upper: bool) -> str:
    parts = [p for p in snake.split("_") if p]
    out = "".join(p[:1].upper() + p[1:] for p in parts)
    return out if upper else out[:1].lower() + out[1:]


def table_patterns(table: str) -> List[Tuple[str, "re.Pattern"]]:
    base = table.split(".")[-1]
    bound = r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])"
    pats = [("table", re.compile(bound % re.escape(base), re.I))]
    model = camel(singular(base), True)
    if model and model.lower() != base.lower():
        pats.append(("model guess", re.compile(r"(?<![A-Za-z0-9_])%ss?(?![A-Za-z0-9_])" % re.escape(model))))
    return pats


def column_patterns(column: str) -> List[Tuple[str, "re.Pattern"]]:
    bound = r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])"
    pats = [("column", re.compile(bound % re.escape(column), re.I))]
    for variant in {camel(column, False), camel(column, True)}:
        if variant.lower() != column.lower():
            pats.append(("column", re.compile(bound % re.escape(variant))))
    return pats


def iter_source_files(root: Path, exts: Set[str], exclude_dirs: Set[str]):
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and d not in exclude_dirs)
        for fname in sorted(files):
            path = Path(dirpath) / fname
            if path.suffix.lower() not in exts:
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:4096]:
                continue
            yield path, data.decode("utf-8", "replace")


def grep_usage(src: str, changes: List[dict], include_safe: bool = False, exts: Optional[Set[str]] = None,
               exclude_dirs: Optional[Set[str]] = None, max_hits: int = 50, any_file: bool = False,
               relative_to: Optional[str] = None) -> List[dict]:
    root = Path(src)
    if not root.is_dir():
        raise FileNotFoundError(f"--grep-usage folder not found: {src}")
    targets: Dict[Tuple[str, str], List[dict]] = {}
    for c in changes:
        if not c["table"] or (c["class"] == "additive-safe" and not include_safe):
            continue
        for col in (c["column"].split(",") if c["column"] else [""]):
            targets.setdefault((c["table"], col), []).append(c)
    files = list(iter_source_files(root, exts or DEFAULT_EXTS, exclude_dirs or set()))
    base = Path(relative_to or os.getcwd()).resolve()
    results = []
    table_files: Dict[str, Set[str]] = {}
    for table in {t for t, _ in targets}:
        pats = table_patterns(table)
        table_files[table] = {str(p) for p, text in files if any(rx.search(text) for _, rx in pats)}
    for (table, column), cs in sorted(targets.items()):
        pats = table_patterns(table) if not column else column_patterns(column)
        hits = []
        truncated = False
        for path, text in files:
            if column and not any_file and str(path) not in table_files[table]:
                continue
            for lineno, line in enumerate(text.split("\n"), 1):
                for kind, rx in pats:
                    if rx.search(line):
                        try:
                            shown = path.resolve().relative_to(base).as_posix()
                        except ValueError:
                            shown = path.as_posix()
                        if len(hits) >= max_hits:
                            truncated = True
                        else:
                            hits.append({"file": shown, "line": lineno, "match": kind,
                                         "text": squash(line)[:160]})
                        break
        results.append({"target": f"{table}.{column}" if column else table, "table": table,
                        "column": column, "changes": sorted({c["kind"] for c in cs}),
                        "hits": hits, "truncated": truncated})
    return results


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------

def render_markdown(result: dict) -> str:
    s = result["summary"]
    parts = [f"{s[c]} {c}" for c in reversed(CLASSES) if s[c]]
    out = ["# Schema diff", "", f"- Old: `{result['old']}`", f"- New: `{result['new']}`",
           f"- Verdict: **{result['verdict']}**" + (f" ({', '.join(parts)})" if parts else ""), ""]
    if result["changes"]:
        out += ["## Changes", "", "| # | Class | Object | Change | What to do |", "|--:|---|---|---|---|"]
        for i, c in enumerate(result["changes"], 1):
            out.append(f"| {i} | {c['class']} | `{c['object']}` | {c['detail']} | {c['advice']} |")
        out.append("")
    else:
        out += ["No schema changes.", ""]
    if "usage" in result:
        out += ["## Code that references the affected objects", ""]
        if not result["usage"]:
            out += ["No affected objects to search for.", ""]
        for u in result["usage"]:
            out.append(f"### `{u['target']}` ({len(u['hits'])}{'+' if u['truncated'] else ''} hits)")
            out.append("")
            if not u["hits"]:
                out += ["No references found. Check ORM models, raw SQL in other repos and reporting tools "
                        "before trusting that.", ""]
                continue
            for h in u["hits"]:
                out.append(f"- `{h['file']}:{h['line']}` ({h['match']}): `{h['text']}`")
            out.append("")
        out += ["Matches are textual (word boundaries; snake_case and camelCase). A hit is a place to look, "
                "not proof that the code breaks; a miss is not proof it is safe.", ""]
    return "\n".join(out).rstrip("\n") + "\n"


def exit_code(result: dict, fail_on: str) -> int:
    if fail_on == "never":
        return 0
    return 1 if any(RANK[c["class"]] >= RANK[fail_on] for c in result["changes"]) else 0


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
    p = argparse.ArgumentParser(prog="schema_diff.py", description=__doc__.split("\n\n")[0])
    p.add_argument("old", help="snapshot .json, or a migration folder or .sql file")
    p.add_argument("new", help="snapshot .json, or a migration folder or .sql file")
    p.add_argument("--dialect", choices=["postgres", "mysql"], default="postgres")
    p.add_argument("--old-until", metavar="NAME", help="replay OLD only up to the first file containing NAME")
    p.add_argument("--new-until", metavar="NAME", help="replay NEW only up to the first file containing NAME")
    p.add_argument("--include-down", action="store_true")
    p.add_argument("--grep-usage", metavar="DIR", help="search this source folder for the affected tables and columns")
    p.add_argument("--usage-all", action="store_true", help="also search for additive-safe changes")
    p.add_argument("--usage-any-file", action="store_true",
                   help="match column names in every file, not only files that mention the table")
    p.add_argument("--ext", action="append", default=[], metavar=".ext", help="file extension to search (repeatable)")
    p.add_argument("--exclude-dir", action="append", default=[], metavar="NAME", help="folder name to skip (repeatable)")
    p.add_argument("--max-hits", type=int, default=50, help="hits to list per object (default 50)")
    p.add_argument("--fail-on", choices=["breaking", "expand-contract", "never"], default="never",
                   help="exit 1 when a change of this class (or worse) exists")
    p.add_argument("--format", choices=["md", "json"], default="md")
    p.add_argument("--json", action="store_true", help="same as --format json")
    p.add_argument("-o", "--output", help="write the report here instead of stdout")
    p.add_argument("--relative-to", help="show paths relative to this folder (default: current folder)")
    args = p.parse_args(argv)
    try:
        old = load_state(args.old, args.dialect, args.old_until, args.include_down, args.relative_to)
        new = load_state(args.new, args.dialect, args.new_until, args.include_down, args.relative_to)
        changes = diff_snapshots(old, new)
        counts = {c: sum(1 for x in changes if x["class"] == c) for c in CLASSES}
        old_label = label_path(args.old, args.relative_to) + (f" (until {args.old_until})" if args.old_until else "")
        new_label = label_path(args.new, args.relative_to) + (f" (until {args.new_until})" if args.new_until else "")
        result = {"tool": "migguard schema_diff", "old": old_label, "new": new_label,
                  "verdict": verdict_of(changes), "summary": counts, "changes": changes}
        if args.grep_usage:
            exts = {e if e.startswith(".") else "." + e for e in args.ext} or None
            result["usage"] = grep_usage(args.grep_usage, changes, args.usage_all, exts,
                                         set(args.exclude_dir), args.max_hits, args.usage_any_file,
                                         args.relative_to)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    fmt = "json" if args.json else args.format
    text = json.dumps(result, indent=2, sort_keys=True) + "\n" if fmt == "json" else render_markdown(result)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_bytes(text.encode("utf-8"))
    else:
        sys.stdout.write(text)
    return exit_code(result, args.fail_on)


if __name__ == "__main__":
    sys.exit(main())
