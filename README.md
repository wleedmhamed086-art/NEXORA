# NEXORA

**Global Digital Products & Services**  
*Your Digital World. One Marketplace.*

NEXORA is a bilingual Arabic/English storefront and commerce backend for digital products, creative services and AI solutions.

## Implemented foundation

- Responsive storefront with language switching, category filters, search and cart.
- Public catalogue API and server-side price calculation.
- Guest order creation with unique references and idempotency protection.
- USD-only product catalogue and checkout pricing.
- Database adapter supports local SQLite and managed PostgreSQL through `DATABASE_URL`; PostgreSQL uses psycopg and server-side parameterized queries.
- Admin-protected product creation, order review, manual payment confirmation, delivery recording and audit log.
- ScarabPay supplier catalogue read-only connectivity using a separate server-side credential.
- ScarabPay customer checkout invoice creation and HMAC-verified payment webhook handling, using a separate payment API key and webhook secret.
- Supplier purchasing is deliberately disabled. ScarabPay is a supplier, not the customer payment gateway.

## Local development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
uvicorn main:app --reload --env-file .env
```

Open http://127.0.0.1:8000. The admin workspace is at /admin. API documentation: /api/docs.

Set a strong NEXORA_ADMIN_API_KEY before using the /admin workspace or protected API routes. The admin key is entered at connection time and held only in page memory; send it in the X-Admin-Key header. Never commit real credentials or embed them in the storefront.

Run the automated tests with `pip install -e .[dev]` followed by `pytest`.

## Catalogue policy\n\nThe catalogue supports `digital`, `services`, `ai`, `game_topups`, `game_services`, and `transferable_accounts`. Prices are USD-only. Game top-ups and gift cards must come from authorized suppliers. Gaming services must comply with the game publisher rules. Account listings are permitted only when the account provider explicitly allows transfer; personal financial/payment accounts, accounts registered to another person, stolen accounts, and game accounts whose terms prohibit sale or transfer must not be listed. PUBG account sales are excluded; authorized PUBG UC top-ups may be listed where the supplier is approved.\n\n## Production requirements

SQLite is intended for local evaluation only. For production, configure a managed PostgreSQL connection in `DATABASE_URL` (with TLS/SSL as required by the provider). The application creates its initial tables on startup; a versioned migration system and a tested backup/restore procedure are still required before production orders. ScarabPay is the selected customer payment gateway. Configure `SCARABPAY_PAYMENT_API_KEY` and `SCARABPAY_PAYMENT_WEBHOOK_SECRET` to enable USD checkout invoices and signed payment confirmations. The webhook is the authority for marking orders paid; browser redirects are not treated as proof of payment. Payment amounts are USD-only until currency conversion and settlement rules are explicitly implemented.

The customer-payment API is separate from the Gift Merchants supplier API. Customer checkout uses `POST /pay/api/v1/invoices`, and the webhook at `/api/payments/scarabpay/webhook` verifies the raw-body HMAC signature and delivery id before marking an order paid. The Gift Merchants integration remains read-only (`GET /me` and `GET /products`); supplier purchases are still disabled. Do not reuse the payment API key as the supplier API token.

Before launch: add versioned database migrations and backup/restore validation, add authentication and role management, configure and verify the ScarabPay project and live credentials, verify supplier order contracts, add rate limiting and email notifications, and run deployment/security tests. Test the complete invoice/webhook lifecycle with a sandbox key before accepting live payments.
