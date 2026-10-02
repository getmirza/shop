"""Daily public coin catalog repricing from a verified USD/Toman quote."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from apps.product.models import Product

logger = logging.getLogger(__name__)

USD_TOMAN_RATE_URL = os.getenv(
    "USD_TOMAN_RATE_URL", "https://rates.muchtoman.com/rates"
)
USD_TOMAN_RATE_SOURCE = "muchtoman"
SHOP_CATALOG_TENANT = os.getenv("SHOP_CATALOG_TENANT", "")
TEHRAN = ZoneInfo("Asia/Tehran")
MAX_RATE_AGE = timedelta(hours=36)
MAX_FUTURE_SKEW = timedelta(minutes=5)
MIN_CHANGE_RATIO = Decimal("0.05")
PRICE_QUANTUM_IRR = Decimal("1E3")


def _positive_decimal(value: object, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid {label}") from exc
    if not result.is_finite() or result <= 0:
        raise ValueError(f"Invalid {label}")
    return result


def round_to_significant_digits(value: Decimal, digits: int) -> Decimal:
    """Round a positive decimal with explicit half-up significant-digit rules."""
    if digits < 1:
        raise ValueError("digits must be positive")
    value = _positive_decimal(value, "exchange rate")
    quantum = Decimal(1).scaleb(value.adjusted() - digits + 1)
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def parse_usd_toman_rate(
    payload: dict[str, Any], *, now: datetime | None = None
) -> tuple[Decimal, datetime]:
    """Validate the API quote, source status, and publication timestamp."""
    try:
        rate = _positive_decimal(payload["toman"]["usd"], "USD/Toman rate")
        raw_timestamp = payload["updatedAt"]
        timestamp_ms = int(raw_timestamp)
        as_of = datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC)
        source_status = str(payload["sources"]["fiat_gold_coins"])
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise ValueError("Incomplete USD/Toman rate response") from exc

    if not source_status.lower().startswith("ok"):
        raise ValueError(f"USD/Toman fiat source is not healthy: {source_status}")

    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        raise ValueError("Reference time must be timezone-aware")
    reference = reference.astimezone(UTC)
    age = reference - as_of
    if age < -MAX_FUTURE_SKEW:
        raise ValueError("USD/Toman rate timestamp is in the future")
    if age > MAX_RATE_AGE:
        raise ValueError("USD/Toman rate timestamp is stale")

    return round_to_significant_digits(rate, 2), as_of


def has_material_fx_change(previous_rate: Decimal, current_rate: Decimal) -> bool:
    """Return true only when the rounded rate moved strictly more than five percent."""
    previous = _positive_decimal(previous_rate, "previous USD/Toman rate")
    current = _positive_decimal(current_rate, "current USD/Toman rate")
    return abs(current - previous) / previous > MIN_CHANGE_RATIO


def scale_irr_price(
    unit_price: Decimal, previous_rate: Decimal, current_rate: Decimal
) -> Decimal:
    """Keep each package's existing relative price and discount at the new FX rate."""
    price = _positive_decimal(unit_price, "catalog price")
    previous = _positive_decimal(previous_rate, "previous USD/Toman rate")
    current = _positive_decimal(current_rate, "current USD/Toman rate")
    return (price * current / previous).quantize(
        PRICE_QUANTUM_IRR, rounding=ROUND_HALF_UP
    )


def reprice_catalog_product(
    product: Product, *, rate: Decimal, as_of: datetime
) -> bool:
    """Update one eligible catalog package; test packs retain their fixed price."""
    metadata = dict(product.meta_data or {})
    if (
        metadata.get("catalog") is not True
        or metadata.get("hidden") is True
        or metadata.get("test") is True
        or metadata.get("test_pack") is True
        or metadata.get("public_test_pack") is True
    ):
        return False

    previous_value = metadata.get("usd_irt")
    if previous_value is None:
        return False
    previous_rate = _positive_decimal(previous_value, "product USD/Toman baseline")
    current_rate = _positive_decimal(rate, "current USD/Toman rate")
    previous_as_of = metadata.get("usd_irt_updated_at")
    if previous_as_of:
        try:
            last_applied_at = datetime.fromisoformat(str(previous_as_of))
        except ValueError as exc:
            raise ValueError("Invalid product USD/Toman timestamp") from exc
        if last_applied_at.tzinfo is None:
            raise ValueError("Product USD/Toman timestamp must be timezone-aware")
        if as_of.astimezone(UTC) <= last_applied_at.astimezone(UTC):
            return False
    if not has_material_fx_change(previous_rate, current_rate):
        return False

    product.unit_price = scale_irr_price(
        product.unit_price, previous_rate, current_rate
    )
    metadata["usd_irt"] = format(current_rate, "f")
    metadata["usd_irt_updated_at"] = as_of.astimezone(UTC).isoformat()
    metadata["usd_irt_source"] = USD_TOMAN_RATE_SOURCE
    product.meta_data = metadata
    return True


