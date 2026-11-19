"""An app's gift on the first sign-in to it (USSO ``client.first_authorized``)."""

import logging
from decimal import Decimal
from typing import ClassVar, Self
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from apps.rewards import client_gifts
from apps.rewards.models import ClientGiftGrant, RewardBudget, RewardSettings
from apps.rewards.schemas import ClientGift
from server.config import Settings
from tests.test_rewards_routes import patch_user

URL = "/rewards/webhooks/usso-client"
HEADERS = {"X-Webhook-Secret": "correct-secret"}
KEYBOARD = "mirza-keyboard"
WEEK = {
    "bundles": [{"asset": "dictation_seconds", "quota": 3600, "unit": "second"}],
    "duration_days": 7,
    "idempotency_key_template": "trial:dictation_seconds:{user_id}",
}


class FakeSaas:
    """Stands in for the accounting client; answers as saas is told to."""

    posts: ClassVar[list[dict[str, object]]] = []
    scopes: ClassVar[list[str]] = []
    status: ClassVar[int] = 201
    error: ClassVar[Exception | None] = None

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get_token(self, scope: str) -> None:
        self.scopes.append(scope)

    async def post(self, *, url: str, json: dict[str, object]) -> httpx.Response:
        self.posts.append({"url": url, "json": json, "tenant_id": self.tenant_id})
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, request=httpx.Request("POST", url))


