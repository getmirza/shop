import asyncio
import logging
from decimal import Decimal

import httpx
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from ufaas.proposal import ProposalSchema

from apps.purchase.crypto import (
    create_crypto_payment,
    crypto_view,
    get_crypto_payment,
    is_crypto_ipg,
    merge_available_ipgs,
    normalize_network,
    panel_checkout_url,
    require_crypto_enabled,
)
from apps.tenant.models import Tenant
from server.config import Settings
from utils.accounting import AccountingClient
from utils.currency import Currency
from utils.ipg import (
    IPGPaymentSchema,
    PaymentSchema,
    PaymentStatus,
    create_payment,
    get_payment_ipg_service_url,
    get_payment_ipg_url,
)

from .models import Purchase
from .settlement import attach_attempt, basket_mismatch, fail_overdue_at_start


async def purchases_options(purchase: Purchase) -> list[str]:
    tenant = await Tenant.get_by_tenant_id(purchase.tenant_id)
    return merge_available_ipgs(tenant.ipgs if tenant else None)


def successful_crypto_try(purchase: Purchase) -> PaymentSchema | None:
    for trial in purchase.tries.values():
        if is_crypto_ipg(trial.ipg) and trial.status == PaymentStatus.SUCCESS:
            return trial
    return None


async def _start_rejection(
    purchase: Purchase, ipg: str, amount: Decimal | None
) -> dict | None:
    """Why a payment attempt may not start (None when it may)."""
    if purchase.is_overdue():
        await fail_overdue_at_start(purchase)
        return {
            "status": False,
            "message": "Purchase is overdue",
            "error": "purchase_overdue",
        }
    if amount is not None and amount != purchase.amount:
        # A payer-chosen amount let a smaller gateway payment complete the
        # whole purchase. The gateway must always charge the purchase amount.
        return {
            "status": False,
            "message": "Payment amount must equal the purchase amount",
            "error": "invalid_amount",
        }
    if not purchase.status.is_open():
        return {
            "status": False,
            "message": f"Purchase was {purchase.status}",
            "error": "invalid_purchase",
        }
    if (
        purchase.amount
        and not is_crypto_ipg(ipg)
        and str(purchase.currency) != Currency.IRR.value
    ):
        # Card gateways charge rials only.
        return {
            "status": False,
            "message": "Gateway payments must be in IRR",
            "error": "unsupported_currency",
        }
    return None


def _settled_meanwhile() -> dict:
    return {
        "status": False,
        "message": "Purchase was settled while the payment was being created",
        "error": "invalid_purchase",
    }


async def start_purchase(
    purchase: Purchase,
    tenant_id: str,
    ipg: str,
    *,
    amount: Decimal | None = None,
    user_id: str | None = None,
    phone: str | None = None,
    network: str | None = None,
    **kwargs: object,
) -> dict:
    del kwargs
    if is_crypto_ipg(ipg):
        require_crypto_enabled()
    rejection = await _start_rejection(purchase, ipg, amount)
    if rejection is not None:
        return rejection
    amount = purchase.amount

    callback_url = (
        f"{Settings.core_url}{Settings.base_path}/purchases/{purchase.uid}/verify"
    )

    if amount == 0:
        return {"status": True, "uid": purchase.uid, "url": callback_url}

    if is_crypto_ipg(ipg):
        chain = normalize_network(network)
        payment = await create_crypto_payment(purchase=purchase, network=chain)
        if not await attach_attempt(purchase, payment):
            return _settled_meanwhile()
        return {
            "status": True,
            "uid": purchase.uid,
            "ipg": "crypto",
            "url": panel_checkout_url(purchase.uid),
            "crypto": crypto_view(payment),
        }

    ipg_schema = IPGPaymentSchema(
        user_id=user_id,
        wallet_id=purchase.wallet_id,
        amount=amount,
        description=purchase.description,
        callback_url=callback_url,
        phone=phone,
        idempotency_key=f"{purchase.uid}:{len(purchase.tries) + 1}",
    )
    logging.info("IPGPaymentSchema: %s", ipg_schema.model_dump(exclude={"phone"}))

    payment = await create_payment(tenant_id, ipg, ipg_schema)
    if not await attach_attempt(purchase, payment):
        # Settled (paid, failed) while the gateway created this payment; the
        # new gateway payment is never started and expires at the adapter.
        return _settled_meanwhile()
    return {
        "status": True,
        "uid": purchase.uid,
        "ipg": ipg,
        "url": f"{get_payment_ipg_url(ipg)}/{payment.uid}/start",
    }


