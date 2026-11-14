---
name: migguard-diff
description: >-
  Shows what a migration pull request changes in the schema and which application code will break,
  by diffing two schema snapshots (or two migration states) with schema_diff.py. Classifies every
  change as additive-safe, needs expand/contract or breaking, and greps the source tree for the
  affected tables and columns. Use when the user says "what does this migration change", "will
  this migration break the app", "review the schema change in this PR", "which code uses this
  column", "is it safe to drop this column", or "diff the schema".
argument-hint: "[migration folder or two snapshots]"
---

# migguard-diff: what changes, and what code notices

A migration PR shows SQL. The reviewer needs to know three things: what the schema looks like
before and after, which changes the already-running app cannot survive, and where in the code the
affected columns are used. `schema_diff.py` answers all three from files, with no database.

## Inputs

- Either two snapshot files from `migguard-schema`, or one migration folder plus the name of the
  last already-deployed migration (`--old-until`). For a PR: old = the folder up to the last merged
  migration, new = the folder with the PR's files.
- The source folder to search for usage, usually `src/` or `app/`.
- Engine (PostgreSQL default, `--dialect mysql`).
- Commands below say `python3`; on Windows use `python` (or `py -3`).

## Outputs

- A report: verdict, a table of changes with class and what to do, and the file:line hits per
  affected table and column.
- A plain-language review comment for the PR: what is safe, what is not, what to do instead.
- Optionally the JSON report (`--json`) for CI, with `--fail-on breaking`.

## Steps

1. **Confirm authorization.** The repository belongs to the user or they have permission to review it.
   Nothing here needs a database or network access.

2. **Pick old and new.** For a PR on a migrations folder:
   ```
   python3 "${CLAUDE_SKILL_DIR}/schema_diff.py" db/migrations db/migrations \
     --old-until 0005 --grep-usage src/
   ```
   `--old-until 0005` replays up to the first file whose path contains `0005`; the second argument
   replays everything. Two snapshots work too: `schema_diff.py before.json after.json`.
   The folder form needs `ddl_schema.py` from `${CLAUDE_SKILL_DIR}/../migguard-schema/` (installed
   with this pack).

3. **Read the verdict, then the breaking rows.** `breaking` means running code can fail; `needs
   expand/contract` means it works but only a multi-step rollout is safe; `additive-safe` means old
   code keeps working. Explain each breaking row in one sentence of consequence, for example "the
   running app inserts into `orders` without `shipping_address`, so every insert fails after this
   migration".

4. **Check the usage hits.** For each affected object look at the file:line list. Hits are places
   to look, not proof of breakage. Open the important ones and say which are reads, which are
   writes, and which are just comments. A column with zero hits is not proof it is unused: ORMs
   generate SQL, other services share the database, reports and ETL jobs read it. Say which of
   those you could not search.

5. **Treat "possible rename" as a question.** The diff pairs one dropped and one added column of a
   compatible type. Ask the user whether it is a rename or an unrelated drop and add; the advice
   differs only slightly (both are breaking), but the data copy plan depends on it.

6. **Write the review.** Group by class. For every breaking change give the safe sequence in two
   lines and point to `migguard-plan`. For additive-safe changes, still run `migguard-lint`: a safe
   change can hold a dangerous lock (a plain `CREATE INDEX`).

7. **Gate CI if asked**: `--fail-on breaking` exits 1; `--fail-on expand-contract` is stricter.

## Decision rules

- New `NOT NULL` column with no default is breaking: old code inserts without it. With a default it
  is safe for the app (but may rewrite the table on old PostgreSQL; that is `migguard-lint`'s job).
- A new unique constraint or index is breaking because duplicates fail the migration and old code
  can keep creating them.
- Widening an integer is `expand-contract` (compatible, but rewrites the table); `varchar(n)` to
  larger or `text` is safe because PostgreSQL skips the rewrite.
- A dropped unique constraint is `expand-contract`: `ON CONFLICT (col)` upserts need it.
- Table renames are detected only when column names and types match exactly.

## What NOT to do

- Do not say "no code uses it" from an empty grep. Say what was searched and what was not.
- Do not call a migration safe because every change is `additive-safe`; locks and rewrites are a
  separate check.
- Do not diff a live database; use files the user gives you.
- Do not edit application code to silence hits. Report them and let the user decide.
- Do not search folders outside the one the user named, and skip `.env` files and secrets.
