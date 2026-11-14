---
name: migguard-lint
description: >-
  Reviews a database migration for changes that lock tables, rewrite them, lose data or break the
  running app, explains each finding in plain language and rewrites the migration into its safe
  form. Runs sql_lint.py (PostgreSQL and MySQL, 24 rules, severity raised for big tables).
  Use when the user says "review this migration", "is this migration safe", "lint my SQL
  migrations", "will this lock the table", "check my migration before I deploy", or "why is my
  ALTER TABLE slow".
argument-hint: "[migration file or folder]"
---

# migguard-lint: review the migration before it reviews you

A migration that is fine on a laptop database can take production down: a plain `CREATE INDEX`
blocks writes for ten minutes, `ADD COLUMN ... NOT NULL` fails the deploy, a rename breaks the
version of the app that is still running. This skill runs `sql_lint.py`, then does the part a
script cannot: explain each finding to this user and write the safe version.

## Inputs

- A migration file, several files, or a folder (Flyway, Prisma, Rails `structure.sql`, plain
  `.sql`). The database engine: PostgreSQL (default) or MySQL. Ask if it is not obvious.
- Row counts for the tables the migration touches. These decide severity, so ask for them; the
  user can get them with `SELECT reltuples::bigint FROM pg_class WHERE relname = 'orders'`
  (PostgreSQL) or `SELECT table_rows FROM information_schema.tables` (MySQL). An estimate is fine.
- Whether the migration runner wraps each file in a transaction (Flyway, Rails, Alembic and
  Django do by default). Commands below say `python3`; on Windows use `python` (or `py -3`).

## Outputs

- A report with every finding: rule id, severity, file and line, why it matters, safe alternative.
- A corrected migration (new file or edited copy) that keeps the same intent, plus a short list of
  deploy steps for anything that needs more than one release.
- A list of what the linter could not analyze (Python migrations, `DO` blocks).

## Steps

1. **Confirm authorization.** The migration should belong to the user's own project or one they
   have permission to change. This skill reads files; it never connects to a database.

2. **Collect facts.** List the migration files, the engine, and the row count of each table the
   SQL touches. If the user does not know, run once without sizes and ask for the tables the report
   lists under "Tables locked or rewritten with no size hint".

3. **Run the linter.**
   ```
   python3 "${CLAUDE_SKILL_DIR}/sql_lint.py" db/migrations --table-size orders=5M --table-size users=2M
   ```
   Add `--dialect mysql` for MySQL, `--assume-transaction` when the runner wraps files in a
   transaction, `--json` for machine-readable output, `--fail-on high` in CI.

4. **Python migrations are not parsed.** Django and Alembic files show under "Not analyzed". Get
   their SQL first (`python manage.py sqlmigrate <app> <name>`, `alembic upgrade <from>:<to> --sql`),
   save it to a `.sql` file and lint that. Say plainly that the Python file itself was not checked.

5. **Explain findings, worst first.** For each one say, in two sentences: what the statement does to
   the database, and who gets hurt (writers blocked, old app version failing, data gone). Use the
   linter's "Why it matters" as the base, not as a paste. Quote the table size when it raised the
   severity.

6. **Write the safe form.** Start from the linter's "Safe alternative" snippet, adapt names and types,
   and keep each step as its own statement so it can be retried. A change that cannot be made safe in
   one deploy (rename, type change, drop column, new unique constraint on a live table) goes to
   `migguard-plan`; do not squeeze it into one file.

7. **Re-run the linter on the corrected file** and show that the findings are gone or that the
   remaining ones are accepted. Suppress a deliberate exception with
   `-- migguard-ignore: MG003 reason` above the statement, never by deleting the rule.

8. **Hand off.** Destructive findings (MG004, MG005, MG011, MG012) need `migguard-rollback` for the
   backup and recovery plan. To see what code the change breaks, use `migguard-diff`.

## Decision rules

- Severity is a prior, not a verdict. A `high` on a 500-row table is probably fine; say so, and say
  that you rely on the number the user gave.
- Tables created earlier in the same file are exempt from lock rules. Tables created in an earlier
  file are not: they may be big by now.
- `CREATE INDEX CONCURRENTLY` cannot run inside a transaction. If the runner wraps files, the fix is
  a separate migration with the transaction switched off, not removing `CONCURRENTLY`.
- MySQL: prefer `ALGORITHM=INSTANT`, then `INPLACE, LOCK=NONE`. If the server refuses, the change
  needs an online schema change tool (gh-ost, pt-online-schema-change), which this pack does not run.
- When two findings conflict (a safe index build wants no transaction, the runner wants one), say
  which constraint wins and what it costs.

## What NOT to do

- Do not run a migration, connect to a database or suggest "just run it on prod and see".
- Do not mark a migration safe because the linter is quiet: it checks statements one file at a
  time, does not know your data, and does not parse Python migrations or `DO` blocks.
- Do not guess table sizes. Ask, or state the assumption and how the verdict changes without it.
- Do not remove a rule or add `--ignore` to get a clean report; fix the statement or add a
  commented `migguard-ignore` with a reason.
- Do not weaken a safe rewrite into the original to "keep the diff small".
- Do not paste real connection strings, passwords or row data into the report.
