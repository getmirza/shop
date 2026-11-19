"""
The gift of an app, given the first time a person signs in to it.

USSO announces ``client.first_authorized`` once per person and app (OIDC
client). The reward settings say which app gives what (``client_gifts``); the
gift is a personal SaaS enrollment.

- **Once.** SaaS keeps one enrollment per idempotency key, so the key from the
  gift's template is the guard. Every delivery asks SaaS, a repeated one too,
  and gets the saved gift back. A key SaaS holds with other terms (409) is a
  gift already given elsewhere, and is done as well.
- **Answers.** 200 when there is nothing more to do (given, already given, or
  nothing to give). 503 when the gift could not be confirmed: USSO keeps the
  event and sends it again.
- **Budget.** A gift's ``budget`` caps how many are given, counted in the
  campaign ``client_gift:<client id>``. SaaS answers a repeat like a first
  request, so a ``ClientGiftGrant`` row per person and app says who already
  has a place in the budget: only the delivery that makes the row takes one,
  and gives both back when SaaS does not confirm. A repeat never takes one.
"""

import logging
from decimal import Decimal

import httpx
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from pymongo.errors import DuplicateKeyError

from server.config import Settings
from utils.accounting import AccountingClient
from utils.saas import AcquisitionType, EnrollmentCreateSchema

from .budget import release, reserve, set_cap
from .models import ClientGiftGrant, RewardSettings
from .schemas import ClientGift, ClientGiftResult, USSOClientWebhookSchema

logger = logging.getLogger(__name__)

EVENT = "client.first_authorized"
_ENROLLMENT_SCOPE = "create:finance/saas/enrollment"
_ONE_GIFT = Decimal(1)


def campaign_of(client_id: str) -> str:
    return f"client_gift:{client_id}"


def _log(
    status: str, reason: str, payload: USSOClientWebhookSchema, level: int
) -> None:
    logger.log(
        level,
        "client_gift %s user=%s client=%s event_id=%s reason=%s",
        status,
        payload.user_id,
        payload.client_id,
        payload.event_id,
        reason,
    )


def _result(
    status: str, reason: str, payload: USSOClientWebhookSchema, level: int
) -> ClientGiftResult:
    _log(status, reason, payload, level)
    return ClientGiftResult(status=status, reason=reason)


async def _claim(
    tenant_id: str, client_id: str, user_id: str
) -> ClientGiftGrant | None:
    """The person's new row for this app; None when an earlier delivery made it."""
    row = ClientGiftGrant(tenant_id=tenant_id, client_id=client_id, user_id=user_id)
    try:
        return await row.save()
    except DuplicateKeyError:
        return None


async def _within_budget(tenant_id: str, client_id: str, gift: ClientGift) -> bool:
    """Take one gift from the app's budget; the settings hold the cap."""
    campaign = campaign_of(client_id)
    cap = None if gift.budget is None else Decimal(gift.budget)
    await set_cap(tenant_id, campaign, cap)
    return await reserve(tenant_id, campaign, _ONE_GIFT)


async def _enroll(tenant_id: str, enrollment: EnrollmentCreateSchema) -> bool:
    """Ask SaaS for the gift; False when it holds the key with other terms."""
    async with AccountingClient(tenant_id) as client:
        await client.get_token(_ENROLLMENT_SCOPE)
        response = await client.post(
            url=f"{Settings.core_url}/api/saas/v1/enrollments",
            json=enrollment.model_dump(mode="json"),
        )
    if response.status_code == httpx.codes.CONFLICT:
        return False
    response.raise_for_status()
    return True


async def grant_client_gift(payload: USSOClientWebhookSchema) -> ClientGiftResult:
    if payload.event != EVENT:
        return _result("skipped", "other_event", payload, logging.INFO)
    tenant_id, user_id, client_id = (
        payload.tenant_id,
        payload.user_id,
        payload.client_id,
    )
    if not (tenant_id and user_id and client_id and payload.event_id):
        return _result("skipped", "malformed_event", payload, logging.ERROR)

    settings = await RewardSettings.get_or_create(tenant_id)
    gift = settings.client_gifts.get(client_id)
    if gift is None:
        return _result("skipped", "no_gift_for_client", payload, logging.INFO)
    # Only the delivery that makes the row takes a place in the budget.
    claim = await _claim(tenant_id, client_id, user_id)
    if claim and not await _within_budget(tenant_id, client_id, gift):
        # No row is kept: a delivery after the cap is raised can still give.
        await claim.delete()
        return _result("skipped", "budget_exhausted", payload, logging.WARNING)

    enrollment = EnrollmentCreateSchema(
        user_id=user_id,
        bundles=gift.bundles,
        duration=gift.duration_days,
        status="active",
        acquisition_type=AcquisitionType.promotion,
        # The same for every delivery of the event (USSO's event id is fixed
        # per person and app): SaaS refuses a key whose request differs.
        meta_data={
            "reason": "client_gift",
            "client_id": client_id,
            "event_id": payload.event_id,
        },
        idempotency_key=gift.key_for(user_id=user_id, client_id=client_id),
    )
    try:
        created = await _enroll(tenant_id, enrollment)
    except BaseException as error:
        # Not confirmed (also when the request is cancelled): this delivery's
        # place in the budget and its row go back, so the next one takes them
        # again. A repeat leaves those of the first delivery as they are.
        if claim:
            await release(tenant_id, campaign_of(client_id), _ONE_GIFT)
            await claim.delete()
        if not isinstance(error, Exception):
            raise
        _log("failed", _fault(error), payload, logging.ERROR)
        raise BaseHTTPException(
            503,
            "client_gift_not_confirmed",
            "The gift could not be confirmed; send the event again",
        ) from error
    if claim and not created:
        # Given elsewhere: no place in the budget. The row stays, so a repeat
        # takes none either.
        await release(tenant_id, campaign_of(client_id), _ONE_GIFT)
    if not (claim and created):
        return _result("granted", "already_granted", payload, logging.INFO)
    return _result("granted", "created", payload, logging.INFO)


def _fault(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"saas_{error.response.status_code}"
    return type(error).__name__
