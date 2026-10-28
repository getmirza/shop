import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from ufaas.services import AccountingClient
from usso import UserData

import utils.ipg as ipg_client
from apps.purchase.crypto import CRYPTO_IPG_NAME
from apps.purchase.models import Purchase
from apps.purchase.routes import PurchaseRouter
from apps.purchase.services import (
    create_proposal,
    start_purchase,
    verify_payment,
    verify_purchase,
)
from utils.ipg import PaymentSchema, PaymentStatus
from utils.wallets import get_wallets


@pytest.fixture(autouse=True)
def enable_crypto_for_integration_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("apps.purchase.crypto.Settings.crypto_ipg_enabled", True)


def _open_purchase(**kwargs: object) -> Purchase:
    data = {
        "uid": "purchase-1",
        "tenant_id": "tenant-1",
        "user_id": "user-1",
        "wallet_id": "wallet-1",
        "amount": Decimal("1000000"),
        "currency": "IRR",
        "description": "test purchase",
        "callback_url": "https://panel.uln.me/dashboard/account/billing/",
        "available_ipgs": ["ipg", "crypto"],
        "status": PaymentStatus.INIT,
        "tries": {},
    }
    data.update(kwargs)
    return Purchase.model_construct(**data)


@pytest.mark.asyncio
async def test_get_wallets_requests_accounting_api_path_without_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACCOUNTING_SERVICE_URL", "https://getmirza.ir")
    seen: list[httpx.Request] = []

    async def fake_send(request: httpx.Request, **kwargs: object) -> httpx.Response:
        del kwargs
        await asyncio.sleep(0)
        seen.append(request)
        return httpx.Response(200, json={"items": []}, request=request)

    async with AccountingClient(
        "tenant-1", agent_id="agent", agent_private_key="key"
    ) as client:
        monkeypatch.setattr(client, "send", fake_send)
        wallets = await get_wallets(client, workspace_id="workspace-1")

    assert wallets == []
    assert len(seen) == 1
    assert (
        str(seen[0].url)
        == "https://getmirza.ir/api/accounting/v1/wallets?workspace_id=workspace-1"
    )


async def _fake_save(self: Purchase, *args: object, **kwargs: object) -> Purchase:
    del args, kwargs
    await asyncio.sleep(0)
    return self


async def _stored_purchase(**kwargs: object) -> Purchase:
    """A real stored purchase: starting one updates it atomically in the DB."""
    built = _open_purchase(**kwargs)
    await Purchase.get_pymongo_collection().delete_many({"uid": built.uid})
    data = built.model_dump(exclude={"id", "revision_id"})
    return await Purchase(**data).save()


@pytest.mark.asyncio
async def test_start_purchase_marks_overdue_purchase_failed() -> None:
    purchase = await _stored_purchase(
        created_at=datetime.now(UTC) - timedelta(hours=2),
    )

    with patch.object(Purchase, "save", _fake_save):
        result = await start_purchase(
            purchase,
            tenant_id="tenant-1",
            ipg="payping",
        )

    assert result["status"] is False
    assert result["error"] == "purchase_overdue"
    assert purchase.status == PaymentStatus.FAILED


@pytest.mark.asyncio
async def test_start_purchase_crypto_stores_try_and_returns_panel_url() -> None:
    purchase = await _stored_purchase()
    crypto_payment = PaymentSchema(
        uid="pay_1",
        ipg=CRYPTO_IPG_NAME,
        status=PaymentStatus.PENDING,
        wallet_address="TADDR",
        network="TRON",
        crypto_amount=Decimal("1.00"),
        crypto_currency="USDT",
        payment_url="https://crypto.uln.me/pay/pay_1",
    )

    with (
        patch(
            "apps.purchase.services.create_crypto_payment",
            AsyncMock(return_value=crypto_payment),
        ) as create_crypto,
        patch.object(Purchase, "save", _fake_save),
        patch(
            "apps.purchase.services.panel_checkout_url",
            return_value="https://panel.uln.me/dashboard/account/billing/checkout/?purchase_id=x",
        ),
    ):
        result = await start_purchase(
            purchase,
            tenant_id="tenant-1",
            ipg="crypto",
            network="TRON",
        )

    create_crypto.assert_awaited_once()
    assert result["status"] is True
    assert result["ipg"] == "crypto"
    assert result["crypto"]["wallet_address"] == "TADDR"
    assert "checkout" in result["url"]
    assert purchase.tries["pay_1"].wallet_address == "TADDR"
    assert purchase.status is PaymentStatus.PENDING


