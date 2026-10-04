"""Coin price in rials, from the live dollar rate at purchase time."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

import httpx
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from server.config import Settings

RATE_SIGNIFICANT_DIGITS = 2
# IPGs settle in whole toman, so rial amounts must be multiples of 10.
_RIAL_STEP = Decimal(10)


def round_significant(
    value: Decimal, digits: int = RATE_SIGNIFICANT_DIGITS
) -> Decimal:
    """Round half up to ``digits`` significant digits (2670500 -> 2700000)."""
    if value <= 0:
        raise ValueError("value must be positive")
    quantum = Decimal(1).scaleb(value.adjusted() - digits + 1)
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    # 2.7E+6 is equal to 2700000 but serializes differently; keep plain digits.
    return rounded.quantize(Decimal(1)) if rounded.as_tuple().exponent > 0 else rounded


@dataclass(frozen=True, slots=True)
class CoinRate:
    usd_irr: Decimal
    coin_usd: Decimal

    def irr_price(self, coins: Decimal) -> Decimal:
        """Rial price of ``coins``, rounded to whole toman."""
        rials = coins * self.coin_usd * self.usd_irr
        price = ((rials / _RIAL_STEP).to_integral_value(ROUND_HALF_UP) * _RIAL_STEP)
        price = price.quantize(Decimal(1))
        if price <= 0:
            raise BaseHTTPException(
                400, "amount_too_small", "The amount is too small to charge"
            )
        return price


def _pair_rate(pairs: list[dict], base: str, quote: str) -> Decimal:
    for pair in pairs:
        if pair["base"] == base and pair["quote"] == quote:
            return Decimal(str(pair["rate"]))
    raise KeyError(f"{base}/{quote}")


async def coin_rate() -> CoinRate:
    """Live USD/IRR (two significant digits) and coin value from the IPG rate book."""
    unavailable = BaseHTTPException(
        503, "usd_rate_unavailable", "Could not resolve the USD rate"
    )
    try:
        async with httpx.AsyncClient(
            base_url=Settings.crypto_ipg_url.rstrip("/"), timeout=10
        ) as client:
            response = await client.get("/rates")
            response.raise_for_status()
        pairs = response.json()["pairs"]
        return CoinRate(
            usd_irr=round_significant(_pair_rate(pairs, "USD", "IRR")),
            coin_usd=_pair_rate(pairs, "COIN", "USD"),
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise unavailable from exc
