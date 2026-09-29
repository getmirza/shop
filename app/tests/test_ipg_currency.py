import json
from decimal import Decimal

import httpx
import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.errors.status import ForbiddenError
from usso import UserData

import utils.ipg as ipg
from apps.purchase.routes import require_ipg_payment_create_scope
from apps.purchase.services import verify_payment
from utils.ipg import (
    IPGPaymentSchema,
    PaymentSchema,
    PaymentStatus,
    provider_payment_amount,
)


def test_payping_converts_rial_to_toman_exactly() -> None:
    assert provider_payment_amount("payping", Decimal("12500")) == Decimal("1250")


def test_payping_rejects_rial_amount_that_cannot_be_converted_exactly() -> None:
    with pytest.raises(BaseHTTPException) as error:
        provider_payment_amount("payping", Decimal("12501"))

    assert error.value.status_code == 400


def test_other_ipgs_keep_rial_amount() -> None:
    assert provider_payment_amount("zibal", Decimal("12501")) == Decimal("12501")


def test_shop_payment_creation_requires_shop_key_scope() -> None:
    require_ipg_payment_create_scope(UserData(scopes=["create:finance/ipg/payment"]))
    with pytest.raises(ForbiddenError):
        require_ipg_payment_create_scope(UserData(scopes=["read:finance/ipg/payment"]))


def test_zibal_uses_private_service_for_creation_and_public_url_for_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ipg.Settings,
        "core_url",
        "https://getmirza.ir",
    )
    monkeypatch.setattr(
        ipg.Settings,
        "zibal_ipg_internal_url",
        "http://zibal:8000/api/zibal/v1/payments",
    )

    assert ipg.get_payment_ipg_service_url("zibal") == (
        "http://zibal:8000/api/zibal/v1/payments"
    )
    assert ipg.get_payment_ipg_url("zibal") == (
        "https://getmirza.ir/api/zibal/v1/payments"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "internal_url"),
    [
        ("payping", "http://payping:8000/api/payping/v1/payments"),
        ("zibal", "http://zibal:8000/api/zibal/v1/payments"),
    ],
)
async def test_ipg_status_lookup_uses_private_service_url(
    monkeypatch: pytest.MonkeyPatch, provider: str, internal_url: str
) -> None:
    requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"uid": "payment-1", "status": "SUCCESS"})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(ipg.Settings, f"{provider}_ipg_internal_url", internal_url)
    monkeypatch.setattr(
        ipg.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )
    payment = PaymentSchema(uid="payment-1", ipg=provider, status=PaymentStatus.PENDING)

    assert await verify_payment(object(), payment) is PaymentStatus.SUCCESS
    assert requests[0].url == f"{internal_url}/payment-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "internal_url", "expected_amount"),
    [
        (
            "payping",
            "http://payping:8000/api/payping/v1/payments",
            1250,
        ),
        (
            "zibal",
            "http://zibal:8000/api/zibal/v1/payments",
            12500,
        ),
    ],
)
async def test_shop_creates_payping_and_zibal_payments_on_private_services(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    internal_url: str,
    expected_amount: int,
) -> None:
    requests: list[httpx.Request] = []

    class FakeAccountingClient:
        def __init__(self, tenant_id: str) -> None:
            assert tenant_id == "tenant-1"

        async def __aenter__(self) -> "FakeAccountingClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get_token(self, scope: str) -> None:
            assert scope == "create:finance/ipg/payment"

    def provider_response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json={"uid": "payment-1", "status": "PENDING"})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        ipg.Settings,
        f"{provider}_ipg_internal_url",
        internal_url,
    )
    monkeypatch.setattr(
        ipg.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )
    monkeypatch.setattr(ipg, "AccountingClient", FakeAccountingClient)

    payment = await ipg.create_payment(
        "tenant-1",
        provider,
        IPGPaymentSchema(
            wallet_id="wallet-1",
            amount=Decimal("12500"),
            description="top up",
            callback_url="https://shop.example/callback",
            idempotency_key="purchase-1:1",
        ),
    )

    assert payment.uid == "payment-1"
    assert requests[0].url == internal_url
    payload = json.loads(requests[0].content)
    assert payload["amount"] == expected_amount
    assert type(payload["amount"]) is int
    assert "idempotency_key" not in payload
    assert requests[0].headers["Idempotency-Key"] == "purchase-1:1"


@pytest.mark.asyncio
async def test_shop_surfaces_payping_merchant_activation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeAccountingClient:
        def __init__(self, tenant_id: str) -> None:
            assert tenant_id == "tenant-1"

        async def __aenter__(self) -> "FakeAccountingClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get_token(self, scope: str) -> None:
            assert scope == "create:finance/ipg/payment"

    def provider_response(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            503,
            json={
                "detail": {
                    "code": "payping_gateway_not_active",
                    "message": "درگاه پی‌پینگ برای پذیرنده فعال نیست.",
                }
            },
        )

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        ipg.Settings,
        "payping_ipg_internal_url",
        "http://payping:8000/api/payping/v1/payments",
    )
    monkeypatch.setattr(
        ipg.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )
    monkeypatch.setattr(ipg, "AccountingClient", FakeAccountingClient)

    with pytest.raises(BaseHTTPException) as error:
        await ipg.create_payment(
            "tenant-1",
            "payping",
            IPGPaymentSchema(
                wallet_id="wallet-1",
                amount=Decimal("50000"),
                description="100 test coins",
                callback_url="https://shop.example/callback",
                idempotency_key="purchase-1:1",
            ),
        )

    assert error.value.status_code == 503
    assert error.value.error_code == "payping_gateway_not_active"


@pytest.mark.asyncio
async def test_shop_rejects_amounts_that_are_fractional_in_provider_currency() -> None:
    with pytest.raises(BaseHTTPException) as error:
        await ipg.create_payment(
            "tenant-1",
            "payping",
            IPGPaymentSchema(
                wallet_id="wallet-1",
                amount=Decimal("1005"),
                description="top up",
                callback_url="https://shop.example/callback",
            ),
        )

    assert error.value.status_code == 400
