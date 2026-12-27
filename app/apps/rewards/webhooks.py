import asyncio
import logging
import secrets
from decimal import Decimal

from fastapi_mongo_base.errors.status import ForbiddenError
from pymongo.errors import DuplicateKeyError

from server.config import Settings
from utils.accounting import AccountingClient
from utils.saas import AcquisitionType, Bundle, EnrollmentCreateSchema

from .budget import REFERRAL_CAMPAIGN, release, reserve
from .models import ReferralRewardGrant, RewardSettings, SignupRewardGrant
from .notify import notify_bot_referral_reward, notify_user_gift
from .schemas import USSOReferWebhookSchema, USSOUserWebhookSchema

logger = logging.getLogger(__name__)

SIGNUP_CAMPAIGN = "signup"
_ENROLLMENT_SCOPE = "create:finance/saas/enrollment"


def verify_usso_webhook_secret(provided_secret: str | None) -> None:
    expected_secret = Settings.usso_webhook_secret
    if not expected_secret or not provided_secret:
        raise ForbiddenError()
    if not secrets.compare_digest(provided_secret, expected_secret):
        raise ForbiddenError()


def _gift_enrollment(
    *,
    user_id: str,
    coins: Decimal,
    days: int,
    meta_data: dict[str, object],
    idempotency_key: str,
) -> EnrollmentCreateSchema:
    # The key makes SaaS return the gift it already saved when a redelivery
    # follows an attempt whose answer was lost, instead of giving a second.
    return EnrollmentCreateSchema(
        user_id=user_id,
        bundles=[Bundle(asset="coin", quota=coins)],
        duration=days,
        acquisition_type=AcquisitionType.gifted,
        meta_data=meta_data,
        idempotency_key=idempotency_key,
    )


async def grant_signup_reward(
    tenant_id: str,
    payload: USSOUserWebhookSchema,
    *,
    tell_bot: bool = True,
) -> tuple[Decimal, int] | None:
    """
    Gift coins to a new user, once, despite webhook redelivery.

    Return the coins and days given now, or None when nothing was given (the
    user already has this gift, or the budget is spent). ``tell_bot`` is off
    when the bot itself asks: it puts the gift in its own welcome message.
    """
    grant = SignupRewardGrant(tenant_id=tenant_id, user_id=payload.user_id)
    try:
        await grant.save()
    except DuplicateKeyError:
        return None

    settings = await RewardSettings.get_or_create(tenant_id)
    coins, days = settings.signup_coins, settings.signup_days
    if not await reserve(tenant_id, SIGNUP_CAMPAIGN, coins):
        await grant.delete()
        logger.error(
            "Signup budget exhausted for tenant %s; no gift for %s",
            tenant_id,
            payload.user_id,
        )
        return None

    enrollment = _gift_enrollment(
        user_id=payload.user_id,
        coins=coins,
        days=days,
        meta_data={"source": "signup", "campaign_id": SIGNUP_CAMPAIGN},
        idempotency_key=f"signup:{payload.user_id}",
    )
    try:
        async with AccountingClient(tenant_id) as client:
            await client.get_token(_ENROLLMENT_SCOPE)
            response = await client.post(
                url=f"{Settings.core_url}/api/saas/v1/enrollments",
                json=enrollment.model_dump(mode="json"),
            )
            response.raise_for_status()
    except BaseException:
        # No gift was confirmed (also when the request is cancelled): free the
        # dedup slot and the budget. If SaaS did save it, the redelivery reuses
        # the same key and SaaS returns that gift instead of a second one.
        await release(tenant_id, SIGNUP_CAMPAIGN, coins)
        await grant.delete()
        raise

    await notify_user_gift(
        tenant_id=tenant_id,
        user_id=payload.user_id,
        source="signup",
        coins=coins,
        days=days,
        tell_bot=tell_bot,
    )
    return coins, days


async def grant_referral_reward(
    tenant_id: str,
    payload: USSOReferWebhookSchema,
) -> None:
    """Pays the configured referral coins to each side, once per invitee."""
    if payload.referrer_user_id == payload.invitee_user_id:
        return
    grant = ReferralRewardGrant(
        tenant_id=tenant_id,
        referrer_user_id=payload.referrer_user_id,
        referee_user_id=payload.invitee_user_id,
    )
    try:
        await grant.save()
    except DuplicateKeyError:
        return

    settings = await RewardSettings.get_or_create(tenant_id)
    amounts = {
        payload.invitee_user_id: settings.referral_invitee_coins,
        payload.referrer_user_id: settings.referral_referrer_coins,
    }
    sources = {
        payload.invitee_user_id: "referral_invitee",
        payload.referrer_user_id: "referral_referrer",
    }
    days = settings.referral_days
    total = sum(amounts.values(), Decimal(0))
    if not await reserve(tenant_id, REFERRAL_CAMPAIGN, total):
        # Keep no dedup row: a redelivery after the cap is raised can still pay.
        await grant.delete()
        logger.error(
            "Referral budget exhausted for tenant %s; no reward for %s",
            tenant_id,
            payload.invitee_user_id,
        )
        return

    async def give(user_id: str) -> None:
        enrollment = _gift_enrollment(
            user_id=user_id,
            coins=amounts[user_id],
            days=days,
            meta_data={
                "source": "referral",
                "campaign_id": REFERRAL_CAMPAIGN,
                "referral_code": payload.referral_code,
            },
            idempotency_key=f"referral:{sources[user_id]}:{payload.invitee_user_id}",
        )
        response = await client.post(
            url=f"{Settings.core_url}/api/saas/v1/enrollments",
            json=enrollment.model_dump(mode="json"),
        )
        response.raise_for_status()

    async with AccountingClient(tenant_id) as client:
        await client.get_token(_ENROLLMENT_SCOPE)
        outcomes = await asyncio.gather(*map(give, amounts), return_exceptions=True)

    results = dict(zip(amounts, outcomes, strict=True))
    failures = {u: r for u, r in results.items() if isinstance(r, BaseException)}
    for user_id in failures:
        await release(tenant_id, REFERRAL_CAMPAIGN, amounts[user_id])
    if len(failures) == len(results):
        # Nothing was paid: free the dedup slot so a re-delivery can retry.
        await grant.delete()
        raise next(iter(failures.values()))
    if failures:
        # Half paid: keep the grant so a retry cannot pay the other side twice.
        logger.error(
            "Partial referral reward for %s: %s", payload.invitee_user_id, failures
        )

    for user_id in amounts:
        if user_id not in failures:
            await notify_user_gift(
                tenant_id=tenant_id,
                user_id=user_id,
                source=sources[user_id],
                coins=amounts[user_id],
                days=days,
            )
    if payload.referrer_user_id not in failures:
        await notify_bot_referral_reward(
            referrer_user_id=payload.referrer_user_id,
            invitee_user_id=payload.invitee_user_id,
            coins=settings.referral_referrer_coins,
        )
