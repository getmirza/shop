from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema
from apps.basket.services import create_saas_enrollment
from apps.product.schemas import ItemType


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
