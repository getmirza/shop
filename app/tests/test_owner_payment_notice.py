"""The owner is told, through the bot, who paid, how much and for what."""

import json
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from apps.basket import notify
from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema, BasketStatusEnum
from server.config import Settings


def _basket(unit_price: Decimal = Decimal(500000)) -> Basket:
    item = BasketItemSchema(
        uid="p", name="بسته‌ی هزار سکه", unit_price=unit_price, quantity=Decimal(2)
    )
    return Basket(
        user_id="user-1",
        tenant_id="tenant-1",
        purchase_id="purchase-1",
        status=BasketStatusEnum.reserved,
        items={"p": item},
    )


def _serve(monkeypatch: pytest.MonkeyPatch, handler: object) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        notify.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


@pytest.mark.asyncio
async def test_owner_gets_user_amount_and_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    _serve(monkeypatch, lambda r: seen.append(r) or httpx.Response(200))
    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")
    basket = _basket()

    await notify.notify_owner_payment(basket)

    (request,) = seen
    assert request.headers["x-api-key"] == "bot-key"
    assert request.url.path.endswith("/billing/owner-payment-notice")
    body = json.loads(request.content)
    assert body["user_id"] == "user-1"
    assert body["purchase_id"] == "purchase-1"
    assert Decimal(body["amount"]) == Decimal(basket.amount) > 0
    assert body["items"] == [{"name": "بسته‌ی هزار سکه", "quantity": "2"}]


@pytest.mark.asyncio
async def test_free_basket_is_not_announced(monkeypatch: pytest.MonkeyPatch) -> None:
    called = AsyncMock()
    _serve(monkeypatch, lambda r: called() or httpx.Response(200))
    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")

    await notify.notify_owner_payment(_basket(Decimal(0)))

    called.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["status", "network"])
async def test_bot_failure_never_breaks_the_purchase(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "network":
            raise httpx.ConnectError("down")
        return httpx.Response(502)

    _serve(monkeypatch, handler)
    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")

    await notify.notify_owner_payment(_basket())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "calls"), [(BasketStatusEnum.reserved, 1), (BasketStatusEnum.paid, 0)]
)
async def test_owner_is_told_once_per_delivery(
    monkeypatch: pytest.MonkeyPatch, status: BasketStatusEnum, calls: int
) -> None:
    owner = AsyncMock()
    monkeypatch.setattr(basket_services, "notify_owner_payment", owner)
    monkeypatch.setattr(basket_services, "notify_bot_charged", AsyncMock())
    monkeypatch.setattr(basket_services, "purchase_basket_saas", AsyncMock())
    basket = _basket()
    basket.status = status
    monkeypatch.setattr(Basket, "save", AsyncMock(return_value=basket))

    await basket_services.fulfil_basket(basket)

    assert owner.await_count == calls


@pytest.mark.asyncio
async def test_store_purchase_names_the_store_and_unknown_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []
    _serve(monkeypatch, lambda r: seen.append(r) or httpx.Response(200))
    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")

    await notify.notify_owner_store_payment(
        source="مایکت", user_id="user-1", purchase_id="m1", item_name="coins_100"
    )
    await notify.notify_owner_store_payment(
        source="بازار",
        user_id="user-1",
        purchase_id="b1",
        item_name="dictation_1h_monthly",
        amount=Decimal(990000),
    )

    myket, bazaar = (json.loads(r.content) for r in seen)
    assert (myket["source"], myket["amount"]) == ("مایکت", "")
    assert (bazaar["source"], bazaar["amount"]) == ("بازار", "990000")
    assert bazaar["items"] == [{"name": "dictation_1h_monthly", "quantity": "1"}]
