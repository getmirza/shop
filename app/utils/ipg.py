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

from server.config import Settings
from utils.accounting import AccountingClient
from utils.decimals import BsonDecimal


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
    crypto_amount: BsonDecimal | None = None
    crypto_currency: str | None = None
    expires_at: datetime | None = None


class IPGPaymentSchema(BaseModel):
    user_id: str | None = None
    wallet_id: str
    amount: BsonDecimal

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
    provider_amount = provider_payment_amount(ipg, ipg_schema.amount)
    if provider_amount != provider_amount.to_integral_value():
        raise BaseHTTPException(
            400,
            "invalid_ipg_amount",
            "IPG amounts must be whole units in the provider currency",
        )
    provider_payload = ipg_schema.model_dump(mode="json", exclude={"idempotency_key"})
    provider_payload["amount"] = int(provider_amount)
    async with AccountingClient(tenant_id) as client:
        await client.get_token("create:finance/ipg/payment")
        if ipg.lower() in {"payping", "zibal"}:
            headers = (
                {"Idempotency-Key": ipg_schema.idempotency_key}
                if ipg_schema.idempotency_key
                else None
            )
            async with httpx.AsyncClient(timeout=20) as ipg_client:
                response = await ipg_client.post(
                    url=payment_ipg_url,
                    json=provider_payload,
                    headers=headers,
                )
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as error:
                    if ipg.lower() == "payping":
                        try:
                            body = error.response.json()
                        except ValueError:
                            body = {}
                        detail = body.get("detail") if isinstance(body, dict) else None
                        if isinstance(detail, dict):
                            code = detail.get("code")
                            message = detail.get("message")
                            if isinstance(code, str) and isinstance(message, str):
                                raise BaseHTTPException(
                                    error.response.status_code, code, message
                                ) from error
                    raise BaseHTTPException(
                        502,
                        "ipg_payment_creation_failed",
                        "The payment provider could not start this payment.",
                    ) from error
        else:
            response = await client.post(
                url=payment_ipg_url,
                json=provider_payload,
            )
            response.raise_for_status()

    return PaymentSchema.model_validate(response.json() | {"ipg": ipg})
