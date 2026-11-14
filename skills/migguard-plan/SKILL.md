---
name: migguard-plan
description: >-
  Turns a risky schema change into a zero-downtime expand, migrate, contract plan with ordered
  deploy steps, batched backfill SQL, a verification query per step and the point of no return
  called out. Covers renaming a column, adding NOT NULL, changing a type, splitting a table, adding
  a unique index on a big table and backfilling in batches. Use when the user says "how do I
  rename this column safely", "zero downtime migration", "add a NOT NULL column to a big table",
  "change a column type without locking", "backfill in batches", or "split this table".
argument-hint: "[the change you want to make]"
---

# migguard-plan: change the schema without taking the app down

The app and the schema never change at the same instant. Between "migration ran" and "all servers
run the new code" both versions of the app talk to the database, and a rollback brings the old one
back. A safe plan keeps every intermediate state valid for both. This skill writes that plan. It
has no script: the value is the ordering and the checks.

## Inputs

- The change in one sentence: "rename `orders.total_cents` to `amount_cents`", "make `users.email`
  NOT NULL", "change `events.id` from int to bigint".
- Engine and version (PostgreSQL 12+ matters for `SET NOT NULL`; MySQL 8 for `INSTANT`).
- Row count of the table, write rate, and how deploys work (rolling, blue/green, one server).
- How the app reads and writes the column: ORM, raw SQL, other services, reports, ETL jobs.
- Commands below say `python3`; on Windows use `python` (or `py -3`).

## Outputs

One plan document, in this shape:

1. **Summary**: change, table size, total number of deploys, and the point of no return.
2. **Steps table**: step, what changes, migration or code, how long it holds a lock, verification
   query, how to roll back this step.
3. **SQL** for every migration step and the batch backfill script.
4. **Checks** to run between steps, and the signal that says "stop, do not continue".

## Steps

1. **Confirm authorization.** The user owns this database or has permission to change it. Never run
   anything against a database; write the plan and the SQL.

2. **Gather the facts** above. If the app is still reading the column in places you cannot see, say
   so and add a step that finds them (`migguard-diff --grep-usage`, query logs, `pg_stat_statements`).

3. **Pick the pattern** from the table below and adapt it. Always three phases: expand (add, nothing
   breaks), migrate (move data and traffic), contract (remove the old thing).

   | Change | Expand | Migrate | Contract |
   |---|---|---|---|
   | Rename column | add new column | dual-write, backfill, read new | drop old column |
   | Add NOT NULL | add nullable or CHECK ... NOT VALID | backfill, VALIDATE | SET NOT NULL, drop helper CHECK |
   | Change type | add new-typed column | dual-write, backfill, read new | drop old column, rename if needed |
   | Split table | create new table(s) | dual-write, backfill, read new | stop writing old, drop old |
   | Unique index | CREATE UNIQUE INDEX CONCURRENTLY | dedupe, verify | ADD CONSTRAINT ... USING INDEX |
   | Large backfill | add column/default | batched UPDATE outside DDL | add constraint |

4. **Write each step as a deploy**, in order, each with: the migration SQL (with `SET lock_timeout`),
   the code change that goes with it, a verification query, and its rollback. Verification examples:
   `SELECT count(*) FROM orders WHERE amount_cents IS NULL` must reach 0 before the contract phase;
   `SELECT count(*) FROM orders WHERE amount_cents IS DISTINCT FROM total_cents` must be 0.

5. **Write the batch backfill.** Primary-key ranges, small batches, a pause, resumable:
   ```sql
   -- run in a loop from a script; stop when it reports 0 rows
   UPDATE orders SET amount_cents = total_cents
   WHERE id IN (SELECT id FROM orders WHERE amount_cents IS NULL ORDER BY id LIMIT 5000);
   ```
   Commit between batches, sleep between them, and watch replica lag and lock waits. Never one
   `UPDATE` over the whole table.

6. **Call out the point of no return.** It is the first step that destroys information or that old
   code cannot live with: dropping the old column, `SET NOT NULL` while old code still writes NULL,
   `DROP TABLE`. Say it in one sentence, put it in the summary, and require a verified backup before
   it (hand off to `migguard-rollback`).

7. **Lint every SQL step** with `python3 "${CLAUDE_SKILL_DIR}/../migguard-lint/sql_lint.py" step1.sql`
   before presenting it, and fix findings.

8. **State the cost**: number of deploys, calendar time, extra storage while both columns exist.

## Decision rules

- If the table is small (thousands of rows) and the user can take a short maintenance window, say the
  one-step version is acceptable and give it, plus why the plan is longer for big tables.
- Dual-write by application code is the default; triggers are the fallback when several services
  write the column. Say which you chose and why.
- One migration, one lock. Never combine a lock-heavy statement with a backfill in one transaction.
- PostgreSQL before 12: `SET NOT NULL` always scans; plan a window or accept the scan on small tables.
- If a step cannot be rolled back, say "cannot be rolled back" and name the restore path.

## What NOT to do

- Do not give a plan that is safe only if deploys are instant or the app is stopped, unless the user
  said that is true.
- Do not skip the verification query because "the backfill finished". Run the check.
- Do not drop the old column in the same release that stops using it.
- Do not run, apply or "try" any step against a real database; no connection strings in the plan.
- Do not invent table sizes, lock durations or replica lag; label every estimate as an estimate.
