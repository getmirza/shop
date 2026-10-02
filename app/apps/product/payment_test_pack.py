"""Definition for the public payment-flow test package."""

from __future__ import annotations

PAYMENT_TEST_PACK = {
    "uid": "01a0fa1b-031c-74a6-ae3c-6de400b54b4d",
    "tenant_id": "0197f464-46c8-72a1-8b23-0819b8622a0c",
    "user_id": "0197f464-46e0-7392-a54f-b08f07be6926",
    "name": "۱۰ سکه (تست پرداخت)",  # ruff: ignore[ambiguous-unicode-character-string]
    "description": "بستهٔ تست برای بررسی فرایند پرداخت؛ ۱۰ سکه",  # ruff: ignore[ambiguous-unicode-character-string]
    "unit_price": "50000",
    "currency": "IRR",
    "item_type": "saas_package",
    "plan_duration": 365,
    "bundles": [{"asset": "coin", "quota": "10", "order": 1}],
    "status": "active",
    "is_deleted": False,
    "meta_data": {
        "catalog": True,
        "sort": 0,
        "public_test_pack": True,
        "coin_usd": "0",
    },
}
