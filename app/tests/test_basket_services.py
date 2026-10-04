from decimal import Decimal
from typing import ClassVar, Self
from unittest.mock import AsyncMock, MagicMock

import pytest

from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema
from apps.basket.services import create_saas_enrollment
from apps.product.schemas import ItemType
from utils.fx import CoinRate


def _saas_item() -> BasketItemSchema:
    return BasketItemSchema(
        uid="prod-1",
        name="Pro Plan",
        unit_price=Decimal("10"),
        item_type=ItemType.saas_package,
        bundles=[{"asset": "credits", "quota": "100"}],
        plan_duration=30,
    )


def _mock_client(response_json: dict) -> MagicMock:
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = response_json
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    return client


@pytest.mark.asyncio
async def test_create_saas_enrollment_forwards_basket_workspace_id() -> None:
    """A basket billed to a workspace passes that workspace_id to saas."""
    basket = Basket(user_id="user-1", tenant_id="tenant-1", workspace_id="ws-1")
    item = _saas_item()
    client = _mock_client({
        "uid": "enr-1",
        "user_id": "user-1",
        "tenant_id": "tenant-1",
        "workspace_id": "ws-1",
        "bundles": [{"asset": "credits", "quota": "100"}],
    })

    enrollment = await create_saas_enrollment(client, basket, item)

    assert enrollment is not None
    assert enrollment.workspace_id == "ws-1"
    sent_json = client.post.call_args.kwargs["json"]
    assert sent_json["workspace_id"] == "ws-1"


@pytest.mark.asyncio
async def test_create_saas_enrollment_omits_workspace_id_for_personal_basket() -> None:
    """A basket with no workspace bills the user's personal balance, as today."""
    basket = Basket(user_id="user-1", tenant_id="tenant-1")
    item = _saas_item()
    client = _mock_client({
        "uid": "enr-2",
        "user_id": "user-1",
        "tenant_id": "tenant-1",
        "bundles": [{"asset": "credits", "quota": "100"}],
    })

    enrollment = await create_saas_enrollment(client, basket, item)

    assert enrollment is not None
    assert enrollment.workspace_id is None
    sent_json = client.post.call_args.kwargs["json"]
    assert sent_json.get("workspace_id") is None


class _InvoiceResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return {
            "uid": "invoice-1",
            "tenant_id": "tenant-1",
            "user_id": "user-1",
            "workspace_id": "workspace-1",
            "period_jalali": "1405/01",
            "asset": "coin",
            "coin_amount": "2.5",
            "irr_amount": "3750",
            "status": "pending",
        }


class _InvoiceClient:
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

    async def get(self, *, url: str) -> _InvoiceResponse:
        assert url.endswith("/api/saas/v1/invoices/invoice-1")
        return _InvoiceResponse()


@pytest.mark.asyncio
async def test_create_invoice_settlement_checkout_builds_linked_basket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given: a pending workspace invoice owned by the authenticated scope.
    _InvoiceClient.token_requests.clear()
    monkeypatch.setattr(basket_services, "AccountingClient", _InvoiceClient)
    monkeypatch.setattr(
        basket_services,
        "coin_rate",
        AsyncMock(return_value=CoinRate(Decimal("2700000"), Decimal("0.01"))),
    )
    checkout = AsyncMock(return_value="https://pay.example/checkout")
    monkeypatch.setattr(basket_services, "create_checkout_basket_url", checkout)

    # When: an invoice settlement checkout is created.
    url = await basket_services.create_invoice_settlement_checkout(
        invoice_id="invoice-1",
        tenant_id="tenant-1",
        user_id="user-1",
        workspace_id="workspace-1",
        callback_url="https://client.example/done",
    )

    # Then: the basket carries invoice metadata into the SaaS enrollment flow.
    basket = await Basket.find_one({"invoice_id": "invoice-1"})
    assert url == "https://pay.example/checkout"
    assert _InvoiceClient.token_requests == ["read:finance/saas/invoice"]
    assert basket is not None
    assert basket.workspace_id == "workspace-1"
    assert basket.currency == "IRR"
    # 2.5 coins x $0.01 x 2,700,000 IRR, not the invoice's stamped irr_amount.
    assert basket.items["invoice-1"].unit_price == Decimal("67500")
    assert basket.items["invoice-1"].meta_data["usd_irr_rate"] == "2700000"
    bundles = basket.items["invoice-1"].bundles
    assert len(bundles) == 1
    assert bundles[0]["asset"] == "coin"
    assert Decimal(str(bundles[0]["quota"])) == Decimal("2.5")
    checkout.assert_awaited_once_with(basket, "https://client.example/done")
    await basket.delete()
