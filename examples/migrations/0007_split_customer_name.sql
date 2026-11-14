-- DANGEROUS: backfills every row in one statement, drops a column the app still reads,
-- and builds a unique constraint under an exclusive lock.
ALTER TABLE customers ADD COLUMN display_name text;
UPDATE customers SET display_name = full_name;
ALTER TABLE customers DROP COLUMN full_name;

ALTER TABLE orders ADD CONSTRAINT orders_tracking_code_key UNIQUE (tracking_code);
