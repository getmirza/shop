from decimal import Decimal

import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

import utils.ipg as ipg
from apps.purchase.services import verify_payment
from utils.ipg import (
    IPGPaymentSchema,
    PaymentSchema,
    PaymentStatus,
    ipg_request_headers,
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


def test_payping_status_request_uses_service_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ipg.Settings, "payping_service_api_key", "service-secret")

    assert ipg_request_headers("payping") == {"X-API-Key": "service-secret"}


@pytest.mark.asyncio
async def test_payping_status_lookup_passes_service_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ipg.Settings, "payping_service_api_key", "service-secret")

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"uid": "payment-1", "status": "SUCCESS"}

    class FakeClient:
        async def get(
            self,
            *,
            url: str,
            headers: dict[str, str] | None = None,
        ) -> FakeResponse:
            assert url.endswith("/api/payping/v1/payments/payment-1")
            assert headers == {"X-API-Key": "service-secret"}
            return FakeResponse()

    payment = PaymentSchema(
        uid="payment-1",
        ipg="payping",
        status=PaymentStatus.PENDING,
    )

    assert await verify_payment(FakeClient(), payment) is PaymentStatus.SUCCESS


@pytest.mark.asyncio
async def test_payping_request_converts_amount_and_sends_service_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[dict[str, object]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"uid": "payment-1", "status": "PENDING"}

    class FakeAccountingClient:
        def __init__(self, tenant_id: str) -> None:
            assert tenant_id == "tenant-1"

        async def __aenter__(self) -> "FakeAccountingClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get_token(self, scope: str) -> None:
            assert scope == "create:finance/ipg/payment"

        async def post(
            self,
            *,
            url: str,
            json: dict[str, object],
            headers: dict[str, str] | None = None,
        ) -> FakeResponse:
            requests.append({"url": url, "json": json, "headers": headers})
            return FakeResponse()

    monkeypatch.setattr(ipg.Settings, "payping_service_api_key", "service-secret")
    monkeypatch.setattr(ipg, "AccountingClient", FakeAccountingClient)
    payment = await ipg.create_payment(
        "tenant-1",
        "payping",
        IPGPaymentSchema(
            wallet_id="wallet-1",
            amount=Decimal("12500"),
            description="top up",
            callback_url="https://shop.example/callback",
        ),
    )

    assert payment.uid == "payment-1"
    assert requests[0]["url"].endswith("/api/payping/v1/payments")
    assert requests[0]["json"]["amount"] == "1250"
    assert requests[0]["headers"] == {"X-API-Key": "service-secret"}


@pytest.mark.asyncio
async def test_payping_shop_call_fails_closed_without_service_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ipg.Settings, "payping_service_api_key", "")

    with pytest.raises(BaseHTTPException) as error:
        await ipg.create_payment(
            "tenant-1",
            "payping",
            IPGPaymentSchema(
                wallet_id="wallet-1",
                amount=Decimal("12500"),
                description="top up",
                callback_url="https://shop.example/callback",
            ),
        )

    assert error.value.status_code == 503
