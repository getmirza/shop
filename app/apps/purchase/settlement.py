"""
One settlement path for gateway payments, shared by the callback and the reconciler.

A purchase moves between states only through atomic, conditional updates
(``find_one_and_update`` on the current status), each appending an audit entry
to ``Purchase.transitions``. Whatever runs first (the payer's return, the
reconciler, a reload), a successful payment is:

1. marked SUCCESS once, with ``ledger_status`` and ``delivery_status`` pending;
2. posted to Accounting once: one compound proposal (treasury -> buyer top-up,
   buyer -> shop debit) under the idempotency key ``shop-purchase:<uid>``;
3. delivered once: the basket claim plus per-item SaaS idempotency keys.

Steps 2 and 3 record their own completion and are retried until done, so a
crash or an Accounting outage between steps never loses or repeats work.
Crypto purchases keep their existing path and are not handled here.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
from beanie.odm.utils.encoder import Encoder
from pymongo import ReturnDocument

from apps.purchase.crypto import is_crypto_ipg
from apps.tenant.models import Tenant
from server.config import Settings
from utils.accounting import AccountingClient
from utils.currency import Currency
from utils.ipg import (
    PaymentSchema,
    PaymentStatus,
    get_payment_ipg_service_url,
    provider_payment_amount,
)
from utils.tracing import get_trace_id

from .models import Purchase

if TYPE_CHECKING:
    from apps.basket.models import Basket

logger = logging.getLogger("shop.settlement")

SOURCE_CALLBACK = "callback"
SOURCE_RECONCILER = "reconciler"
# One later passive re-read of a failed purchase (a late success whose
# redirect back to Shop was lost).
SOURCE_LATE_RECHECK = "late_recheck"
RECHECK_SOURCES = frozenset({SOURCE_CALLBACK, SOURCE_LATE_RECHECK})
# Marks a second paid attempt of an already paid purchase (to be refunded).
DUPLICATE_PAYMENT = "duplicate_payment_needs_refund"
# Gateways whose adapter offers an internal ``POST /payments/{uid}/reconcile``.
RECONCILABLE_IPGS = frozenset({"zibal", "payping"})
OPEN_STATUSES = [PaymentStatus.INIT.value, PaymentStatus.PENDING.value]
LEDGER_SCOPE = "create:finance/accounting/compoundproposal"
# A basket claimed this long ago but still not marked delivered was interrupted.
STALE_CLAIM_AFTER = timedelta(minutes=10)


def uses_legacy_settlement(purchase: Purchase) -> bool:
    """
    Free purchases, crypto and gateways without a reconcile endpoint.

    Those keep the verify path used before this module (crypto has its own
    callback and fulfilment; other gateways are not enabled for Mirza).
    """
    if purchase.amount == 0:
        return True
    return any(
        trial.ipg.lower() not in RECONCILABLE_IPGS for trial in purchase.tries.values()
    )


def now_utc() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def audit_entry(
    previous: str | None,
    new: str,
    *,
    reason: str | None,
    source: str,
    gateway_code: str | None = None,
    try_uid: str | None = None,
) -> dict[str, Any]:
    """One audit record. No personal data or secrets: ids, states and codes only."""
    entry: dict[str, Any] = {
        "from": previous,
        "to": new,
        "reason": reason,
        "gateway_code": gateway_code,
        "source": source,
        "trace_id": get_trace_id(),
        "at": now_utc(),
    }
    if try_uid:
        entry["try_uid"] = try_uid
    return entry


def _log_transition(purchase_uid: str, entry: dict[str, Any]) -> None:
    logger.info(
        "purchase transition purchase=%s try=%s from=%s to=%s reason=%s "
        "gateway_code=%s source=%s",
        purchase_uid,
        entry.get("try_uid"),
        entry["from"],
        entry["to"],
        entry["reason"],
        entry["gateway_code"],
        entry["source"],
    )


async def reload(purchase: Purchase) -> Purchase:
    fresh = await Purchase.get(purchase.id)
    return fresh if fresh is not None else purchase


async def transition_purchase(
    purchase: Purchase,
    from_statuses: list[str],
    to_status: PaymentStatus,
    *,
    reason: str | None,
    source: str,
    gateway_code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> bool:
    """Move the purchase to ``to_status`` only from ``from_statuses``. True if moved."""
    entry = audit_entry(
        str(purchase.status),
        to_status.value,
        reason=reason,
        source=source,
        gateway_code=gateway_code,
    )
    updated = await Purchase.get_pymongo_collection().find_one_and_update(
        {"_id": purchase.id, "status": {"$in": from_statuses}},
        {
            "$set": {"status": to_status.value, "updated_at": entry["at"]}
            | (extra or {}),
            "$push": {"transitions": entry},
        },
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        return False
    _log_transition(purchase.uid, entry)
    return True


async def transition_try(
    purchase: Purchase,
    try_uid: str,
    from_statuses: list[str],
    to_status: PaymentStatus,
    *,
    reason: str | None,
    source: str,
    gateway_code: str | None = None,
) -> bool:
    """Atomically move one payment attempt (``tries.<uid>``) to ``to_status``."""
    previous = purchase.tries[try_uid].status
    entry = audit_entry(
        str(previous),
        to_status.value,
        reason=reason,
        source=source,
        gateway_code=gateway_code,
        try_uid=try_uid,
    )
    field = f"tries.{try_uid}"
    values: dict[str, Any] = {
        f"{field}.status": to_status.value,
        f"{field}.verified_at": entry["at"],
        "updated_at": entry["at"],
    }
    if to_status == PaymentStatus.FAILED:
        values[f"{field}.failure_reason"] = reason
    updated = await Purchase.get_pymongo_collection().find_one_and_update(
        {"_id": purchase.id, f"{field}.status": {"$in": from_statuses}},
        {"$set": values, "$push": {"transitions": entry}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        return False
    _log_transition(purchase.uid, entry)
    return True


async def attach_attempt(purchase: Purchase, payment: PaymentSchema) -> bool:
    """
    Add a new payment attempt to an open purchase, atomically.

    Never a full-document save: the purchase may have been settled while the
    gateway was creating the payment, and a stale copy written back would
    revert it. Returns False (nothing written) when the purchase is no
    longer open.
    """
    entry = audit_entry(
        str(purchase.status),
        PaymentStatus.PENDING.value,
        reason=f"attempt_started:{payment.ipg}",
        source="start",
        try_uid=payment.uid,
    )
    updated = await Purchase.get_pymongo_collection().find_one_and_update(
        {"_id": purchase.id, "status": {"$in": OPEN_STATUSES}},
        {
            "$set": {
                f"tries.{payment.uid}": Encoder().encode(payment.model_dump()),
                "status": PaymentStatus.PENDING.value,
                "updated_at": entry["at"],
            },
            "$push": {"transitions": entry},
        },
    )
    if updated is None:
        logger.warning(
            "attempt not attached, purchase no longer open purchase=%s try=%s",
            purchase.uid,
            payment.uid,
        )
        return False
    purchase.tries[payment.uid] = payment
    purchase.status = PaymentStatus.PENDING
    return True


async def fail_overdue_at_start(purchase: Purchase) -> None:
    """
    Fail an overdue purchase whose payer tries to pay again.

    Only when no attempt is still open: an open attempt may have been paid
    and is settled (or expired) by the reconciler instead.
    """
    if any(trial.status.is_open() for trial in purchase.tries.values()):
        return
    if await transition_purchase(
        purchase,
        OPEN_STATUSES,
        PaymentStatus.FAILED,
        reason="overdue",
        source="start",
        extra={"failure_reason": "overdue"},
    ):
        purchase.status = PaymentStatus.FAILED


@dataclass(frozen=True)
class GatewayAnswer:
    """What a gateway adapter reported for one attempt (``None``: no answer)."""

    status: PaymentStatus | None
    amount: Decimal | None = None
    failure_reason: str | None = None
    failure_code: str | None = None
    error: str | None = None
    # The adapter cannot settle this attempt on its own (e.g. PayPing rejected
    # verify after a paid callback): a human must look now.
    review_required: bool = False


async def ask_gateway(trial: PaymentSchema, *, active: bool) -> GatewayAnswer:
    """
    Ask the attempt's adapter for its status.

    ``active`` (reconciler) asks the adapter to check with the provider first;
    otherwise the adapter's recorded status is read (the callback already
    verified with the provider before redirecting here).
    """
    ipg = trial.ipg.lower()
    if ipg not in RECONCILABLE_IPGS:
        return GatewayAnswer(None, error="unsupported_gateway")
    url = f"{get_payment_ipg_service_url(ipg)}/{trial.uid}"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            if active:
                response = await client.post(f"{url}/reconcile")
            else:
                response = await client.get(url)
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError) as error:
        logger.warning(
            "gateway query failed try=%s ipg=%s error_type=%s",
            trial.uid,
            ipg,
            type(error).__name__,
        )
        return GatewayAnswer(None, error=f"gateway_error:{type(error).__name__}")
    raw_status = str(body.get("status", ""))
    try:
        status = PaymentStatus(raw_status)
    except ValueError:
        # CREATING / CREATION_UNKNOWN and anything new: still open.
        status = PaymentStatus.PENDING
    amount = body.get("amount")
    return GatewayAnswer(
        status,
        amount=Decimal(str(amount)) if amount is not None else None,
        failure_reason=body.get("failure_reason"),
        failure_code=(
            str(body["failure_code"]) if body.get("failure_code") is not None else None
        ),
        review_required=bool(body.get("review_required")),
    )


def amount_matches(
    purchase: Purchase, trial: PaymentSchema, answer: GatewayAnswer
) -> bool:
    """The gateway must report exactly the purchase amount (in provider units)."""
    if answer.amount is None:
        return False
    try:
        expected = provider_payment_amount(trial.ipg, purchase.amount)
    except Exception:  # an unconvertible amount never matches
        return False
    return answer.amount == expected


async def apply_gateway_answers(purchase: Purchase, *, source: str) -> Purchase:
    """
    Ask the attempts' gateways and record successes and failures.

    Attempts are asked one at a time. Once one attempt is paid, the others are
    only read, never verified: verifying captures the money, and a second
    capture would charge the payer twice (an unverified payment is returned
    to the payer by the bank). An attempt the adapter already captured anyway
    (the payer came back from it) is recorded as a duplicate to refund.
    """
    active = source == SOURCE_RECONCILER
    # On the payer's return (and once more later) a failed attempt is asked
    # again: the adapter may have verified a late but genuine payment.
    recheck = {PaymentStatus.FAILED} if source in RECHECK_SOURCES else set()
    trials = [
        trial
        for trial in purchase.tries.values()
        if (trial.status.is_open() or trial.status in recheck)
        and not is_crypto_ipg(trial.ipg)
    ]
    winner = successful_try(purchase)
    for trial in trials:
        answer = await ask_gateway(trial, active=active and winner is None)
        if answer.review_required and answer.status != PaymentStatus.SUCCESS:
            # A verified success always settles (with the amount check
            # below): a stale or forged review flag must not block a payment.
            await flag_for_review(
                purchase,
                f"gateway_review:{answer.failure_code or answer.failure_reason}",
                source=source,
            )
            continue
        if answer.status == PaymentStatus.SUCCESS:
            if not amount_matches(purchase, trial, answer):
                logger.error(
                    "gateway amount mismatch purchase=%s try=%s ipg=%s "
                    "expected=%s reported=%s",
                    purchase.uid,
                    trial.uid,
                    trial.ipg,
                    purchase.amount,
                    answer.amount,
                )
                await flag_for_review(purchase, "amount_mismatch", source=source)
                continue
            if winner is not None and winner.uid != trial.uid:
                await record_duplicate(purchase, trial, source=source)
                continue
            await transition_try(
                purchase,
                trial.uid,
                [*OPEN_STATUSES, PaymentStatus.FAILED.value],
                PaymentStatus.SUCCESS,
                reason="gateway_verified",
                source=source,
            )
            purchase = await reload(purchase)
            winner = successful_try(purchase)
        elif answer.status == PaymentStatus.FAILED:
            await transition_try(
                purchase,
                trial.uid,
                OPEN_STATUSES,
                PaymentStatus.FAILED,
                reason=answer.failure_reason or "gateway_failed",
                gateway_code=answer.failure_code,
                source=source,
            )
    return await reload(purchase)


async def flag_for_review(purchase: Purchase, reason: str, *, source: str) -> None:
    """Mark an open purchase for a human; the status itself is not changed."""
    entry = audit_entry(
        str(purchase.status), str(purchase.status), reason=reason, source=source
    )
    entry["review"] = True
    updated = await Purchase.get_pymongo_collection().find_one_and_update(
        {"_id": purchase.id, "reconcile_state": {"$ne": "manual_review"}},
        {
            "$set": {"reconcile_state": "manual_review", "updated_at": entry["at"]},
            "$push": {"transitions": entry},
        },
    )
    if updated is not None:
        logger.warning(
            "purchase needs manual review purchase=%s reason=%s source=%s",
            purchase.uid,
            reason,
            source,
        )


def paid_tries(purchase: Purchase) -> list[PaymentSchema]:
    """Paid non-crypto attempts not yet marked duplicate, earliest first."""
    paid = [
        trial
        for trial in purchase.tries.values()
        if trial.status == PaymentStatus.SUCCESS
        and not is_crypto_ipg(trial.ipg)
        and trial.failure_reason != DUPLICATE_PAYMENT
    ]
    epoch = datetime.min.replace(tzinfo=UTC)
    return sorted(paid, key=lambda t: (as_utc(t.verified_at) or epoch, t.uid))


def successful_try(purchase: Purchase) -> PaymentSchema | None:
    """The one attempt that pays for the purchase (stable across calls)."""
    paid = paid_tries(purchase)
    return paid[0] if paid else None


async def record_duplicate(
    purchase: Purchase, trial: PaymentSchema, *, source: str
) -> None:
    """A second captured payment: record it for a refund and flag the purchase."""
    entry = audit_entry(
        str(trial.status),
        PaymentStatus.SUCCESS.value,
        reason=DUPLICATE_PAYMENT,
        source=source,
        try_uid=trial.uid,
    )
    field = f"tries.{trial.uid}"
    updated = await Purchase.get_pymongo_collection().find_one_and_update(
        {"_id": purchase.id, f"{field}.failure_reason": {"$ne": DUPLICATE_PAYMENT}},
        {
            "$set": {
                f"{field}.status": PaymentStatus.SUCCESS.value,
                f"{field}.failure_reason": DUPLICATE_PAYMENT,
                f"{field}.verified_at": entry["at"],
                "updated_at": entry["at"],
            },
            "$inc": {"duplicate_payment_count": 1},
            "$push": {"transitions": entry},
        },
    )
    if updated is not None:
        logger.error(
            "duplicate payment captured, refund needed purchase=%s try=%s ipg=%s "
            "amount=%s",
            purchase.uid,
            trial.uid,
            trial.ipg,
            purchase.amount,
        )
    await flag_for_review(purchase, "duplicate_payment", source=source)


async def mark_extra_paid_tries(purchase: Purchase, *, source: str) -> Purchase:
    """Concurrent callers may each record a paid attempt: keep one, flag the rest."""
    for extra in paid_tries(purchase)[1:]:
        await record_duplicate(purchase, extra, source=source)
    return await reload(purchase)


async def mark_paid(purchase: Purchase, trial: PaymentSchema, *, source: str) -> bool:
    """Purchase -> SUCCESS once, opening the ledger and delivery steps."""
    return await transition_purchase(
        purchase,
        [*OPEN_STATUSES, PaymentStatus.FAILED.value],
        PaymentStatus.SUCCESS,
        reason=f"gateway_verified:{trial.ipg}",
        source=source,
        extra={
            "verified_at": now_utc(),
            "ledger_status": "pending" if purchase.amount > 0 else "posted",
            "delivery_status": "pending" if purchase.basket_id else "not_applicable",
        },
    )


async def settle_purchase(purchase: Purchase, *, source: str) -> Purchase:
    """
    Bring a traditional-gateway purchase up to date with its gateways.

    Shared by the payment callback and the reconciler. Safe to run any number
    of times, concurrently.
    """
    if str(purchase.currency) != Currency.IRR.value:
        # Zibal and PayPing charge rials; any other currency would make the
        # ledger record money the gateway never received.
        await flag_for_review(purchase, "unsupported_currency", source=source)
        return await reload(purchase)
    has_open_tries = any(
        trial.status.is_open() and not is_crypto_ipg(trial.ipg)
        for trial in purchase.tries.values()
    )
    if (
        purchase.status.is_open()
        or purchase.status == PaymentStatus.FAILED
        or (purchase.status == PaymentStatus.SUCCESS and has_open_tries)
    ):
        purchase = await apply_gateway_answers(purchase, source=source)
        purchase = await mark_extra_paid_tries(purchase, source=source)
        trial = successful_try(purchase)
        if trial is not None and purchase.status != PaymentStatus.SUCCESS:
            await mark_paid(purchase, trial, source=source)
            purchase = await reload(purchase)
        elif purchase.status.is_open():
            await fail_if_finished(purchase, source=source)
            purchase = await reload(purchase)
    if purchase.status == PaymentStatus.SUCCESS:
        purchase = await complete_paid_purchase(purchase, source=source)
    return purchase


async def fail_if_finished(purchase: Purchase, *, source: str) -> None:
    """
    Fail an open purchase whose every attempt failed, once it is overdue.

    Before the purchase window ends the payer may still retry with another
    attempt, so the purchase itself stays open.
    """
    if not purchase.is_overdue():
        return
    trials = list(purchase.tries.values())
    if not trials:
        if source == SOURCE_RECONCILER:
            await transition_purchase(
                purchase,
                [PaymentStatus.INIT.value],
                PaymentStatus.FAILED,
                reason="expired_unstarted",
                source=source,
                extra={"failure_reason": "expired_unstarted"},
            )
        return
    if any(trial.status.is_open() for trial in trials):
        return
    if any(trial.status != PaymentStatus.FAILED for trial in trials):
        return
    reason = trials[-1].failure_reason or "gateway_failed"
    await transition_purchase(
        purchase,
        OPEN_STATUSES,
        PaymentStatus.FAILED,
        reason=reason,
        source=source,
        extra={"failure_reason": reason},
    )


async def complete_paid_purchase(purchase: Purchase, *, source: str) -> Purchase:
    """Run the ledger and delivery steps that are still pending."""
    if purchase.ledger_status == "pending":
        await post_ledger(purchase, source=source)
    if purchase.delivery_status == "pending":
        await deliver(purchase, source=source)
    return await reload(purchase)


def ledger_payload(
    purchase: Purchase,
    trial: PaymentSchema,
    treasury_wallet_id: str,
    shop_wallet_id: str,
) -> dict[str, Any]:
    """
    The compound proposal for one gateway payment.

    Deterministic (no timestamps or trace ids) so that a replay under the same
    idempotency key is accepted by Accounting rather than rejected as a conflict.
    """
    amount = str(purchase.amount)
    return {
        "description": f"Gateway payment for Shop purchase {purchase.uid}",
        "status": "init",
        "idempotency_key": f"shop-purchase:{purchase.uid}",
        "meta_data": {
            "source": "shop_gateway_settlement",
            "purchase_id": purchase.uid,
            "payment_id": trial.uid,
            "ipg": trial.ipg,
        },
        "legs": [
            {
                "currency": str(purchase.currency),
                "amount": amount,
                "participants": [
                    {"wallet_id": treasury_wallet_id, "amount": f"-{amount}"},
                    {"wallet_id": purchase.wallet_id, "amount": amount},
                ],
            },
            {
                "currency": str(purchase.currency),
                "amount": amount,
                "participants": [
                    {"wallet_id": purchase.wallet_id, "amount": f"-{amount}"},
                    {"wallet_id": shop_wallet_id, "amount": amount},
                ],
            },
        ],
    }


async def _set_ledger(purchase: Purchase, values: dict[str, Any]) -> None:
    await Purchase.get_pymongo_collection().update_one(
        {"_id": purchase.id, "ledger_status": "pending"},
        {"$set": values | {"updated_at": now_utc()}},
    )


async def post_ledger(purchase: Purchase, *, source: str) -> bool:
    """Record the gateway receipt and the purchase debit in Accounting, once."""
    trial = successful_try(purchase)
    if trial is None:
        return False
    tenant = await Tenant.get_by_tenant_id(purchase.tenant_id)
    treasury = (tenant.treasury_wallet_id if tenant else None) or (
        Settings.shop_treasury_wallet_id
    )
    if tenant is None or not treasury:
        logger.error(
            "ledger not posted: treasury wallet not configured purchase=%s",
            purchase.uid,
        )
        await _set_ledger(purchase, {"ledger_error": "treasury_wallet_not_configured"})
        return False
    payload = ledger_payload(purchase, trial, treasury, tenant.wallet_id)
    try:
        async with AccountingClient(purchase.tenant_id) as client:
            await client.get_token(LEDGER_SCOPE)
            response = await client.post("/compound-proposals", json=payload)
            response.raise_for_status()
            body = response.json()
    except Exception as error:  # retried by the reconciler
        logger.warning(
            "ledger post failed purchase=%s source=%s error_type=%s",
            purchase.uid,
            source,
            type(error).__name__,
        )
        await _set_ledger(purchase, {"ledger_error": type(error).__name__})
        return False
    status = str(body.get("status"))
    if status != "completed":
        logger.warning(
            "ledger proposal not completed purchase=%s proposal=%s status=%s",
            purchase.uid,
            body.get("uid"),
            status,
        )
        await _set_ledger(
            purchase,
            {
                "ledger_error": f"proposal_{status}",
                "ledger_proposal_id": body.get("uid"),
            },
        )
        return False
    await Purchase.get_pymongo_collection().update_one(
        {"_id": purchase.id, "ledger_status": "pending"},
        {
            "$set": {
                "ledger_status": "posted",
                "ledger_proposal_id": body.get("uid"),
                "ledger_error": None,
                "updated_at": now_utc(),
            },
            "$push": {
                "transitions": audit_entry(
                    "ledger_pending",
                    "ledger_posted",
                    reason="accounting_completed",
                    source=source,
                )
            },
        },
    )
    logger.info(
        "ledger posted purchase=%s proposal=%s source=%s",
        purchase.uid,
        body.get("uid"),
        source,
    )
    return True


async def _set_delivery(purchase: Purchase, values: dict[str, Any]) -> None:
    await Purchase.get_pymongo_collection().update_one(
        {"_id": purchase.id, "delivery_status": "pending"},
        {"$set": values | {"updated_at": now_utc()}},
    )


async def mark_delivered(purchase: Purchase, *, source: str, reason: str) -> None:
    await Purchase.get_pymongo_collection().update_one(
        {"_id": purchase.id, "delivery_status": "pending"},
        {
            "$set": {
                "delivery_status": "delivered",
                "delivery_error": None,
                "updated_at": now_utc(),
            },
            "$push": {
                "transitions": audit_entry(
                    "delivery_pending", "delivered", reason=reason, source=source
                )
            },
        },
    )
    logger.info(
        "purchase delivered purchase=%s source=%s reason=%s",
        purchase.uid,
        source,
        reason,
    )


def basket_mismatch(basket: "Basket", purchase: Purchase) -> str | None:
    """
    Why ``purchase`` may not deliver ``basket`` (None when it may).

    The basket must name this purchase as its payment (set by checkout, not by
    the client), and the purchase must charge exactly the basket's price.
    """
    if basket.purchase_id != purchase.uid:
        return "basket_not_paid_by_this_purchase"
    if Decimal(basket.amount) != Decimal(purchase.amount) or str(
        basket.currency
    ) != str(purchase.currency):
        return "basket_amount_mismatch"
    return None


async def deliver(purchase: Purchase, *, source: str) -> bool:
    """Deliver the purchased basket once; True once it is delivered."""
    from apps.basket import services as basket_services
    from apps.basket.models import Basket
    from apps.basket.schemas import BasketStatusEnum

    basket = await Basket.get_item(
        uid=purchase.basket_id,
        tenant_id=purchase.tenant_id,
        user_id=purchase.user_id,
    )
    if basket is None:
        logger.error(
            "delivery impossible: basket missing purchase=%s basket=%s",
            purchase.uid,
            purchase.basket_id,
        )
        await _set_delivery(purchase, {"delivery_error": "basket_not_found"})
        return False
    mismatch = basket_mismatch(basket, purchase)
    if mismatch:
        # Never deliver a basket this purchase did not pay for in full.
        logger.error(
            "delivery refused purchase=%s basket=%s reason=%s",
            purchase.uid,
            basket.uid,
            mismatch,
        )
        await _set_delivery(purchase, {"delivery_error": mismatch})
        await flag_for_review(purchase, mismatch, source=source)
        return False
    try:
        if basket.status != BasketStatusEnum.paid:
            delivered = await basket_services.fulfil_basket(basket)
            if not delivered:
                # Another call holds the claim and records delivery itself.
                return False
            await mark_delivered(purchase, source=source, reason="basket_fulfilled")
            return True
        claimed_at = as_utc(basket.paid_claimed_at)
        if claimed_at is None:
            # Paid by the code before this change, which delivered on claim.
            await mark_delivered(purchase, source=source, reason="basket_already_paid")
            return True
        if now_utc() - claimed_at < STALE_CLAIM_AFTER:
            return False
        # The claim was taken but delivery never recorded (crash, restart):
        # enrollments carry idempotency keys, so delivering again is safe.
        logger.warning(
            "redelivering interrupted basket purchase=%s basket=%s",
            purchase.uid,
            basket.uid,
        )
        await basket_services.purchase_basket_saas(basket, basket.tenant_id)
        await mark_delivered(purchase, source=source, reason="interrupted_redelivered")
    except Exception as error:  # retried by the reconciler
        logger.warning(
            "delivery failed purchase=%s source=%s error_type=%s",
            purchase.uid,
            source,
            type(error).__name__,
        )
        await _set_delivery(purchase, {"delivery_error": type(error).__name__})
        return False
    return True
