"""
Cafe Bazaar keyboard subscriptions (apps/bazaar).

Bazaar's developer API and saas are faked at their HTTP edge: Bazaar answers
``GET .../subscriptions/{sku}/purchases/{token}/`` like its docs say, saas
creates one enrollment per idempotency key.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Self
from uuid import uuid4

import httpx
import pytest
from fastapi import Request
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.bazaar import client as bazaar_client
from apps.bazaar import renewal, services
from apps.bazaar.models import BazaarSubscription
from server.config import Settings

SKU = "dictation_5h_monthly"
SECRET = "test-pishkhan-token"


class FakeBazaar:
    """Bazaar's subscription API: token -> answer."""

    def __init__(self) -> None:
        self.subscriptions: dict[str, dict[str, object]] = {}
        self.down = False
        self.calls: list[httpx.Request] = []

    def sell(self, token: str, valid_until: datetime, *, renewing: bool = True) -> None:
        self.subscriptions[token] = {
            "kind": "androidpublisher#subscriptionPurchase",
            "initiationTimestampMsec": int(datetime.now(UTC).timestamp() * 1000),
            "validUntilTimestampMsec": int(valid_until.timestamp() * 1000),
            "autoRenewing": renewing,
            "linkedSubscriptionToken": f"linked-{token}",
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.down:
            return httpx.Response(502, text="bad gateway")
        token = request.url.path.rstrip("/").rsplit("/", 1)[-1]
        if token not in self.subscriptions:
            return httpx.Response(
                404,
                json={
                    "error": "not_found",
                    "error_description": "The requested subscription is not found!",
                },
            )
        return httpx.Response(200, json=self.subscriptions[token])


class FakeSaas:
    """saas enrollments: one per idempotency key, like the real one."""

    enrollments: ClassVar[dict[str, dict[str, object]]] = {}
    posts: ClassVar[list[dict[str, object]]] = []
    fail = False

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get_token(self, scope: str) -> None:
        assert scope == "create:finance/saas/enrollment"

    async def post(self, *, url: str, json: dict[str, object]) -> httpx.Response:
        request = httpx.Request("POST", url)
        if FakeSaas.fail:
            return httpx.Response(503, request=request)
        FakeSaas.posts.append(json)
        key = str(json["idempotency_key"])
        stored = FakeSaas.enrollments.setdefault(key, {**json, "uid": f"enr-{uuid4()}"})
        return httpx.Response(200, json=stored, request=request)


@pytest.fixture
def bazaar(monkeypatch: pytest.MonkeyPatch) -> FakeBazaar:
    fake = FakeBazaar()
    monkeypatch.setattr(Settings, "bazaar_api_secret", SECRET)
    monkeypatch.setattr(
        bazaar_client,
        "_http",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)),
    )
    FakeSaas.enrollments = {}
    FakeSaas.posts = []
    FakeSaas.fail = False
    monkeypatch.setattr(services, "AccountingClient", FakeSaas)
    return fake


def as_user(monkeypatch: pytest.MonkeyPatch, tenant_id: str, user_id: str) -> None:
    user = UserData(sub=user_id, tenant_id=tenant_id)

    async def fake_get_user(
        self: object, request: Request, **kwargs: object
    ) -> UserData:
        await asyncio.sleep(0)
        return user

    monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", fake_get_user)


def token() -> str:
    return f"token-{uuid4().hex}"


def tenant() -> str:
    return f"tenant-{uuid4()}"


async def verify(
    tenant_id: str, user_id: str, purchase_token: str
) -> BazaarSubscription:
    return await services.verify(
        tenant_id=tenant_id, user_id=user_id, sku=SKU, purchase_token=purchase_token
    )


async def record_of(tenant_id: str, purchase_token: str) -> BazaarSubscription | None:
    return await BazaarSubscription.find_one({
        "tenant_id": tenant_id,
        "purchase_token": purchase_token,
    })


