# Migration lint report

- Dialect: postgres
- Files linted: 8 (23 statements)
- Findings: 12 (5 critical, 4 high, 3 medium)
- Table sizes given: customers=2,000,000, orders=5,000,000
- Tables locked or rewritten with no size hint: `order_items` (pass `--table-size name=rows` so severity can reflect them)

## Summary

| Severity | Rule | File | Line | Table | Problem |
|---|---|---|---:|---|---|
| high | MG001 | examples/migrations/0004_add_shipping_columns.sql | 2 | `orders` | ADD COLUMN NOT NULL without a default |
| medium | MG016 | examples/migrations/0004_add_shipping_columns.sql | 2 | `orders` | No lock_timeout before locking DDL |
| critical | MG002 | examples/migrations/0004_add_shipping_columns.sql | 3 | `orders` | Column default or generated column forces a table rewrite |
| critical | MG003 | examples/migrations/0004_add_shipping_columns.sql | 5 | `orders` | CREATE INDEX without CONCURRENTLY |
| high | MG006 | examples/migrations/0006_rename_total.sql | 2 | `orders` | Rename of a column or table |
| medium | MG016 | examples/migrations/0006_rename_total.sql | 2 | `orders` | No lock_timeout before locking DDL |
| critical | MG007 | examples/migrations/0006_rename_total.sql | 3 | `orders` | Column type change rewrites the table |
| medium | MG016 | examples/migrations/0007_split_customer_name.sql | 3 | `customers` | No lock_timeout before locking DDL |
| critical | MG013 | examples/migrations/0007_split_customer_name.sql | 4 | `customers` | UPDATE without WHERE |
| high | MG004 | examples/migrations/0007_split_customer_name.sql | 5 | `customers` | DROP COLUMN |
| critical | MG018 | examples/migrations/0007_split_customer_name.sql | 7 | `orders` | UNIQUE or PRIMARY KEY constraint built under an exclusive lock |
| high | MG010 | examples/migrations/0008_require_display_name.sql | 4 | `customers` | SET NOT NULL scans the whole table |

## Details

### MG001 ADD COLUMN NOT NULL without a default (high)

`examples/migrations/0004_add_shipping_columns.sql:2`, table `orders`

```sql
ALTER TABLE orders ADD COLUMN shipping_address text NOT NULL
```

Adds NOT NULL column `shipping_address` to `orders` with no default.

`orders` is about 5,000,000 rows (from --table-size).

**Why it matters.** On a table that already has rows PostgreSQL rejects the statement and the deploy fails. MySQL accepts it and fills an implicit zero value. Either way the old app version keeps inserting rows that do not set the column, and those inserts fail.

**Safe alternative.** Add the column as nullable (or with a constant DEFAULT), backfill in batches, then enforce NOT NULL with a validated CHECK constraint.

```sql
ALTER TABLE orders ADD COLUMN shipping_address text;
-- backfill shipping_address in batches, then:
ALTER TABLE orders ADD CONSTRAINT orders_shipping_address_nn CHECK (shipping_address IS NOT NULL) NOT VALID;
ALTER TABLE orders VALIDATE CONSTRAINT orders_shipping_address_nn;
ALTER TABLE orders ALTER COLUMN shipping_address SET NOT NULL;
ALTER TABLE orders DROP CONSTRAINT orders_shipping_address_nn;
```

### MG016 No lock_timeout before locking DDL (medium)

`examples/migrations/0004_add_shipping_columns.sql:2`, table `orders`

```sql
ALTER TABLE orders ADD COLUMN shipping_address text NOT NULL
```

This is the first statement in the file that takes a lock and nothing sets lock_timeout before it.

`orders` is about 5,000,000 rows (from --table-size).

**Why it matters.** DDL waits for a lock behind any long transaction, and every query that arrives after it queues behind the DDL, so a short migration can stall the whole table.

**Safe alternative.** Start the migration with SET lock_timeout = '3s' (SET LOCAL inside a transaction) and retry on failure.

```sql
SET lock_timeout = '3s';
```

### MG002 Column default or generated column forces a table rewrite (critical)

`examples/migrations/0004_add_shipping_columns.sql:3`, table `orders`

```sql
ALTER TABLE orders ADD COLUMN tracking_code uuid NOT NULL DEFAULT gen_random_uuid()
```

