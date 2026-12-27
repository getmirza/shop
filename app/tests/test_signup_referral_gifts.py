from decimal import Decimal
from typing import ClassVar, Self
from uuid import uuid4

import httpx
import pytest

from apps.rewards import notify, webhooks
from apps.rewards.models import RewardBudget, SignupRewardGrant
from apps.rewards.schemas import USSOReferWebhookSchema, USSOUserWebhookSchema
from server.config import Settings


class _Response:
    def raise_for_status(self) -> None:
        return None


class FakeClient:
    posts: ClassVar[list[dict[str, object]]] = []

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get_token(self, scope: str) -> None:
        return None

    async def post(self, *, url: str, json: dict[str, object]) -> _Response:
        self.posts.append({"url": url, "json": json})
        return _Response()


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    FakeClient.posts = []
    monkeypatch.setattr(webhooks, "AccountingClient", FakeClient)
    monkeypatch.setattr(notify, "AccountingClient", FakeClient)
    monkeypatch.setattr(Settings, "referral_invitee_coins", "50")
    monkeypatch.setattr(Settings, "referral_referrer_coins", "50")
    monkeypatch.setattr(Settings, "signup_coins", "50")
    monkeypatch.setattr(Settings, "referral_days", "14")
    monkeypatch.setattr(Settings, "signup_days", "14")

    async def no_bot(**kwargs: object) -> None:  # ruff: ignore[unused-async]
        return None

    monkeypatch.setattr(webhooks, "notify_bot_referral_reward", no_bot)
    return FakeClient.posts


def _enrollments() -> list[dict[str, object]]:
    return [p["json"] for p in FakeClient.posts if "enrollments" in str(p["url"])]


def _notifications() -> list[dict[str, object]]:
    return [p["json"] for p in FakeClient.posts if "notifications" in str(p["url"])]


@pytest.mark.asyncio
async def test_signup_grants_50_coins_for_14_days_and_notifies_once() -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = USSOUserWebhookSchema(tenant_id=tenant_id, user_id="user-1")

    await webhooks.grant_signup_reward(tenant_id, payload)
    await webhooks.grant_signup_reward(tenant_id, payload)  # redelivery

    enrollments = _enrollments()
    assert len(enrollments) == 1
    assert enrollments[0]["user_id"] == "user-1"
    assert enrollments[0]["bundles"][0]["quota"] == "50"
    assert enrollments[0]["acquisition_type"] == "gifted"
    assert enrollments[0]["meta_data"]["source"] == "signup"
    assert enrollments[0]["meta_data"]["campaign_id"] == "signup"
    # 14 days, whatever unit EnrollmentCreateSchema uses for duration.
    assert enrollments[0]["duration"] == 14
    notifications = _notifications()
    assert len(notifications) == 1
    assert notifications[0]["user_id"] == "user-1"
    assert notifications[0]["delivery_type"] == "user"


@pytest.mark.asyncio
async def test_signup_failure_frees_dedup_and_budget_so_retry_can_pay() -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = USSOUserWebhookSchema(tenant_id=tenant_id, user_id="user-2")

    class Broken(FakeClient):
        async def post(self, *, url: str, json: dict[str, object]) -> _Response:
            raise RuntimeError("down")

    webhooks.AccountingClient = Broken  # restored by monkeypatch teardown order
    with pytest.raises(RuntimeError):
        await webhooks.grant_signup_reward(tenant_id, payload)
    webhooks.AccountingClient = FakeClient

    assert await SignupRewardGrant.find_one({"tenant_id": tenant_id}) is None
    budget = await RewardBudget.find_one(
        {"tenant_id": tenant_id, "campaign_id": "signup"}
    )
    assert budget is not None
    assert budget.spent == Decimal(0)

    await webhooks.grant_signup_reward(tenant_id, payload)
    assert len(_enrollments()) == 1