@pytest.mark.asyncio
async def test_start_purchase_rejects_unknown_crypto_network() -> None:
    purchase = _open_purchase()
    with pytest.raises(BaseHTTPException) as exc:
        await start_purchase(
            purchase,
            tenant_id="tenant-1",
            ipg="crypto",
            network="BITCOIN",
        )
    assert exc.value.error_code == "unsupported_crypto_network"


@pytest.mark.parametrize("ipg", ["payping", "zibal"])
@pytest.mark.asyncio
async def test_start_purchase_returns_public_provider_checkout_url(
    ipg: str,
) -> None:
    purchase = await _stored_purchase(available_ipgs=[ipg])
    payment = PaymentSchema(
        uid="provider-payment-1",
        ipg=ipg,
        status=PaymentStatus.PENDING,
    )

    with (
        patch(
            "apps.purchase.services.create_payment",
            AsyncMock(return_value=payment),
        ) as create_provider_payment,
        patch.object(Purchase, "save", _fake_save),
    ):
        result = await start_purchase(
            purchase,
            tenant_id="tenant-1",
            ipg=ipg,
        )

    create_provider_payment.assert_awaited_once()
    request_schema = create_provider_payment.await_args.args[2]
    assert request_schema.idempotency_key == "purchase-1:1"
    assert result["url"] == (
        f"https://getmirza.ir/api/{ipg}/v1/payments/provider-payment-1/start"
    )


@pytest.mark.parametrize(
    ("provider", "internal_url", "provider_amount"),
    [
        ("payping", "http://payping:8000/api/payping/v1/payments", 100_000),
        ("zibal", "http://zibal:8000/api/zibal/v1/payments", 1_000_000),
    ],
)
@pytest.mark.asyncio
async def test_purchase_start_calls_ipg_service_and_returns_public_checkout_link(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    internal_url: str,
    provider_amount: int,
) -> None:
    purchase = await _stored_purchase(available_ipgs=[provider])
    requests: list[httpx.Request] = []
    token_scopes: list[str] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            201,
            json={
                "uid": f"{provider}-payment-1",
                "status": "PENDING",
                "amount": provider_amount,
                "payment_url": f"https://{provider}.example/checkout/1",
            },
        )

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        ipg_client.Settings,
        "core_url",
        "https://getmirza.ir",
    )
    monkeypatch.setattr(
        ipg_client.Settings,
        f"{provider}_ipg_internal_url",
        internal_url,
    )
    monkeypatch.setattr(
        ipg_client.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )

    class FakeAccountingClient:
        def __init__(self, tenant_id: str) -> None:
            assert tenant_id == "tenant-1"

        async def __aenter__(self) -> "FakeAccountingClient":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get_token(self, scope: str) -> None:
            token_scopes.append(scope)

    monkeypatch.setattr(ipg_client, "AccountingClient", FakeAccountingClient)

    router = PurchaseRouter()

    monkeypatch.setattr(
        router,
        "get_user",
        AsyncMock(
            return_value=UserData(
                user_id="user-1",
                tenant_id="tenant-1",
                scopes=["create:finance/ipg/payment"],
            )
        ),
    )
    monkeypatch.setattr(Purchase, "get_by_uid", AsyncMock(return_value=purchase))

    with patch.object(Purchase, "save", _fake_save):
        result = await router.start_purchase_url(
            request=object(),
            uid=purchase.uid,
            ipg=provider,
        )

    assert token_scopes == ["create:finance/ipg/payment"]
    assert requests[0].url == internal_url
    assert requests[0].headers["Idempotency-Key"] == "purchase-1:1"
    assert json.loads(requests[0].content)["amount"] == provider_amount
    assert result.redirect_url == (
        f"https://getmirza.ir/api/{provider}/v1/payments/{provider}-payment-1/start"
    )
    assert purchase.status is PaymentStatus.PENDING


