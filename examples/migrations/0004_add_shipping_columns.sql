-- DANGEROUS: written the way most first drafts are.
ALTER TABLE orders ADD COLUMN shipping_address text NOT NULL;
ALTER TABLE orders ADD COLUMN tracking_code uuid NOT NULL DEFAULT gen_random_uuid();

CREATE INDEX idx_orders_placed_at ON orders (placed_at);