@pytest.fixture(autouse=True)
def _saas(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSaas.posts = []
    FakeSaas.scopes = []
    FakeSaas.status = 201
    FakeSaas.error = None
    monkeypatch.setattr(client_gifts, "AccountingClient", FakeSaas)
    monkeypatch.setattr(Settings, "usso_webhook_secret", "correct-secret")
    # The test log setup disables loggers made at import; main.py's uvicorn
    # setup enables them again in the service.
    monkeypatch.setattr(client_gifts.logger, "disabled", False)


async def _tenant_with_gift(**changes: object) -> str:
    tenant_id = f"tenant-{uuid4()}"
    await RewardSettings(
        tenant_id=tenant_id, client_gifts={KEYBOARD: {**WEEK, **changes}}
    ).save()
    return tenant_id


def _event(tenant_id: str, user_id: str = "user-1", **changes: object) -> dict:
    return {
        "event": "client.first_authorized",
        "event_id": f"cfa:{tenant_id}:{user_id}:{KEYBOARD}",
        "tenant_id": tenant_id,
        "user_id": user_id,
        "client_id": KEYBOARD,
        "client_name": "Mirza keyboard",
        "at": "2026-11-19T10:00:00Z",
        **changes,
    }


async def _spent(tenant_id: str) -> Decimal | None:
    budget = await RewardBudget.find_one({
        "tenant_id": tenant_id,
        "campaign_id": f"client_gift:{KEYBOARD}",
    })
    return None if budget is None else budget.spent


async def _claimed(tenant_id: str, user_id: str = "user-1") -> bool:
    row = await ClientGiftGrant.find_one({
        "tenant_id": tenant_id,
        "client_id": KEYBOARD,
        "user_id": user_id,
    })
    return row is not None


async def test_first_sign_in_makes_one_enrollment_with_the_template_key(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    tenant_id = await _tenant_with_gift()
    event = _event(tenant_id)

    with caplog.at_level(logging.INFO, logger=client_gifts.logger.name):
        response = await client.post(URL, json=event, headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "granted", "reason": "created"}
    assert FakeSaas.scopes == ["create:finance/saas/enrollment"]
    assert len(FakeSaas.posts) == 1
    post = FakeSaas.posts[0]
    assert post["tenant_id"] == tenant_id
    assert str(post["url"]).endswith("/api/saas/v1/enrollments")
    body = post["json"]
    assert body["user_id"] == "user-1"
    assert body["workspace_id"] is None
    assert [(b["asset"], b["quota"], b["unit"]) for b in body["bundles"]] == [
        ("dictation_seconds", "3600", "second")
    ]
    assert body["duration"] == 7
    assert body["expire_at"] is None
    assert Decimal(body["price"]) == 0
    assert body["status"] == "active"
    assert body["acquisition_type"] == "promotion"
    assert body["meta_data"] == {
        "reason": "client_gift",
        "client_id": KEYBOARD,
        "event_id": event["event_id"],
    }
    assert body["idempotency_key"] == "trial:dictation_seconds:user-1"
    assert (
        f"client_gift granted user=user-1 client={KEYBOARD} "
        f"event_id={event['event_id']} reason=created"
    ) in caplog.text


async def test_repeated_event_asks_saas_with_the_same_request_and_is_granted(
    client: httpx.AsyncClient,
) -> None:
    tenant_id = await _tenant_with_gift()
    event = _event(tenant_id)

    first = await client.post(URL, json=event, headers=HEADERS)
    second = await client.post(URL, json=event, headers=HEADERS)

    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json() == {"status": "granted", "reason": "created"}
    assert second.json() == {"status": "granted", "reason": "already_granted"}
    # saas's key decides, also for a repeat (the first delivery may have
    # stopped before saas was asked). Both requests must be the same, or saas
    # would refuse the second as a different enrollment.
    one, two = (dict(post["json"]) for post in FakeSaas.posts)
    one.pop("start_at")
    two.pop("start_at")
    assert one == two


async def test_repeated_events_use_the_budget_once_per_person(
    client: httpx.AsyncClient,
) -> None:
    tenant_id = await _tenant_with_gift(budget=2)

    for user_id in ("user-a", "user-a", "user-a", "user-b", "user-b"):
        answer = await client.post(
            URL, json=_event(tenant_id, user_id), headers=HEADERS
        )
        assert answer.json()["status"] == "granted"

    # A cap of 2 gives 2 people the gift, however often USSO repeats.
    assert await _spent(tenant_id) == 2
    third = await client.post(URL, json=_event(tenant_id, "user-c"), headers=HEADERS)
    assert third.json() == {"status": "skipped", "reason": "budget_exhausted"}
    assert not await _claimed(tenant_id, "user-c")


async def test_fault_on_a_repeat_keeps_the_first_delivery_s_budget(
    client: httpx.AsyncClient,
) -> None:
    tenant_id = await _tenant_with_gift(budget=1)
    await client.post(URL, json=_event(tenant_id), headers=HEADERS)
    FakeSaas.status = 502

    repeat = await client.post(URL, json=_event(tenant_id), headers=HEADERS)

    assert repeat.status_code == 503
    assert await _claimed(tenant_id)
    assert await _spent(tenant_id) == 1


async def test_key_already_used_with_other_terms_is_done_not_an_error(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    tenant_id = await _tenant_with_gift(budget=5)
    FakeSaas.status = 409  # e.g. the week ai-toolkit gave under the same key

    with caplog.at_level(logging.INFO, logger=client_gifts.logger.name):
        response = await client.post(URL, json=_event(tenant_id), headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "granted", "reason": "already_granted"}
    assert "client_gift granted user=user-1" in caplog.text
    assert "reason=already_granted" in caplog.text
    # This gift was not given here, so it does not use the budget; the person
    # is still recorded, so a repeat does not take from the budget either.
    assert await _spent(tenant_id) == 0
    assert await _claimed(tenant_id)
    repeat = await client.post(URL, json=_event(tenant_id), headers=HEADERS)
    assert repeat.json() == {"status": "granted", "reason": "already_granted"}
    assert await _spent(tenant_id) == 0


async def test_unknown_client_is_skipped_without_asking_saas(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    tenant_id = await _tenant_with_gift()
    event = _event(tenant_id, client_id="mirza-flow")

    with caplog.at_level(logging.INFO, logger=client_gifts.logger.name):
        response = await client.post(URL, json=event, headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "skipped", "reason": "no_gift_for_client"}
    assert FakeSaas.posts == []
    assert "client_gift skipped user=user-1 client=mirza-flow" in caplog.text


async def test_other_event_is_skipped_even_with_few_fields(
    client: httpx.AsyncClient,
) -> None:
    tenant_id = await _tenant_with_gift()

    full = await client.post(
        URL, json=_event(tenant_id, event="client.updated"), headers=HEADERS
    )
    bare = await client.post(
        URL, json={"event": "client.deleted", "tenant_id": tenant_id}, headers=HEADERS
    )

    assert (full.status_code, bare.status_code) == (200, 200)
    assert full.json() == {"status": "skipped", "reason": "other_event"}
    assert bare.json() == {"status": "skipped", "reason": "other_event"}
    assert FakeSaas.posts == []


async def test_missing_or_wrong_secret_is_403(client: httpx.AsyncClient) -> None:
    tenant_id = await _tenant_with_gift()
    event = _event(tenant_id)

    missing = await client.post(URL, json=event)
    wrong = await client.post(URL, json=event, headers={"X-Webhook-Secret": "wrong"})

    assert (missing.status_code, wrong.status_code) == (403, 403)
    assert FakeSaas.posts == []


@pytest.mark.parametrize(
    "fault",
    [
        502,
        403,  # e.g. a missing scope: retried until a person repairs it
        httpx.ReadTimeout("saas is slow"),
        httpx.ConnectError("saas is down"),
    ],
)
async def test_saas_fault_answers_5xx_so_usso_sends_the_event_again(
    client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
    fault: int | Exception,
) -> None:
    tenant_id = await _tenant_with_gift(budget=1)
    if isinstance(fault, int):
        FakeSaas.status = fault
    else:
        FakeSaas.error = fault

    with caplog.at_level(logging.INFO, logger=client_gifts.logger.name):
        failed = await client.post(URL, json=_event(tenant_id), headers=HEADERS)

    assert failed.status_code == 503, failed.text
    assert "client_gift failed user=user-1" in caplog.text
    assert await _spent(tenant_id) == 0
    assert not await _claimed(tenant_id)

    # The redelivery, once saas is well, gives the gift (the one budget slot
    # was given back).
    FakeSaas.status, FakeSaas.error = 201, None
    again = await client.post(URL, json=_event(tenant_id), headers=HEADERS)

    assert again.json()["status"] == "granted"
    assert await _spent(tenant_id) == 1


async def test_budget_caps_the_number_of_gifts(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    tenant_id = await _tenant_with_gift(budget=2)

    with caplog.at_level(logging.INFO, logger=client_gifts.logger.name):
        answers = [
            (
                await client.post(
                    URL, json=_event(tenant_id, f"user-{n}"), headers=HEADERS
                )
            ).json()
            for n in range(3)
        ]

    assert [a["status"] for a in answers] == ["granted", "granted", "skipped"]
    assert answers[2]["reason"] == "budget_exhausted"
    assert [p["json"]["user_id"] for p in FakeSaas.posts] == ["user-0", "user-1"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "client_gift skipped user=user-2" in warnings[0].getMessage()
    assert "reason=budget_exhausted" in warnings[0].getMessage()

    # Raising the cap in the settings lets the next delivery through.
    settings = await RewardSettings.get_or_create(tenant_id)
    settings.client_gifts[KEYBOARD].budget = 3
    await settings.save()
    retry = await client.post(URL, json=_event(tenant_id, "user-2"), headers=HEADERS)
    assert retry.json()["status"] == "granted"


async def test_no_budget_means_no_cap_but_gifts_are_counted(
    client: httpx.AsyncClient,
) -> None:
    tenant_id = await _tenant_with_gift()

    for n in range(3):
        await client.post(URL, json=_event(tenant_id, f"user-{n}"), headers=HEADERS)

    assert len(FakeSaas.posts) == 3
    assert await _spent(tenant_id) == 3


async def test_first_sign_in_event_without_a_user_is_skipped(
    client: httpx.AsyncClient,
) -> None:
    tenant_id = await _tenant_with_gift()
    event = _event(tenant_id)
    del event["user_id"]

    response = await client.post(URL, json=event, headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == {"status": "skipped", "reason": "malformed_event"}
    assert FakeSaas.posts == []


async def test_admin_sets_and_reads_client_gifts_through_reward_settings(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    patch_user(
        monkeypatch,
        tenant_id=tenant_id,
        user_id="admin-1",
        scopes=["admin:finance/shop/reward"],
    )

    before = await client.get("/rewards/settings")
    updated = await client.patch(
        "/rewards/settings", json={"client_gifts": {KEYBOARD: {**WEEK, "budget": 500}}}
    )
    other = await client.patch("/rewards/settings", json={"reward_days": 9})
    read = await client.get("/rewards/settings")

    assert before.json()["client_gifts"] == {}  # no gift is configured in code
    assert updated.status_code == 200
    expected = {
        KEYBOARD: {
            "bundles": [
                {
                    "asset": "dictation_seconds",
                    "quota": "3600",
                    "order": 1,
                    "unit": "second",
                    "meta_data": None,
                }
            ],
            "duration_days": 7,
            "idempotency_key_template": "trial:dictation_seconds:{user_id}",
            "budget": 500,
        }
    }
    assert updated.json()["client_gifts"] == expected
    # A change of another setting leaves the gifts as they are.
    assert other.json()["client_gifts"] == expected
    assert read.json()["client_gifts"] == expected

    # The saved setting is the one the webhook uses.
    granted = await client.post(URL, json=_event(tenant_id), headers=HEADERS)
    assert granted.json()["status"] == "granted"

    cleared = await client.patch("/rewards/settings", json={"client_gifts": {}})
    assert cleared.json()["client_gifts"] == {}


async def test_settings_refuse_a_gift_that_cannot_work(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_user(
        monkeypatch,
        tenant_id=f"tenant-{uuid4()}",
        scopes=["admin:finance/shop/reward"],
    )
    bad = [
        {KEYBOARD: {**WEEK, "idempotency_key_template": "trial:{client_id}"}},
        {KEYBOARD: {**WEEK, "idempotency_key_template": "t:{user_id}:{nope}"}},
        {KEYBOARD: {**WEEK, "idempotency_key_template": "t:{user_id.x}"}},
        {KEYBOARD: {**WEEK, "idempotency_key_template": "{user_id}"}},
        # Only the plain placeholders: a width could make the key too long
        # for saas, which would then refuse every gift.
        {KEYBOARD: {**WEEK, "idempotency_key_template": "trial:{user_id:>300}"}},
        {KEYBOARD: {**WEEK, "idempotency_key_template": "trial:{user_id!r}"}},
        {
            KEYBOARD: {
                **WEEK,
                "idempotency_key_template": "trial:{client_id:5}{user_id}",
            }
        },
        # 220 + a 36-character user id is above saas's 255.
        {KEYBOARD: {**WEEK, "idempotency_key_template": "t" * 220 + "{user_id}"}},
        {
            "c" * 100: {
                **WEEK,
                "idempotency_key_template": "t" * 150 + "{client_id}{user_id}",
            }
        },
        {KEYBOARD: {**WEEK, "bundles": []}},
        {KEYBOARD: {**WEEK, "duration_days": 0}},
        {KEYBOARD: {**WEEK, "budget": -1}},
        {"bad.client": WEEK},
        {"$client": WEEK},
    ]

    codes = [
        (
            await client.patch("/rewards/settings", json={"client_gifts": gifts})
        ).status_code
        for gifts in bad
    ]

    assert codes == [422] * len(bad)


def test_key_template_may_name_the_client() -> None:
    gift = ClientGift(**{
        **WEEK,
        "idempotency_key_template": "gift:{client_id}:{user_id}",
    })

    assert gift.key_for(user_id="u1", client_id=KEYBOARD) == f"gift:{KEYBOARD}:u1"
    with pytest.raises(ValidationError):
        ClientGift(**{**WEEK, "idempotency_key_template": "trial:{}"})


def test_longest_key_that_saas_accepts_is_allowed() -> None:
    template = "t" * 219 + "{user_id}"  # 219 + a 36-character user id = 255

    assert ClientGift(**{**WEEK, "idempotency_key_template": template})
