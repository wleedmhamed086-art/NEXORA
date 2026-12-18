from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

APP_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = APP_DIR / "public"
DB_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = os.getenv("DATABASE_PATH", "./data/nexora.db")
ADMIN_API_KEY = os.getenv("NEXORA_ADMIN_API_KEY", "")
ORDER_STATUSES = {"awaiting_payment", "fraud_review", "paid", "processing", "fulfilled", "cancelled", "refunded"}

@asynccontextmanager
async def lifespan(application: FastAPI):
    init_db()
    yield

app = FastAPI(title="NEXORA", description="Global Digital Products & Services", version="1.1.0", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

class DatabaseConnection:
    """Small DB-API adapter keeping the existing parameterized SQL portable."""
    def __init__(self, connection: Any, postgres: bool = False):
        self.connection = connection
        self.postgres = postgres

    def execute(self, query: str, params: tuple[Any, ...] = ()):
        if self.postgres:
            query = query.replace("?", "%s")
        return self.connection.execute(query, params)

    def executescript(self, script: str) -> None:
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self) -> None:
        self.connection.commit()

    def rollback(self) -> None:
        self.connection.rollback()

    def close(self) -> None:
        self.connection.close()

@contextmanager
def db():
    if DB_URL:
        if not DB_URL.startswith(("postgres://", "postgresql://")):
            raise RuntimeError("DATABASE_URL must use postgres:// or postgresql://")
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("PostgreSQL support requires the psycopg package") from exc
        raw_conn = psycopg.connect(DB_URL, row_factory=dict_row, connect_timeout=10)
        conn = DatabaseConnection(raw_conn, postgres=True)
    else:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        raw_conn = sqlite3.connect(DB_PATH, timeout=20)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA foreign_keys = ON")
        raw_conn.execute("PRAGMA busy_timeout = 20000")
        conn = DatabaseConnection(raw_conn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db() -> None:
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS products (
            id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '', category TEXT NOT NULL,
            product_type TEXT NOT NULL DEFAULT 'digital', price TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'USD', image_url TEXT,
            delivery_note TEXT NOT NULL DEFAULT '', supplier TEXT NOT NULL DEFAULT 'manual',
            supplier_product_id TEXT, active INTEGER NOT NULL DEFAULT 1, stock INTEGER,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_products_active_category ON products(active, category);
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY, reference TEXT NOT NULL UNIQUE, customer_email TEXT NOT NULL,
            customer_name TEXT NOT NULL DEFAULT '', customer_note TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL, subtotal TEXT NOT NULL, total TEXT NOT NULL,
            status TEXT NOT NULL, payment_status TEXT NOT NULL, supplier_status TEXT NOT NULL,
            idempotency_key TEXT UNIQUE, request_hash TEXT NOT NULL, delivery_payload TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at DESC);
        CREATE TABLE IF NOT EXISTS fraud_events (
            id TEXT PRIMARY KEY, order_id TEXT, customer_email TEXT NOT NULL,
            risk_score INTEGER NOT NULL, risk_level TEXT NOT NULL,
            signals TEXT NOT NULL, decision TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_fraud_events_email ON fraud_events(customer_email, created_at DESC);
        CREATE TABLE IF NOT EXISTS webhook_events (
            delivery_id TEXT PRIMARY KEY, event_type TEXT NOT NULL,
            processed_at TEXT NOT NULL, payload_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS order_items (
            id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            product_id TEXT NOT NULL, product_name TEXT NOT NULL, quantity INTEGER NOT NULL,
            unit_price TEXT NOT NULL, line_total TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id TEXT PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL,
            entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
        );
        """)
        if conn.postgres:
            columns = {row["column_name"] for row in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name='orders'").fetchall()}
        else:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}
        for column in ("payment_invoice_id", "payment_checkout_url", "payment_expires_at"):
            if column not in columns:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {column} TEXT")

def money(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(422, "Invalid monetary amount")
    if not amount.is_finite() or amount < 0:
        raise HTTPException(422, "Amount must be a non-negative number")
    return amount

def audit(conn: sqlite3.Connection, actor: str, action: str, entity_type: str, entity_id: str, details: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log(id,actor,action,entity_type,entity_id,details,created_at) VALUES(?,?,?,?,?,?,?)",
        (str(uuid.uuid4()), actor, action, entity_type, entity_id, json.dumps(details or {}, ensure_ascii=False), now_iso()),
    )

def require_admin(x_admin_key: str | None = Header(default=None)) -> str:
    if not ADMIN_API_KEY:
        raise HTTPException(503, "Admin access is not configured. Set NEXORA_ADMIN_API_KEY on the server.")
    if not x_admin_key or not hmac.compare_digest(x_admin_key, ADMIN_API_KEY):
        raise HTTPException(401, "Invalid admin credentials")
    return "admin"

class ProductInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=140)
    description: str = Field(default="", max_length=4000)
    category: str = Field(pattern="^(digital|services|ai|game_topups|game_services|transferable_accounts)$")
    product_type: str = Field(default="digital", pattern="^(digital|service|ai_solution|game_topup|game_service|transferable_account)$")
    price: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    currency: str = Field(default="USD", pattern="^USD$")
    image_url: str | None = Field(default=None, max_length=1000)
    delivery_note: str = Field(default="", max_length=1000)
    supplier: str = Field(default="manual", pattern="^(manual|scarabpay)$")
    supplier_product_id: str | None = Field(default=None, max_length=120)
    active: bool = True
    stock: int | None = Field(default=None, ge=0)

    @field_validator("image_url")
    @classmethod
    def safe_image_url(cls, value: str | None) -> str | None:
        if value and not value.startswith(("https://", "/")):
            raise ValueError("Image URL must use HTTPS or a local path")
        return value

class OrderLine(BaseModel):
    product_id: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=1, le=20)

class OrderInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    customer_email: str = Field(min_length=5, max_length=254)
    customer_name: str = Field(default="", max_length=120)
    customer_note: str = Field(default="", max_length=1000)
    items: list[OrderLine] = Field(min_length=1, max_length=30)

    @field_validator("customer_email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("Enter a valid email address")
        return value.lower()

def slugify(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value.lower()).strip("-")
    return value[:90] or uuid.uuid4().hex[:12]

@app.get("/api/health")
def health():
    return {"ok": True, "service": "NEXORA", "version": app.version, "time": now_iso()}

@app.get("/api/categories")
def categories():
    return [
        {"id": "digital", "name": "Digital Products", "description": "Downloadable tools, templates and resources"},
        {"id": "services", "name": "Creative Services", "description": "Specialist work delivered to order"},
        {"id": "ai", "name": "AI Solutions", "description": "AI tools, workflows and subscriptions"},
        {"id": "game_topups", "name": "Game Top-ups & Gift Cards", "description": "Authorized game credits and digital gift cards"},
        {"id": "game_services", "name": "Gaming Services", "description": "Permitted coaching, design and gaming support services"},
        {"id": "transferable_accounts", "name": "Transferable Digital Accounts", "description": "Only accounts whose provider explicitly permits transfer"},
    ]

@app.get("/api/products")
def list_products(category: str | None = None, q: str | None = Query(default=None, max_length=100), limit: int = Query(default=60, ge=1, le=100), offset: int = Query(default=0, ge=0)):
    clauses = ["active=1"]
    params: list[Any] = []
    if category:
        clauses.append("category=?")
        params.append(category)
    if q:
        clauses.append("(name LIKE ? OR description LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    with db() as conn:
        rows = conn.execute(
            f"SELECT id,slug,name,description,category,product_type,price,currency,image_url,delivery_note,stock FROM products WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        total = conn.execute(f"SELECT COUNT(*) AS total FROM products WHERE {' AND '.join(clauses)}", params).fetchone()["total"]
    return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}

@app.post("/api/orders", status_code=status.HTTP_201_CREATED)
def create_order(payload: OrderInput, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    key = (idempotency_key or "").strip()[:120] or None
    client_ip = request.client.host if request.client else "unknown"
    email_key = payload.customer_email.strip().lower()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with db() as conn:
        recent_email = conn.execute("SELECT COUNT(*) AS n FROM orders WHERE customer_email=? AND created_at >= ?", (email_key, cutoff)).fetchone()["n"]
        recent_ip = conn.execute("SELECT COUNT(*) AS n FROM audit_log WHERE actor=? AND action='order.created' AND created_at >= ?", (hashlib.sha256(client_ip.encode()).hexdigest(), cutoff)).fetchone()["n"]
        if recent_email >= 8 or recent_ip >= 15:
            raise HTTPException(429, "Order limit reached. Please try again later.")
    canonical = {"email": payload.customer_email, "name": payload.customer_name, "note": payload.customer_note,
                 "items": sorted([{"product_id": i.product_id, "quantity": i.quantity} for i in payload.items], key=lambda x: x["product_id"])}
    request_hash = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
    with db() as conn:
        if key:
            existing = conn.execute("SELECT * FROM orders WHERE idempotency_key=?", (key,)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise HTTPException(409, "Idempotency key was already used for a different order")
                return {"order": public_order(existing), "replayed": True}
        quantities: dict[str, int] = {}
        for line in payload.items:
            quantities[line.product_id] = quantities.get(line.product_id, 0) + line.quantity
        products = []
        for product_id, quantity in quantities.items():
            product = conn.execute("SELECT * FROM products WHERE id=? AND active=1", (product_id,)).fetchone()
            if not product:
                raise HTTPException(404, f"Product unavailable: {product_id}")
            if product["stock"] is not None and product["stock"] < quantity:
                raise HTTPException(409, f"Insufficient stock for {product['name']}")
            products.append(product)
        currencies = {p["currency"] for p in products}
        if len(currencies) != 1:
            raise HTTPException(422, "An order can contain products in one currency only")
        currency = currencies.pop()
        subtotal = Decimal("0.00")
        lines = []
        for product in products:
            quantity = quantities[product["id"]]
            unit = money(product["price"])
            line_total = unit * quantity
            subtotal += line_total
            lines.append((product, quantity, unit, line_total))
        order_id = str(uuid.uuid4())
        reference = "NX-" + uuid.uuid4().hex[:10].upper()
        created = now_iso()
        conn.execute(
            """INSERT INTO orders(id,reference,customer_email,customer_name,customer_note,currency,subtotal,total,status,payment_status,supplier_status,idempotency_key,request_hash,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_id, reference, payload.customer_email, payload.customer_name, payload.customer_note, currency, str(subtotal), str(subtotal), "awaiting_payment", "unpaid", "not_started", key, request_hash, created, created),
        )
        for product, quantity, unit, line_total in lines:
            conn.execute("INSERT INTO order_items(id,order_id,product_id,product_name,quantity,unit_price,line_total) VALUES(?,?,?,?,?,?,?)",
                         (str(uuid.uuid4()), order_id, product["id"], product["name"], quantity, str(unit), str(line_total)))
        audit(conn, hashlib.sha256(client_ip.encode()).hexdigest(), "order.created", "order", order_id, {"reference": reference, "currency": currency, "total": str(subtotal)})
        email_orders = conn.execute("SELECT COUNT(*) AS n FROM orders WHERE customer_email=? AND created_at >= ?", (email_key, (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat())).fetchone()["n"]
        signals = []
        score = 0
        if subtotal >= Decimal("500.00"):
            score += 25; signals.append("high_order_value")
        if email_orders >= 4:
            score += 25; signals.append("email_order_velocity")
        if any(qty >= 5 for qty in quantities.values()):
            score += 15; signals.append("unusual_quantity")
        level = "high" if score >= 40 else ("medium" if score >= 20 else "low")
        decision = "review" if level == "high" else "allow"
        conn.execute("INSERT INTO fraud_events(id,order_id,customer_email,risk_score,risk_level,signals,decision,created_at) VALUES(?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), order_id, email_key, score, level, json.dumps(signals), decision, now_iso()))
        if decision == "review":
            conn.execute("UPDATE orders SET status=? WHERE id=?", ("fraud_review", order_id))
            audit(conn, "risk_engine", "order.flagged", "order", order_id, {"score": score, "signals": signals})
        saved = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    return {"order": public_order(saved), "replayed": False, "message": "Order created. Payment is not yet collected."}

def public_order(row: sqlite3.Row) -> dict[str, Any]:
    return {"reference": row["reference"], "customer_email": row["customer_email"], "currency": row["currency"],
            "total": row["total"], "status": row["status"], "payment_status": row["payment_status"], "created_at": row["created_at"]}

@app.get("/api/orders/{reference}")
def get_order(reference: str, email: str = Query(min_length=5, max_length=254)):
    with db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE reference=?", (reference.upper(),)).fetchone()
        if not row or not hmac.compare_digest(row["customer_email"].lower(), email.lower()):
            raise HTTPException(404, "Order not found")
        items = conn.execute("SELECT product_name,quantity,unit_price,line_total FROM order_items WHERE order_id=?", (row["id"],)).fetchall()
    return {"order": public_order(row), "items": [dict(i) for i in items], "delivery": json.loads(row["delivery_payload"]) if row["status"] == "fulfilled" and row["delivery_payload"] else None}

@app.post("/api/admin/products", status_code=201)
def admin_create_product(payload: ProductInput, actor: str = Depends(require_admin)):
    product_id = str(uuid.uuid4())
    slug = slugify(payload.name)
    created = now_iso()
    with db() as conn:
        if conn.execute("SELECT 1 FROM products WHERE slug=?", (slug,)).fetchone():
            slug = f"{slug}-{product_id[:6]}"
        conn.execute(
            """INSERT INTO products(id,slug,name,description,category,product_type,price,currency,image_url,delivery_note,supplier,supplier_product_id,active,stock,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (product_id, slug, payload.name, payload.description, payload.category, payload.product_type, str(money(payload.price)), payload.currency,
             payload.image_url, payload.delivery_note, payload.supplier, payload.supplier_product_id, int(payload.active), payload.stock, created, created))
        audit(conn, actor, "product.created", "product", product_id, {"slug": slug})
        row = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    return {"product": dict(row)}

@app.patch("/api/admin/products/{product_id}")
def admin_update_product(product_id: str, payload: ProductInput, actor: str = Depends(require_admin)):
    with db() as conn:
        existing = conn.execute("SELECT id FROM products WHERE id=?", (product_id,)).fetchone()
        if not existing:
            raise HTTPException(404, "Product not found")
        conn.execute(
            """UPDATE products SET name=?,description=?,category=?,product_type=?,price=?,currency=?,image_url=?,
            delivery_note=?,supplier=?,supplier_product_id=?,active=?,stock=?,updated_at=? WHERE id=?""",
            (payload.name, payload.description, payload.category, payload.product_type, str(money(payload.price)),
             payload.currency, payload.image_url, payload.delivery_note, payload.supplier, payload.supplier_product_id,
             int(payload.active), payload.stock, now_iso(), product_id))
        audit(conn, actor, "product.updated", "product", product_id, {"active": payload.active})
        row = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    return {"product": dict(row)}

@app.get("/api/admin/products")
def admin_products(actor: str = Depends(require_admin)):
    with db() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY created_at DESC").fetchall()
    return {"items": [dict(r) for r in rows]}

@app.get("/api/admin/fraud-events")
def admin_fraud_events(limit: int = Query(default=100, ge=1, le=200), actor: str = Depends(require_admin)):
    with db() as conn:
        rows = conn.execute("SELECT f.id,f.order_id,o.reference,o.status AS order_status,f.customer_email,f.risk_score,f.risk_level,f.signals,f.decision,f.created_at FROM fraud_events f LEFT JOIN orders o ON o.id=f.order_id ORDER BY f.created_at DESC LIMIT ?", (limit,)).fetchall()
    return {"items": [{**dict(row), "signals": json.loads(row["signals"])} for row in rows]}

@app.post("/api/admin/orders/{reference}/fraud-review")
def review_fraud_order(reference: str, payload: dict[str, str], actor: str = Depends(require_admin)):
    decision = (payload.get("decision") or "").strip().lower()
    reason = (payload.get("reason") or "").strip()
    if decision not in {"approve", "reject"} or not reason or len(reason) > 1000:
        raise HTTPException(422, "A valid decision and review reason are required")
    with db() as conn:
        order = conn.execute("SELECT * FROM orders WHERE reference=?", (reference.upper(),)).fetchone()
        if not order:
            raise HTTPException(404, "Order not found")
        if order["status"] != "fraud_review":
            raise HTTPException(409, "Order is not awaiting fraud review")
        new_status = "awaiting_payment" if decision == "approve" else "cancelled"
        conn.execute("UPDATE orders SET status=?,updated_at=? WHERE id=?", (new_status, now_iso(), order["id"]))
        conn.execute("UPDATE fraud_events SET decision=? WHERE order_id=?", (decision, order["id"]))
        audit(conn, actor, "order.fraud_reviewed", "order", order["id"], {"decision": decision, "reason": reason})
        updated = conn.execute("SELECT * FROM orders WHERE id=?", (order["id"],)).fetchone()
    return {"order": public_order(updated), "decision": decision}

@app.get("/api/admin/orders")
def admin_orders(status_filter: str | None = Query(default=None, alias="status"), limit: int = Query(default=100, ge=1, le=200), actor: str = Depends(require_admin)):
    with db() as conn:
        if status_filter and status_filter not in ORDER_STATUSES:
            raise HTTPException(422, "Unknown order status")
        if status_filter:
            rows = conn.execute("SELECT * FROM orders WHERE status=? ORDER BY created_at DESC LIMIT ?", (status_filter, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            item_rows = conn.execute("SELECT product_name,quantity,unit_price,line_total FROM order_items WHERE order_id=?", (row["id"],)).fetchall()
            result.append({**dict(row), "items": [dict(i) for i in item_rows], "delivery_payload": None})
    return {"items": result}

@app.post("/api/admin/orders/{reference}/deliver")
def deliver_order(reference: str, delivery: dict[str, Any], actor: str = Depends(require_admin)):
    if not delivery or len(json.dumps(delivery, ensure_ascii=False)) > 20000:
        raise HTTPException(422, "A delivery payload is required (maximum 20 KB)")
    with db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE reference=?", (reference.upper(),)).fetchone()
        if not row:
            raise HTTPException(404, "Order not found")
        if row["status"] == "fraud_review":
            raise HTTPException(409, "Order is under fraud review and cannot be delivered")
        if row["payment_status"] != "paid":
            raise HTTPException(409, "Order must be paid before delivery")
        if row["status"] == "fulfilled":
            raise HTTPException(409, "Order has already been delivered")
        conn.execute("UPDATE orders SET status='fulfilled',supplier_status='fulfilled',delivery_payload=?,updated_at=? WHERE id=?",
                     (json.dumps(delivery, ensure_ascii=False), now_iso(), row["id"]))
        audit(conn, actor, "order.delivered", "order", row["id"], {"reference": row["reference"]})
        updated = conn.execute("SELECT * FROM orders WHERE id=?", (row["id"],)).fetchone()
    return {"order": public_order(updated), "message": "Delivery recorded."}

@app.get("/api/admin/audit")
def admin_audit(limit: int = Query(default=100, ge=1, le=300), actor: str = Depends(require_admin)):
    with db() as conn:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return {"items": [dict(r) for r in rows]}

def payment_gateway_configured() -> bool:
    key = os.getenv("SCARABPAY_PAYMENT_API_KEY", "")
    secret = os.getenv("SCARABPAY_PAYMENT_WEBHOOK_SECRET", "")
    return key.startswith(("sk_test_", "sk_live_")) and bool(secret)

@app.post("/api/orders/{reference}/checkout")
async def create_scarabpay_checkout(reference: str, payload: dict[str, str]):
    email = (payload.get("customer_email") or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(422, "A valid customer_email is required")
    if not payment_gateway_configured():
        raise HTTPException(503, "ScarabPay payment gateway is not configured")
    with db() as conn:
        order = conn.execute("SELECT * FROM orders WHERE reference=? AND customer_email=?", (reference.upper(), email)).fetchone()
        if not order:
            raise HTTPException(404, "Order not found")
        if order["payment_status"] == "paid":
            return {"status": "paid", "reference": order["reference"], "checkout_url": None}
        if order["status"] in {"cancelled", "refunded", "fraud_review"}:
            raise HTTPException(409, "This order is not eligible for checkout")
        if order["currency"] != "USD":
            raise HTTPException(422, "ScarabPay checkout currently requires USD-priced orders")
        if order["payment_invoice_id"] and order["payment_checkout_url"]:
            return {"status": "pending", "reference": order["reference"], "invoice_id": order["payment_invoice_id"], "checkout_url": order["payment_checkout_url"], "expires_at": order["payment_expires_at"], "reused": True}
        total, customer_email = order["total"], order["customer_email"]
    api_key = os.getenv("SCARABPAY_PAYMENT_API_KEY", "")
    base = os.getenv("SCARABPAY_PAYMENT_API_BASE_URL", "https://scarabpay.com/pay/api/v1").rstrip("/")
    body = {"amount": str(money(total)), "order_id": reference.upper(), "description": f"NEXORA order {reference.upper()}", "customer_email": customer_email}
    return_url = os.getenv("SCARABPAY_PAYMENT_RETURN_URL", "").strip()
    if return_url:
        body["return_url"] = return_url
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(f"{base}/invoices", headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, json=body)
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach ScarabPay. Retry checkout.")
    if response.status_code >= 400:
        raise HTTPException(502, f"ScarabPay invoice request failed with HTTP {response.status_code}")
    try:
        invoice = response.json()["data"]
        invoice_id, checkout_url, invoice_status = invoice["id"], invoice["checkout_url"], invoice["status"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "ScarabPay returned an invalid invoice response")
    if not isinstance(checkout_url, str) or not checkout_url.startswith("https://scarabpay.com/pay/"):
        raise HTTPException(502, "ScarabPay returned an unexpected checkout URL")
    if invoice_status not in {"pending", "paid"}:
        raise HTTPException(409, f"ScarabPay invoice is not payable: {invoice_status}")
    with db() as conn:
        current = conn.execute("SELECT * FROM orders WHERE reference=?", (reference.upper(),)).fetchone()
        if not current:
            raise HTTPException(404, "Order not found")
        if current["payment_status"] != "paid":
            conn.execute("UPDATE orders SET payment_invoice_id=?,payment_checkout_url=?,payment_expires_at=?,updated_at=? WHERE id=?", (invoice_id, checkout_url, invoice.get("expires_at"), now_iso(), current["id"]))
    return {"status": invoice_status, "reference": reference.upper(), "invoice_id": invoice_id, "checkout_url": checkout_url, "expires_at": invoice.get("expires_at"), "reused": response.status_code == 200}

@app.post("/api/payments/scarabpay/webhook")
async def scarabpay_payment_webhook(request: Request):
    secret = os.getenv("SCARABPAY_PAYMENT_WEBHOOK_SECRET", "")
    if not secret:
        raise HTTPException(503, "ScarabPay webhook verification is not configured")
    raw_body = await request.body()
    parts = dict(part.split("=", 1) for part in request.headers.get("X-ScarabPay-Signature", "").split(",") if "=" in part)
    timestamp, signature = parts.get("t", ""), parts.get("v1", "")
    try:
        timestamp_int = int(timestamp)
    except ValueError:
        raise HTTPException(400, "Invalid ScarabPay signature timestamp")
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    if abs(datetime.now(timezone.utc).timestamp() - timestamp_int) > 300 or not hmac.compare_digest(expected, signature):
        raise HTTPException(400, "Invalid ScarabPay webhook signature")
    try:
        event = json.loads(raw_body)
        delivery_id = request.headers.get("X-ScarabPay-Delivery") or event["id"]
        event_type, data = event["event"], event["data"]
        reference = str(data["order_id"]).upper()
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Invalid ScarabPay webhook payload")
    payment_key = os.getenv("SCARABPAY_PAYMENT_API_KEY", "")
    if payment_key.startswith("sk_live_") and event.get("sandbox"):
        raise HTTPException(400, "Sandbox event cannot settle a live order")
    if payment_key.startswith("sk_test_") and not event.get("sandbox"):
        raise HTTPException(400, "Live event cannot settle a sandbox order")
    if not payment_key.startswith(("sk_live_", "sk_test_")):
        raise HTTPException(503, "ScarabPay payment API key mode is invalid")
    with db() as conn:
        if conn.execute("SELECT 1 FROM webhook_events WHERE delivery_id=?", (delivery_id,)).fetchone():
            return {"ok": True, "duplicate": True}
        order = conn.execute("SELECT * FROM orders WHERE reference=?", (reference,)).fetchone()
        if not order:
            raise HTTPException(404, "Order not found for payment event")
        if event_type == "invoice.paid":
            try:
                paid_amount = money(data.get("paid_amount", "0"))
            except Exception:
                raise HTTPException(409, "Invalid payment amount")
            if paid_amount != money(order["total"]) or data.get("status") != "paid" or order["currency"] != "USD":
                raise HTTPException(409, "Payment amount, status or currency does not exactly match the order")
            if not order["payment_invoice_id"] or not data.get("id") or data.get("id") != order["payment_invoice_id"]:
                raise HTTPException(409, "A matching stored invoice ID is required before settlement")
            if order["status"] == "fraud_review":
                raise HTTPException(409, "Order is under fraud review and cannot be settled automatically")
            if order["payment_status"] != "paid":
                conn.execute("UPDATE orders SET payment_status='paid',status='paid',updated_at=? WHERE id=?", (now_iso(), order["id"]))
                audit(conn, "scarabpay", "payment.confirmed", "order", order["id"], {"reference": reference, "invoice_id": data.get("id")})
        conn.execute("INSERT INTO webhook_events(delivery_id,event_type,processed_at,payload_hash) VALUES(?,?,?,?)", (delivery_id, event_type, now_iso(), hashlib.sha256(raw_body).hexdigest()))
    return {"ok": True, "event": event_type}

def scarabpay_configured() -> bool:
    return bool(os.getenv("SCARABPAY_API_TOKEN"))

@app.get("/api/admin/suppliers/scarabpay/me")
async def scarabpay_me(actor: str = Depends(require_admin)):
    token = os.getenv("SCARABPAY_API_TOKEN", "")
    if not token:
        raise HTTPException(503, "ScarabPay is not configured")
    base = os.getenv("SCARABPAY_API_BASE_URL", "https://api.scarabpay.com/api/gift-merchants/v1").rstrip("/")
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(f"{base}/me", headers={"Authorization": f"Bearer {token}"})
    if response.status_code >= 400:
        raise HTTPException(502, f"ScarabPay returned HTTP {response.status_code}")
    return {"configured": True, "supplier_account": response.json()}

@app.get("/api/admin/suppliers/scarabpay/products")
async def scarabpay_products(actor: str = Depends(require_admin)):
    token = os.getenv("SCARABPAY_API_TOKEN", "")
    if not token:
        raise HTTPException(503, "ScarabPay is not configured")
    base = os.getenv("SCARABPAY_API_BASE_URL", "https://api.scarabpay.com/api/gift-merchants/v1").rstrip("/")
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(f"{base}/products", headers={"Authorization": f"Bearer {token}"})
    if response.status_code >= 400:
        raise HTTPException(502, f"ScarabPay returned HTTP {response.status_code}")
    return {"supplier": "scarabpay", "catalogue": response.json(), "synced": False}

@app.get("/api/admin/suppliers/scarabpay/status")
def scarabpay_status(actor: str = Depends(require_admin)):
    return {"configured": scarabpay_configured(),
            "base_url": os.getenv("SCARABPAY_API_BASE_URL", "https://api.scarabpay.com/api/gift-merchants/v1"),
            "automatic_fulfilment": False,
            "note": "Supplier orders are disabled until the provider order schema, customer payment flow and live account are verified."}

@app.get("/admin", include_in_schema=False)
def admin_dashboard():
    page = PUBLIC_DIR / "admin.html"
    if not page.exists():
        raise HTTPException(404, "Admin dashboard not installed")
    return FileResponse(page)

@app.get("/", include_in_schema=False)
def storefront():
    index = PUBLIC_DIR / "index.html"
    if not index.exists():
        return JSONResponse({"service": "NEXORA", "message": "Storefront asset missing"}, status_code=503)
    return FileResponse(index)

if PUBLIC_DIR.exists():
    app.mount("/assets", StaticFiles(directory=PUBLIC_DIR), name="assets")
