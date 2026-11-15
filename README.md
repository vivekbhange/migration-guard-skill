# migration-guard-skill

**Review the migration before the migration reviews you.**

![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
![Claude Code plugin](https://img.shields.io/badge/Claude%20Code-plugin-6b4fbb.svg)

A migration that runs in two seconds on your laptop can hold a lock for ten minutes in production.
A plain `CREATE INDEX` blocks every write. `ADD COLUMN ... NOT NULL` fails the deploy. A column rename
is instant, and the version of the app that is still running starts throwing errors. A `DROP COLUMN`
cannot be taken back at all. None of this shows up in code review, because the SQL looks fine.

This Claude Code pack reads the migration the way the person on call at 2 a.m. would. It lints SQL
for locks, table rewrites and data loss, writes the zero-downtime version of risky changes, replays
your migrations into a schema snapshot and an ER diagram, diffs the schema against the code that
uses it, and writes rollback plans that say which steps cannot be undone.

Everything runs locally with the Python standard library. No script connects to a database, and the
output is deterministic: the same migrations produce the same report.

## What's inside

| Skill | What it does |
|---|---|
| [`migguard-lint`](skills/migguard-lint/SKILL.md) | `sql_lint.py`: 24 rules for PostgreSQL and MySQL (locks, rewrites, data loss, unsafe constraints). Severity rises with table size. Explains each finding and rewrites it safely. |
| [`migguard-plan`](skills/migguard-plan/SKILL.md) | Expand, migrate, contract plans for rename, NOT NULL, type change, table split, unique index and batched backfill, with a verification query per step and the point of no return. |
| [`migguard-schema`](skills/migguard-schema/SKILL.md) | `ddl_schema.py`: replays DDL in filename order into a JSON snapshot, a markdown summary and a Mermaid `erDiagram`. Lists what it did not understand. |
| [`migguard-diff`](skills/migguard-diff/SKILL.md) | `schema_diff.py`: classifies each change as additive-safe, needs expand/contract or breaking, and greps your source for the tables and columns affected. |
| [`migguard-rollback`](skills/migguard-rollback/SKILL.md) | Down migrations and recovery plans. Marks irreversible steps, requires a tested backup, never calls a destructive change reversible. |

| Agent | What it does |
|---|---|
| [`lock-risk-reviewer`](agents/lock-risk-reviewer.md) | Rates lock and rewrite risk per statement from the SQL, table sizes and engine, with evidence and stated assumptions. |
| [`rollback-planner`](agents/rollback-planner.md) | Drafts the rollback and recovery plan: reversible, reversible with a cost, irreversible, and what to do if the migration fails halfway. |

## Install

```
/plugin marketplace add vivekbhange-hub/migration-guard-skill
/plugin install migration-guard-skill@migration-guard-skill
```

Manual install: copy `skills/*` into `~/.claude/skills/` and `agents/*` into `~/.claude/agents/`.
Keep `migguard-schema` next to `migguard-diff`: the diff script reads migration folders with it.

Requirements: Python 3.9 or newer. Nothing else.

## Try it in 60 seconds

The repo ships a fictional shop, [`examples/migrations/`](examples/migrations): eight ordered
migrations for customers and orders. Three are deliberately dangerous (`0004`, `0006`, `0007`) and
one is a medium-risk `SET NOT NULL` (`0008`); `0003` and `0005` show the safe way to do similar
things. In Claude Code:

> Review the migrations in examples/migrations. The orders table has about 5 million rows.

Or run the steps yourself (on Windows use `python` instead of `python3`):

```
python3 skills/migguard-lint/sql_lint.py examples/migrations --table-size orders=5M --table-size customers=2M
python3 skills/migguard-schema/ddl_schema.py examples/migrations --md-out schema.md --mermaid-out erd.mmd
python3 skills/migguard-diff/schema_diff.py examples/migrations examples/migrations --old-until 0003 --grep-usage examples/app
```

Example output, copied from the committed files in [`examples/output/`](examples/output/). First the
lint report ([`lint-report.md`](examples/output/lint-report.md)); the table sizes you pass in raise
the severity of rules that scale with them:

```text from=lint-report.md
- Findings: 12 (5 critical, 4 high, 3 medium)
- Table sizes given: customers=2,000,000, orders=5,000,000
- Tables locked or rewritten with no size hint: `order_items` (pass `--table-size name=rows` so severity can reflect them)
| Severity | Rule | File | Line | Table | Problem |
|---|---|---|---:|---|---|
| high | MG001 | examples/migrations/0004_add_shipping_columns.sql | 2 | `orders` | ADD COLUMN NOT NULL without a default |
| critical | MG002 | examples/migrations/0004_add_shipping_columns.sql | 3 | `orders` | Column default or generated column forces a table rewrite |
| critical | MG003 | examples/migrations/0004_add_shipping_columns.sql | 5 | `orders` | CREATE INDEX without CONCURRENTLY |
...
| high | MG004 | examples/migrations/0007_split_customer_name.sql | 5 | `customers` | DROP COLUMN |
| critical | MG018 | examples/migrations/0007_split_customer_name.sql | 7 | `orders` | UNIQUE or PRIMARY KEY constraint built under an exclusive lock |
```

Every finding also carries the reason and a rewrite. For `0004` line 2:

```sql from=lint-report.md
ALTER TABLE orders ADD COLUMN shipping_address text;
-- backfill shipping_address in batches, then:
ALTER TABLE orders ADD CONSTRAINT orders_shipping_address_nn CHECK (shipping_address IS NOT NULL) NOT VALID;
ALTER TABLE orders VALIDATE CONSTRAINT orders_shipping_address_nn;
ALTER TABLE orders ALTER COLUMN shipping_address SET NOT NULL;
ALTER TABLE orders DROP CONSTRAINT orders_shipping_address_nn;
```

The files `0003` and `0005` produce no findings: bounded lock wait, `CREATE INDEX CONCURRENTLY`, a
constant default, and a foreign key added `NOT VALID` then validated.

The schema snapshot ([`schema.md`](examples/output/schema.md), [`schema.json`](examples/output/schema.json))
and the diagram ([`erd.mmd`](examples/output/erd.mmd)) come from replaying all eight files:

```text from=schema.md
- Tables: 3, enum types: 1
- Statements: 23 (19 applied, 4 ignored as data or session statements, 0 not understood)
| `customers` | 4 | id | 0 | 1 |
| `order_items` | 5 | id | 1 | 0 |
| `orders` | 9 | id | 1 | 3 |
```

```text from=erd.mmd
    customers ||--o{ orders : "customer_id"
    orders ||--o{ order_items : "order_id"
```

Finally, what the migrations after `0003` change for the app that is running today
([`diff-report.md`](examples/output/diff-report.md)), with the code that uses the affected columns:

```text from=diff-report.md
- Verdict: **breaking** (5 breaking, 4 additive-safe)
| # | Class | Object | Change | What to do |
|--:|---|---|---|---|
| 1 | breaking | `customers.full_name` | column `full_name` is gone and `display_name` was added with a compatible type (possible rename) | Expand/contract: add the new column, dual-write, backfill, switch reads, drop the old one (migguard-plan). |
| 5 | breaking | `orders.total_cents` | column `total_cents` is gone and `amount_cents` was added with a compatible type (possible rename, type integer -> bigint) | Expand/contract: add the new column, dual-write, backfill, switch reads, drop the old one (migguard-plan). |
...
### `customers.full_name` (3 hits)
- `examples/app/dashboard.js:8` (column): `return db.query("SELECT id, full_name FROM customers ORDER BY full_name");`
- `examples/app/orders_service.py:21` (column): `return f"{row['full_name']} <{row['email']}>"`
```

`python examples/regenerate.py --check` proves the committed outputs are exactly what the scripts
produce today, and the test suite checks that every excerpt above appears in them, in order.

## How it works

```mermaid
flowchart LR
  A[Migration files<br/>.sql / Flyway / Prisma] --> B[migguard-lint<br/>sql_lint.py]
  A --> C[migguard-schema<br/>ddl_schema.py]
  C -->|schema.json + erd.mmd| D[migguard-diff<br/>schema_diff.py]
  S[Application source] -->|--grep-usage| D
  B -->|findings| E[migguard-plan<br/>expand / migrate / contract]
  D -->|breaking changes| E
  E --> F[migguard-rollback]
  B -.-> G[lock-risk-reviewer]
  F -.-> H[rollback-planner]
```

1. **Lint.** Each file is split into statements by a tokenizer that respects `--` and `/* */`
   comments, quotes and PostgreSQL dollar quoting, so a semicolon in a string or a keyword in a comment
   never triggers a rule. Every rule (MG001 to MG024) has a severity, the reason, and the safe form.
   Table sizes you pass raise or lower severity; tables created in the same file are exempt.
2. **Snapshot.** `ddl_schema.py` replays CREATE, ALTER, DROP, RENAME and index statements in natural
   filename order (`V2` before `V10`), skipping down and undo files. Anything it cannot model lands in a
   "not understood" section.
3. **Diff and plan.** `schema_diff.py` compares two snapshots (or two points in one migration folder
   with `--old-until`), classes each change by what it does to code that is already deployed, and
   finds the file and line of every reference. The plan and rollback skills turn that into ordered
   deploys, verification queries and a recovery path.

Rules you can suppress one at a time with `-- migguard-ignore: MG003 reason` above a statement, or
for a file with `-- migguard-ignore-file: MG016`. Run `sql_lint.py --list-rules` for the catalog.

## Responsible use

This pack is for migrations in projects you own or have permission to change. It reads files and
prints advice; it never connects to a database or runs SQL, and the skills tell Claude not to either.

- Backup and restore commands appear as text for you to run. Nothing here takes or restores a backup.
- Do not paste production connection strings, passwords or customer rows into a conversation. The
  pack needs table names and approximate row counts, nothing more.
- A clean report is not an approval. Read the "Principles and limits" below before shipping.

## Principles and limits

- **It checks statements, not your data.** The linter does not know how many rows a table has until
  you say so, whether a column holds duplicates, or how long your longest transaction runs. Severity
  moves with the sizes you give; unknown sizes are listed, not guessed.
- **Python migrations are not parsed.** Django and Alembic files, Rails `.rb` and Knex `.js` are
  reported as "not analyzed" with the command that prints their SQL (`sqlmigrate`, `--sql`).
- **PostgreSQL first, MySQL second.** MySQL support covers ALGORITHM and LOCK hints, `MODIFY` and
  `CHANGE`, `RENAME TABLE`, dropped foreign key indexes and the shared rules. `INSTANT` support depends on
  the server version, which the linter cannot see.
- **The snapshot is what the migrations say.** Views, functions, triggers, sequences, partitions and
  `CREATE TABLE ... AS` are listed under "not understood". Drift in production is not visible.
- **Rename detection is a guess.** One dropped and one added column of a compatible type are
  reported as a possible rename; the diff says "possible" because it cannot know.
- **Usage grep is text search.** A hit is a place to look. ORM-generated SQL, other services and
  dynamic column names are invisible to it, so an empty result is not proof the column is unused.
- **No rollback is free.** The rollback skill refuses to call data-destroying steps reversible and
  requires a tested backup before them.
- **Nothing leaves your machine.** No network calls, no telemetry, no third-party packages.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Run the tests with
`python -m unittest discover -s tests -v`.

## Author

Built by [Vivek Bhange](https://vivekbhange.tech), Full-Stack AI Engineer.
See this project on my portfolio: https://vivekbhange.tech/projects/migration-guard-skill/
More open-source skill packs: https://vivekbhange.tech/projects/

## License

MIT © 2026 Vivek Bhange. See [LICENSE](LICENSE).
