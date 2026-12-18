# NEXORA — Cloudflare Workers + D1

The Cloudflare runtime is a native JavaScript Worker backed by D1. The existing FastAPI application uses synchronous DB-API operations, which do not map directly to the asynchronous D1 binding. This Worker provides the Cloudflare API runtime without pretending that the synchronous Python database layer can run unchanged.

## Local development

Requirements: Node.js 20+ and npm.

```bash
npm install
npx wrangler d1 migrations apply nexora-db --local
npm run dev
```

Local development uses Wrangler's local D1 database. Cloudflare login is only needed for remote account operations.

## Create the D1 database

```bash
npx wrangler d1 create nexora-db
```

Copy the database ID returned by Wrangler into wrangler.jsonc, replacing the placeholder. Then apply the schema:

```bash
npx wrangler d1 migrations apply nexora-db --remote
```

Do not apply remote migrations until the correct Cloudflare account and database are selected.

## Configure secrets

Use Cloudflare dashboard secrets or Wrangler:

```bash
npx wrangler secret put NEXORA_ADMIN_API_KEY
npx wrangler secret put SCARABPAY_PAYMENT_API_KEY
npx wrangler secret put SCARABPAY_PAYMENT_WEBHOOK_SECRET
npx wrangler secret put SCARABPAY_API_TOKEN
```

The last secret is optional and belongs to the separate Gift Merchants supplier API. Never reuse it as the customer-payment key. Begin with ScarabPay Sandbox credentials. Never commit secrets or paste them into chat.

Set SCARABPAY_PAYMENT_RETURN_URL only after the public Worker URL and return flow are confirmed.

## Deployment

```bash
npm run deploy
```

Cloudflare can assign a workers.dev hostname if enabled for the account. ScarabPay must separately accept and verify that exact hostname before relying on Website Payments.

## Worker routes

- Public catalogue, categories and health.
- Order creation with server-side pricing, idempotency, and customer tracking.
- Admin product listing/creation/update, order listing, payment confirmation, delivery and audit history.
- ScarabPay USD invoice checkout and HMAC/timestamp-verified payment webhook.
- Separate, read-only Gift Merchants supplier status/account/catalogue checks.
- Existing public storefront and admin HTML served as Workers Static Assets.


## Free-plan boundaries

Cloudflare's current Free limits include 100,000 Worker requests per day. D1 Free currently includes 5 million rows read per day, 100,000 rows written per day, 500 MB per database and 5 GB aggregate storage per account. D1 Free allows up to 50 read-query subrequests per Worker invocation; batched statements count as one query for that limit. If daily D1 read/write limits are exceeded, database queries stop working until the daily reset. These are usage limits, not a guarantee of unlimited free production hosting. Review Cloudflare's current pricing and limits before launch.

## Release gates

This is a Cloudflare implementation branch, not proof of a deployed or production-tested store. Before live payments:
1. Run local D1 migrations and the Worker.
2. Test catalogue, order creation, idempotency, tracking, admin authentication and fulfilment.
3. Test ScarabPay Sandbox invoice and signed webhook, including duplicates, stale signatures, wrong amount and key mode.
4. Confirm the public hostname with ScarabPay and configure the webhook URL.
5. Review rate limiting, admin key rotation, privacy, refunds, support and fulfilment policies.

Gift Merchants automatic ordering is deliberately disabled until its order API contract and fulfilment lifecycle are verified. The original FastAPI app remains for local development and the existing PostgreSQL path.
