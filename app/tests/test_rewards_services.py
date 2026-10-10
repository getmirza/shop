import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar, Self
from uuid import uuid4

import pytest

from apps.rewards import services, webhooks
from apps.rewards.models import GiftCode, ReferralRewardGrant
from apps.rewards.schemas import USSOReferWebhookSchema


class FakeEnrollmentResponse:
    def raise_for_status(self) -> None:
        return None


class FakeAccountingClient:
    posts: ClassVar[list[dict[str, object]]] = []
    token_requests: ClassVar[list[str]] = []

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        return None

    async def get_token(self, scope: str) -> None:
        self.token_requests.append(scope)

    async def post(
        self, *, url: str, json: dict[str, object]
    ) -> FakeEnrollmentResponse:
        self.posts.append({"url": url, "json": json, "tenant_id": self.tenant_id})
        return FakeEnrollmentResponse()


@pytest.fixture(autouse=True)
def fake_accounting_client(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeAccountingClient.posts = []
    FakeAccountingClient.token_requests = []
    monkeypatch.setattr(services, "AccountingClient", FakeAccountingClient)


@pytest.mark.asyncio
async def test_gift_code_redemption_grants_once_per_user() -> None:
    tenant_id = f"tenant-{uuid4()}"
    gift_code = await GiftCode(
        tenant_id=tenant_id,
        code=f"gift-{uuid4()}",
        max_uses=2,
        reward_coins=Decimal("75"),
        reward_days=14,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        created_by="admin",
    ).save()

    first = await services.redeem_gift_code(
        tenant_id,
        gift_code.code,
        "user-1",
        workspace_id="workspace-1",
    )
    second = await services.redeem_gift_code(
        tenant_id,
        gift_code.code,
        "user-1",
    )

    assert first.status == "rewarded"
    assert first.reward_coins == Decimal("75")
    assert first.reward_days == 14
    assert second.status == "already_redeemed"
    assert len(FakeAccountingClient.posts) == 1
    assert FakeAccountingClient.posts[0]["json"]["workspace_id"] == "workspace-1"
    assert FakeAccountingClient.token_requests == [
        "create:finance/saas/enrollment",
    ]
    refreshed = await GiftCode.get_by_code(tenant_id, gift_code.code)
    assert refreshed is not None
    assert refreshed.redeemed_count == 1


@pytest.mark.asyncio
async def test_expired_gift_code_is_rejected() -> None:
    tenant_id = f"tenant-{uuid4()}"
    gift_code = await GiftCode(
        tenant_id=tenant_id,
        code=f"expired-{uuid4()}",
        max_uses=1,
        created_by="admin",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    ).save()

    result = await services.redeem_gift_code(tenant_id, gift_code.code, "user-1")

    assert result.status == "invalid_code"
    assert FakeAccountingClient.posts == []


@pytest.mark.asyncio
async def test_gift_code_max_uses_is_atomic_under_concurrency() -> None:
    tenant_id = f"tenant-{uuid4()}"
    gift_code = await GiftCode(
        tenant_id=tenant_id,
        code=f"gift-{uuid4()}",
        max_uses=1,
        created_by="admin",
    ).save()

    results = await asyncio.gather(
        services.redeem_gift_code(tenant_id, gift_code.code, "user-1"),
        services.redeem_gift_code(tenant_id, gift_code.code, "user-2"),
    )

    assert sorted(result.status for result in results) == [
        "code_exhausted",
        "rewarded",
    ]
    assert len(FakeAccountingClient.posts) == 1
    refreshed = await GiftCode.get_by_code(tenant_id, gift_code.code)
    assert refreshed is not None
    assert refreshed.redeemed_count == 1


def test_reward_models_are_registered_with_beanie() -> None:
    """
    A model that declares its own `Settings` without `__abstract__ = False`
    is silently excluded from `init_beanie`'s document list -- it still
    works for basic save/find (inherited collection binding), but its
    declared indexes (including the dedup-enforcing unique ones) never
    actually get created. Caught this exact bug in production once
    already; this guards against it recurring for these models or any
    new one added to this module later.
    """
    from fastapi_mongo_base.db.mongo import discover_beanie_document_models

    from apps.rewards.models import (
        GiftCode,
        GiftCodeRedemption,
        ReferralRewardGrant,
        RewardSettings,
    )

    discovered = discover_beanie_document_models()
    for model in (GiftCode, GiftCodeRedemption, ReferralRewardGrant, RewardSettings):
        assert model in discovered, (
            f"{model.__name__} is excluded from Beanie's document_models -- "
            "its declared indexes will never be created. Check that its "
            "Settings class sets `__abstract__ = False`."
        )


class FailingFor(FakeAccountingClient):
    """Fails the enrollment post for the users listed in ``fail_users``."""

    fail_users: ClassVar[set[str]] = set()

    async def post(
        self, *, url: str, json: dict[str, object]
    ) -> FakeEnrollmentResponse:
        if json["user_id"] in self.fail_users:
            raise RuntimeError("core down")
        return await super().post(url=url, json=json)


def _referral(tenant_id: str) -> USSOReferWebhookSchema:
    return USSOReferWebhookSchema(
        tenant_id=tenant_id,
        referral_code="ABC",
        referrer_user_id="referrer-1",
        invitee_user_id=f"invitee-{uuid4()}",
    )


@pytest.fixture
def referral_env(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    notified: list[dict[str, object]] = []

    async def fake_notify(**kwargs: object) -> None:  # ruff: ignore[unused-async]
        notified.append(kwargs)

    monkeypatch.setattr(webhooks, "AccountingClient", FailingFor)
    monkeypatch.setattr(webhooks, "notify_bot_referral_reward", fake_notify)
    FailingFor.fail_users = set()
    return notified


@pytest.mark.asyncio
async def test_total_failure_frees_the_grant_for_retry(
    referral_env: list[dict[str, object]],
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = _referral(tenant_id)
    FailingFor.fail_users = {payload.referrer_user_id, payload.invitee_user_id}

    with pytest.raises(RuntimeError):
        await webhooks.grant_referral_reward(tenant_id, payload)
    assert (
        await ReferralRewardGrant.find_one({"referee_user_id": payload.invitee_user_id})
        is None
    )

    FailingFor.fail_users = set()
    await webhooks.grant_referral_reward(tenant_id, payload)
    assert len(FailingFor.posts) == 2
    assert len(referral_env) == 1


@pytest.mark.asyncio
async def test_partial_failure_keeps_grant_and_skips_notice_if_referrer_unpaid(
    referral_env: list[dict[str, object]],
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = _referral(tenant_id)
    FailingFor.fail_users = {payload.referrer_user_id}

    await webhooks.grant_referral_reward(tenant_id, payload)
    await webhooks.grant_referral_reward(tenant_id, payload)  # re-delivery

    assert [p["json"]["user_id"] for p in FailingFor.posts] == [payload.invitee_user_id]
    assert referral_env == []


@pytest.mark.asyncio
async def test_self_referral_is_ignored(referral_env: list[dict[str, object]]) -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = _referral(tenant_id)
    payload.invitee_user_id = payload.referrer_user_id

    await webhooks.grant_referral_reward(tenant_id, payload)

    assert FailingFor.posts == []
    assert referral_env == []
