"""Gateway phone lookup and the bot notification after a bot purchase."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from apps.basket import notify
from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema, BasketStatusEnum
from server.config import Settings
from utils import usso
from utils.phone import gateway_mobile

DASHBOARD_URL = "https://getmirza.ir/dashboard/account/billing/?from=shop"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("989121234567", "09121234567"),
        ("+989121234567", "09121234567"),
        ("00989121234567", "09121234567"),
        ("09121234567", "09121234567"),
        ("9121234567", "09121234567"),
        ("۰۹۱۲۱۲۳۴۵۶۷", "09121234567"),
        ("+98 912 123 4567", "09121234567"),
        ("", None),
        (None, None),
        ("12345", None),
        ("+15551234567", None),
        ("02112345678", None),
    ],
)
def test_gateway_mobile(raw: str | None, expected: str | None) -> None:
    assert gateway_mobile(raw) == expected


def _serve(monkeypatch: pytest.MonkeyPatch, module: object, handler: object) -> None:
    real = httpx.AsyncClient

    def factory(**kwargs: object) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_phone_is_read_with_the_callers_own_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "items": [
                    {"type": "email", "identifier": "a@b.c"},
                    {"type": "phone", "identifier": "989000000000"},
                    {"type": "phone", "identifier": "989121234567", "verified_at": "x"},
                ]
            },
        )

    _serve(monkeypatch, usso, handler)
    monkeypatch.setattr(usso, "request_access_token", lambda request: "user-jwt")

    phone = await usso.fetch_user_phone(object(), "user-1")

    assert phone == "989121234567"
    assert seen[0].headers["authorization"] == "Bearer user-jwt"
    assert seen[0].url.path == "/api/sso/v1/users/user-1/identifiers"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_phone_lookup_failure_means_no_phone(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    _serve(monkeypatch, usso, lambda request: httpx.Response(status))
    monkeypatch.setattr(usso, "request_access_token", lambda request: "user-jwt")

    assert await usso.fetch_user_phone(object(), "user-1") is None


@pytest.mark.asyncio
async def test_no_token_means_no_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    called = MagicMock()
    _serve(monkeypatch, usso, lambda request: called() or httpx.Response(200))
    monkeypatch.setattr(usso, "request_access_token", lambda request: None)

    assert await usso.fetch_user_phone(object(), "user-1") is None
    called.assert_not_called()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://t.me/mirzabenevisbot", ("telegram", "mirzabenevisbot")),
        ("https://t.me/mirzabenevisbot?start=x", ("telegram", "mirzabenevisbot")),
        ("https://ble.ir/mirzabenevis_bot", ("bale", "mirzabenevis_bot")),
        (DASHBOARD_URL, None),
        ("https://t.me/", None),
        ("https://evil.example/t.me/bot", None),
        ("", None),
        (None, None),
    ],
)
def test_bot_target(url: str | None, expected: tuple[str, str] | None) -> None:
    assert notify.bot_target(url) == expected


def _basket(callback_url: str, status: BasketStatusEnum) -> Basket:
    item = BasketItemSchema(
        uid="p",
        name="pack",
        unit_price=Decimal(1),
        bundles=[{"asset": "coin", "quota": "100"}],
        quantity=Decimal(2),
    )
    return Basket(
        user_id="user-1",
        tenant_id="tenant-1",
        workspace_id="ws-1",
        purchase_id="purchase-1",
        callback_url=callback_url,
        status=status,
        items={"p": item},
    )


@pytest.mark.asyncio
async def test_bot_is_told_the_coins_charged(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "sent"})

    _serve(monkeypatch, notify, handler)
    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")

    await notify.notify_bot_charged(
        _basket("https://t.me/mirzabenevisbot", BasketStatusEnum.paid)
    )

    request = seen[0]
    assert request.headers["x-api-key"] == "bot-key"
    assert request.url.path.endswith("/billing/purchase-charged")
    assert httpx.Response(200, content=request.content).json() == {
        "user_id": "user-1",
        "workspace_id": "ws-1",
        "platform": "telegram",
        "bot_name": "mirzabenevisbot",
        "purchase_id": "purchase-1",
        "coins": "200",
    }


@pytest.mark.asyncio
async def test_bot_failure_never_breaks_the_purchase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, notify, lambda request: httpx.Response(502))
    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")

    await notify.notify_bot_charged(
        _basket("https://t.me/mirzabenevisbot", BasketStatusEnum.paid)
    )


@pytest.mark.asyncio
async def test_dashboard_purchases_do_not_notify_the_bot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = MagicMock()
    _serve(monkeypatch, notify, lambda request: sent() or httpx.Response(200))
    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")

    await notify.notify_bot_charged(_basket(DASHBOARD_URL, BasketStatusEnum.paid))

    sent.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_calls"),
    [(BasketStatusEnum.reserved, 1), (BasketStatusEnum.paid, 0)],
)
async def test_buy_basket_notifies_once(
    monkeypatch: pytest.MonkeyPatch, status: BasketStatusEnum, expected_calls: int
) -> None:
    notifier = AsyncMock()
    monkeypatch.setattr(basket_services, "notify_bot_charged", notifier)
    monkeypatch.setattr(basket_services, "purchase_basket_saas", AsyncMock())
    basket = _basket("https://t.me/mirzabenevisbot", status)
    monkeypatch.setattr(Basket, "save", AsyncMock(return_value=basket))

    await basket_services.buy_basket(basket)

    assert notifier.await_count == expected_calls
    assert basket.status == BasketStatusEnum.paid


@pytest.mark.asyncio
async def test_purchase_reports_where_the_buyer_should_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.purchase.models import Purchase
    from apps.purchase.routes import basket_return_url

    bot_basket = _basket("https://t.me/mirzabenevisbot", BasketStatusEnum.locked)
    monkeypatch.setattr(Basket, "get_item", AsyncMock(return_value=bot_basket))
    purchase = Purchase.model_construct(
        basket_id="b1", tenant_id="tenant-1", user_id="user-1"
    )

    assert await basket_return_url(purchase) == "https://t.me/mirzabenevisbot"

    monkeypatch.setattr(Basket, "get_item", AsyncMock(return_value=None))
    assert await basket_return_url(purchase) is None
    assert (
        await basket_return_url(
            Purchase.model_construct(basket_id=None, tenant_id="t", user_id="u")
        )
        is None
    )
