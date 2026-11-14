-- DANGEROUS: the running app still reads orders.total_cents, and the type change rewrites the table.
ALTER TABLE orders RENAME COLUMN total_cents TO amount_cents;
ALTER TABLE orders ALTER COLUMN amount_cents TYPE bigint;
