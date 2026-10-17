from datetime import UTC, datetime

from pymongo.errors import DuplicateKeyError

from server.config import Settings
from utils.accounting import AccountingClient
from utils.saas import AcquisitionType, Bundle, EnrollmentCreateSchema

from .models import GiftCode, GiftCodeRedemption, RewardSettings
from .schemas import RedeemResult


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
        return RedeemResult(status="code_exhausted")

    try:
        await GiftCodeRedemption(
            tenant_id=tenant_id,
            code=code,
            redeemed_by_user_id=redeeming_user_id,
        ).save()
    except DuplicateKeyError:
        await collection.find_one_and_update(
            {"_id": gift_code.id},
            {"$inc": {"redeemed_count": -1}},
        )
        return RedeemResult(status="already_redeemed")

    settings = await RewardSettings.get_or_create(tenant_id)
    coins = gift_code.reward_coins or settings.reward_coins
    days = gift_code.reward_days or settings.reward_days
    enrollment = EnrollmentCreateSchema(
        user_id=redeeming_user_id,
        workspace_id=workspace_id,
        bundles=[Bundle(asset="coin", quota=coins)],
        duration=days,
        acquisition_type=AcquisitionType.gifted,
        meta_data={"source": "gift_code", "campaign_id": f"gift_code:{code}"},
    )
    async with AccountingClient(tenant_id) as client:
        await client.get_token("create:finance/saas/enrollment")
        enrollment_response = await client.post(
            url=f"{Settings.core_url}/api/saas/v1/enrollments",
            json=enrollment.model_dump(mode="json"),
        )
        enrollment_response.raise_for_status()

    return RedeemResult(
        status="rewarded",
        reward_coins=coins,
        reward_days=days,
    )
