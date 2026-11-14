-- Safe: nullable column, constant default, and a foreign key added in two steps.
SET lock_timeout = '3s';

ALTER TABLE orders ADD COLUMN note text;
ALTER TABLE orders ADD COLUMN currency text NOT NULL DEFAULT 'USD';

ALTER TABLE order_items
    ADD CONSTRAINT order_items_order_id_fkey
    FOREIGN KEY (order_id) REFERENCES orders (id) NOT VALID;
ALTER TABLE order_items VALIDATE CONSTRAINT order_items_order_id_fkey;
