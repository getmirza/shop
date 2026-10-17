"""
Trace-ID continuity in shop's financial path: ingress, accounting (wallet)
client, IPG creation, payment callback, and the bot notification.
Shared adapter behaviour lives in ``tests/test_tracing.py``.
"""

from __future__ import annotations

import re
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.basket import notify
from apps.purchase import crypto, routes
from apps.purchase.schemas import PurchaseCreateSchema
from server.config import Settings
from server.server import app as fastapi_app
from utils.accounting import AccountingClient
from utils import ipg
from utils.tracing import get_trace_id, trace_scope
from utils.wallets import get_wallets

UUID7 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
STORED = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"
INGRESS = "0192f3a4-5b6c-7d8e-9f01-23456789eeee"
SERVICE_KEY = "svc-secret-key"
BEARER = "Bearer wallet-access-token"


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    async def handle(self: object, request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"items": []}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return calls


def test_real_app_mints_echoes_and_replaces() -> None:
    client = TestClient(fastapi_app)
    path = f"{Settings.base_path}/health"
    assert UUID7.match(client.get(path).headers["X-Trace-ID"])
    assert client.get(path, headers={"X-Trace-ID": INGRESS}).headers["X-Trace-ID"] == INGRESS
    assert UUID7.match(client.get(path, headers={"X-Trace-ID": "bad\r\nvalue"}).headers["X-Trace-ID"])


async def test_accounting_wallet_call_carries_trace_and_keeps_bearer(
    wire: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_ID", "agent-1")
    monkeypatch.setenv("AGENT_PRIVATE_KEY", "unused-in-this-test")
    monkeypatch.setenv("ACCOUNTING_SERVICE_URL", "https://wallets.uln.me")
    async with AccountingClient("tenant-1") as client:
        client.headers["Authorization"] = BEARER
        with trace_scope(STORED):
            await get_wallets(client, workspace_id="w1")
    request = wire[0]
    assert request.url.path.endswith("/api/accounting/v1/wallets")
    assert request.headers["X-Trace-ID"] == STORED
    assert request.headers["Authorization"] == BEARER


async def test_ipg_creation_call_carries_trace(
    wire: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ipg, "get_payment_ipg_service_url", lambda _ipg: "http://zibal:8000/api/zibal/v1/payments")
    schema = ipg.IPGPaymentSchema(
        wallet_id="w1", amount=Decimal(10_000), description="credit", callback_url="https://getmirza.ir/cb",
        idempotency_key="idem-1",
    )
    with (
        patch.object(AccountingClient, "__init__", lambda self, tenant_id: httpx.AsyncClient.__init__(self)),
        patch.object(AccountingClient, "get_token", new=AsyncMock(return_value="t")),
        trace_scope(STORED),
    ):
        await ipg.create_payment("tenant-1", "zibal", schema)
    request = next(r for r in wire if r.url.host == "zibal")
    assert request.headers["X-Trace-ID"] == STORED
    assert request.headers["Idempotency-Key"] == "idem-1"


async def test_bot_notification_carries_trace_and_keeps_api_key(
    wire: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Settings, "bot_webhook_api_key", SERVICE_KEY, raising=False)
    monkeypatch.setattr(Settings, "bot_base_url", "http://mirza-bot-app-1:8000/api/bot/v1", raising=False)
    basket = SimpleNamespace(
        callback_url="https://t.me/mirza_bot", user_id="u1", workspace_id="w1", purchase_id="p1", items={}
    )
    with trace_scope(STORED):
        await notify.notify_bot_charged(basket)
    request = wire[0]
    assert request.headers["X-Trace-ID"] == STORED
    assert request.headers["x-api-key"] == SERVICE_KEY


async def test_new_purchase_stores_the_trace_for_the_payment_callback() -> None:
    captured: dict[str, object] = {}

    class FakePurchase:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        async def save(self) -> FakePurchase:
            return self

    router = SimpleNamespace(
        get_user=AsyncMock(return_value=SimpleNamespace(tenant_id="t1", user_id="u1")),
        authorize=AsyncMock(),
    )
    data = PurchaseCreateSchema(
        user_id="u1", wallet_id="w1", amount=Decimal(1000), description="d", callback_url="https://getmirza.ir/x",
        available_ipgs=["zibal"],
    )
    with (
        patch.object(routes, "Purchase", FakePurchase),
        patch.object(routes.Tenant, "get_by_tenant_id", new=AsyncMock(return_value=SimpleNamespace(ipgs=["zibal"]))),
        trace_scope(STORED),
    ):
        await routes.PurchaseRouter.create_item(router, SimpleNamespace(), data)
    assert captured["meta_data"] == {"trace_id": STORED}


async def test_payment_callback_resumes_the_purchase_trace() -> None:
    purchase = SimpleNamespace(meta_data={"trace_id": STORED}, tries={}, tenant_id="t1")
    with (
        patch("apps.purchase.models.Purchase.get_by_uid", new=AsyncMock(return_value=purchase)),
        trace_scope(INGRESS),  # the gateway/crypto-ipg request has its own ingress ID
    ):
        with pytest.raises(BaseHTTPException):  # unknown payment id: stops after adoption
            await crypto.handle_crypto_callback("p1", {"id": "nope"})
        assert get_trace_id() == STORED
