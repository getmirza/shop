"""
Cafe Bazaar keyboard subscriptions: verify a purchase, grant each paid period.

- **Verify.** The app sends the SKU and the purchase token after a purchase
  (and again on restore). Bazaar is asked; only a subscription Bazaar knows,
  still inside its period, grants seconds. The first user who sends a token
  owns it; the same token from another user is refused.
- **Grant.** Every paid period is one saas enrollment of ``dictation_seconds``
  that ends with the period. Its idempotency key is
  ``bazaar:<purchase token>:<period end in ms>``, so a repeated verify, a
  restore or a renewal check never grants a period twice.
- **Renewal.** Bazaar renews the subscription itself and moves
  ``validUntilTimestampMsec``. The renewal job (``renewal``) asks Bazaar again
  ``RECHECK_BEFORE`` before the period ends; a later end is a new period and
  is granted. A period that is not renewed is checked every
  ``RECHECK_EVERY`` until ``GRACE`` after its end (Bazaar retries a failed
  charge), then the subscription is expired. One Bazaar does not know any
  more is revoked (refunded or cancelled by Bazaar): it is never checked
  again. Seconds already granted stay.
"""

import logging
from datetime import UTC, datetime, timedelta

import httpx
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from pymongo.errors import DuplicateKeyError

from apps.basket.notify import notify_owner_store_payment
from server.config import Settings
from utils.accounting import AccountingClient
from utils.saas import AcquisitionType, Bundle, EnrollmentCreateSchema
from utils.tracing import get_trace_id

from . import client
from .catalog import ASSET, PLANS, Plan
from .models import BazaarSubscription, Period

logger = logging.getLogger("shop.bazaar")

RECHECK_BEFORE = timedelta(hours=6)
# Near the end of a period (the last RECHECK_BEFORE and the first hour after
# it) Bazaar is asked every 15 minutes, so a renewal is granted soon after the
# charge; later in the grace, every 2 hours (Bazaar allows 50,000 calls a day).
RECHECK_EVERY = timedelta(minutes=15)
RECHECK_LATE = timedelta(hours=2)
GRACE = timedelta(days=3)
# A failed check is tried again after 5, 10, 20 ... minutes, at most an hour.
FAILURE_BACKOFF = timedelta(minutes=5)
MAX_BACKOFF = timedelta(hours=1)


