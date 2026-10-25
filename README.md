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