@pytest.mark.asyncio
async def test_shareable_start_link_works_without_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.purchase import routes as purchase_routes

    purchase = await _stored_purchase(available_ipgs=["zibal"])
    router = PurchaseRouter()
    monkeypatch.setattr(router, "get_user_or_none", lambda *_a, **_k: None)
    monkeypatch.setattr(
        router, "get_user", AsyncMock(side_effect=AssertionError("login required"))
    )
    monkeypatch.setattr(Purchase, "get_by_uid", AsyncMock(return_value=purchase))
    monkeypatch.setattr(
        purchase_routes, "fetch_user_phone", AsyncMock(return_value=None)
    )
    started = AsyncMock(
        return_value={"status": True, "url": "https://zibal.example/1", "ipg": "zibal"}
    )
    monkeypatch.setattr(purchase_routes, "start_purchase", started)

    response = await router.start_purchase(
        request=object(), uid=purchase.uid, ipg="zibal", amount=Decimal("1")
    )

    assert response.headers["location"] == "https://zibal.example/1"
    # A payer can never choose the amount through the public link.
    assert started.await_args.kwargs["amount"] is None
    assert started.await_args.kwargs["user_id"] == purchase.user_id


async def _start_link(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[object],
    available_ipgs: list[str],
    ipg: str | None = None,
) -> tuple[object, AsyncMock]:
    from apps.purchase import routes as purchase_routes

    purchase = await _stored_purchase(available_ipgs=available_ipgs)
    router = PurchaseRouter()
    monkeypatch.setattr(router, "get_user_or_none", lambda *_a, **_k: None)
    monkeypatch.setattr(Purchase, "get_by_uid", AsyncMock(return_value=purchase))
    monkeypatch.setattr(
        purchase_routes, "fetch_user_phone", AsyncMock(return_value=None)
    )
    started = AsyncMock(side_effect=outcomes)
    monkeypatch.setattr(purchase_routes, "start_purchase", started)
    result = await router.start_purchase(request=object(), uid=purchase.uid, ipg=ipg)
    return result, started


@pytest.mark.asyncio
async def test_start_link_tries_next_gateway_when_first_cannot_create_payment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, started = await _start_link(
        monkeypatch,
        [
            BaseHTTPException(503, "102", "no active gateway"),
            {"status": True, "url": "https://zibal.example/1", "ipg": "zibal"},
        ],
        ["payping", "zibal"],
    )

    assert result.headers["location"] == "https://zibal.example/1"
    assert [c.kwargs["ipg"] for c in started.await_args_list] == ["payping", "zibal"]


@pytest.mark.asyncio
async def test_start_link_does_not_retry_a_chosen_gateway_or_a_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(BaseHTTPException):
        await _start_link(
            monkeypatch,
            [BaseHTTPException(503, "102", "no active gateway")],
            ["payping", "zibal"],
            ipg="payping",
        )
    with pytest.raises(BaseHTTPException):
        await _start_link(
            monkeypatch,
            [BaseHTTPException(400, "invalid_purchase", "closed")],
            ["payping", "zibal"],
        )


@pytest.mark.asyncio
async def test_retrieve_purchase_requests_wallet_read_scope_before_listing_wallets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    purchase = _open_purchase()
    router = PurchaseRouter()
    calls: list[object] = []
    workspace_id = "workspace-1"
    accounting_client = MagicMock()
    accounting_client.__aenter__ = AsyncMock(return_value=accounting_client)
    accounting_client.__aexit__ = AsyncMock(return_value=None)
    accounting_client.get_token = AsyncMock(
        side_effect=lambda scope: calls.append(("token", scope))
    )

    monkeypatch.setattr(
        router,
        "get_user",
        AsyncMock(
            return_value=UserData(
                user_id="user-1",
                tenant_id="tenant-1",
                workspace_id=workspace_id,
                scopes=[],
            )
        ),
    )
    monkeypatch.setattr(Purchase, "get_item", AsyncMock(return_value=purchase))
    monkeypatch.setattr(
        "apps.purchase.routes.AccountingClient",
        lambda tenant_id: accounting_client,
    )

    def list_wallets(
        client: object,
        *,
        workspace_id: str | None = None,
        user_id: str | None = None,
    ) -> list[object]:
        calls.append(("wallets", client is accounting_client, workspace_id, user_id))
        return []

    monkeypatch.setattr(
        "apps.purchase.routes.get_wallets", AsyncMock(side_effect=list_wallets)
    )

    result = await router.retrieve_item(request=object(), uid=purchase.uid)

    assert calls == [
        ("token", "read:finance/accounting/wallet"),
        ("wallets", True, workspace_id, "user-1"),
    ], "checkout must attach the Accounting read token before listing wallets"
    assert result.uid == purchase.uid


