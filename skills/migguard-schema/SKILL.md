---
name: migguard-schema
description: >-
  Replays the DDL in a migration folder in filename order and builds a snapshot of the schema as it
  is now: tables, columns with type, nullability and default, primary keys, unique constraints,
  indexes, foreign keys and enums. Writes JSON, a markdown summary and a Mermaid ER diagram, and
  lists every statement it could not model instead of guessing. Use when the user says "what does
  the schema look like right now", "draw the ERD from my migrations", "snapshot the schema",
  "what tables do we have", "what did the schema look like at migration 0005", or "document our
  database".
argument-hint: "[migration folder]"
---

# migguard-schema: the schema as the migrations leave it

Nobody reads forty migration files to learn what `orders` looks like. This skill replays them with
`ddl_schema.py` and gives the result as data (for `migguard-diff`), as a summary, and as a diagram.
It reads files only; it never touches a database, so it describes what the migrations say, which is
not always what production has (manual fixes, drift). Say that when it matters.

## Inputs

- A migration folder or list of `.sql` files: Flyway (`V1__x.sql`), Prisma (`migrations/<ts>/migration.sql`),
  Knex or Rails output that is plain SQL, a `schema.sql`, or sqlmigrate/`--sql` output from Django
  and Alembic. Python and Ruby migration files are ignored; get their SQL first.
- The engine, PostgreSQL (default) or MySQL.
- Optionally a point in time: "as of migration 0005" becomes `--until 0005`.
- Commands below say `python3`; on Windows use `python` (or `py -3`).

## Outputs

- `docs/schema/schema.json`: snapshot, input for `migguard-diff`.
- `docs/schema/schema.md`: tables, columns, constraints, enums, and a "Not understood" section.
- `docs/schema/erd.mmd`: Mermaid `erDiagram`, ready to paste into a README or a Mermaid viewer.
- A short answer in chat to the question the user actually asked.

## Steps

1. **Confirm authorization.** The migrations belong to the user's project or the user has permission
   to read them. Do not ask for production credentials; this skill never needs them.

2. **Find the migrations** and the order the runner applies them in. Note any down or undo files:
   they are skipped by default (`--include-down` replays them). Check that the filenames sort
   correctly; the script uses natural order, so `V2` comes before `V10`.

3. **Run the replay.**
   ```
   python3 "${CLAUDE_SKILL_DIR}/ddl_schema.py" db/migrations \
     --json-out docs/schema/schema.json --md-out docs/schema/schema.md \
     --mermaid-out docs/schema/erd.mmd
   ```
   Add `--dialect mysql` for MySQL and `--until <name>` for a past state. With no output flags the
   markdown summary prints to the terminal. `--strict` exits 1 if anything was not understood.

4. **Read the "Not understood" section first.** Each entry has file, line, statement and reason:
   views, functions, triggers, sequences, partitioning, `CREATE TABLE ... AS`, tables created outside
   the migrations. Tell the user plainly which parts of the schema may be wrong or missing because
   of them. Do not fill the gap by guessing.

5. **Answer the question.** "What does the schema look like?" gets the table list with one line per
   table and the relationships, not the whole file. "What does `orders` look like?" gets that one
   table's columns and constraints. Quote names exactly as in the snapshot.

6. **Show the diagram** by including `erd.mmd` in a fenced `mermaid` block. For large schemas (over
   about 25 tables) draw the neighbourhood of the table the user cares about and link the full file.

7. **Spot oddities worth mentioning**: foreign key columns without an index, tables without a primary
   key, nullable columns that look like they should not be, `not_valid` constraints that were never
   validated, unique indexes on nullable columns.

## Decision rules

- The snapshot is the migrations' view. If the user has a live database, suggest comparing with
  `pg_dump --schema-only` (run by them, never by you) and treat differences as drift to investigate.
- A statement listed under "Ignored on purpose" (INSERT, UPDATE, SET, GRANT) changes data or session
  state, not structure; do not report it as missing.
- Unnamed constraints get PostgreSQL's default names (`orders_customer_id_fkey`, `users_email_key`).
  Say so if the user will reference them in a later `DROP CONSTRAINT`.
- Table and column names are normalised the way PostgreSQL does it: unquoted names fold to lower
  case, quoted names keep their case, the `public` schema prefix is dropped.

## What NOT to do

- Do not present the snapshot as the production schema. It is what the migrations produce.
- Do not guess the effect of a statement under "Not understood", and do not delete the section to
  make the report look clean.
- Do not connect to a database, run `pg_dump`, or ask for credentials.
- Do not edit the user's migration files to make the replay succeed. If a file cannot be replayed,
  report it.
- Do not commit generated snapshots that contain real table names the user wants kept private
  without asking.
