import asyncio
from decimal import Decimal
from typing import ClassVar, Self
from uuid import uuid4

import httpx
import pytest
from fastapi import Request
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.rewards import webhooks
from server.config import Settings


async def _no_user_gift_notice(**kwargs: object) -> None:
    await asyncio.sleep(0)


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


def patch_user(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tenant_id: str,
    user_id: str = "user-1",
    scopes: list[str] | None = None,
    claims: dict[str, object] | None = None,
) -> None:
    user = UserData(
        sub=user_id,
        tenant_id=tenant_id,
        scopes=scopes,
        claims=claims,
    )

    async def fake_get_user(
        self: object,
        request: Request,
        **kwargs: object,
    ) -> UserData:
        await asyncio.sleep(0)
        return user

    monkeypatch.setattr(
        usso_routes.AbstractUSSORouterBase,
        "get_user",
        fake_get_user,
    )


@pytest.mark.asyncio
async def test_admin_routes_reject_non_admin_scope(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    patch_user(
        monkeypatch,
        tenant_id=tenant_id,
        scopes=["create:finance/shop/reward"],
    )

    responses = [
        await client.post("/rewards/gift-codes", json={"max_uses": 1}),
        await client.get("/rewards/settings"),
        await client.patch("/rewards/settings", json={"reward_days": 10}),
    ]

    assert [response.status_code for response in responses] == [403, 403, 403]


@pytest.mark.asyncio
async def test_admin_routes_accept_admin_scope(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    patch_user(
        monkeypatch,
        tenant_id=tenant_id,
        user_id="admin-1",
        scopes=["admin:finance/shop/reward"],
    )

    created = await client.post(
        "/rewards/gift-codes",
        json={"max_uses": 3, "reward_coins": "125", "reward_days": 30},
    )
    settings = await client.get("/rewards/settings")
    updated = await client.patch(
        "/rewards/settings",
        json={"reward_coins": "80", "reward_days": 12},
    )

    assert created.status_code == 201
    assert created.json()["created_by"] == "admin-1"
    assert created.json()["max_uses"] == 3
    assert settings.status_code == 200
    assert settings.json()["reward_days"] == 7
    assert updated.status_code == 200
    assert updated.json()["reward_coins"] == "80"
    assert updated.json()["reward_days"] == 12


@pytest.mark.asyncio
async def test_redeem_route_rejects_plain_end_user_self_call(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    patch_user(monkeypatch, tenant_id=tenant_id, user_id="user-1")

    response = await client.post(
        "/rewards/gift-codes/redeem",
        json={"code": "anything", "redeeming_user_id": "user-1"},
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_webhook_rejects_missing_and_wrong_secret(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Settings, "usso_webhook_secret", "correct-secret")
    payload = {
        "event": "referral.used",
        "tenant_id": f"tenant-{uuid4()}",
        "referral_code": "ABC123",
        "referrer_user_id": "referrer-1",
        "invitee_user_id": f"invitee-{uuid4()}",
        "usage_count": 1,
    }

    missing = await client.post("/rewards/webhooks/usso-refer", json=payload)
    wrong = await client.post(
        "/rewards/webhooks/usso-refer",
        json=payload,
        headers={"X-Webhook-Secret": "wrong-secret"},
    )

    assert missing.status_code == 403
    assert wrong.status_code == 403


@pytest.mark.asyncio
async def test_webhook_duplicate_delivery_is_idempotent(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeAccountingClient.posts = []
    FakeAccountingClient.token_requests = []
    monkeypatch.setattr(Settings, "usso_webhook_secret", "correct-secret")
    monkeypatch.setattr(webhooks, "AccountingClient", FakeAccountingClient)
    monkeypatch.setattr(webhooks, "notify_user_gift", _no_user_gift_notice)
    payload = {
        "event": "referral.used",
        "tenant_id": f"tenant-{uuid4()}",
        "referral_code": "ABC123",
        "referrer_user_id": "referrer-1",
        "invitee_user_id": f"invitee-{uuid4()}",
        "usage_count": 1,
    }
    headers = {"X-Webhook-Secret": "correct-secret"}

    first = await client.post(
        "/rewards/webhooks/usso-refer",
        json=payload,
        headers=headers,
    )
    second = await client.post(
        "/rewards/webhooks/usso-refer",
        json=payload,
        headers=headers,
    )

    assert first.status_code == 204
    assert second.status_code == 204
    assert len(FakeAccountingClient.posts) == 2
    assert FakeAccountingClient.token_requests == [
        "create:finance/saas/enrollment",
    ]
    coins = {
        post["json"]["user_id"]: post["json"]["bundles"][0]["quota"]
        for post in FakeAccountingClient.posts
    }
    assert coins == {
        payload["invitee_user_id"]: "50",
        payload["referrer_user_id"]: "50",
    }
    assert all(
        post["json"]["acquisition_type"] == "gifted"
        and post["json"]["status"] == "active"
        for post in FakeAccountingClient.posts
    )


@pytest.mark.asyncio
async def test_referral_registered_event_grants_and_notifies_bot_once(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeAccountingClient.posts = []
    monkeypatch.setattr(Settings, "usso_webhook_secret", "correct-secret")
    monkeypatch.setattr(webhooks, "AccountingClient", FakeAccountingClient)
    monkeypatch.setattr(webhooks, "notify_user_gift", _no_user_gift_notice)
    notified: list[dict[str, object]] = []

    async def fake_notify(**kwargs: object) -> None:  # ruff: ignore[unused-async]
        notified.append(kwargs)

    monkeypatch.setattr(webhooks, "notify_bot_referral_reward", fake_notify)
    # Defaults come from REFERRAL_INVITEE_COINS / REFERRAL_REFERRER_COINS (50/50).
    payload = {
        "event": "referral_registered",
        "tenant_id": f"tenant-{uuid4()}",
        "referral_code": "ABC123",
        "referrer_user_id": "referrer-1",
        "invitee_user_id": f"invitee-{uuid4()}",
    }
    headers = {"X-Webhook-Secret": "correct-secret"}

    for _ in range(2):
        response = await client.post(
            "/rewards/webhooks/usso-refer", json=payload, headers=headers
        )
        assert response.status_code == 204

    assert len(FakeAccountingClient.posts) == 2
    assert notified == [
        {
            "referrer_user_id": "referrer-1",
            "invitee_user_id": payload["invitee_user_id"],
            "coins": Decimal("50"),
        }
    ]


def test_referral_reward_defaults_follow_env_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.rewards.models import RewardSettings

    monkeypatch.setattr(Settings, "referral_invitee_coins", "250")
    monkeypatch.setattr(Settings, "referral_referrer_coins", "75")

    settings = RewardSettings(tenant_id="tenant-env")

    assert settings.referral_invitee_coins == Decimal(250)
    assert settings.referral_referrer_coins == Decimal(75)


def _signup_gift_fakes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Fake SaaS; return the gift notices the user would have been sent."""
    notices: list[dict[str, object]] = []

    async def record_notice(**kwargs: object) -> None:
        await asyncio.sleep(0)
        notices.append(kwargs)

    FakeAccountingClient.posts = []
    FakeAccountingClient.token_requests = []
    monkeypatch.setattr(Settings, "usso_webhook_secret", "correct-secret")
    monkeypatch.setattr(webhooks, "AccountingClient", FakeAccountingClient)
    monkeypatch.setattr(webhooks, "notify_user_gift", record_notice)
    return notices


@pytest.mark.asyncio
async def test_signup_gift_route_gives_a_service_made_account_its_gift_once(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notices = _signup_gift_fakes(monkeypatch)
    tenant_id = f"tenant-{uuid4()}"
    user_id = f"bot-user-{uuid4()}"
    patch_user(
        monkeypatch,
        tenant_id=tenant_id,
        user_id="bot-service",
        scopes=["create:finance/shop/reward"],
    )

    first = await client.post("/rewards/signup-gifts", json={"user_id": user_id})
    second = await client.post("/rewards/signup-gifts", json={"user_id": user_id})
    # The same account later signs in to an app: USSO announces it, no new gift.
    webhook = await client.post(
        "/rewards/webhooks/usso-signup",
        json={"event": "user.activated", "tenant_id": tenant_id, "user_id": user_id},
        headers={"X-Webhook-Secret": "correct-secret"},
    )

    assert first.status_code == 200
    assert first.json() == {"granted": True, "coins": "50", "days": 14}
    assert second.json() == {"granted": False, "coins": None, "days": None}
    assert webhook.status_code == 204
    assert len(FakeAccountingClient.posts) == 1
    gift = FakeAccountingClient.posts[0]["json"]
    assert gift["user_id"] == user_id
    assert gift["acquisition_type"] == "gifted"
    assert gift["meta_data"]["source"] == "signup"
    assert FakeAccountingClient.posts[0]["tenant_id"] == tenant_id
    # The user is told once, as for a gift that came through USSO.
    assert [(n["user_id"], n["source"]) for n in notices] == [(user_id, "signup")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "scopes", "target", "headers"),
    [
        # A signed-in user asking for their own gift, also with a made-up key.
        ("user-1", [], "user-1", {}),
        ("user-1", [], "user-1", {"x-api-key": "anything"}),
        ("user-1", [], "user-2", {"x-api-key": "anything"}),
        # A service key that may read rewards but not give them.
        ("bot-service", ["read:finance/shop/reward"], "user-1", {"x-api-key": "k"}),
    ],
)
async def test_signup_gift_route_rejects_a_caller_without_the_create_scope(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    scopes: list[str],
    target: str,
    headers: dict[str, str],
) -> None:
    notices = _signup_gift_fakes(monkeypatch)
    patch_user(
        monkeypatch, tenant_id=f"tenant-{uuid4()}", user_id=caller, scopes=scopes
    )

    response = await client.post(
        "/rewards/signup-gifts", json={"user_id": target}, headers=headers
    )

    assert response.status_code == 403
    assert FakeAccountingClient.posts == []
    assert notices == []


@pytest.mark.asyncio
async def test_signup_gift_route_refuses_an_id_too_long_to_be_a_user(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _signup_gift_fakes(monkeypatch)
    patch_user(
        monkeypatch,
        tenant_id=f"tenant-{uuid4()}",
        user_id="bot-service",
        scopes=["create:finance/shop/reward"],
    )

    response = await client.post("/rewards/signup-gifts", json={"user_id": "u" * 65})

    assert response.status_code == 422
    assert FakeAccountingClient.posts == []


@pytest.mark.asyncio
async def test_signup_gift_route_can_be_asked_again_after_saas_failed(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _signup_gift_fakes(monkeypatch)
    tenant_id = f"tenant-{uuid4()}"
    patch_user(
        monkeypatch,
        tenant_id=tenant_id,
        user_id="bot-service",
        scopes=["create:finance/shop/reward"],
    )

    class Down(FakeAccountingClient):
        async def post(
            self, *, url: str, json: dict[str, object]
        ) -> FakeEnrollmentResponse:
            raise httpx.ConnectError("saas is down")

    monkeypatch.setattr(webhooks, "AccountingClient", Down)
    with pytest.raises(httpx.ConnectError):
        await client.post("/rewards/signup-gifts", json={"user_id": "user-9"})
    monkeypatch.setattr(webhooks, "AccountingClient", FakeAccountingClient)

    retry = await client.post("/rewards/signup-gifts", json={"user_id": "user-9"})

    assert retry.json() == {"granted": True, "coins": "50", "days": 14}
    assert len(FakeAccountingClient.posts) == 1
