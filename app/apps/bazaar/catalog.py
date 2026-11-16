"""
The keyboard's Bazaar subscription products (owner, 2026-11-16).

The SKU ids must match the products in the Bazaar panel exactly; Bazaar never
lets a SKU change after it is made. Each is a 30-day auto-renewing
subscription. Every paid period grants its seconds until the period ends.
"""

from dataclasses import dataclass
from decimal import Decimal

ASSET = "dictation_seconds"


@dataclass(frozen=True)
class Plan:
    sku: str
    seconds: int
    price_irr: Decimal


PLANS: dict[str, Plan] = {
    plan.sku: plan
    for plan in (
        Plan("dictation_1h_monthly", 3600, Decimal(990_000)),
        Plan("dictation_5h_monthly", 18000, Decimal(1_990_000)),
        Plan("dictation_10h_monthly", 36000, Decimal(3_490_000)),
    )
}
