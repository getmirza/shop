from decimal import Decimal
from typing import ClassVar, Self
from uuid import uuid4

import pytest

from apps.rewards import webhooks
from apps.rewards.budget import REFERRAL_CAMPAIGN, release, reserve
from apps.rewards.models import ReferralRewardGrant, RewardBudget
from apps.rewards.schemas import USSOReferWebhookSchema
from server.config import Settings


class _Response:
    def raise_for_status(self) -> None:
        return None


class FakeClient:
    posts: ClassVar[list[dict[str, object]]] = []
    fail: ClassVar[bool] = False

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get_token(self, scope: str) -> None:
        return None

    async def post(self, *, url: str, json: dict[str, object]) -> _Response:
        if self.fail:
            raise RuntimeError("accounting down")
        self.posts.append(json)
        return _Response()


def _payload(tenant_id: str) -> USSOReferWebhookSchema:
    return USSOReferWebhookSchema(
        tenant_id=tenant_id,
        referral_code="CODE1",
        referrer_user_id=f"referrer-{uuid4()}",
        invitee_user_id=f"invitee-{uuid4()}",
    )


@pytest.fixture(autouse=True)
def _fake_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeClient.posts = []
    FakeClient.fail = False
    monkeypatch.setattr(webhooks, "AccountingClient", FakeClient)

    async def noop(**kwargs: object) -> None:  # ruff: ignore[unused-async]
        return None

    monkeypatch.setattr(webhooks, "notify_bot_referral_reward", noop)
    monkeypatch.setattr(webhooks, "notify_user_gift", noop)
    monkeypatch.setattr(Settings, "referral_invitee_coins", "100")
    monkeypatch.setattr(Settings, "referral_referrer_coins", "30")


@pytest.mark.asyncio
async def test_reserve_respects_cap_atomically_in_sequence() -> None:
    tenant_id = f"tenant-{uuid4()}"
    await RewardBudget(
        tenant_id=tenant_id, campaign_id="c", cap=Decimal(100)
    ).save()

    assert await reserve(tenant_id, "c", Decimal(60)) is True
    assert await reserve(tenant_id, "c", Decimal(60)) is False
    assert await reserve(tenant_id, "c", Decimal(40)) is True
    assert await reserve(tenant_id, "c", Decimal(1)) is False

    await release(tenant_id, "c", Decimal(40))
    assert await reserve(tenant_id, "c", Decimal(40)) is True


@pytest.mark.asyncio
async def test_reserve_without_cap_is_unlimited_but_tracks_spend() -> None:
    tenant_id = f"tenant-{uuid4()}"

    assert await reserve(tenant_id, "free", Decimal(1_000_000)) is True

    budget = await RewardBudget.find_one(
        {"tenant_id": tenant_id, "campaign_id": "free"}
    )
    assert budget is not None
    assert budget.spent == Decimal(1_000_000)


@pytest.mark.asyncio
async def test_referral_reward_records_source_and_campaign_and_spend() -> None:
    tenant_id = f"tenant-{uuid4()}"

    await webhooks.grant_referral_reward(tenant_id, _payload(tenant_id))

    assert len(FakeClient.posts) == 2
    for post in FakeClient.posts:
        assert post["meta_data"]["source"] == "referral"
        assert post["meta_data"]["campaign_id"] == REFERRAL_CAMPAIGN
    budget = await RewardBudget.find_one(
        {"tenant_id": tenant_id, "campaign_id": REFERRAL_CAMPAIGN}
    )
    assert budget is not None
    assert budget.spent == Decimal(130)


@pytest.mark.asyncio
async def test_referral_reward_is_skipped_when_budget_exhausted() -> None:
    tenant_id = f"tenant-{uuid4()}"
    await RewardBudget(
        tenant_id=tenant_id, campaign_id=REFERRAL_CAMPAIGN, cap=Decimal(100)
    ).save()
    payload = _payload(tenant_id)

    await webhooks.grant_referral_reward(tenant_id, payload)

    assert FakeClient.posts == []
    # No dedup row is kept, so a redelivery after the cap is raised can pay.
    assert (
        await ReferralRewardGrant.find_one(
            {"tenant_id": tenant_id, "referee_user_id": payload.invitee_user_id}
        )
        is None
    )


@pytest.mark.asyncio
async def test_failed_reward_refunds_the_reservation() -> None:
    tenant_id = f"tenant-{uuid4()}"
    FakeClient.fail = True

    with pytest.raises(RuntimeError):
        await webhooks.grant_referral_reward(tenant_id, _payload(tenant_id))

    budget = await RewardBudget.find_one(
        {"tenant_id": tenant_id, "campaign_id": REFERRAL_CAMPAIGN}
    )
    assert budget is not None
    assert budget.spent == Decimal(0)


@pytest.mark.asyncio
async def test_set_cap_creates_updates_and_clears_without_losing_spend() -> None:
    from apps.rewards.budget import set_cap

    tenant_id = f"tenant-{uuid4()}"

    await set_cap(tenant_id, "c", Decimal(100))
    assert await reserve(tenant_id, "c", Decimal(70)) is True
    await set_cap(tenant_id, "c", Decimal(80))
    assert await reserve(tenant_id, "c", Decimal(20)) is False
    await set_cap(tenant_id, "c", None)
    assert await reserve(tenant_id, "c", Decimal(20)) is True

    budget = await RewardBudget.find_one({"tenant_id": tenant_id, "campaign_id": "c"})
    assert budget is not None
    assert budget.spent == Decimal(90)
