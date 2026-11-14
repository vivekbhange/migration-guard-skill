---
name: migguard-rollback
description: >-
  Writes the down migration or the recovery plan for a given migration, marks which steps are
  irreversible because they destroy data, and requires a backup and restore check before any of
  them runs. Never claims a destructive change can be undone. Use when the user says "write the
  down migration", "how do I roll back this migration", "can I undo this migration", "what if the
  migration fails halfway", "recovery plan for this schema change", or "do I need a backup before
  this".
argument-hint: "[migration file]"
---

# migguard-rollback: the way back, stated honestly

Most "down" migrations are fiction. `DROP COLUMN` has no inverse: the data is gone, and a `down`
that re-adds an empty column hides that. This skill sorts each step of a migration into reversible,
reversible with a cost, and irreversible, writes the down SQL only for the first two, and for the
third writes the recovery plan: backup, restore test, and what to do if the deploy fails at each point.
It has no script; it works from the migration SQL and the facts the user gives.

## Inputs

- The migration file(s) and the migration tool (Flyway undo, Rails `down`, Alembic `downgrade`,
  Django reverse, goose, plain SQL).
- Engine and how backups work: `pg_dump`, snapshots, point-in-time recovery, managed provider
  backups, MySQL binlogs. Ask what exists and when it last ran.
- Whether the app version before the deploy can run against the schema after it.
- Commands below say `python3`; on Windows use `python` (or `py -3`).

## Outputs

1. **Step classification table**: each statement, reversible yes, yes with cost, or no, and why.
2. **Down migration SQL** for the reversible steps, in reverse order, with `SET lock_timeout`.
3. **Recovery plan** for irreversible steps: backup command (as text for the user to run), restore
   verification, abort points, and who decides to restore.
4. **Go / no-go** line: what must be true before the migration runs.

## Steps

1. **Confirm authorization.** The user owns the database or has permission to change and restore it.
   Do not run backups, restores or any SQL; write them out for the user to run.

2. **Classify each statement**:
   - Reversible: `CREATE TABLE`, `ADD COLUMN`, `CREATE INDEX`, adding a constraint, adding an enum
     value (but enum values cannot be removed; mark it "cannot be undone, harmless").
   - Reversible with a cost: `ALTER COLUMN TYPE` (rewrite again, may fail on values that no longer
     fit), `SET NOT NULL` (down is `DROP NOT NULL`, but data written meanwhile may rely on it), a rename
     (instant, but the app must roll back too), `ADD UNIQUE` (down drops it; duplicates may now exist).
   - Irreversible: `DROP COLUMN`, `DROP TABLE`, `TRUNCATE`, `DELETE`, `UPDATE` that overwrites data,
     narrowing a type, `DROP TYPE`, dropping a constraint that guaranteed data quality.

3. **Write the down SQL** for the first two groups. Reverse the order. Use `IF EXISTS` so a half-applied
   migration can be undone. Note anything the down cannot restore (column contents, dropped defaults,
   data written since).

4. **For each irreversible step, write the recovery path**:
   - Before: a backup the user has verified by restoring it to a scratch database, with a check query
     (row count or checksum of the affected table).
   - A cheaper reversible stand-in when one exists: rename to `_deprecated` instead of dropping, copy
     the column to a side table before dropping it, `CREATE TABLE x_backup AS SELECT ...`.
   - After: how to restore just that table or column (`pg_restore -t`, a side-table copy) and how long
     it takes at this size, labelled as an estimate.

5. **Cover failure midway.** PostgreSQL DDL is transactional, so a failed single-transaction file
   rolls back whole; say so. MySQL DDL commits implicitly, so a failure leaves a partial state:
   list the statements in order and say how to detect which one ran (`SHOW CREATE TABLE`).
   `CREATE INDEX CONCURRENTLY` leaves an `INVALID` index on failure: give the `DROP INDEX` and retry.

6. **Tell the app side.** If the previous app version cannot run on the schema after the migration,
   say that a code rollback alone will not work and which migration step has to be undone first.

7. **Lint the down file** with `python3 "${CLAUDE_SKILL_DIR}/../migguard-lint/sql_lint.py" down.sql --include-down`:
   a down migration locks tables too.

8. **Write the go / no-go checklist**: backup verified, restore tested, `lock_timeout` set, window or
   traffic level agreed, owner on call, abort criteria.

## Decision rules

- If any step is irreversible, a backup and a tested restore are a precondition, not a suggestion.
- A down migration that exists but loses data must say so in its first comment line.
- Prefer a forward fix to a rollback when the old schema is no longer valid for the data written
  since the migration ran.
- If the user has no backup, say the migration should not run until they do, and say why in one sentence.

## What NOT to do

- Do not claim a destructive change is reversible, and do not write a `down` that recreates an
  empty column or table and calls it a rollback.
- Do not run a restore, a backup or a migration, and do not ask for connection strings.
- Do not omit the backup step because "it is only staging" or "the table is small" without the user
  saying so.
- Do not hide the data-loss warning inside a long paragraph; it goes first.
- Do not invent restore times; give a method for measuring them on a scratch copy.