@pytest.mark.asyncio
async def test_verify_payment_refetches_crypto_status() -> None:
    trial = PaymentSchema(
        uid="pay_1",
        ipg="crypto",
        status=PaymentStatus.PENDING,
    )
    paid = PaymentSchema(
        uid="pay_1",
        ipg="crypto",
        status=PaymentStatus.SUCCESS,
    )
    client = MagicMock()
    with patch(
        "apps.purchase.services.get_crypto_payment",
        AsyncMock(return_value=paid),
    ):
        status = await verify_payment(client, trial)
    assert status is PaymentStatus.SUCCESS


@pytest.mark.asyncio
async def test_verify_purchase_marks_crypto_success_without_proposal() -> None:
    trial = PaymentSchema(
        uid="pay_1",
        ipg="crypto",
        status=PaymentStatus.PENDING,
    )
    purchase = _open_purchase(
        status=PaymentStatus.PENDING,
        tries={"pay_1": trial},
        basket_id=None,
    )

    with (
        patch(
            "apps.purchase.services.verify_payment",
            AsyncMock(return_value=PaymentStatus.SUCCESS),
        ),
        patch.object(Purchase, "save", _fake_save),
        patch(
            "apps.purchase.services.AccountingClient",
        ) as accounting,
    ):
        updated = await verify_purchase("tenant-1", purchase)
        proposal = await create_proposal(updated)

    accounting.assert_not_called()
    assert proposal is None
    assert updated.status is PaymentStatus.SUCCESS


@pytest.mark.asyncio
async def test_handle_crypto_callback_fulfills_basket() -> None:
    from apps.purchase.crypto import handle_crypto_callback

    trial = PaymentSchema(
        uid="pay_1",
        ipg="crypto",
        status=PaymentStatus.PENDING,
    )
    purchase = _open_purchase(
        uid="purchase-1",
        status=PaymentStatus.PENDING,
        tries={"pay_1": trial},
        basket_id="basket-1",
    )

    paid = _open_purchase(
        uid="purchase-1",
        status=PaymentStatus.SUCCESS,
        tries={"pay_1": trial},
        basket_id="basket-1",
    )

    with (
        patch(
            "apps.purchase.models.Purchase.get_by_uid",
            AsyncMock(return_value=purchase),
        ),
        patch(
            "apps.purchase.services.verify_purchase",
            AsyncMock(return_value=paid),
        ),
        patch(
            "apps.purchase.services.fulfill_paid_purchase",
            AsyncMock(return_value=paid),
        ) as fulfill,
    ):
        result = await handle_crypto_callback(
            "purchase-1",
            {"id": "pay_1", "status": "paid"},
        )

    fulfill.assert_awaited_once()
    assert result.status is PaymentStatus.SUCCESS


@pytest.mark.asyncio
async def test_handle_crypto_callback_rejects_unknown_payment() -> None:
    from apps.purchase.crypto import handle_crypto_callback

    purchase = _open_purchase(tries={})
    with (
        patch(
            "apps.purchase.models.Purchase.get_by_uid",
            AsyncMock(return_value=purchase),
        ),
        pytest.raises(BaseHTTPException) as exc,
    ):
        await handle_crypto_callback(
            "purchase-1",
            {"id": "pay_other", "status": "paid"},
        )
    assert exc.value.error_code == "unknown_crypto_payment"
