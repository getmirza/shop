"""Dollar-rate rounding and coin pricing used when a package is bought."""

from decimal import Decimal

import httpx
import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from utils import fx


@pytest.mark.parametrize(
    ("rate", "expected"),
    [
        ("2670500", "2700000"),
        ("2649999", "2600000"),
        ("2650000", "2700000"),
        ("99999", "100000"),
        ("950", "950"),
        ("0.0123456", "0.012"),
    ],
)
def test_round_significant_keeps_two_digits(rate: str, expected: str) -> None:
    assert fx.round_significant(Decimal(rate)) == Decimal(expected)


def test_amounts_serialize_as_plain_digits_not_exponents() -> None:
    rate = fx.CoinRate(
        usd_irr=fx.round_significant(Decimal("2670500")), coin_usd=Decimal("0.01")
    )
    assert str(rate.usd_irr) == "2700000"
    assert str(rate.irr_price(Decimal(100))) == "2700000"
    assert str(rate.irr_price(Decimal(1200))) == "32400000"
    assert "E" not in format(rate.irr_price(Decimal("2.5")), "")


def test_round_significant_rejects_non_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        fx.round_significant(Decimal(0))


def test_irr_price_is_whole_toman() -> None:
    rate = fx.CoinRate(usd_irr=Decimal("2700000"), coin_usd=Decimal("0.01"))
    assert rate.irr_price(Decimal(100)) == Decimal("2700000")
    assert rate.irr_price(Decimal("2.5")) == Decimal("67500")
    # 0.0003 coins = 8.1 rials -> rounded to the nearest multiple of 10
    assert rate.irr_price(Decimal("0.0003")) == Decimal("10")


def test_irr_price_rejects_amounts_that_round_to_zero() -> None:
    rate = fx.CoinRate(usd_irr=Decimal("2700000"), coin_usd=Decimal("0.01"))
    with pytest.raises(BaseHTTPException) as exc_info:
        rate.irr_price(Decimal("0.00001"))
    assert exc_info.value.error_code == "amount_too_small"


def _serve(monkeypatch: pytest.MonkeyPatch, handler: object) -> None:
    real_client = httpx.AsyncClient

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(fx.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_coin_rate_reads_rate_book_and_rounds_dollar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/rates")
        return httpx.Response(
            200,
            json={
                "pairs": [
                    {"base": "COIN", "quote": "USD", "rate": "0.01"},
                    {"base": "USD", "quote": "IRR", "rate": "2670500"},
                ]
            },
        )

    _serve(monkeypatch, handler)
    rate = await fx.coin_rate()
    assert rate.usd_irr == Decimal("2700000")
    assert rate.coin_usd == Decimal("0.01")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, json={"pairs": []}),
        httpx.Response(200, json={"unexpected": True}),
        httpx.Response(200, text="not json"),
    ],
)
async def test_coin_rate_fails_closed_when_rate_unavailable(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response
) -> None:
    _serve(monkeypatch, lambda request: response)
    with pytest.raises(BaseHTTPException) as exc_info:
        await fx.coin_rate()
    assert exc_info.value.status_code == 503
    assert exc_info.value.error_code == "usd_rate_unavailable"
