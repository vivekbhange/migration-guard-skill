"""Fictional order service used as the target of schema_diff.py --grep-usage."""


def create_order(conn, customer_id, total_cents):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO orders (customer_id, total_cents) VALUES (%s, %s) RETURNING id",
            (customer_id, total_cents),
        )
        return cur.fetchone()[0]


def revenue_by_customer(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT customer_id, SUM(total_cents) FROM orders GROUP BY customer_id")
        return cur.fetchall()


def customer_label(row):
    # row comes from: SELECT id, full_name, email FROM customers
    return f"{row['full_name']} <{row['email']}>"
