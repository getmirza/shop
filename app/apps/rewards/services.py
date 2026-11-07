import logging
from datetime import UTC, datetime

import httpx
from pymongo.errors import DuplicateKeyError

from server.config import Settings
from utils.accounting import AccountingClient
from utils.saas import AcquisitionType, Bundle, EnrollmentCreateSchema

from .models import GiftCode, GiftCodeRedemption, RewardSettings
from .schemas import RedeemResult

logger = logging.getLogger(__name__)


def gift_code_key(gift_code: GiftCode, user_id: str) -> str:
    """One SaaS enrollment per code and user, however often it is retried."""
    return f"gift_code:{gift_code.id}:{user_id}"


def _nothing_saved(error: BaseException, *, sent: bool) -> bool:
    """
    True when SaaS cannot have saved the gift.

    Then the use is given back. In every other case (a lost answer, a SaaS
    5xx, a cancelled request) SaaS may hold the gift, so the use stays held
    for this user and their retry asks SaaS again with the same key.
    """
    if not sent or isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code < httpx.codes.INTERNAL_SERVER_ERROR
    return False


async def _give_back(gift_code: GiftCode, redemption: GiftCodeRedemption) -> None:
    """Undo a redemption whose gift was not given, so the code can be used."""
    try:
        await redemption.delete()
        await GiftCode.get_pymongo_collection().find_one_and_update(
            {"_id": gift_code.id},
            {"$inc": {"redeemed_count": -1}},
        )
    except Exception:
        logger.exception(
            "Could not give back gift code %s for user %s",
            gift_code.code,
            redemption.redeemed_by_user_id,
        )


async def _mark_given(redemption: GiftCodeRedemption) -> None:
    redemption.gift_pending = False
    await redemption.save()


async def redeem_gift_code(
    tenant_id: str,
    code: str,
    redeeming_user_id: str,
    workspace_id: str | None = None,
) -> RedeemResult:
    gift_code = await GiftCode.get_by_code(tenant_id, code)
    if gift_code is None or not gift_code.is_active:
        return RedeemResult(status="invalid_code")
    expires_at = gift_code.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= datetime.now(UTC):
        return RedeemResult(status="invalid_code")

    collection = GiftCode.get_pymongo_collection()
    reserved = await collection.find_one_and_update(
        {"_id": gift_code.id, "redeemed_count": {"$lt": gift_code.max_uses}},
        {"$inc": {"redeemed_count": 1}},
    )
    if reserved is None:
        held = await _pending_redemption(tenant_id, code, redeeming_user_id)
        if held is None:
            return RedeemResult(status="code_exhausted")
        return await _send_gift(gift_code, held, workspace_id)

    redemption = GiftCodeRedemption(
        tenant_id=tenant_id,
        code=code,
        redeemed_by_user_id=redeeming_user_id,
        gift_pending=True,
    )
    try:
        await redemption.save()
    except DuplicateKeyError:
        await collection.find_one_and_update(
            {"_id": gift_code.id},
            {"$inc": {"redeemed_count": -1}},
        )
        held = await _pending_redemption(tenant_id, code, redeeming_user_id)
        if held is None:
            return RedeemResult(status="already_redeemed")
        redemption = held

    return await _send_gift(gift_code, redemption, workspace_id)


async def _pending_redemption(
    tenant_id: str, code: str, user_id: str
) -> GiftCodeRedemption | None:
    """This user's earlier redemption whose gift SaaS has not confirmed."""
    return await GiftCodeRedemption.find_one({
        "tenant_id": tenant_id,
        "code": code,
        "redeemed_by_user_id": user_id,
        "gift_pending": True,
    })


async def _send_gift(
    gift_code: GiftCode,
    redemption: GiftCodeRedemption,
    workspace_id: str | None,
) -> RedeemResult:
    tenant_id = redemption.tenant_id
    user_id = redemption.redeemed_by_user_id
    sent = False
    try:
        settings = await RewardSettings.get_or_create(tenant_id)
        coins = gift_code.reward_coins or settings.reward_coins
        days = gift_code.reward_days or settings.reward_days
        enrollment = EnrollmentCreateSchema(
            user_id=user_id,
            workspace_id=workspace_id,
            bundles=[Bundle(asset="coin", quota=coins)],
            duration=days,
            acquisition_type=AcquisitionType.gifted,
            meta_data={
                "source": "gift_code",
                "campaign_id": f"gift_code:{gift_code.code}",
            },
            idempotency_key=gift_code_key(gift_code, user_id),
        )
        async with AccountingClient(tenant_id) as client:
            await client.get_token("create:finance/saas/enrollment")
            sent = True
            enrollment_response = await client.post(
                url=f"{Settings.core_url}/api/saas/v1/enrollments",
                json=enrollment.model_dump(mode="json"),
            )
            enrollment_response.raise_for_status()
    except httpx.HTTPStatusError as error:
        if error.response.status_code == httpx.codes.CONFLICT:
            # SaaS already holds a gift under this key (an earlier attempt
            # whose answer was lost): it was given, so keep the redemption.
            await _mark_given(redemption)
            return RedeemResult(status="already_redeemed")
        if _nothing_saved(error, sent=sent):
            await _give_back(gift_code, redemption)
        raise
    except BaseException as error:
        if _nothing_saved(error, sent=sent):
            await _give_back(gift_code, redemption)
        raise

    await _mark_given(redemption)
    return RedeemResult(
        status="rewarded",
        reward_coins=coins,
        reward_days=days,
    )
