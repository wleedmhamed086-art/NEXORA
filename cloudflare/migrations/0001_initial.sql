-- NEXORA D1 schema. Keep this migration aligned with main.py models.
-- Apply with: npx wrangler d1 migrations apply nexora-db --local
-- Then apply to the remote database only after reviewing the target account/database.

CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    product_type TEXT NOT NULL DEFAULT 'digital',
    price TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    image_url TEXT,
    delivery_note TEXT NOT NULL DEFAULT '',
    supplier TEXT NOT NULL DEFAULT 'manual',
    supplier_product_id TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    stock INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_products_active_category
    ON products(active, category);

-- Reject atomic stock reservations that would make tracked inventory negative.
CREATE TRIGGER IF NOT EXISTS prevent_negative_product_stock
BEFORE UPDATE OF stock ON products
WHEN OLD.stock IS NOT NULL AND NEW.stock < 0
BEGIN
    SELECT RAISE(ABORT, 'Insufficient stock');
END;

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    reference TEXT NOT NULL UNIQUE,
    customer_email TEXT NOT NULL,
    customer_name TEXT NOT NULL DEFAULT '',
    customer_note TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL,
    subtotal TEXT NOT NULL,
    total TEXT NOT NULL,
    status TEXT NOT NULL,
    payment_status TEXT NOT NULL,
    supplier_status TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    request_hash TEXT NOT NULL,
    delivery_payload TEXT,
    payment_invoice_id TEXT,
    payment_checkout_url TEXT,
    payment_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_created
    ON orders(created_at DESC);

CREATE TABLE IF NOT EXISTS webhook_events (
    delivery_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    payload_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    product_id TEXT NOT NULL,
    product_name TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price TEXT NOT NULL,
    line_total TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
