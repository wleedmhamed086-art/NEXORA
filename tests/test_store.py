from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient
import main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(main, "ADMIN_API_KEY", "test-admin-secret")
    with TestClient(main.app) as test_client:
        yield test_client


def add_product(client, price="19.99"):
    response = client.post(
        "/api/admin/products",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={
            "name": "Starter Template",
            "description": "A downloadable starter resource.",
            "category": "digital",
            "product_type": "digital",
            "price": price,
            "currency": "USD",
            "supplier": "manual",
            "active": True,
        },
    )
    assert response.status_code == 201
    return response.json()["product"]


def place_order(client, product_id, key="order-key-001"):
    return client.post(
        "/api/orders",
        headers={"Idempotency-Key": key},
        json={
            "customer_email": "buyer@example.com",
            "customer_name": "Buyer",
            "items": [{"product_id": product_id, "quantity": 2}],
        },
    )


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["service"] == "NEXORA"


def test_order_uses_server_price_and_idempotency(client):
    product = add_product(client, "19.99")
    first = place_order(client, product["id"])
    second = place_order(client, product["id"])
    assert first.status_code == 201
    assert first.json()["order"]["total"] == "39.98"
    assert second.json()["replayed"] is True
    assert second.json()["order"]["reference"] == first.json()["order"]["reference"]


def test_payment_required_before_delivery_and_customer_tracking(client):
    product = add_product(client)
    order = place_order(client, product["id"], "order-key-002").json()["order"]
    ref = order["reference"]

    blocked = client.post(
        f"/api/admin/orders/{ref}/deliver",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={"content": "https://files.example/download"},
    )
    assert blocked.status_code == 409

    manual_payment = client.post(
        f"/api/admin/orders/{ref}/confirm-payment",
        headers={"X-Admin-Key": "test-admin-secret"},
    )
    assert manual_payment.status_code == 404

    delivered = client.post(
        f"/api/admin/orders/{ref}/deliver",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={"content": "Download instructions"},
    )
    assert delivered.status_code == 409

    tracked = client.get(f"/api/orders/{ref}", params={"email": "buyer@example.com"})
    assert tracked.status_code == 200
    assert tracked.json()["delivery"] is None


def test_admin_closed_without_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "closed.db"))
    monkeypatch.setattr(main, "ADMIN_API_KEY", "")
    with TestClient(main.app) as test_client:
        assert test_client.get("/api/admin/orders").status_code == 503


def test_storefront_and_admin_pages(client):
    assert client.get("/").status_code == 200
    assert client.get("/admin").status_code == 200


def test_idempotency_key_cannot_be_reused_for_different_order(client):
    product = add_product(client, "12.00")
    first = place_order(client, product["id"], "same-key")
    assert first.status_code == 201
    changed = client.post(
        "/api/orders",
        headers={"Idempotency-Key": "same-key"},
        json={
            "customer_email": "different@example.com",
            "items": [{"product_id": product["id"], "quantity": 1}],
        },
    )
    assert changed.status_code == 409


def test_catalog_is_usd_only(client):
    response = client.post(
        "/api/admin/products",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={
            "name": "Euro Resource",
            "category": "digital",
            "price": "9.00",
            "currency": "EUR",
            "active": True,
        },
    )
    assert response.status_code == 422


def test_game_topup_and_transferable_account_categories(client):
    headers = {"X-Admin-Key": "test-admin-secret"}
    for category, product_type, name in [
        ("game_topups", "game_topup", "PUBG UC Top-up"),
        ("game_services", "game_service", "Gaming Coaching"),
        ("transferable_accounts", "transferable_account", "Approved Software Account"),
    ]:
        response = client.post(
            "/api/admin/products",
            headers=headers,
            json={
                "name": name,
                "category": category,
                "product_type": product_type,
                "price": "5.00",
                "currency": "USD",
                "active": True,
            },
        )
        assert response.status_code == 201
        assert response.json()["product"]["category"] == category

def test_scarabpay_checkout_requires_gateway_configuration(client, monkeypatch):
    monkeypatch.delenv("SCARABPAY_PAYMENT_API_KEY", raising=False)
    product = add_product(client)
    order = place_order(client, product["id"], "checkout-not-configured").json()["order"]
    response = client.post(
        f"/api/orders/{order['reference']}/checkout",
        json={"customer_email": "buyer@example.com"},
    )
    assert response.status_code == 503


def test_payment_webhook_rejects_invalid_signature(client, monkeypatch):
    monkeypatch.setenv("SCARABPAY_PAYMENT_WEBHOOK_SECRET", "test-webhook-secret")
    response = client.post(
        "/api/payments/scarabpay/webhook",
        content=b'{"id":"evt_1","event":"invoice.paid","data":{"order_id":"NX-123","status":"paid","paid_amount":"1.00"}}',
        headers={
            "X-ScarabPay-Delivery": "evt_1",
            "X-ScarabPay-Signature": f"t={int(__import__('time').time())},v1=invalid",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 400


def test_fraud_review_order_cannot_start_checkout(client):
    product = add_product(client, "300.00")
    headers = {"Idempotency-Key": "fraud-review-order"}
    response = client.post(
        "/api/orders",
        headers=headers,
        json={
            "customer_email": "highvalue@example.com",
            "items": [{"product_id": product["id"], "quantity": 5}],
        },
    )
    assert response.status_code == 201
    order = response.json()["order"]
    assert order["status"] == "fraud_review"
    checkout = client.post(
        f"/api/orders/{order['reference']}/checkout",
        json={"customer_email": "highvalue@example.com"},
    )
    assert checkout.status_code == 503 or checkout.status_code == 409


def test_fraud_review_requires_reason_and_records_decision(client):
    product = add_product(client, "300.00")
    response = client.post(
        "/api/orders",
        headers={"Idempotency-Key": "fraud-review-decision"},
        json={
            "customer_email": "review@example.com",
            "items": [{"product_id": product["id"], "quantity": 5}],
        },
    )
    order = response.json()["order"]
    assert order["status"] == "fraud_review"

    missing_reason = client.post(
        f"/api/admin/orders/{order['reference']}/fraud-review",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={"decision": "approve", "reason": ""},
    )
    assert missing_reason.status_code == 422

    approved = client.post(
        f"/api/admin/orders/{order['reference']}/fraud-review",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={"decision": "approve", "reason": "Customer identity verified by support."},
    )
    assert approved.status_code == 200
    assert approved.json()["order"]["status"] == "awaiting_payment"


def test_fraud_review_order_cannot_be_delivered_even_if_paid(client):
    product = add_product(client, "300.00")
    response = client.post(
        "/api/orders",
        headers={"Idempotency-Key": "fraud-review-delivery"},
        json={
            "customer_email": "hold@example.com",
            "items": [{"product_id": product["id"], "quantity": 5}],
        },
    )
    order = response.json()["order"]
    with main.db() as conn:
        conn.execute(
            "UPDATE orders SET payment_status='paid' WHERE reference=?",
            (order["reference"],),
        )
    delivered = client.post(
        f"/api/admin/orders/{order['reference']}/deliver",
        headers={"X-Admin-Key": "test-admin-secret"},
        json={"content": "https://files.example/download"},
    )
    assert delivered.status_code == 409