async def persist_repriced_product(
    product: Product,
    *,
    previous_price: Decimal,
    previous_rate: str,
    previous_timestamp: str | None,
    as_of: datetime,
) -> bool:
    """Update price fields only if the observed catalog state remains current."""
    metadata = product.meta_data or {}
    conditions: dict[str, object] = {
        "_id": product.id,
        "status": "active",
        "is_deleted": False,
        "meta_data.catalog": True,
        "meta_data.hidden": {"$ne": True},
        "meta_data.test": {"$ne": True},
        "meta_data.test_pack": {"$ne": True},
        "meta_data.public_test_pack": {"$ne": True},
        "meta_data.usd_irt": previous_rate,
        "unit_price": format(previous_price, "f"),
    }
    if previous_timestamp:
        conditions["meta_data.usd_irt_updated_at"] = previous_timestamp
    else:
        conditions["meta_data.usd_irt_updated_at"] = {"$exists": False}

    result = await Product.get_pymongo_collection().update_one(
        conditions,
        {
            "$set": {
                "unit_price": format(product.unit_price, "f"),
                "meta_data.usd_irt": metadata["usd_irt"],
                "meta_data.usd_irt_updated_at": as_of.astimezone(UTC).isoformat(),
                "meta_data.usd_irt_source": USD_TOMAN_RATE_SOURCE,
                "updated_at": datetime.now(UTC),
            }
        },
    )
    return result.modified_count == 1


async def fetch_usd_toman_rate() -> tuple[Decimal, datetime]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; MirzaShopPricing/1.0)",
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(12), headers=headers) as client:
        response = await client.get(USD_TOMAN_RATE_URL)
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        raise TypeError("USD/Toman API returned a non-object response")
    return parse_usd_toman_rate(payload)


async def refresh_public_coin_catalog() -> dict[str, int | str]:
    """Reprice eligible public SaaS packs, preserving prices if the feed is invalid."""
    if not SHOP_CATALOG_TENANT:
        raise ValueError("SHOP_CATALOG_TENANT must be set for catalog repricing")

    rate, as_of = await fetch_usd_toman_rate()
    products = await Product.find(
        {
            "tenant_id": SHOP_CATALOG_TENANT,
            "status": "active",
            "is_deleted": False,
            "item_type": "saas_package",
            "meta_data.catalog": True,
            "meta_data.hidden": {"$ne": True},
            "meta_data.test": {"$ne": True},
            "meta_data.test_pack": {"$ne": True},
            "meta_data.public_test_pack": {"$ne": True},
            "meta_data.usd_irt": {"$exists": True},
        }
    ).to_list()

    updated = 0
    unchanged = 0
    for product in products:
        original_price = product.unit_price
        original_metadata = dict(product.meta_data or {})
        previous_rate = original_metadata.get("usd_irt")
        if reprice_catalog_product(product, rate=rate, as_of=as_of):
            saved = await persist_repriced_product(
                product,
                previous_price=original_price,
                previous_rate=str(previous_rate),
                previous_timestamp=original_metadata.get("usd_irt_updated_at"),
                as_of=as_of,
            )
            if saved:
                updated += 1
            else:
                unchanged += 1
        else:
            unchanged += 1

    logger.info(
        "catalog_pricing.refresh.complete source=%s rate_toman=%s as_of=%s "
        "updated=%s unchanged=%s",
        USD_TOMAN_RATE_SOURCE,
        rate,
        as_of.isoformat(),
        updated,
        unchanged,
    )
    return {
        "rate_toman": format(rate, "f"),
        "updated": updated,
        "unchanged": unchanged,
    }


async def run_catalog_pricing_refresh() -> None:
    try:
        await refresh_public_coin_catalog()
    except Exception:
        logger.exception("catalog_pricing.refresh.failed")


def create_catalog_pricing_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=TEHRAN)
    scheduler.add_job(
        run_catalog_pricing_refresh,
        trigger="cron",
        hour=12,
        minute=0,
        id="refresh-public-coin-catalog-prices",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=12 * 60 * 60,
    )
    scheduler.add_job(
        run_catalog_pricing_refresh,
        trigger="date",
        run_date=datetime.now(TEHRAN) + timedelta(seconds=2),
        id="initial-public-coin-catalog-price-refresh",
        replace_existing=True,
        max_instances=1,
    )
    return scheduler