Adding `tracking_code` rewrites `orders` because its default is a volatile function.

`orders` is about 5,000,000 rows (from --table-size), so severity is raised.

**Why it matters.** A volatile default (random(), gen_random_uuid(), nextval through serial or identity) or a stored generated column is computed per row, so PostgreSQL rewrites the whole table under an ACCESS EXCLUSIVE lock. Constant and stable defaults ('USD', 0, now()) are metadata-only on PostgreSQL 11 and later.

**Safe alternative.** Add the column without the default, set the default for new rows with ALTER COLUMN SET DEFAULT, then backfill existing rows in batches.

```sql
ALTER TABLE orders ADD COLUMN tracking_code uuid;
ALTER TABLE orders ALTER COLUMN tracking_code SET DEFAULT <expression>;
-- then backfill existing rows in batches
```

### MG003 CREATE INDEX without CONCURRENTLY (critical)

`examples/migrations/0004_add_shipping_columns.sql:5`, table `orders`

```sql
CREATE INDEX idx_orders_placed_at ON orders (placed_at)
```

Builds an index on `orders` and blocks writes until it finishes.

`orders` is about 5,000,000 rows (from --table-size), so severity is raised.

**Why it matters.** A plain CREATE INDEX blocks every INSERT, UPDATE and DELETE on the table for the whole index build.

**Safe alternative.** Use CREATE INDEX CONCURRENTLY, outside a transaction block. If it fails it leaves an INVALID index: drop it and retry.

```sql
CREATE INDEX CONCURRENTLY idx_orders_placed_at ON orders (placed_at);
```

### MG006 Rename of a column or table (high)

`examples/migrations/0006_rename_total.sql:2`, table `orders`

```sql
ALTER TABLE orders RENAME COLUMN total_cents TO amount_cents
```

Renames column `total_cents` to `amount_cents` on `orders`.

`orders` is about 5,000,000 rows (from --table-size).

**Why it matters.** The rename is instant, but the running app still uses the old name, so every query that touches it fails until the new code is live, and fails again on rollback.

**Safe alternative.** Expand and contract: add the new name, dual-write, backfill, switch reads, then drop the old one. For a table, create a view under the old name while code migrates.

```sql
ALTER TABLE orders ADD COLUMN amount_cents <type>;
-- dual-write total_cents and amount_cents from the app, backfill in batches, switch reads,
-- then drop total_cents in a later release.
```

### MG016 No lock_timeout before locking DDL (medium)

`examples/migrations/0006_rename_total.sql:2`, table `orders`

```sql
ALTER TABLE orders RENAME COLUMN total_cents TO amount_cents
```

This is the first statement in the file that takes a lock and nothing sets lock_timeout before it.

`orders` is about 5,000,000 rows (from --table-size).

**Why it matters.** DDL waits for a lock behind any long transaction, and every query that arrives after it queues behind the DDL, so a short migration can stall the whole table.

**Safe alternative.** Start the migration with SET lock_timeout = '3s' (SET LOCAL inside a transaction) and retry on failure.

```sql
SET lock_timeout = '3s';
```

### MG007 Column type change rewrites the table (critical)

`examples/migrations/0006_rename_total.sql:3`, table `orders`

```sql
ALTER TABLE orders ALTER COLUMN amount_cents TYPE bigint
```

Changes `amount_cents` on `orders` to bigint.

`orders` is about 5,000,000 rows (from --table-size), so severity is raised.

**Why it matters.** ALTER COLUMN ... TYPE rewrites the table and rebuilds its indexes under an ACCESS EXCLUSIVE lock unless the change is binary coercible (for example varchar(n) to text). MySQL MODIFY and CHANGE usually copy the table.

**Safe alternative.** Add a new column of the target type, dual-write, backfill in batches, switch reads, then drop the old column.

```sql
ALTER TABLE orders ADD COLUMN amount_cents_new bigint;
-- dual-write amount_cents and amount_cents_new, backfill in batches, switch reads, then drop amount_cents
```

### MG016 No lock_timeout before locking DDL (medium)

`examples/migrations/0007_split_customer_name.sql:3`, table `customers`

```sql
ALTER TABLE customers ADD COLUMN display_name text
```

