"""Verify Myket keyboard-pack purchases and grant one 30-day enrollment."""

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from pymongo.errors import DuplicateKeyError

from apps.basket.notify import notify_owner_store_payment
from apps.bazaar.catalog import ASSET, PLANS, Plan
from apps.keyboard.coins import ASSET as COIN_ASSET
from apps.keyboard.coins import COIN_PACKS, CoinPack
from server.config import Settings
from utils.accounting import AccountingClient
from utils.saas import AcquisitionType, Bundle, EnrollmentCreateSchema
from utils.tracing import get_trace_id

from . import client
from .models import MyketPurchase

logger = logging.getLogger()

PURCHASE_DURATION = timedelta(days=30)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _error(status_code: int, error_code: str, detail: str) -> BaseHTTPException:
    return BaseHTTPException(status_code, error_code, detail)


def _plan(myket_sku: str) -> Plan | CoinPack:
    catalog_sku = Settings.myket_sku_map.get(myket_sku)
    plan: Plan | CoinPack | None = None
    if catalog_sku is not None:
        plan = PLANS.get(catalog_sku) or COIN_PACKS.get(catalog_sku)
    if plan is None:
        raise _error(400, "unknown_product", "Unknown Myket product")
    return plan


def _taken() -> BaseHTTPException:
    return _error(409, "purchase_taken", "This purchase belongs to another account")


def _mismatch(record: MyketPurchase, plan: Plan | CoinPack) -> BaseHTTPException:
    return _error(
        400,
        "product_mismatch",
        f"This purchase is for {record.sku!r}, not {plan.sku!r}",
    )


def _unavailable() -> BaseHTTPException:
    return _error(
        503,
        "myket_unavailable",
        "Myket purchase verification is unavailable",
    )


async def _ask(
    *, user_id: str, myket_sku: str, purchase_token: str
) -> client.PurchaseResult:
    trace_id = get_trace_id()
    if not Settings.myket_access_token:
        logger.error(
            "myket.purchase failed user=%s sku=%s trace=%s token_tail=%s "
            "reason=MYKET_ACCESS_TOKEN is not set",
            user_id,
            myket_sku,
            trace_id,
            purchase_token[-6:],
        )
        raise _error(
            503,
            "myket_not_configured",
            "MYKET_ACCESS_TOKEN is not configured",
        )
    try:
        return await client.purchase(myket_sku, purchase_token)
    except client.NotConfiguredError as error:
        logger.exception(
            "myket.purchase failed user=%s sku=%s trace=%s token_tail=%s "
            "reason=MYKET_ACCESS_TOKEN is not set",
            user_id,
            myket_sku,
            trace_id,
            purchase_token[-6:],
        )
        raise _error(
            503,
            "myket_not_configured",
            "MYKET_ACCESS_TOKEN is not configured",
        ) from error
    except client.PurchaseNotValidError as error:
        logger.warning(
            "myket.purchase refused user=%s sku=%s trace=%s token_tail=%s "
            "reason=not_valid",
            user_id,
            myket_sku,
            trace_id,
            purchase_token[-6:],
        )
        raise _error(
            402,
            "purchase_not_valid",
            "Myket did not confirm this purchase",
        ) from error
    except client.PurchaseNotFoundError as error:
        logger.warning(
            "myket.purchase refused user=%s sku=%s trace=%s token_tail=%s "
            "reason=not_found",
            user_id,
            myket_sku,
            trace_id,
            purchase_token[-6:],
        )
        raise _error(
            402,
            "purchase_not_found",
            "Myket does not know this purchase",
        ) from error
    except client.MyketUnavailableError as error:
        logger.exception(
            "myket.purchase failed user=%s sku=%s trace=%s token_tail=%s reason=verify",
            user_id,
            myket_sku,
            trace_id,
            purchase_token[-6:],
        )
        raise _unavailable() from error


def _validate_record(
    record: MyketPurchase | None, user_id: str, plan: Plan | CoinPack
) -> None:
    if record is not None and record.user_id != user_id:
        raise _taken()
    if record is not None and record.sku != plan.sku:
        raise _mismatch(record, plan)


