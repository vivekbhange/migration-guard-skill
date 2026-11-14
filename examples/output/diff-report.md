# Schema diff

- Old: `examples/migrations (until 0003)`
- New: `examples/migrations`
- Verdict: **breaking** (5 breaking, 4 additive-safe)

## Changes

| # | Class | Object | Change | What to do |
|--:|---|---|---|---|
| 1 | breaking | `customers.full_name` | column `full_name` is gone and `display_name` was added with a compatible type (possible rename) | Expand/contract: add the new column, dual-write, backfill, switch reads, drop the old one (migguard-plan). |
| 2 | breaking | `order_items(order_id)` | new foreign key `order_items_order_id_fkey` from (order_id) to `orders` | Rows that violate it fail the migration and old code that writes orphans starts failing; add NOT VALID, clean up, validate (migguard-plan). |
| 3 | breaking | `orders(tracking_code)` | new unique constraint or index `orders_tracking_code_key` on (tracking_code) | Existing duplicates fail the migration and old code that inserts duplicates starts failing; dedupe first, build the index concurrently (migguard-plan). |
| 4 | breaking | `orders.shipping_address` | new column `shipping_address` (text) is NOT NULL with no default; every code path that inserts into the table must now set it | Add it nullable (or with a default), backfill in batches, enforce NOT NULL last (migguard-plan). |
| 5 | breaking | `orders.total_cents` | column `total_cents` is gone and `amount_cents` was added with a compatible type (possible rename, type integer -> bigint) | Expand/contract: add the new column, dual-write, backfill, switch reads, drop the old one (migguard-plan). |
| 6 | additive-safe | `orders(placed_at)` | new index `idx_orders_placed_at` on (placed_at) | Safe for old code. Build it concurrently (migguard-lint). |
| 7 | additive-safe | `orders.currency` | new column `currency` (text, NOT NULL with a default) | Safe for old code. Check the lock cost with migguard-lint. |
| 8 | additive-safe | `orders.note` | new column `note` (text, nullable) | Safe for old code. Check the lock cost with migguard-lint. |
| 9 | additive-safe | `orders.tracking_code` | new column `tracking_code` (uuid, NOT NULL with a default) | Safe for old code. Check the lock cost with migguard-lint. |

## Code that references the affected objects

### `customers.full_name` (3 hits)

- `examples/app/dashboard.js:8` (column): `return db.query("SELECT id, full_name FROM customers ORDER BY full_name");`
- `examples/app/orders_service.py:20` (column): `# row comes from: SELECT id, full_name, email FROM customers`
- `examples/app/orders_service.py:21` (column): `return f"{row['full_name']} <{row['email']}>"`

### `order_items.order_id` (0 hits)

No references found. Check ORM models, raw SQL in other repos and reporting tools before trusting that.

### `orders` (3 hits)

- `examples/app/dashboard.js:3` (table): `// order.total_cents comes straight from the orders table`
- `examples/app/orders_service.py:7` (table): `"INSERT INTO orders (customer_id, total_cents) VALUES (%s, %s) RETURNING id",`
- `examples/app/orders_service.py:15` (table): `cur.execute("SELECT customer_id, SUM(total_cents) FROM orders GROUP BY customer_id")`

### `orders.total_cents` (6 hits)

- `examples/app/dashboard.js:3` (column): `// order.total_cents comes straight from the orders table`
- `examples/app/dashboard.js:4` (column): `return `$${(order.total_cents / 100).toFixed(2)}`;`
- `examples/app/orders_service.py:4` (column): `def create_order(conn, customer_id, total_cents):`
- `examples/app/orders_service.py:7` (column): `"INSERT INTO orders (customer_id, total_cents) VALUES (%s, %s) RETURNING id",`
- `examples/app/orders_service.py:8` (column): `(customer_id, total_cents),`
- `examples/app/orders_service.py:15` (column): `cur.execute("SELECT customer_id, SUM(total_cents) FROM orders GROUP BY customer_id")`

### `orders.tracking_code` (0 hits)

No references found. Check ORM models, raw SQL in other repos and reporting tools before trusting that.

Matches are textual (word boundaries; snake_case and camelCase). A hit is a place to look, not proof that the code breaks; a miss is not proof it is safe.