def now_utc() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    """MongoDB hands back naive UTC; compare like with like."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _msec(value: datetime) -> int:
    return int(_aware(value).timestamp() * 1000)


def grant_key(record: BazaarSubscription, valid_until: datetime) -> str:
    return f"bazaar:{record.purchase_token}:{_msec(valid_until)}"


def _plan(sku: str) -> Plan:
    plan = PLANS.get(sku)
    if plan is None:
        raise BaseHTTPException(
            status_code=400,
            error_code="unknown_product",
            detail=f"Unknown subscription product {sku!r}",
            message={"en": "Unknown product", "fa": "این بسته شناخته نشد"},
        )
    return plan


def _unavailable(reason: str) -> BaseHTTPException:
    return BaseHTTPException(
        status_code=503,
        error_code="bazaar_unavailable",
        detail=f"Bazaar did not answer clearly: {reason}",
        message={
            "en": "Bazaar is not answering. Your purchase is safe; try again soon.",
            "fa": "بازار پاسخ نمی‌دهد. خرید شما محفوظ است؛ کمی بعد دوباره امتحان کنید.",
        },
    )


async def _ask(sku: str, token: str) -> client.SubscriptionState:
    """Ask Bazaar; turn its failures into the answers the app gets."""
    try:
        return await client.subscription(sku, token)
    except client.NotConfiguredError as error:
        raise BaseHTTPException(
            status_code=503,
            error_code="bazaar_not_configured",
            detail="Bazaar purchase checks are not configured",
            message={
                "en": "Purchases cannot be checked yet. Try again later.",
                "fa": "فعلاً بررسی خرید ممکن نیست. بعداً امتحان کنید.",
            },
        ) from error
    except client.PurchaseNotFoundError as error:
        raise BaseHTTPException(
            status_code=402,
            error_code="purchase_not_found",
            detail="Bazaar does not know this purchase",
            message={
                "en": "Bazaar did not confirm this purchase.",
                "fa": "بازار این خرید را تأیید نکرد.",
            },
        ) from error
    except client.BazaarUnavailableError as error:
        raise _unavailable(str(error)) from error


def _taken() -> BaseHTTPException:
    return BaseHTTPException(
        status_code=409,
        error_code="purchase_taken",
        detail="This purchase belongs to another account",
        message={
            "en": "This purchase is already used by another Mirza account.",
            "fa": "این خرید قبلاً برای حساب دیگری از میرزا ثبت شده است.",
        },
    )


async def verify(
    *,
    tenant_id: str,
    user_id: str,
    sku: str,
    purchase_token: str,
) -> BazaarSubscription:
    """Verify a purchase with Bazaar and grant its current period (idempotent)."""
    plan = _plan(sku)
    record = await BazaarSubscription.find_one({
        "tenant_id": tenant_id,
        "purchase_token": purchase_token,
    })
    if record is not None and record.user_id != user_id:
        logger.warning(
            "bazaar.purchase_taken subscription=%s owner=%s caller=%s",
            record.uid,
            record.user_id,
            user_id,
        )
        raise _taken()
    if record is not None and record.sku != plan.sku:
        raise BaseHTTPException(
            status_code=400,
            error_code="product_mismatch",
            detail=f"This purchase is for {record.sku!r}, not {plan.sku!r}",
            message={"en": "Wrong product", "fa": "این خرید برای بستهٔ دیگری است"},
        )

    try:
        state = await _ask(plan.sku, purchase_token)
    except BaseHTTPException:
        logger.warning(
            "bazaar.verify_failed user=%s sku=%s token_tail=%s",
            user_id,
            plan.sku,
            purchase_token[-6:],
            exc_info=True,
        )
        raise

    if record is None:
        record = BazaarSubscription(
            tenant_id=tenant_id,
            user_id=user_id,
            sku=plan.sku,
            purchase_token=purchase_token,
            valid_until=state.valid_until,
            # Due now: if the grant below fails, the renewal job grants it
            # without waiting for the app to send the token again.
            next_check_at=now_utc(),
            trace_id=get_trace_id(),
        )
        try:
            await record.insert()
        except DuplicateKeyError:
            # Two sends of the same token at once: the other one saved it.
            record = await BazaarSubscription.find_one({
                "tenant_id": tenant_id,
                "purchase_token": purchase_token,
            })
            if record is None:
                raise
            if record.user_id != user_id:
                raise _taken() from None
        logger.info(
            "bazaar.subscription_recorded subscription=%s user=%s sku=%s "
            "valid_until=%s auto_renewing=%s",
            record.uid,
            user_id,
            plan.sku,
            state.valid_until.isoformat(),
            state.auto_renewing,
        )
    try:
        return await apply(record, state)
    except httpx.HTTPError as error:
        # saas did not take the grant. The record stays due, so the renewal
        # job sends the same grant again; the app may also send it again.
        logger.warning(
            "bazaar.grant_failed subscription=%s user=%s sku=%s reason=%s",
            record.uid,
            user_id,
            plan.sku,
            type(error).__name__,
        )
        raise _unavailable("grant") from error


async def apply(
    record: BazaarSubscription, state: client.SubscriptionState
) -> BazaarSubscription:
    """Bring the record to what Bazaar says; grant the period if it is new."""
    now = now_utc()
    record.last_checked_at = now
    record.check_failures = 0
    record.auto_renewing = state.auto_renewing
    record.linked_token = state.linked_token or record.linked_token
    if state.valid_until > now:
        if not any(
            _msec(period.valid_until) == _msec(state.valid_until)
            for period in record.periods
        ):
            await _grant(record, state.valid_until)
        record.valid_until = state.valid_until
        record.status = "active"
        record.next_check_at = max(
            state.valid_until - RECHECK_BEFORE, now + RECHECK_EVERY
        )
    elif state.auto_renewing and now < state.valid_until + GRACE:
        # The period ended and Bazaar has not charged yet: ask again.
        record.valid_until = state.valid_until
        late = now > state.valid_until + timedelta(hours=1)
        record.next_check_at = now + (RECHECK_LATE if late else RECHECK_EVERY)
    else:
        if record.status == "active":
            logger.info(
                "bazaar.subscription_expired subscription=%s user=%s "
                "valid_until=%s auto_renewing=%s",
                record.uid,
                record.user_id,
                state.valid_until.isoformat(),
                state.auto_renewing,
            )
        record.valid_until = state.valid_until
        record.status = "expired"
        record.next_check_at = None
    await record.save()
    return record


async def _grant(record: BazaarSubscription, valid_until: datetime) -> None:
    """Create the period's enrollment in saas; safe to repeat (same key)."""
    plan = PLANS[record.sku]
    key = grant_key(record, valid_until)
    enrollment = EnrollmentCreateSchema(
        user_id=record.user_id,
        # The buyer's own Bazaar account paid: a personal subscription.
        workspace_id=None,
        bundles=[Bundle(asset=ASSET, quota=plan.seconds, unit="second")],
        price=plan.price_irr,
        expire_at=_aware(valid_until),
        acquisition_type=AcquisitionType.purchased,
        # Only fixed values: a retry must send the same request (saas compares).
        meta_data={
            "source": "bazaar_subscription",
            "sku": plan.sku,
            "subscription_id": record.uid,
            "currency": "IRR",
        },
        idempotency_key=key,
    )
    async with AccountingClient(record.tenant_id) as accounting:
        await accounting.get_token("create:finance/saas/enrollment")
        response = await accounting.post(
            url=f"{Settings.core_url}/api/saas/v1/enrollments",
            json=enrollment.model_dump(mode="json"),
        )
        response.raise_for_status()
        enrollment_id = response.json().get("uid")
    record.periods.append(
        Period(
            valid_until=valid_until,
            enrollment_id=enrollment_id,
            idempotency_key=key,
            granted_at=now_utc(),
        )
    )
    await notify_owner_store_payment(
        source="بازار",
        user_id=record.user_id,
        purchase_id=key,
        item_name=plan.sku,
        amount=plan.price_irr,
    )
    logger.info(
        "bazaar.period_granted subscription=%s user=%s sku=%s seconds=%s "
        "valid_until=%s enrollment=%s period=%d",
        record.uid,
        record.user_id,
        plan.sku,
        plan.seconds,
        valid_until.isoformat(),
        enrollment_id,
        len(record.periods),
    )