async def verify(
    *,
    tenant_id: str,
    user_id: str,
    sku: str,
    purchase_token: str,
) -> MyketPurchase:
    """Verify and grant a Myket purchase, once per purchase token."""
    try:
        plan = _plan(sku)
        record = await MyketPurchase.find_one({
            "tenant_id": tenant_id,
            "purchase_token": purchase_token,
        })
        _validate_record(record, user_id, plan)
    except BaseHTTPException as error:
        logger.warning(
            "myket.purchase refused user=%s sku=%s trace=%s token_tail=%s reason=%s",
            user_id,
            sku,
            get_trace_id(),
            purchase_token[-6:],
            error.error_code,
        )
        raise
    if record is not None and record.enrollment_id is not None:
        return record

    result = await _ask(user_id=user_id, myket_sku=sku, purchase_token=purchase_token)
    # A monthly pack ends 30 days after its purchase; coins do not expire.
    expire_at = (
        result.purchase_time + PURCHASE_DURATION if isinstance(plan, Plan) else None
    )
    if expire_at is not None and expire_at <= datetime.now(UTC):
        logger.warning(
            "myket.purchase refused user=%s sku=%s trace=%s token_tail=%s "
            "reason=expired",
            user_id,
            sku,
            get_trace_id(),
            purchase_token[-6:],
        )
        raise _error(402, "purchase_expired", "This Myket purchase has expired")

    if record is None:
        record = MyketPurchase(
            tenant_id=tenant_id,
            user_id=user_id,
            sku=plan.sku,
            purchase_token=purchase_token,
            purchase_time=result.purchase_time,
            idempotency_key=f"myket:{purchase_token}",
            trace_id=get_trace_id(),
        )
        try:
            await record.insert()
        except DuplicateKeyError:
            record = await MyketPurchase.find_one({
                "tenant_id": tenant_id,
                "purchase_token": purchase_token,
            })
            if record is None:
                raise
            try:
                _validate_record(record, user_id, plan)
            except BaseHTTPException as error:
                logger.warning(
                    "myket.purchase refused user=%s sku=%s trace=%s token_tail=%s "
                    "reason=%s",
                    user_id,
                    sku,
                    get_trace_id(),
                    purchase_token[-6:],
                    error.error_code,
                )
                raise error from None
            if record.enrollment_id is not None:
                return record

    try:
        await _grant(record, plan, expire_at)
    except httpx.HTTPError as error:
        logger.exception(
            "myket.purchase failed user=%s sku=%s trace=%s token_tail=%s reason=grant",
            user_id,
            sku,
            get_trace_id(),
            purchase_token[-6:],
        )
        raise _unavailable() from error
    logger.info(
        "myket.purchase verified user=%s sku=%s trace=%s token_tail=%s enrollment=%s",
        user_id,
        sku,
        get_trace_id(),
        purchase_token[-6:],
        record.enrollment_id,
    )
    return record


async def _grant(
    record: MyketPurchase, plan: Plan | CoinPack, expire_at: datetime | None
) -> None:
    if isinstance(plan, CoinPack):
        # Coins never expire; the store's price is not known here (see coins.py).
        bundle = Bundle(asset=COIN_ASSET, quota=plan.coins)
        price, expires = Decimal(0), None
        currency: dict[str, str] = {}
    else:
        bundle = Bundle(asset=ASSET, quota=plan.seconds, unit="second")
        price, expires = plan.price_irr, expire_at
        currency = {"currency": "IRR"}
    enrollment = EnrollmentCreateSchema(
        user_id=record.user_id,
        workspace_id=None,
        bundles=[bundle],
        price=price,
        expire_at=expires,
        acquisition_type=AcquisitionType.purchased,
        meta_data={
            "source": "myket_purchase",
            "sku": plan.sku,
            "purchase_id": record.uid,
        } | currency,
        idempotency_key=record.idempotency_key,
    )
    async with AccountingClient(record.tenant_id) as accounting:
        await accounting.get_token("create:finance/saas/enrollment")
        response = await accounting.post(
            url=f"{Settings.core_url}/api/saas/v1/enrollments",
            json=enrollment.model_dump(mode="json"),
        )
        response.raise_for_status()
        record.enrollment_id = response.json().get("uid")
    record.granted_at = datetime.now(UTC)
    await record.save()
    await notify_owner_store_payment(
        source="مایکت",
        user_id=record.user_id,
        purchase_id=record.uid,
        item_name=plan.sku,
        amount=None if isinstance(plan, CoinPack) else plan.price_irr,
    )
