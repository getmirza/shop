"""Price coin packages from the live dollar rate when they are bought."""

from collections.abc import Iterable
from decimal import Decimal

from apps.product.schemas import ItemType
from utils.fx import CoinRate, coin_rate

COIN_ASSET = "coin"
# Catalog test packs keep the price they were created with.
_FIXED_PRICE_FLAGS = ("test", "test_pack", "public_test_pack")


def coin_quota(item: object) -> Decimal | None:
    """Coins in a rial-priced coin package, or None when its price stays fixed."""
    meta = item.meta_data or {}
    if (
        item.item_type != ItemType.saas_package
        or str(item.currency).upper() != "IRR"
        or not item.bundles
        # Invoice settlements are priced when the checkout is created.
        or meta.get("invoice_id")
        or any(meta.get(flag) is True for flag in _FIXED_PRICE_FLAGS)
    ):
        return None
    credit = _credit_coins(meta)
    if credit is not None:
        return credit
    total = Decimal(0)
    for bundle in item.bundles:
        if bundle.get("asset") != COIN_ASSET:
            return None
        total += Decimal(str(bundle["quota"]))
    # Bonus coins are a gift inside the bundle: only the paid coins are priced.
    total -= _bonus_coins(meta)
    return total if total > 0 else None


def _credit_coins(meta: dict) -> Decimal | None:
    """Coins the keyboard's custom credit is worth (price only; it delivers minutes)."""
    try:
        coins = Decimal(str(meta["credit_coins"]))
    except (KeyError, ArithmeticError):
        return None
    return coins if coins.is_finite() and coins > 0 else None


def _bonus_coins(meta: dict) -> Decimal:
    try:
        bonus = Decimal(str(meta.get("bonus_coins") or 0))
    except ArithmeticError:
        return Decimal(0)
    return bonus if bonus.is_finite() and bonus > 0 else Decimal(0)


def apply_coin_rate(item: object, quota: Decimal, rate: CoinRate) -> None:
    item.unit_price = rate.irr_price(quota)
    item.meta_data = {
        **(item.meta_data or {}),
        "usd_irr_rate": str(rate.usd_irr),
        "coin_usd": str(rate.coin_usd),
    }


async def reprice_coin_items(items: Iterable[object]) -> None:
    """Set each coin package's price to coins x coin value x dollar rate."""
    quotas = [(item, coin_quota(item)) for item in items]
    quotas = [(item, quota) for item, quota in quotas if quota is not None]
    if not quotas:
        return
    rate = await coin_rate()
    for item, quota in quotas:
        apply_coin_rate(item, quota, rate)
