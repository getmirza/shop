"""Coin packages are priced from the dollar rate when they are bought."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from apps.basket import pricing
from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema, DiscountSchema
from apps.product.schemas import ItemType
from utils.fx import CoinRate

RATE = CoinRate(usd_irr=Decimal("2700000"), coin_usd=Decimal("0.01"))


def _item(
    uid: str = "pack-1",
    *,
    quota: str = "100",
    unit_price: str = "1",
    currency: str = "IRR",
    asset: str = "coin",
    meta_data: dict | None = None,
    item_type: ItemType = ItemType.saas_package,
) -> BasketItemSchema:
    return BasketItemSchema(
        uid=uid,
        name="pack",
        unit_price=Decimal(unit_price),
        currency=currency,
        item_type=item_type,
        bundles=[{"asset": asset, "quota": quota}],
        meta_data=meta_data,
    )


@pytest.fixture
def rate(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=RATE)
    monkeypatch.setattr(pricing, "coin_rate", mock)
    return mock


@pytest.mark.asyncio
async def test_coin_package_price_follows_coins_and_dollar_rate(
    rate: AsyncMock,
) -> None:
    small, large = _item("a", quota="100"), _item("b", quota="1200")

    await pricing.reprice_coin_items([small, large])

    # Linear in coins: no volume discount (discounts come later).
    assert small.unit_price == Decimal("2700000")
    assert large.unit_price == Decimal("32400000")
    assert small.meta_data["usd_irr_rate"] == "2700000"
    assert small.meta_data["coin_usd"] == "0.01"
    rate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "item",
    [
        _item(currency="USD"),
        _item(asset="credits"),
        _item(item_type=ItemType.retail_product),
        _item(meta_data={"invoice_id": "inv-1"}),
        _item(meta_data={"test_pack": True}),
        _item(meta_data={"test": True}),
    ],
)
async def test_other_items_keep_their_price_and_skip_the_rate_lookup(
    rate: AsyncMock, item: BasketItemSchema
) -> None:
    await pricing.reprice_coin_items([item])

    assert item.unit_price == Decimal(1)
    rate.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_outage_blocks_checkout_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi_mongo_base.core.exceptions import BaseHTTPException

    outage = BaseHTTPException(503, "usd_rate_unavailable", "down")
    monkeypatch.setattr(pricing, "coin_rate", AsyncMock(side_effect=outage))
    item = _item()

    with pytest.raises(BaseHTTPException):
        await pricing.reprice_coin_items([item])
    assert item.unit_price == Decimal(1)


@pytest.mark.asyncio
async def test_equal_packages_merge_after_repricing(rate: AsyncMock) -> None:
    basket = await Basket(user_id="user-1", tenant_id="tenant-1").save()
    try:
        await basket.add_basket_item(_item("x", unit_price="5"))
        await basket.add_basket_item(_item("y", unit_price="9"))

        assert len(basket.items) == 1
        (only,) = basket.items.values()
        assert only.quantity == Decimal(2)
        assert basket.subtotal == Decimal("5400000")
    finally:
        await basket.delete()


@pytest.mark.asyncio
async def test_checkout_recomputes_percentage_discount_on_new_price(
    monkeypatch: pytest.MonkeyPatch, rate: AsyncMock
) -> None:
    from apps.voucher.models import Voucher

    voucher = Voucher(
        tenant_id="tenant-1", code="TEN", rate=Decimal(10), cap=None
    )
    monkeypatch.setattr(Voucher, "get_by_code", AsyncMock(return_value=voucher))
    basket = Basket(
        user_id="user-1",
        tenant_id="tenant-1",
        items={"p": _item("p", unit_price="1000")},
        # Computed earlier on the old 1,000 IRR subtotal.
        discount=DiscountSchema(code="TEN", user_id="user-1", discount=Decimal(100)),
    )

    await pricing.reprice_coin_items(basket.items.values())
    await basket_services.refresh_discount(basket)

    assert basket.subtotal == Decimal("2700000")
    assert basket.discount.discount == Decimal("270000")
    assert basket.amount == Decimal("2430000")


@pytest.mark.asyncio
async def test_discount_never_exceeds_subtotal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.voucher.models import Voucher

    monkeypatch.setattr(Voucher, "get_by_code", AsyncMock(return_value=None))
    basket = Basket(
        user_id="user-1",
        tenant_id="tenant-1",
        items={"p": _item("p", unit_price="100")},
        discount=DiscountSchema(code="X", user_id="user-1", discount=Decimal(500)),
    )

    await basket_services.refresh_discount(basket)

    assert basket.discount.discount == Decimal(100)
    assert basket.amount == Decimal(0)


@pytest.mark.asyncio
async def test_bonus_coins_are_a_gift_and_are_not_charged(rate: AsyncMock) -> None:
    # 1200 coins = 1000 paid + 200 bonus, as in the public catalog.
    pack = _item("big", quota="1200", meta_data={"bonus_coins": 200})

    await pricing.reprice_coin_items([pack])

    assert pack.unit_price == Decimal("27000000")
    assert pack.bundles[0]["quota"] == "1200"


@pytest.mark.asyncio
@pytest.mark.parametrize("bonus", ["200", 200, 200.0])
async def test_bonus_coins_accept_string_and_number(
    rate: AsyncMock, bonus: object
) -> None:
    pack = _item("big", quota="1200", meta_data={"bonus_coins": bonus})

    await pricing.reprice_coin_items([pack])

    assert pack.unit_price == Decimal("27000000")


@pytest.mark.asyncio
async def test_pack_made_only_of_bonus_keeps_its_price(rate: AsyncMock) -> None:
    pack = _item("free", quota="50", meta_data={"bonus_coins": 50})

    await pricing.reprice_coin_items([pack])

    assert pack.unit_price == Decimal(1)
    rate.assert_not_awaited()