This is the first statement in the file that takes a lock and nothing sets lock_timeout before it.

`customers` is about 2,000,000 rows (from --table-size).

**Why it matters.** DDL waits for a lock behind any long transaction, and every query that arrives after it queues behind the DDL, so a short migration can stall the whole table.

**Safe alternative.** Start the migration with SET lock_timeout = '3s' (SET LOCAL inside a transaction) and retry on failure.

```sql
SET lock_timeout = '3s';
```

### MG013 UPDATE without WHERE (critical)

`examples/migrations/0007_split_customer_name.sql:4`, table `customers`

```sql
UPDATE customers SET display_name = full_name
```

Updates every row in `customers`.

`customers` is about 2,000,000 rows (from --table-size), so severity is raised.

**Why it matters.** Rewrites every row in one transaction: row locks held until commit, table bloat, replication lag, and a rollback that takes as long as the update.

**Safe alternative.** Backfill in batches of a few thousand rows, committing between batches, outside the DDL transaction.

```sql
-- batch version, repeat until 0 rows are updated:
UPDATE customers SET <col> = <value> WHERE id IN (SELECT id FROM customers WHERE <col> IS NULL ORDER BY id LIMIT 5000);
```

### MG004 DROP COLUMN (high)

`examples/migrations/0007_split_customer_name.sql:5`, table `customers`

```sql
ALTER TABLE customers DROP COLUMN full_name
```

Drops column `full_name` from `customers`.

`customers` is about 2,000,000 rows (from --table-size).

**Why it matters.** The data is gone for good, and application code that is still deployed (or that you roll back to) reads and writes the column, so those queries fail the moment the migration runs.

**Safe alternative.** Contract in two deploys: stop reading and writing the column, deploy, take a backup, then drop it in a later migration.

```sql
-- first stop reading and writing `full_name` in the app, deploy, take a backup;
-- then, in a later migration:
ALTER TABLE customers DROP COLUMN full_name;
```

### MG018 UNIQUE or PRIMARY KEY constraint built under an exclusive lock (critical)

`examples/migrations/0007_split_customer_name.sql:7`, table `orders`

```sql
ALTER TABLE orders ADD CONSTRAINT orders_tracking_code_key UNIQUE (tracking_code)
```

Adds a UNIQUE constraint on (tracking_code) by building its index under a lock.

`orders` is about 5,000,000 rows (from --table-size), so severity is raised.

**Why it matters.** ADD CONSTRAINT ... UNIQUE builds its index while holding an ACCESS EXCLUSIVE lock, and the app starts failing on duplicate inserts the moment it exists.

**Safe alternative.** CREATE UNIQUE INDEX CONCURRENTLY first, then ADD CONSTRAINT ... UNIQUE USING INDEX; check for duplicates before you start.

```sql
CREATE UNIQUE INDEX CONCURRENTLY orders_tracking_code_key ON orders (tracking_code);
ALTER TABLE orders ADD CONSTRAINT orders_tracking_code_key UNIQUE USING INDEX orders_tracking_code_key;
```

### MG010 SET NOT NULL scans the whole table (high)

`examples/migrations/0008_require_display_name.sql:4`, table `customers`

```sql
ALTER TABLE customers ALTER COLUMN display_name SET NOT NULL
```

Sets `display_name` NOT NULL on `customers`, scanning every row.

`customers` is about 2,000,000 rows (from --table-size), so severity is raised.

**Why it matters.** PostgreSQL scans every row under an ACCESS EXCLUSIVE lock to prove there are no NULLs. From PostgreSQL 12 the scan is skipped when a validated CHECK (col IS NOT NULL) already proves it.

**Safe alternative.** Add CHECK (col IS NOT NULL) NOT VALID, VALIDATE it, then SET NOT NULL (instant on 12+), then drop the helper constraint.

```sql
ALTER TABLE customers ADD CONSTRAINT customers_display_name_nn CHECK (display_name IS NOT NULL) NOT VALID;
ALTER TABLE customers VALIDATE CONSTRAINT customers_display_name_nn;
ALTER TABLE customers ALTER COLUMN display_name SET NOT NULL;  -- instant on PostgreSQL 12+
ALTER TABLE customers DROP CONSTRAINT customers_display_name_nn;
```
