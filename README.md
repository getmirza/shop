# Universal Finance as a Service (UFaaS)

## Overview
Finance as a Service provides a comprehensive suite of financial service integrations tailored for businesses wanting to offer diverse payment solutions to their customers. This projects supports multiple payment models including one-time payments, wallet-based transactions, subscriptions, metered services with expiry, and pay-as-you-go options.

## Features
- One-Time Payment: Ideal for e-commerce platforms looking to facilitate immediate, single transactions.
- Wallet-Based System: Users can pre-load funds into a digital wallet for seamless microtransactions.
- Subscription Model: Enable recurring billing cycles for services or products on a regular basis.
- Metered Services: Charge users based on usage with an expiration feature for unused services.
- Pay As You Go: Flexible payments based on the usage of services or products in real time.

## Getting Started
### Prerequisites
- Python 3.8 or higher
- API keys (obtained from your UFaaS account)

### Installation
Install the UFaaS SDK using pip:

```bash
pip install ufaas
```
## Configuration
Import and configure the SDK with your API credentials:

```python
from ufaas import ufaas


# Initialize the SDK
faas = ufaas(api_key='your_api_key_here')
```

## Usage
Below are the sample usages for each financial service model:

### One-Time Payment
```python
faas.one_time_payment(amount=100.00, currency='USD', customer_id='cust123')
```

### Wallet-Based Transactions
```python
faas.load_wallet(user_id='user456', amount=150.00)
faas.wallet_transaction(user_id='user456', transaction_amount=20.00)
```

### Subscription
```python
faas.create_subscription(plan_id='plan789', customer_id='cust123')
```

### Metered Service with Expiry
```python
faas.record_usage(user_id='user456', service_id='serv987', usage_amount=5)
faas.set_expiration(user_id='user456', service_id='serv987', expire_after='30 days')
```

### Pay As You Go
```python
faas.pay_as_you_go(user_id='user456', service_used='data', amount_used=10)
```

## Support
For support, please contact our helpdesk at support@ufaas.io or visit our documentation at ufaas.io/docs.

## Contributing
We welcome contributions from the community. If you wish to contribute to the SDK, please review our contribution guidelines and open a pull request.

## License
Distributed under the Apache 2.0 License. See LICENSE for more information.
## Gateway payment settlement and reconciler

Zibal and PayPing purchases settle through one path,
`apps/purchase/settlement.py`, used by both the payment callback
(`/purchases/{uid}/verify`) and the background reconciler
(`apps/purchase/reconciler.py`):

1. the purchase becomes `SUCCESS` once (atomic update on its status), with
   `ledger_status` and `delivery_status` set to `pending`;
2. one Accounting compound proposal, idempotency key `shop-purchase:<uid>`,
   records the gateway receipt (treasury -> buyer) and the purchase
   (buyer -> shop wallet);
3. the basket is delivered once; each SaaS enrollment carries the key
   `shop:<purchase>:<item>`.

Steps 2 and 3 are retried until they succeed. Every change appends
`{from, to, reason, gateway_code, source, trace_id, at}` to
`Purchase.transitions`. Free, crypto and other-gateway purchases keep the
previous path. Purchases settled before this change (`ledger_status` unset)
are never charged again automatically.

The reconciler runs every `SHOP_RECONCILER_INTERVAL_SECONDS`. It asks the
adapters' internal `reconcile` endpoints about purchases open for longer than
`SHOP_RECONCILER_MIN_AGE_MINUTES`, completes paid purchases whose ledger or
delivery step is pending, expires unstarted purchases, and flags a purchase
still unresolved after `SHOP_RECONCILER_REVIEW_AFTER_HOURS` as
`reconcile_state=manual_review` without guessing its status. Metrics for
Prometheus are served at `/api/shop/v1/reconciler/metrics` to in-network
requests only (requests relayed by Traefik are refused).

`scripts/report_unrecorded_gateway_payments.py` is a read-only report of
successful gateway payments missing from the ledger and of adapter payments
that Shop never completed.

## Cafe Bazaar keyboard subscriptions

The Bazaar build of the keyboard sells three 30-day auto-renewing
subscriptions of online dictation (`apps/bazaar/catalog.py`):
`dictation_1h_monthly` (3,600 s), `dictation_5h_monthly` (18,000 s) and
`dictation_10h_monthly` (36,000 s). The SKU ids must match the Bazaar panel.

- `POST /stores/bazaar/subscriptions` `{sku, purchase_token}` (the user's
  token): after a purchase and on restore; safe to repeat. Shop asks Bazaar
  (`GET {BAZAAR_API_BASE}/applications/{package}/subscriptions/{sku}/purchases/{token}/`,
  header `CAFEBAZAAR-PISHKHAN-API-SECRET`). A subscription still inside its
  period grants a saas enrollment of `dictation_seconds` that ends with the
  period. Answers: 200 `{status, valid_until, auto_renewing, ...}`; 402
  `purchase_not_found`; 409 `purchase_taken` (the token belongs to another
  account; the first sender owns it); 400 `unknown_product` /
  `product_mismatch`; 503 `bazaar_unavailable` / `bazaar_not_configured`
  (the app sends it again). When Bazaar confirmed but saas refused the grant,
  the purchase is saved as due and the renewal job grants it on its next pass.
- **Once per period.** The enrollment key is
  `bazaar:<purchase token>:<period end ms>`; saas returns the same enrollment
  for a repeated key.
- **Renewal job** (`apps/bazaar/renewal.py`, every
  `BAZAAR_RENEWAL_INTERVAL_SECONDS`): asks Bazaar again 6 h before a period
  ends, then every 15 min until 1 h after it, then every 2 h. A later end is a
  new period and is granted. Not renewed 3 days after the end (or renewal
  turned off and the end passed): `expired`. Bazaar no longer knows the
  purchase: `revoked`. Granted seconds are never taken back. Failed checks
  back off (5 min doubling, at most 1 h). Off without
  `BAZAAR_PISHKHAN_API_SECRET`.
- **Logs:** `bazaar.subscription_recorded`, `bazaar.period_granted`,
  `bazaar.verify_failed`, `bazaar.purchase_taken`, `bazaar.check_failed`,
  `bazaar.subscription_expired`, `bazaar.subscription_revoked`,
  `bazaar.renewal_pass`. Records: MongoDB collection `bazaar_subscriptions`
  (one per purchase token, with its periods and enrollment ids).
- **Known limits.** Bazaar's subscription answer carries no developer
  payload, so a token is bound to the first account that sends it. A refund
  does not remove seconds already granted. This lives in Shop for now; the
  store plan names a separate Bazaar gateway service, which this module can
  move into unchanged.

## Myket keyboard packs

The Myket build sells the same three keyboard dictation packs as consumable
products. After a successful purchase, the app calls
`POST /stores/myket/purchases` with `{sku, purchase_token}`, then consumes the
product in Myket. Each verified purchase token creates one 30-day saas
enrollment of `dictation_seconds`; retries use the same `myket:<token>`
idempotency key and never grant a second enrollment.

Responses use 402 for a missing, invalid, or expired purchase; 409 when the
token already belongs to another user; 400 for an unknown or mismatched SKU;
and 503 when Myket, configuration, or the saas grant is unavailable. Logs use
`myket.purchase verified`, `myket.purchase refused`, and
`myket.purchase failed`, with only the last six token characters. Configure
`MYKET_ACCESS_TOKEN` only in the server environment, plus
`MYKET_PACKAGE_NAME`, `MYKET_API_BASE`, and optional JSON `MYKET_SKU_MAP`.