async def make_due(record: BazaarSubscription) -> None:
    record.next_check_at = datetime.now(UTC) - timedelta(seconds=1)
    await record.save()


@pytest.mark.asyncio
async def test_a_month_away_is_checked_six_hours_before_its_end(
    bazaar: FakeBazaar,
) -> None:
    end = datetime.now(UTC) + timedelta(days=30)
    purchase = token()
    bazaar.sell(purchase, end)

    record = await verify(tenant(), "buyer", purchase)

    expected = end - services.RECHECK_BEFORE
    assert abs(services._aware(record.next_check_at) - expected) < timedelta(seconds=1)


@pytest.mark.asyncio
async def test_verified_purchase_grants_the_period(
    bazaar: FakeBazaar, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, purchase = tenant(), token()
    end = datetime.now(UTC) + timedelta(days=30)
    bazaar.sell(purchase, end)
    as_user(monkeypatch, tenant_id, "buyer")

    response = await client.post(
        "/stores/bazaar/subscriptions", json={"sku": SKU, "purchase_token": purchase}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "active"
    assert body["seconds_per_period"] == 18000
    assert body["periods"] == 1
    [call] = bazaar.calls
    assert call.headers["CAFEBAZAAR-PISHKHAN-API-SECRET"] == SECRET
    assert call.url.path.endswith(
        f"/applications/app.getmirza.keyboard/subscriptions/{SKU}/purchases/{purchase}/"
    )
    [grant] = FakeSaas.posts
    assert grant["user_id"] == "buyer"
    assert grant["workspace_id"] is None
    assert grant["bundles"][0]["asset"] == "dictation_seconds"
    assert grant["bundles"][0]["quota"] in {18000, "18000"}
    assert grant["acquisition_type"] == "purchased"
    assert (
        grant["idempotency_key"] == f"bazaar:{purchase}:{int(end.timestamp() * 1000)}"
    )
    assert abs(datetime.fromisoformat(grant["expire_at"]) - end) < timedelta(seconds=1)


@pytest.mark.asyncio
async def test_invalid_token_grants_nothing(bazaar: FakeBazaar) -> None:
    tenant_id, purchase = tenant(), token()

    with pytest.raises(Exception) as caught:
        await verify(tenant_id, "buyer", purchase)

    assert caught.value.status_code == 402
    assert caught.value.error_code == "purchase_not_found"
    assert FakeSaas.posts == []
    assert await record_of(tenant_id, purchase) is None


@pytest.mark.asyncio
async def test_replayed_token_grants_no_second_enrollment(bazaar: FakeBazaar) -> None:
    tenant_id, purchase = tenant(), token()
    bazaar.sell(purchase, datetime.now(UTC) + timedelta(days=30))

    first = await verify(tenant_id, "buyer", purchase)
    again = await verify(tenant_id, "buyer", purchase)  # restore, or a retry
    both = await asyncio.gather(
        verify(tenant_id, "buyer", purchase), verify(tenant_id, "buyer", purchase)
    )

    assert again.uid == first.uid
    assert {record.uid for record in both} == {first.uid}
    assert len(FakeSaas.enrollments) == 1
    stored = await record_of(tenant_id, purchase)
    assert len(stored.periods) == 1


@pytest.mark.asyncio
async def test_a_token_belongs_to_its_first_user(bazaar: FakeBazaar) -> None:
    tenant_id, purchase = tenant(), token()
    bazaar.sell(purchase, datetime.now(UTC) + timedelta(days=30))
    await verify(tenant_id, "buyer", purchase)

    with pytest.raises(Exception) as caught:
        await verify(tenant_id, "someone-else", purchase)

    assert caught.value.status_code == 409
    assert caught.value.error_code == "purchase_taken"
    assert len(FakeSaas.enrollments) == 1


@pytest.mark.asyncio
async def test_renewal_grants_the_next_period_once(bazaar: FakeBazaar) -> None:
    tenant_id, purchase = tenant(), token()
    first_end = datetime.now(UTC) + timedelta(hours=2)
    bazaar.sell(purchase, first_end)
    record = await verify(tenant_id, "buyer", purchase)
    # The job looks before the period ends, and not on every pass.
    next_check = services._aware(record.next_check_at)
    assert datetime.now(UTC) < next_check < first_end

    # Bazaar charged the user: the period moves 30 days on.
    second_end = first_end + timedelta(days=30)
    bazaar.sell(purchase, second_end)
    await make_due(record)
    counts = await renewal.run_once()
    await make_due(await record_of(tenant_id, purchase))
    repeat = await renewal.run_once()

    assert counts["renewed"] == 1
    assert repeat["renewed"] == 0
    stored = await record_of(tenant_id, purchase)
    assert stored.status == "active"
    assert len(stored.periods) == 2
    assert len(FakeSaas.enrollments) == 2
    keys = sorted(FakeSaas.enrollments)
    assert keys == sorted([
        f"bazaar:{purchase}:{int(first_end.timestamp() * 1000)}",
        f"bazaar:{purchase}:{int(second_end.timestamp() * 1000)}",
    ])


@pytest.mark.asyncio
async def test_no_renewal_yet_waits_then_expires(bazaar: FakeBazaar) -> None:
    tenant_id, purchase = tenant(), token()
    end = datetime.now(UTC) + timedelta(hours=1)
    bazaar.sell(purchase, end)
    record = await verify(tenant_id, "buyer", purchase)

    # Before the end, Bazaar has not charged yet: check again later.
    await make_due(record)
    waiting = await renewal.run_once()
    stored = await record_of(tenant_id, purchase)
    assert waiting["waiting"] == 1
    assert stored.status == "active"
    assert services._aware(stored.next_check_at) > datetime.now(UTC)

    # The user turned renewal off and the period is over: expired, no grant.
    bazaar.sell(purchase, datetime.now(UTC) - timedelta(minutes=1), renewing=False)
    await make_due(stored)
    over = await renewal.run_once()

    stored = await record_of(tenant_id, purchase)
    assert over["expired"] == 1
    assert stored.status == "expired"
    assert stored.next_check_at is None
    assert len(FakeSaas.enrollments) == 1


@pytest.mark.asyncio
async def test_an_unrenewed_subscription_expires_after_the_grace(
    bazaar: FakeBazaar,
) -> None:
    tenant_id, purchase = tenant(), token()
    bazaar.sell(purchase, datetime.now(UTC) + timedelta(hours=1))
    record = await verify(tenant_id, "buyer", purchase)
    # Still auto-renewing, but Bazaar never charged and the grace is over.
    bazaar.sell(purchase, datetime.now(UTC) - services.GRACE - timedelta(hours=1))
    await make_due(record)

    counts = await renewal.run_once()

    assert counts["expired"] == 1
    assert (await record_of(tenant_id, purchase)).status == "expired"


@pytest.mark.asyncio
async def test_an_expired_purchase_grants_nothing(bazaar: FakeBazaar) -> None:
    tenant_id, purchase = tenant(), token()
    bazaar.sell(purchase, datetime.now(UTC) - timedelta(days=1), renewing=False)

    record = await verify(tenant_id, "buyer", purchase)

    assert record.status == "expired"
    assert FakeSaas.posts == []


@pytest.mark.asyncio
async def test_a_purchase_bazaar_forgets_is_revoked(bazaar: FakeBazaar) -> None:
    tenant_id, purchase = tenant(), token()
    bazaar.sell(purchase, datetime.now(UTC) + timedelta(hours=1))
    record = await verify(tenant_id, "buyer", purchase)
    del bazaar.subscriptions[purchase]
    await make_due(record)

    counts = await renewal.run_once()

    stored = await record_of(tenant_id, purchase)
    assert counts["revoked"] == 1
    assert stored.status == "revoked"
    assert stored.next_check_at is None


@pytest.mark.asyncio
async def test_bazaar_down_at_verify_is_503_and_saves_nothing(
    bazaar: FakeBazaar,
) -> None:
    tenant_id, purchase = tenant(), token()
    bazaar.sell(purchase, datetime.now(UTC) + timedelta(days=30))
    bazaar.down = True

    with pytest.raises(Exception) as caught:
        await verify(tenant_id, "buyer", purchase)

    assert caught.value.status_code == 503
    assert await record_of(tenant_id, purchase) is None
    assert FakeSaas.posts == []


@pytest.mark.asyncio
async def test_failed_checks_back_off_and_a_lost_grant_is_sent_again(
    bazaar: FakeBazaar,
) -> None:
    tenant_id, purchase = tenant(), token()
    first_end = datetime.now(UTC) + timedelta(hours=1)
    bazaar.sell(purchase, first_end)
    record = await verify(tenant_id, "buyer", purchase)

    bazaar.down = True
    await make_due(record)
    failed = await renewal.run_once()
    stored = await record_of(tenant_id, purchase)
    assert failed["check_failed"] == 1
    assert stored.check_failures == 1
    assert services._aware(stored.next_check_at) > datetime.now(UTC)

    # Bazaar is back and renewed, but saas refuses the grant once.
    bazaar.down = False
    bazaar.sell(purchase, first_end + timedelta(days=30))
    FakeSaas.fail = True
    await make_due(stored)
    assert (await renewal.run_once())["check_failed"] == 1
    FakeSaas.fail = False
    await make_due(await record_of(tenant_id, purchase))
    assert (await renewal.run_once())["renewed"] == 1

    stored = await record_of(tenant_id, purchase)
    assert len(stored.periods) == 2
    assert stored.check_failures == 0
    assert len(FakeSaas.enrollments) == 2


@pytest.mark.asyncio
async def test_unknown_product_and_missing_token(
    bazaar: FakeBazaar, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(Exception) as unknown:
        await services.verify(
            tenant_id=tenant(), user_id="buyer", sku="coins_100", purchase_token=token()
        )
    assert unknown.value.status_code == 400

    monkeypatch.setattr(Settings, "bazaar_api_secret", "")
    with pytest.raises(Exception) as off:
        await verify(tenant(), "buyer", token())
    assert off.value.status_code == 503
    assert off.value.error_code == "bazaar_not_configured"
    assert bazaar.calls == []


@pytest.mark.asyncio
async def test_a_grant_saas_refused_is_granted_later_by_the_renewal_job(
    bazaar: FakeBazaar,
) -> None:
    # Review finding: the purchase was saved but its hours were never granted
    # unless the app sent the token again.
    tenant_id, purchase = tenant(), token()
    bazaar.sell(purchase, datetime.now(UTC) + timedelta(days=30))
    FakeSaas.fail = True

    with pytest.raises(Exception) as caught:
        await verify(tenant_id, "buyer", purchase)

    assert getattr(caught.value, "status_code", None) == 503
    record = await record_of(tenant_id, purchase)
    assert record is not None
    assert record.periods == []

    # The job finds it by itself on its next pass; nobody makes it due.
    assert record.uid in {due.uid for due in await services.due()}
    FakeSaas.fail = False
    counts = await renewal.run_once()

    assert counts["renewed"] == 1
    record = await record_of(tenant_id, purchase)
    assert len(record.periods) == 1
    assert len(FakeSaas.enrollments) == 1


@pytest.mark.asyncio
async def test_an_answer_that_is_not_an_object_is_bazaar_unavailable(
    bazaar: FakeBazaar, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        bazaar,
        "handle",
        lambda request: httpx.Response(200, json=["unexpected"]),
    )

    with pytest.raises(bazaar_client.BazaarUnavailableError):
        await bazaar_client.subscription(SKU, token())
