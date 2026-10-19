from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

import httpx
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from server.config import Settings
from utils.ipg import PaymentSchema, PaymentStatus
from utils.tracing import adopt_trace_id

if TYPE_CHECKING:
    from apps.purchase.models import Purchase

CRYPTO_IPG_NAME = "crypto"
CRYPTO_NETWORKS = frozenset({"ETHEREUM", "BSC", "POLYGON", "TRON"})
NATIVE_NETWORKS = {"BNB": "BSC", "ETH": "ETHEREUM", "TRX": "TRON"}
_USDT_QUANT = Decimal("0.01")
_NATIVE_QUANT = Decimal("0.00000001")
_PAID_STATUSES = frozenset({"PAID", "SUCCESS"})
_FAILED_STATUSES = frozenset({"FAILED", "EXPIRED"})
_STABLE_CRYPTO = frozenset({"USDT", "USDC"})
_FX_CURRENCIES = frozenset({"IRR", "IRT", "USD", "COIN"})


def is_crypto_ipg(ipg: str | None) -> bool:
    return (ipg or "").lower() == CRYPTO_IPG_NAME


def is_crypto_configured() -> bool:
    return bool(Settings.crypto_ipg_api_key)


def require_crypto_enabled() -> None:
    if not Settings.crypto_ipg_enabled:
        raise BaseHTTPException(503, "crypto_disabled", "Crypto payments are disabled")


def merge_available_ipgs(ipgs: list[str] | None) -> list[str]:
    crypto_available = Settings.crypto_ipg_enabled and is_crypto_configured()
    merged = [
        item for item in (ipgs or []) if crypto_available or not is_crypto_ipg(item)
    ]
    if crypto_available and CRYPTO_IPG_NAME not in {
        item.lower() for item in merged
    }:
        merged.append(CRYPTO_IPG_NAME)
    if Settings.jibit_ipg_enabled and "jibit-ipg" not in {
        str(item).lower() for item in merged
    }:
        merged.append("jibit-ipg")
    return merged


def map_crypto_status(status: str) -> PaymentStatus:
    normalized = (status or "").upper()
    if normalized in _PAID_STATUSES:
        return PaymentStatus.SUCCESS
    if normalized in _FAILED_STATUSES:
        return PaymentStatus.FAILED
    return PaymentStatus.PENDING


def convert_to_crypto_amount(
    amount: Decimal,
    currency: str,
) -> tuple[Decimal, str]:
    code = (currency or "").upper()
    if code in _STABLE_CRYPTO:
        converted = Decimal(amount).quantize(_USDT_QUANT, rounding=ROUND_HALF_UP)
        if converted <= 0:
            raise BaseHTTPException(
                400,
                "crypto_amount_too_small",
                "Crypto amount is too small",
            )
        return converted, code
    if code in NATIVE_NETWORKS:
        converted = Decimal(amount).quantize(_NATIVE_QUANT, rounding=ROUND_HALF_UP)
        if converted <= 0:
            raise BaseHTTPException(
                400,
                "crypto_amount_too_small",
                "Crypto amount is too small",
            )
        return converted, code
    raise BaseHTTPException(
        400,
        "unsupported_crypto_currency",
        f"Currency {code} cannot be paid with crypto",
    )


def panel_checkout_url(purchase_uid: str) -> str:
    base = Settings.panel_url.rstrip("/")
    return f"{base}/dashboard/account/billing/checkout/?purchase_id={purchase_uid}"


def checkout_url_for_purchase(purchase: object) -> str:
    uid = purchase.uid
    ipgs = [str(item).lower() for item in (purchase.available_ipgs or [])]
    if CRYPTO_IPG_NAME in ipgs:
        return panel_checkout_url(uid)
    return f"{Settings.core_url}{Settings.base_path}/purchases/{uid}/start"


def crypto_callback_url(purchase_uid: str) -> str:
    return (
        f"{Settings.shop_public_url.rstrip('/')}{Settings.base_path}"
        f"/purchases/{purchase_uid}/crypto-callback"
    )


def payment_from_crypto_response(data: Mapping[str, Any]) -> PaymentSchema:
    expires_raw = data.get("expires_at")
    expires_at: datetime | None
    if isinstance(expires_raw, datetime):
        expires_at = expires_raw
    elif expires_raw:
        expires_at = datetime.fromisoformat(str(expires_raw).replace("Z", "+00:00"))
    else:
        expires_at = None
    return PaymentSchema(
        uid=str(data["id"]),
        ipg=CRYPTO_IPG_NAME,
        status=map_crypto_status(str(data.get("status") or "")),
        wallet_address=str(data.get("wallet_address") or "") or None,
        network=str(data.get("network") or "") or None,
        payment_url=str(data.get("payment_url") or "") or None,
        crypto_amount=Decimal(str(data.get("amount") or "0")),
        crypto_currency=str(data.get("currency") or "") or None,
        expires_at=expires_at,
        failure_reason=None,
        meta_data={
            "tx_hash": data.get("tx_hash"),
            "confirmations": data.get("confirmations"),
        },
    )


def _format_crypto_amount(amount: Decimal, currency: str | None) -> str:
    code = (currency or "").upper()
    quant = _NATIVE_QUANT if code in NATIVE_NETWORKS else _USDT_QUANT
    quantized = amount.quantize(quant, rounding=ROUND_HALF_UP)
    return format(quantized, "f").rstrip("0").rstrip(".") or "0"


