"""A paid basket is fulfilled once, however many times its return link is hit."""

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema, BasketStatusEnum

BOT_URL = "https://t.me/mirzabenevisbot"


def _basket(status: BasketStatusEnum) -> Basket:
    item = BasketItemSchema(
        uid="p",
        name="pack",
        unit_price=Decimal(1),
        bundles=[{"asset": "coin", "quota": "10"}],
    )
    return Basket(
        user_id="user-1",
        tenant_id="tenant-1",
        purchase_id="purchase-1",
        callback_url=BOT_URL,
        status=status,
        items={"p": item},
    )


@pytest.fixture
def fulfil(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    calls = {"enroll": AsyncMock(), "notify": AsyncMock()}
    monkeypatch.setattr(basket_services, "purchase_basket_saas", calls["enroll"])
    monkeypatch.setattr(basket_services, "notify_bot_charged", calls["notify"])
    return calls


async def _stored_status(uid: str) -> str:
    stored = await Basket.find_one({"uid": uid})
    assert stored is not None
    return str(stored.status)


@pytest.mark.asyncio
async def test_reload_of_the_return_link_does_not_enroll_again(
    fulfil: dict[str, AsyncMock],
) -> None:
    basket = await _basket(BasketStatusEnum.reserved).save()
    try:
        await basket_services.buy_basket(await Basket.find_one({"uid": basket.uid}))
        await basket_services.buy_basket(await Basket.find_one({"uid": basket.uid}))

        assert fulfil["enroll"].await_count == 1
        assert fulfil["notify"].await_count == 1
        assert await _stored_status(basket.uid) == "paid"
    finally:
        await basket.delete()


@pytest.mark.asyncio
async def test_two_simultaneous_requests_enroll_once(
    monkeypatch: pytest.MonkeyPatch, fulfil: dict[str, AsyncMock]
) -> None:
    async def slow_enroll(*_args: object) -> list:
        await asyncio.sleep(0.05)
        return []

    fulfil["enroll"].side_effect = slow_enroll
    basket = await _basket(BasketStatusEnum.reserved).save()
    try:
        first = await Basket.find_one({"uid": basket.uid})
        second = await Basket.find_one({"uid": basket.uid})

        await asyncio.gather(
            basket_services.buy_basket(first), basket_services.buy_basket(second)
        )

        assert fulfil["enroll"].await_count == 1
        assert fulfil["notify"].await_count == 1
    finally:
        await basket.delete()


@pytest.mark.asyncio
async def test_failed_enrollment_can_be_retried(fulfil: dict[str, AsyncMock]) -> None:
    fulfil["enroll"].side_effect = [RuntimeError("accounting down"), []]
    basket = await _basket(BasketStatusEnum.reserved).save()
    try:
        with pytest.raises(RuntimeError, match="accounting down"):
            await basket_services.buy_basket(await Basket.find_one({"uid": basket.uid}))

        assert await _stored_status(basket.uid) == "reserved"
        fulfil["notify"].assert_not_awaited()

        await basket_services.buy_basket(await Basket.find_one({"uid": basket.uid}))

        assert fulfil["enroll"].await_count == 2
        assert fulfil["notify"].await_count == 1
        assert await _stored_status(basket.uid) == "paid"
    finally:
        await basket.delete()


@pytest.mark.asyncio
async def test_already_paid_basket_is_left_alone(fulfil: dict[str, AsyncMock]) -> None:
    basket = await _basket(BasketStatusEnum.paid).save()
    try:
        result = await basket_services.buy_basket(basket)

        assert result.status == BasketStatusEnum.paid
        fulfil["enroll"].assert_not_awaited()
        fulfil["notify"].assert_not_awaited()
    finally:
        await basket.delete()