async def recheck(record: BazaarSubscription) -> str:
    """Ask Bazaar about one due subscription (renewal job). Returns the outcome."""
    before = len(record.periods)
    try:
        state = await client.subscription(record.sku, record.purchase_token)
    except client.PurchaseNotFoundError:
        record.status = "revoked"
        record.next_check_at = None
        record.last_checked_at = now_utc()
        await record.save()
        logger.warning(
            "bazaar.subscription_revoked subscription=%s user=%s sku=%s",
            record.uid,
            record.user_id,
            record.sku,
        )
        return "revoked"
    except (
        client.BazaarUnavailableError,
        client.NotConfiguredError,
        httpx.HTTPError,
    ) as error:
        return await _check_failed(record, str(error) or type(error).__name__)
    try:
        record = await apply(record, state)
    except (httpx.HTTPError, BaseHTTPException) as error:
        # saas did not take the grant: the same key is sent on the next try.
        return await _check_failed(record, f"grant: {error}")
    if len(record.periods) > before:
        return "renewed"
    return record.status if record.status != "active" else "waiting"


async def _check_failed(record: BazaarSubscription, reason: str) -> str:
    record.check_failures += 1
    wait = min(FAILURE_BACKOFF * 2 ** (record.check_failures - 1), MAX_BACKOFF)
    record.next_check_at = now_utc() + wait
    await BazaarSubscription.get_pymongo_collection().update_one(
        {"_id": record.id},
        {
            "$set": {
                "check_failures": record.check_failures,
                "next_check_at": record.next_check_at,
            }
        },
    )
    logger.warning(
        "bazaar.check_failed subscription=%s user=%s failures=%d retry_in_s=%d "
        "reason=%s",
        record.uid,
        record.user_id,
        record.check_failures,
        wait.total_seconds(),
        reason,
    )
    return "check_failed"


async def due(limit: int = 100) -> list[BazaarSubscription]:
    """The active subscriptions whose next check is now."""
    return (
        await BazaarSubscription
        .find({
            "is_deleted": False,
            "status": "active",
            "next_check_at": {"$lte": now_utc()},
        })
        .sort("next_check_at")
        .limit(limit)
        .to_list()
    )