def crypto_view(payment: PaymentSchema) -> dict[str, str | None]:
    expires = payment.expires_at.isoformat() if payment.expires_at else None
    amount = (
        _format_crypto_amount(payment.crypto_amount, payment.crypto_currency)
        if payment.crypto_amount is not None
        else None
    )
    return {
        "payment_id": payment.uid,
        "payment_url": payment.payment_url,
        "wallet_address": payment.wallet_address,
        "network": payment.network,
        "amount": amount,
        "currency": payment.crypto_currency,
        "expires_at": expires,
        "status": payment.status.value,
    }


def normalize_network(network: str | None) -> str:
    value = (network or Settings.crypto_default_network or "TRON").upper()
    if value not in CRYPTO_NETWORKS:
        raise BaseHTTPException(
            400,
            "unsupported_crypto_network",
            f"Network {value} is not supported",
        )
    return value


async def quote_crypto_amount(
    amount: Decimal,
    from_currency: str,
    to_currency: str,
) -> tuple[Decimal, str]:
    try:
        async with _crypto_client() as client:
            response = await client.get(
                "/rates/quote",
                params={
                    "from": from_currency.upper(),
                    "to": to_currency.upper(),
                    "amount": format(Decimal(amount), "f"),
                },
            )
            response.raise_for_status()
    except BaseHTTPException:
        raise
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code if exc.response is not None else 502
        if status_code == 400:
            raise BaseHTTPException(
                400,
                "unsupported_crypto_currency",
                f"Currency {from_currency} cannot be paid with crypto",
            ) from exc
        raise BaseHTTPException(
            503,
            "crypto_rate_unavailable",
            "Could not resolve crypto rate",
        ) from exc
    except Exception as exc:
        raise BaseHTTPException(
            503,
            "crypto_rate_unavailable",
            "Could not resolve crypto rate",
        ) from exc
    body = response.json()
    quoted = Decimal(str(body["amount_out"]))
    if quoted <= 0:
        raise BaseHTTPException(
            400,
            "crypto_amount_too_small",
            "Crypto amount is too small",
        )
    return quoted, str(body.get("to") or to_currency).upper()


@asynccontextmanager
async def _crypto_client() -> AsyncIterator[httpx.AsyncClient]:
    if not is_crypto_configured():
        raise BaseHTTPException(
            503,
            "crypto_not_configured",
            "Crypto IPG is not configured",
        )
    headers = {
        "X-API-Key": Settings.crypto_ipg_api_key,
        "Accept": "application/json",
    }
    async with httpx.AsyncClient(
        base_url=Settings.crypto_ipg_url.rstrip("/"),
        headers=headers,
        timeout=30,
    ) as client:
        yield client


async def create_crypto_payment(
    *,
    purchase: object,
    network: str | None = None,
) -> PaymentSchema:
    require_crypto_enabled()
    if not is_crypto_configured():
        raise BaseHTTPException(
            503,
            "crypto_not_configured",
            "Crypto IPG is not configured",
        )
    chain = normalize_network(network)
    currency_code = str(purchase.currency or "").upper()
    purchase_amount = Decimal(str(purchase.amount))
    if currency_code in _FX_CURRENCIES:
        amount, currency = await quote_crypto_amount(
            purchase_amount, currency_code, "USDT"
        )
    else:
        amount, currency = convert_to_crypto_amount(purchase_amount, currency_code)
    if currency in NATIVE_NETWORKS:
        chain = NATIVE_NETWORKS[currency]
    purchase_uid = str(purchase.uid)
    payload = {
        "amount": str(amount),
        "currency": currency,
        "network": chain,
        "callback_url": crypto_callback_url(purchase_uid),
    }
    try:
        async with _crypto_client() as client:
            response = await client.post(
                "/payments",
                json=payload,
                headers={"Idempotency-Key": f"shop-{purchase_uid}-{chain}-{currency}"},
            )
            response.raise_for_status()
    except BaseHTTPException:
        raise
    except Exception as exc:
        raise BaseHTTPException(
            502,
            "crypto_ipg_error",
            "Crypto IPG rejected the payment",
        ) from exc
    return payment_from_crypto_response(response.json())


async def get_crypto_payment(payment_id: str) -> PaymentSchema:
    try:
        async with _crypto_client() as client:
            response = await client.get(f"/payments/{payment_id}")
            response.raise_for_status()
    except BaseHTTPException:
        raise
    except Exception as exc:
        raise BaseHTTPException(
            502,
            "crypto_ipg_error",
            "Could not read crypto payment",
        ) from exc
    return payment_from_crypto_response(response.json())


async def handle_crypto_callback(
    purchase_uid: str,
    payload: Mapping[str, Any],
) -> Purchase:
    from apps.purchase.models import Purchase
    from apps.purchase.services import fulfill_paid_purchase, verify_purchase

    purchase = await Purchase.get_by_uid(purchase_uid)
    if purchase is None:
        raise BaseHTTPException(404, "purchase_not_found", "Purchase not found")
    adopt_trace_id((purchase.meta_data or {}).get("trace_id"))
    payment_id = str(payload.get("id") or "")
    if payment_id not in purchase.tries:
        raise BaseHTTPException(
            400,
            "unknown_crypto_payment",
            "Payment does not belong to this purchase",
        )
    purchase = await verify_purchase(purchase.tenant_id, purchase)
    return await fulfill_paid_purchase(purchase)