async def verify_payment(
    client: AccountingClient | None, payment_trials: PaymentSchema
) -> PaymentStatus:
    if not payment_trials.status.is_open():
        return payment_trials.status

    if is_crypto_ipg(payment_trials.ipg):
        payment = await get_crypto_payment(payment_trials.uid)
        payment_trials.status = payment.status
        payment_trials.wallet_address = payment.wallet_address
        payment_trials.network = payment.network
        payment_trials.payment_url = payment.payment_url
        payment_trials.crypto_amount = payment.crypto_amount
        payment_trials.crypto_currency = payment.crypto_currency
        payment_trials.expires_at = payment.expires_at
        payment_trials.meta_data = payment.meta_data
        return payment.status

    if client is None:
        raise BaseHTTPException(502, "ipg_client_missing", "IPG client is required")

    url = "/".join([
        get_payment_ipg_url(payment_trials.ipg),
        payment_trials.uid,
    ])

    if payment_trials.ipg.lower() in {"payping", "zibal"}:
        service_url = "/".join([
            get_payment_ipg_service_url(payment_trials.ipg),
            payment_trials.uid,
        ])
        async with httpx.AsyncClient(timeout=20) as ipg_client:
            response = await ipg_client.get(url=service_url)
    else:
        response = await client.get(url=url)
    response.raise_for_status()
    payment = PaymentSchema(**response.json(), ipg=payment_trials.ipg)
    return payment.status


async def verify_purchase(
    tenant_id: str, purchase: Purchase, **kwargs: object
) -> Purchase:
    del kwargs
    if purchase.amount == 0:
        return await purchase.success(None)

    trials = list(purchase.tries.values())
    has_traditional = any(not is_crypto_ipg(trial.ipg) for trial in trials)
    if has_traditional:
        async with AccountingClient(tenant_id) as client:
            await client.get_token("read:finance/ipg/payment")
            payment_statuses = await asyncio.gather(*[
                verify_payment(client, payment_trials) for payment_trials in trials
            ])
    else:
        payment_statuses = await asyncio.gather(*[
            verify_payment(None, payment_trials) for payment_trials in trials
        ])

    for payment_trial, payment_status in zip(trials, payment_statuses, strict=True):
        if payment_status == PaymentStatus.SUCCESS:
            await purchase.success_payment(payment_trial.uid, save=False)
        elif payment_status == PaymentStatus.FAILED:
            await purchase.fail_payment(payment_trial.uid, save=False)

    return await purchase.save()


async def fulfill_paid_purchase(purchase: Purchase) -> Purchase:
    if purchase.status != PaymentStatus.SUCCESS:
        return purchase
    if successful_crypto_try(purchase) is None:
        return purchase
    if not purchase.basket_id:
        return purchase

    from apps.basket.models import Basket
    from apps.basket.schemas import BasketStatusEnum
    from apps.basket.services import buy_basket, validate_basket

    basket = await Basket.get_item(
        uid=purchase.basket_id,
        tenant_id=purchase.tenant_id,
        user_id=purchase.user_id,
    )
    if basket is None or basket.status == BasketStatusEnum.paid:
        return purchase
    mismatch = basket_mismatch(basket, purchase)
    if mismatch:
        logging.error(
            "crypto delivery refused purchase=%s basket=%s reason=%s",
            purchase.uid,
            basket.uid,
            mismatch,
        )
        return purchase
    await validate_basket(basket)
    await buy_basket(basket)
    return purchase


async def refresh_crypto_tries(purchase: Purchase) -> Purchase:
    open_crypto = [
        trial
        for trial in purchase.tries.values()
        if is_crypto_ipg(trial.ipg) and trial.status.is_open()
    ]
    if not open_crypto:
        return purchase
    return await verify_purchase(purchase.tenant_id, purchase)


async def create_proposal(purchase: Purchase) -> ProposalSchema | None:
    tenant_id = purchase.tenant_id

    if purchase.amount == 0:
        return None
    if successful_crypto_try(purchase) is not None:
        logging.info(
            "skipping accounting proposal for crypto purchase %s",
            purchase.uid,
        )
        return None

    async with AccountingClient(tenant_id) as client:
        wallet = await client.get_wallet(purchase.wallet_id)

        balance = wallet.balance.get(purchase.currency)
        if not balance or balance.available < purchase.amount:
            available = balance.available if balance else 0
            logging.error(
                "insufficient_funds: amount=%s\navailable balance=%s (out of %s)",
                purchase.amount,
                available,
                balance.total if balance else 0,
            )
            raise BaseHTTPException(
                status_code=402,
                error="insufficient_funds",
                detail=(
                    "Not enough available balance in the wallet: "
                    f"needed={purchase.amount} available={available}"
                ),
            )

        tenant = await Tenant.find_one({"tenant_id": purchase.tenant_id})

        proposal = await client.create_proposal(
            from_wallet_id=purchase.wallet_id,
            to_wallet_id=tenant.wallet_id,
            currency=purchase.currency,
            amount=purchase.amount,
            description=purchase.description,
        )
    return proposal
