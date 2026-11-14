# Schema snapshot

- Dialect: postgres
- Migration files replayed: 8 (last: `examples/migrations/0008_require_display_name.sql`)
- Tables: 3, enum types: 1
- Statements: 23 (19 applied, 4 ignored as data or session statements, 0 not understood)

## Tables

| Table | Columns | Primary key | Foreign keys | Indexes |
|---|---:|---|---:|---:|
| `customers` | 4 | id | 0 | 1 |
| `order_items` | 5 | id | 1 | 0 |
| `orders` | 9 | id | 1 | 3 |

### `customers`

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | `bigint` | no |  | primary key, serial |
| `email` | `text` | no |  |  |
| `created_at` | `timestamptz` | no | `now()` |  |
| `display_name` | `text` | no |  |  |

- unique index `customers_email_key` (email)

### `order_items`

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | `bigint` | no |  | primary key, serial |
| `order_id` | `bigint` | no |  | references `orders` (id) |
| `sku` | `varchar(40)` | no |  |  |
| `quantity` | `integer` | no | `1` |  |
| `unit_price_cents` | `integer` | no |  |  |

- foreign key `order_items_order_id_fkey` (order_id) -> `orders`

### `orders`

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | `bigint` | no |  | primary key, serial |
| `customer_id` | `bigint` | no |  | references `customers` (id) |
| `status` | `order_status` | no | `'pending'` |  |
| `amount_cents` | `bigint` | no |  |  |
| `placed_at` | `timestamptz` | no | `now()` |  |
| `shipping_address` | `text` | no |  |  |
| `tracking_code` | `uuid` | no | `gen_random_uuid()` |  |
| `note` | `text` | yes |  |  |
| `currency` | `text` | no | `'USD'` |  |

- unique `orders_tracking_code_key` (tracking_code)
- index `idx_orders_customer_id` (customer_id)
- index `idx_orders_placed_at` (placed_at)
- foreign key `orders_customer_id_fkey` (customer_id) -> `customers`

## Enum types

- `order_status`: pending, paid, shipped

## Not understood

Nothing: every statement was applied or deliberately ignored.

## Ignored on purpose

Data and session statements that do not change structure: SET (3), UPDATE (1).
