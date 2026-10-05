import asyncio
import secrets

from fastapi_mongo_base.errors.status import ForbiddenError
from pymongo.errors import DuplicateKeyError

from server.config import Settings
from utils.accounting import AccountingClient
from utils.saas import AcquisitionType, Bundle, EnrollmentCreateSchema

from .models import ReferralRewardGrant, RewardSettings
from .schemas import USSOReferWebhookSchema


def verify_usso_webhook_secret(provided_secret: str | None) -> None:
    expected_secret = Settings.usso_webhook_secret
    if not expected_secret or not provided_secret:
        raise ForbiddenError()
    if not secrets.compare_digest(provided_secret, expected_secret):
        raise ForbiddenError()


async def grant_referral_reward(
    tenant_id: str,
    payload: USSOReferWebhookSchema,
) -> None:
    try:
        await ReferralRewardGrant(
            tenant_id=tenant_id,
            referrer_user_id=payload.referrer_user_id,
            referee_user_id=payload.invitee_user_id,
        ).save()
    except DuplicateKeyError:
        return

    settings = await RewardSettings.get_or_create(tenant_id)

    def enrollment(user_id: str) -> EnrollmentCreateSchema:
        return EnrollmentCreateSchema(
            user_id=user_id,
            bundles=[Bundle(asset="coin", quota=settings.reward_coins)],
            duration=settings.reward_days,
            acquisition_type=AcquisitionType.gifted,
        )

    async def grant(user_id: str) -> None:
        response = await client.post(
            url=f"{Settings.core_url}/api/saas/v1/enrollments",
            json=enrollment(user_id).model_dump(mode="json"),
        )
        response.raise_for_status()

    async with AccountingClient(tenant_id) as client:
        await client.get_token("create:finance/saas/enrollment")
        await asyncio.gather(*[
            grant(user_id)
            for user_id in (payload.referrer_user_id, payload.invitee_user_id)
        ])
