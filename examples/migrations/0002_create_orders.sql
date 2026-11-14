-- Orders and their line items.
CREATE TYPE order_status AS ENUM ('pending', 'paid', 'shipped');

CREATE TABLE orders (
    id           bigserial PRIMARY KEY,
    customer_id  bigint NOT NULL REFERENCES customers (id),
    status       order_status NOT NULL DEFAULT 'pending',
    total_cents  integer NOT NULL,
    placed_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE order_items (
    id                bigserial PRIMARY KEY,
    order_id          bigint NOT NULL,
    sku               varchar(40) NOT NULL,
    quantity          integer NOT NULL DEFAULT 1,
    unit_price_cents  integer NOT NULL
);
