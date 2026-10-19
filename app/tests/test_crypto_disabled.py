from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from usso import UserData

from apps.purchase.crypto import create_crypto_payment, merge_available_ipgs
from apps.purchase.models import Purchase
from apps.purchase.routes import PurchaseRouter
from apps.purchase.services import start_purchase, verify_payment
from server.config import Settings
from utils.ipg import PaymentSchema, PaymentStatus


@pytest.fixture(autouse=True)
def disabled_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Settings, "crypto_ipg_enabled", False, raising=False)
    monkeypatch.setattr(Settings, "crypto_ipg_api_key", "test-key")
    monkeypatch.setattr(Settings, "jibit_ipg_enabled", False)


@pytest.mark.parametrize(
    "ipgs", [None, [], ["crypto"], ["CRYPTO", "payping", "crypto"]]
)
def test_disabled_crypto_is_removed_from_stored_and_new_options(
    ipgs: list[str] | None,
) -> None:
    assert merge_available_ipgs(ipgs) == (
        ["payping"] if ipgs and "payping" in ipgs else []
    )


@pytest.mark.asyncio
async def test_disabled_creation_does_not_contact_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    monkeypatch.setattr("apps.purchase.crypto.httpx.AsyncClient", client)
    purchase = MagicMock(amount=Decimal(1), currency="USDT", uid="purchase-1")
    with pytest.raises(BaseHTTPException) as exc:
        await create_crypto_payment(purchase=purchase, network="TRON")
    assert exc.value.status_code == 503
    assert exc.value.error_code == "crypto_disabled"
    client.assert_not_called()


@pytest.mark.parametrize("amount", [Decimal("10000"), Decimal(0)])
@pytest.mark.asyncio
async def test_direct_start_cannot_bypass_disabled_gateway(
    monkeypatch: pytest.MonkeyPatch,
    amount: Decimal,
) -> None:
    purchase = MagicMock()
    purchase.is_overdue.return_value = False
    purchase.status = PaymentStatus.INIT
    purchase.amount = amount
    purchase.save = AsyncMock()
    create = AsyncMock()
    monkeypatch.setattr("apps.purchase.services.create_crypto_payment", create)
    with pytest.raises(BaseHTTPException) as exc:
        await start_purchase(purchase, "tenant", "CRYPTO")
    assert exc.value.error_code == "crypto_disabled"
    create.assert_not_awaited()
    purchase.save.assert_not_called()


@pytest.mark.asyncio
async def test_default_start_skips_crypto_in_old_purchase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    purchase = Purchase.model_construct(
        uid="purchase-1",
        tenant_id="tenant-1",
        user_id="user-1",
        available_ipgs=["crypto", "payping"],
    )
    router = PurchaseRouter()
    monkeypatch.setattr(
        router,
        "get_user",
        AsyncMock(
            return_value=UserData(
                user_id="user-1",
                tenant_id="tenant-1",
                scopes=["create:finance/ipg/payment"],
            )
        ),
    )
    monkeypatch.setattr(Purchase, "get_by_uid", AsyncMock(return_value=purchase))
    monkeypatch.setattr(
        "apps.purchase.routes.fetch_user_phone", AsyncMock(return_value=None)
    )
    start = AsyncMock(
        return_value={
            "status": True,
            "url": "https://getmirza.ir/pay",
            "ipg": "payping",
        }
    )
    monkeypatch.setattr("apps.purchase.routes.start_purchase", start)
    result = await router.start_purchase_url(object(), purchase.uid)
    assert start.await_args.kwargs["ipg"] == "payping"
    assert result.ipgs == ["payping"]


@pytest.mark.asyncio
async def test_existing_crypto_payment_can_still_be_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(
            200,
            json={
                "id": "old-payment",
                "status": "PAID",
                "amount": "1",
                "currency": "USDT",
            },
        )

    client = httpx.AsyncClient(
        base_url="https://crypto.example/api/crypto/v1/",
        transport=httpx.MockTransport(respond),
    )
    monkeypatch.setattr(
        "apps.purchase.crypto.httpx.AsyncClient", lambda **kwargs: client
    )
    trial = PaymentSchema(uid="old-payment", ipg="crypto", status=PaymentStatus.PENDING)
    assert await verify_payment(None, trial) == PaymentStatus.SUCCESS


def test_crypto_can_be_explicitly_reenabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Settings, "crypto_ipg_enabled", True)
    assert merge_available_ipgs(["payping"]) == ["payping", "crypto"]


@pytest.mark.asyncio
async def test_crypto_only_purchase_has_no_default_payment_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    purchase = Purchase.model_construct(
        uid="purchase-1",
        tenant_id="tenant-1",
        available_ipgs=["crypto"],
    )
    router = PurchaseRouter()
    monkeypatch.setattr(
        router,
        "get_user",
        AsyncMock(
            return_value=UserData(
                tenant_id="tenant-1",
                scopes=["create:finance/ipg/payment"],
            )
        ),
    )
    monkeypatch.setattr(Purchase, "get_by_uid", AsyncMock(return_value=purchase))
    start = AsyncMock()
    monkeypatch.setattr("apps.purchase.routes.start_purchase", start)
    with pytest.raises(BaseHTTPException) as exc:
        await router.start_purchase_url(object(), purchase.uid)
    assert exc.value.error_code == "payment_method_unavailable"
    start.assert_not_awaited()


def test_enabled_crypto_still_requires_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Settings, "crypto_ipg_enabled", True)
    monkeypatch.setattr(Settings, "crypto_ipg_api_key", "")
    assert merge_available_ipgs(["crypto", "payping"]) == ["payping"]
