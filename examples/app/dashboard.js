// Fictional dashboard code used as the target of schema_diff.py --grep-usage.
export function formatOrder(order) {
  // order.total_cents comes straight from the orders table
  return `$${(order.total_cents / 100).toFixed(2)}`;
}

export async function loadCustomers(db) {
  return db.query("SELECT id, full_name FROM customers ORDER BY full_name");
}
