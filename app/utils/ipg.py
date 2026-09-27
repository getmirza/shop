from datetime import datetime
from decimal import Decimal
from enum import StrEnum

import httpx
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.schemas import (
    BaseEntitySchema,
)
from pydantic import (
    BaseModel,
)
from ufaas.services import AccountingClient

from server.config import Settings


class PaymentStatus(StrEnum):
    INIT = "INIT"
    PENDING = "PENDING"
    FAILED = "FAILED"
    SUCCESS = "SUCCESS"
    REFUNDED = "REFUNDED"

    def is_open(self) -> bool:
        return self in [PaymentStatus.INIT, PaymentStatus.PENDING]


class PaymentSchema(BaseEntitySchema):
    ipg: str
    user_id: str | None = None

    phone: str | None = None

    status: PaymentStatus = PaymentStatus.INIT

    failure_reason: str | None = None
    verified_at: datetime | None = None
    wallet_address: str | None = None
    network: str | None = None
    payment_url: str | None = None
    crypto_amount: Decimal | None = None
    crypto_currency: str | None = None
    expires_at: datetime | None = None


class IPGPaymentSchema(BaseModel):
    user_id: str | None = None
    wallet_id: str
    amount: Decimal

    phone: str | None = None
    description: str  # | None = None
    callback_url: str
    idempotency_key: str | None = None

    status: PaymentStatus = PaymentStatus.INIT


def get_payment_ipg_url(ipg: str) -> str:
    return f"{Settings.core_url}/api/{ipg}/v1/payments"


def get_payment_ipg_service_url(ipg: str) -> str:
    internal_urls = {
        "payping": Settings.payping_ipg_internal_url,
        "zibal": Settings.zibal_ipg_internal_url,
    }
    return internal_urls.get(ipg.lower(), get_payment_ipg_url(ipg))


def provider_payment_amount(ipg: str, amount: Decimal) -> Decimal:
    if ipg.lower() != "payping":
        return amount
    if amount % Decimal(10) != 0:
        raise BaseHTTPException(
            400,
            "invalid_payping_amount",
            "PayPing amounts must convert exactly from rial to toman",
        )
    return amount / Decimal(10)


async def create_payment(
    tenant_id: str, ipg: str, ipg_schema: IPGPaymentSchema
) -> PaymentSchema:
    payment_ipg_url = get_payment_ipg_service_url(ipg)
    provider_payload = ipg_schema.model_copy(
        update={"amount": provider_payment_amount(ipg, ipg_schema.amount)}
    )
    async with AccountingClient(tenant_id) as client:
        await client.get_token("create:finance/ipg/payment")
        if ipg.lower() in {"payping", "zibal"}:
            headers = None
            if ipg.lower() == "payping" and provider_payload.idempotency_key:
                headers = {"Idempotency-Key": provider_payload.idempotency_key}
            async with httpx.AsyncClient(timeout=20) as ipg_client:
                response = await ipg_client.post(
                    url=payment_ipg_url,
                    json=provider_payload.model_dump(
                        mode="json", exclude={"idempotency_key"}
                    ),
                    headers=headers,
                )
        else:
            response = await client.post(
                url=payment_ipg_url,
                json=provider_payload.model_dump(
                    mode="json", exclude={"idempotency_key"}
                ),
            )
        response.raise_for_status()

    return PaymentSchema.model_validate(response.json() | {"ipg": ipg})
