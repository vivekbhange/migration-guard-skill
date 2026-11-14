-- Safe: bounded lock wait, and the index is built without blocking writes.
-- Run this file outside a transaction (CREATE INDEX CONCURRENTLY cannot run inside one).
SET lock_timeout = '3s';

CREATE INDEX CONCURRENTLY idx_orders_customer_id ON orders (customer_id);
