"""Myket keyboard pack verification at the Myket and saas HTTP edges."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Self
from uuid import uuid4

import httpx
import pytest
from fastapi import Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.myket import client as myket_client
from apps.myket import services
from apps.myket.models import MyketPurchase
from server.config import Settings

SKU = "dictation_5h_monthly"
ACCESS_TOKEN = "test-myket-access-secret"


class FakeMyket:
    """Myket product purchases keyed by purchase token."""

    def __init__(self) -> None:
        self.purchases: dict[str, dict[str, object]] = {}
        self.status_code: int | None = None
        self.timeout = False
        self.calls: list[httpx.Request] = []

    def sell(
        self, purchase_token: str, purchased_at: datetime, *, state: int = 0
    ) -> datetime:
        purchased_at = datetime.fromtimestamp(
            int(purchased_at.timestamp() * 1000) / 1000,
            tz=UTC,
        )
        self.purchases[purchase_token] = {
            "kind": "androidpublisher#productPurchase",
            "purchaseTime": int(purchased_at.timestamp() * 1000),
            "purchaseState": state,
            "consumptionState": 1,
        }
        return purchased_at

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.timeout:
            raise httpx.ConnectTimeout("timed out", request=request)
        if self.status_code is not None:
            return httpx.Response(self.status_code, json={"messageCode": "failure"})
        purchase_token = json.loads(request.content)["tokenId"]
        purchase = self.purchases.get(purchase_token)
        if purchase is None:
            return httpx.Response(404, json={"messageCode": "NotFound"})
        return httpx.Response(200, json=purchase)


class FakeSaas:
    """One enrollment per idempotency key, like saas."""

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
        if self.fail:
            return httpx.Response(503, request=request)
        self.posts.append(json)
        key = str(json["idempotency_key"])
        stored = self.enrollments.setdefault(key, {**json, "uid": f"enr-{uuid4()}"})
        return httpx.Response(200, json=stored, request=request)


@pytest.fixture
def myket(monkeypatch: pytest.MonkeyPatch) -> FakeMyket:
    fake = FakeMyket()
    monkeypatch.setattr(Settings, "myket_access_token", ACCESS_TOKEN, raising=False)
    monkeypatch.setattr(
        Settings,
        "myket_sku_map",
        {name: name for name in ("dictation_1h_monthly", SKU, "dictation_10h_monthly")},
        raising=False,
    )
    monkeypatch.setattr(
        myket_client,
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
    return f"myket-token-{uuid4().hex}"


async def verify(
    tenant_id: str, user_id: str, purchase_token: str, sku: str = SKU
) -> MyketPurchase:
    return await services.verify(
        tenant_id=tenant_id,
        user_id=user_id,
        sku=sku,
        purchase_token=purchase_token,
    )


async def record_of(tenant_id: str, purchase_token: str) -> MyketPurchase | None:
    return await MyketPurchase.find_one({
        "tenant_id": tenant_id,
        "purchase_token": purchase_token,
    })


@pytest.mark.asyncio
async def test_verified_purchase_grants_one_month_over_http(
    myket: FakeMyket,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, purchase = f"tenant-{uuid4()}", token()
    purchased_at = myket.sell(purchase, datetime.now(UTC))
    as_user(monkeypatch, tenant_id, "buyer")

    response = await client.post(
        "/stores/myket/purchases",
        json={"sku": SKU, "purchase_token": purchase},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "granted"
    assert response.json()["seconds"] == 18000
    [call] = myket.calls
    assert call.method == "POST"
    assert call.headers["X-Access-Token"] == ACCESS_TOKEN
    assert json.loads(call.content) == {"tokenId": purchase}
    assert call.url.path.endswith(
        f"/applications/app.getmirza.keyboard/purchases/products/{SKU}/verify"
    )
    [grant] = FakeSaas.posts
    assert grant["idempotency_key"] == f"myket:{purchase}"
    assert grant["bundles"][0]["quota"] in {18000, "18000"}
    assert datetime.fromisoformat(str(grant["expire_at"])) == purchased_at + timedelta(
        days=30
    )


@pytest.mark.asyncio
async def test_same_user_replay_calls_neither_dependency(myket: FakeMyket) -> None:
    tenant_id, purchase = f"tenant-{uuid4()}", token()
    myket.sell(purchase, datetime.now(UTC))
    first = await verify(tenant_id, "buyer", purchase)

    replay = await verify(tenant_id, "buyer", purchase)

    assert replay.enrollment_id == first.enrollment_id
    assert len(myket.calls) == 1
    assert len(FakeSaas.posts) == 1


@pytest.mark.asyncio
async def test_other_user_is_409_in_service_and_http(
    myket: FakeMyket,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant_id, purchase = f"tenant-{uuid4()}", token()
    myket.sell(purchase, datetime.now(UTC))
    await verify(tenant_id, "buyer", purchase)
    as_user(monkeypatch, tenant_id, "other")

    with caplog.at_level(logging.WARNING, logger=services.logger.name):
        with pytest.raises(BaseHTTPException) as caught:
            await verify(tenant_id, "other", purchase)
        response = await client.post(
            "/stores/myket/purchases",
            json={"sku": SKU, "purchase_token": purchase},
        )

    assert caught.value.error_code == "purchase_taken"
    assert response.status_code == 409
    assert response.json()["error_code"] == "purchase_taken"
    assert "myket.purchase refused" in caplog.text
    assert len(FakeSaas.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state,error_code", [(1, "purchase_not_valid")])
async def test_refused_purchase_grants_nothing(
    myket: FakeMyket,
    state: int,
    error_code: str,
) -> None:
    tenant_id, purchase = f"tenant-{uuid4()}", token()
    myket.sell(purchase, datetime.now(UTC), state=state)

    with pytest.raises(BaseHTTPException) as caught:
        await verify(tenant_id, "buyer", purchase)

    assert caught.value.status_code == 402
    assert caught.value.error_code == error_code
    assert FakeSaas.posts == []
    assert await record_of(tenant_id, purchase) is None


@pytest.mark.asyncio
async def test_timeout_then_recovery_grants_once(myket: FakeMyket) -> None:
    tenant_id, purchase = f"tenant-{uuid4()}", token()
    myket.sell(purchase, datetime.now(UTC))
    myket.timeout = True
    with pytest.raises(BaseHTTPException) as caught:
        await verify(tenant_id, "buyer", purchase)
    myket.timeout = False

    record = await verify(tenant_id, "buyer", purchase)

    assert caught.value.status_code == 503
    assert record.enrollment_id is not None
    assert len(FakeSaas.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 500])
async def test_myket_credential_or_server_failure_is_503(
    myket: FakeMyket,
    status_code: int,
) -> None:
    myket.status_code = status_code
    with pytest.raises(BaseHTTPException) as caught:
        await verify(f"tenant-{uuid4()}", "buyer", token())
    assert caught.value.status_code == 503
    assert FakeSaas.posts == []


@pytest.mark.asyncio
async def test_myket_5xx_is_503_over_http(
    myket: FakeMyket,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    myket.status_code = 500
    as_user(monkeypatch, f"tenant-{uuid4()}", "buyer")
    response = await client.post(
        "/stores/myket/purchases",
        json={"sku": SKU, "purchase_token": token()},
    )
    assert response.status_code == 503
    assert response.json()["error_code"] == "myket_unavailable"


@pytest.mark.asyncio
async def test_unknown_sku_and_missing_access_token_do_not_call_myket(
    myket: FakeMyket,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with pytest.raises(BaseHTTPException) as unknown:
        await verify(f"tenant-{uuid4()}", "buyer", token(), "unknown")
    monkeypatch.setattr(Settings, "myket_access_token", "")
    with (
        caplog.at_level(logging.ERROR, logger=services.logger.name),
        pytest.raises(BaseHTTPException) as missing,
    ):
        await verify(f"tenant-{uuid4()}", "buyer", token())
    assert unknown.value.error_code == "unknown_product"
    assert missing.value.error_code == "myket_not_configured"
    assert "MYKET_ACCESS_TOKEN is not set" in caplog.text
    assert myket.calls == []


@pytest.mark.asyncio
async def test_failed_grant_retries_with_one_enrollment(myket: FakeMyket) -> None:
    tenant_id, purchase = f"tenant-{uuid4()}", token()
    myket.sell(purchase, datetime.now(UTC))
    FakeSaas.fail = True
    with pytest.raises(BaseHTTPException) as caught:
        await verify(tenant_id, "buyer", purchase)
    FakeSaas.fail = False

    record = await verify(tenant_id, "buyer", purchase)

    assert caught.value.status_code == 503
    assert record.enrollment_id is not None
    assert len(FakeSaas.posts) == 1
    assert len(myket.calls) == 2


@pytest.mark.asyncio
async def test_custom_sku_map_uses_myket_sku_in_url(
    myket: FakeMyket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    purchase = token()
    myket.sell(purchase, datetime.now(UTC))
    monkeypatch.setattr(Settings, "myket_sku_map", {"panel_5h": SKU})

    record = await verify(f"tenant-{uuid4()}", "buyer", purchase, "panel_5h")

    assert record.sku == SKU
    assert "/products/panel_5h/verify" in myket.calls[0].url.path


@pytest.mark.asyncio
async def test_expired_purchase_and_logs_expose_no_secrets(
    myket: FakeMyket,
    caplog: pytest.LogCaptureFixture,
) -> None:
    purchase = token()
    myket.sell(purchase, datetime.now(UTC) - timedelta(days=31))
    with (
        caplog.at_level(logging.INFO, logger=services.logger.name),
        pytest.raises(BaseHTTPException) as caught,
    ):
        await verify(f"tenant-{uuid4()}", "buyer", purchase)
    assert caught.value.error_code == "purchase_expired"
    assert ACCESS_TOKEN not in caplog.text
    assert purchase not in caplog.text
    assert FakeSaas.posts == []


def test_sku_map_from_env_and_bad_map_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.config import _myket_sku_map

    monkeypatch.setenv("MYKET_SKU_MAP", json.dumps({"panel_5h": SKU}))
    assert _myket_sku_map() == {"panel_5h": SKU}
    for bad in ("not json", "[]", json.dumps({"panel_5h": "no_such_plan"})):
        monkeypatch.setenv("MYKET_SKU_MAP", bad)
        with pytest.raises(ValueError):
            _myket_sku_map()