@pytest.mark.asyncio
async def test_referral_pays_50_each_for_14_days_and_notifies_both() -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = USSOReferWebhookSchema(
        tenant_id=tenant_id,
        referral_code="C1",
        referrer_user_id="referrer-9",
        invitee_user_id="invitee-9",
    )

    await webhooks.grant_referral_reward(tenant_id, payload)

    enrollments = _enrollments()
    assert {e["user_id"]: e["bundles"][0]["quota"] for e in enrollments} == {
        "referrer-9": "50",
        "invitee-9": "50",
    }
    assert {e["duration"] for e in enrollments} == {14}
    assert {n["user_id"] for n in _notifications()} == {"referrer-9", "invitee-9"}


@pytest.mark.asyncio
async def test_notification_failure_never_breaks_the_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = f"tenant-{uuid4()}"

    async def boom(*args: object, **kwargs: object) -> None:  # ruff: ignore[unused-async]
        raise httpx.ConnectError("notification down")

    monkeypatch.setattr(notify, "_post_notification", boom)

    await webhooks.grant_signup_reward(
        tenant_id, USSOUserWebhookSchema(tenant_id=tenant_id, user_id="user-3")
    )

    assert len(_enrollments()) == 1


def test_gift_message_is_persian_with_amount_and_days() -> None:
    title, message = notify.gift_message(source="signup", coins=Decimal(50), days=14)

    assert "۵۰" in message
    assert "۱۴" in message
    assert title


@pytest.mark.asyncio
async def test_signup_and_invitee_gifts_also_reach_the_bot_but_not_the_referrer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, object]] = []

    async def fake_bot(payload: dict[str, object]) -> None:  # ruff: ignore[unused-async]
        sent.append(payload)

    monkeypatch.setattr(Settings, "bot_webhook_api_key", "k")
    monkeypatch.setattr(notify, "_post_bot_gift", fake_bot)
    tenant_id = f"tenant-{uuid4()}"

    await webhooks.grant_signup_reward(
        tenant_id, USSOUserWebhookSchema(tenant_id=tenant_id, user_id="u-bot")
    )
    await webhooks.grant_referral_reward(
        tenant_id,
        USSOReferWebhookSchema(
            tenant_id=tenant_id,
            referral_code="C",
            referrer_user_id="r-bot",
            invitee_user_id="i-bot",
        ),
    )

    # The referrer already gets the bot's dedicated referral-reward message.
    assert [(p["user_id"], p["source"]) for p in sent] == [
        ("u-bot", "signup"),
        ("i-bot", "referral_invitee"),
    ]
    assert sent[0]["coins"] == "50"
    assert sent[0]["days"] == 14


@pytest.mark.asyncio
async def test_bot_failure_does_not_stop_the_in_app_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(payload: dict[str, object]) -> None:  # ruff: ignore[unused-async]
        raise httpx.ConnectError("bot down")

    monkeypatch.setattr(Settings, "bot_webhook_api_key", "k")
    monkeypatch.setattr(notify, "_post_bot_gift", boom)
    tenant_id = f"tenant-{uuid4()}"

    await webhooks.grant_signup_reward(
        tenant_id, USSOUserWebhookSchema(tenant_id=tenant_id, user_id="u-x")
    )

    assert len(_notifications()) == 1


@pytest.mark.asyncio
async def test_signup_gift_tells_what_it_gave_and_can_leave_the_bot_message_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_notices: list[dict[str, object]] = []

    async def record(payload: dict[str, object]) -> None:  # ruff: ignore[unused-async]
        bot_notices.append(payload)

    monkeypatch.setattr(Settings, "bot_webhook_api_key", "bot-key")
    monkeypatch.setattr(notify, "_post_bot_gift", record)
    tenant_id = f"tenant-{uuid4()}"
    payload = USSOUserWebhookSchema(tenant_id=tenant_id, user_id="user-bot")

    first = await webhooks.grant_signup_reward(tenant_id, payload, tell_bot=False)
    again = await webhooks.grant_signup_reward(tenant_id, payload, tell_bot=False)

    assert first == (Decimal(50), 14)
    assert again is None
    assert len(_enrollments()) == 1
    # The bot shows the gift in its own welcome; the in-app notice still goes.
    assert bot_notices == []
    assert len(_notifications()) == 1
