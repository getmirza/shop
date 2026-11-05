"""
Step A-1 guards for baskets and purchases.

Each test pins one hole found in the finance review (docs/finance/shop.md):
- a basket item quantity must be a whole number from 1 to 10;
- a user cannot write items, prices or status into a basket directly;
- checkout prices and delivers what the catalog says, not what the basket holds;
- quantity 2 delivers twice the coins;
- only the owner (or a caller with a shop scope) can see or change a basket
  or see a purchase, whatever the base library's own filters do.
"""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import Request
from fastapi_mongo_base.utils import usso_routes
from pydantic import ValidationError
from usso import UserData

from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import (
    BasketItemChangeSchema,
    BasketItemCreateSchema,
    BasketItemSchema,
    BasketUpdateSchema,
)
from apps.basket.services import create_saas_enrollment
from apps.product.models import Product
from apps.product.schemas import ItemType
from apps.purchase import routes as purchase_routes
from apps.purchase.models import Purchase


def act_as(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_id: str,
    tenant_id: str,
    scopes: list[str] | None = None,
) -> None:
    """Make every shop route see this signed-in user."""
    user = UserData(sub=user_id, tenant_id=tenant_id, scopes=scopes)

    async def fake_get_user(
        self: object, request: Request, **kwargs: object
    ) -> UserData:
        await asyncio.sleep(0)
        return user

    monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", fake_get_user)


async def coin_product(tenant_id: str, *, coins: str = "100") -> Product:
    # A fixed-price test pack, so no live dollar rate is needed.
    return await Product(
        tenant_id=tenant_id,
        user_id="admin",
        name="100 coins",
        unit_price=Decimal(50000),
        currency="IRR",
        item_type=ItemType.saas_package,
        bundles=[{"asset": "coin", "quota": coins}],
        meta_data={"test_pack": True},
    ).save()


async def basket_with(product: Product, *, owner: str) -> Basket:
    item = BasketItemSchema.model_validate(product.model_dump())
    return await Basket(
        tenant_id=product.tenant_id,
        user_id=owner,
        items={item.uid: item},
    ).save()


# -- quantity -----------------------------------------------------------------


@pytest.mark.parametrize("quantity", ["0.005", "1.5", "0", "-1", "11"])
def test_new_item_quantity_must_be_whole_from_1_to_10(quantity: str) -> None:
    with pytest.raises(ValidationError):
        BasketItemCreateSchema(uid="p", quantity=quantity)


def test_new_item_quantity_accepts_whole_numbers() -> None:
    assert BasketItemCreateSchema(uid="p", quantity="2").quantity == 2
    assert BasketItemCreateSchema(uid="p", quantity="1.0").quantity == 1


@pytest.mark.parametrize(
    "change",
    [{"new_quantity": "0.005"}, {"new_quantity": "11"}, {"quantity_change": "0.5"}],
)
def test_quantity_change_must_be_whole(change: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        BasketItemChangeSchema(**change)


@pytest.mark.asyncio
async def test_quantity_cannot_grow_past_10() -> None:
    product = await coin_product(f"tenant-{uuid4()}")
    basket = await basket_with(product, owner="u1")
    item_uid = next(iter(basket.items))

    with pytest.raises(ValueError, match="quantity"):
        await basket.update_basket_item(
            item_uid, BasketItemChangeSchema(quantity_change="10")
        )


@pytest.mark.asyncio
async def test_new_quantity_zero_removes_the_item() -> None:
    product = await coin_product(f"tenant-{uuid4()}")
    basket = await basket_with(product, owner="u1")
    item_uid = next(iter(basket.items))

    await basket.update_basket_item(item_uid, BasketItemChangeSchema(new_quantity=0))

    assert basket.items == {}


@pytest.mark.asyncio
async def test_added_item_keeps_the_requested_quantity() -> None:
    product = await coin_product(f"tenant-{uuid4()}")

    item = await BasketItemCreateSchema(uid=product.uid, quantity="3").get_basket_item()

    assert item.quantity == 3


# -- what a user may write into a basket --------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"status": "paid"},
        {"items": []},
        {"invoice_id": "inv-1"},
        {"checkout_at": "2026-01-01T00:00:00"},
    ],
)
def test_basket_update_rejects_server_owned_fields(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        BasketUpdateSchema(**body)


@pytest.mark.asyncio
async def test_patch_basket_cannot_replace_items_or_status(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    product = await coin_product(tenant_id)
    basket = await basket_with(product, owner="u1")
    act_as(monkeypatch, user_id="u1", tenant_id=tenant_id)
    forged = basket.detail.items[0].model_dump(mode="json") | {
        "unit_price": "10",
        "bundles": [{"asset": "coin", "quota": "1000000"}],
    }

    response = await client.patch(
        f"/baskets/{basket.uid}", json={"items": [forged], "status": "paid"}
    )

    assert response.status_code == 422
    stored = await Basket.get_by_uid(basket.uid)
    assert stored.status == "active"
    assert next(iter(stored.items.values())).unit_price == Decimal(50000)


# -- checkout trusts the catalog ----------------------------------------------


@pytest.mark.asyncio
async def test_checkout_restores_catalog_price_and_coins() -> None:
    product = await coin_product(f"tenant-{uuid4()}")
    basket = await basket_with(product, owner="u1")
    item = next(iter(basket.items.values()))
    item.unit_price = Decimal(10)
    item.bundles = [{"asset": "coin", "quota": "1000000"}]
    item.quantity = Decimal(2)

    await basket_services.refresh_items_from_catalog(basket)

    item = next(iter(basket.items.values()))
    assert item.unit_price == Decimal(50000)
    assert [(b["asset"], Decimal(str(b["quota"]))) for b in item.bundles] == [
        ("coin", Decimal(100))
    ]
    assert item.quantity == 2
    assert basket.amount == Decimal(100000)


@pytest.mark.asyncio
async def test_checkout_rejects_a_fractional_quantity_already_stored() -> None:
    product = await coin_product(f"tenant-{uuid4()}")
    basket = await basket_with(product, owner="u1")
    next(iter(basket.items.values())).quantity = Decimal("0.005")

    with pytest.raises(Exception, match="quantity"):
        await basket_services.refresh_items_from_catalog(basket)


@pytest.mark.asyncio
async def test_checkout_rejects_an_item_missing_from_the_catalog() -> None:
    product = await coin_product(f"tenant-{uuid4()}")
    basket = await basket_with(product, owner="u1")
    product.is_deleted = True
    await product.save()

    with pytest.raises(Exception, match="product"):
        await basket_services.refresh_items_from_catalog(basket)


@pytest.mark.asyncio
async def test_invoice_settlement_keeps_its_own_price() -> None:
    item = BasketItemSchema(
        uid="inv-1",
        name="debt",
        unit_price=Decimal(7000),
        currency="IRR",
        bundles=[{"asset": "coin", "quota": "7"}],
        meta_data={"invoice_id": "inv-1"},
    )
    basket = Basket(
        tenant_id="t", user_id="u1", invoice_id="inv-1", items={item.uid: item}
    )

    await basket_services.refresh_items_from_catalog(basket)

    assert basket.amount == Decimal(7000)


# -- delivery follows quantity ------------------------------------------------


@pytest.mark.asyncio
async def test_quantity_two_delivers_twice_the_coins() -> None:
    item = BasketItemSchema(
        uid="prod-1",
        name="100 coins",
        unit_price=Decimal(50000),
        quantity=Decimal(2),
        item_type=ItemType.saas_package,
        bundles=[{"asset": "coin", "quota": "100"}],
    )
    basket = Basket(user_id="u1", tenant_id="t", purchase_id="pur-1")
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "uid": "enr-1",
            "user_id": "u1",
            "tenant_id": "t",
            "bundles": [{"asset": "coin", "quota": "200"}],
        },
    )
    sent: list[dict[str, object]] = []

    async def post(*, url: str, json: dict[str, object]) -> SimpleNamespace:
        await asyncio.sleep(0)
        sent.append(json)
        return response

    await create_saas_enrollment(SimpleNamespace(post=post), basket, item)

    assert [Decimal(b["quota"]) for b in sent[0]["bundles"]] == [Decimal(200)]
    assert Decimal(sent[0]["price"]) == Decimal(100000)
    assert sent[0]["idempotency_key"] == "shop:pur-1:prod-1"


# -- ownership ----------------------------------------------------------------


@pytest.fixture
async def strangers_basket(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Basket, str]:
    tenant_id = f"tenant-{uuid4()}"
    product = await coin_product(tenant_id)
    basket = await basket_with(product, owner="owner-1")
    act_as(monkeypatch, user_id="stranger-1", tenant_id=tenant_id)
    return basket, next(iter(basket.items))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/baskets/{uid}", None),
        ("PATCH", "/baskets/{uid}", {"meta_data": {"x": 1}}),
        ("DELETE", "/baskets/{uid}", None),
        ("POST", "/baskets/{uid}/items", {"uid": "{product}", "quantity": "1"}),
        ("PATCH", "/baskets/{uid}/items/{item}", {"new_quantity": "2"}),
        ("DELETE", "/baskets/{uid}/items/{item}", None),
        ("POST", "/baskets/{uid}/checkout", None),
    ],
)
async def test_stranger_cannot_touch_someone_elses_basket(
    client: httpx.AsyncClient,
    strangers_basket: tuple[Basket, str],
    method: str,
    path: str,
    body: dict[str, object] | None,
) -> None:
    basket, item_uid = strangers_basket
    url = path.format(uid=basket.uid, item=item_uid)
    if body and body.get("uid") == "{product}":
        body = {**body, "uid": item_uid}

    response = await client.request(method, url, json=body)

    assert response.status_code == 404, response.text
    stored = await Basket.get_by_uid(basket.uid)
    assert stored.status == "active"
    assert not stored.is_deleted
    assert next(iter(stored.items.values())).quantity == 1
    assert not stored.meta_data


@pytest.mark.asyncio
async def test_owner_can_change_their_own_basket(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    product = await coin_product(tenant_id)
    basket = await basket_with(product, owner="owner-1")
    item_uid = next(iter(basket.items))
    act_as(monkeypatch, user_id="owner-1", tenant_id=tenant_id)

    response = await client.patch(
        f"/baskets/{basket.uid}/items/{item_uid}", json={"new_quantity": "2"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["quantity"] == "2"


@pytest.mark.asyncio
async def test_owner_can_patch_meta_and_delete_an_open_basket(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    product = await coin_product(tenant_id)
    basket = await basket_with(product, owner="owner-1")
    act_as(monkeypatch, user_id="owner-1", tenant_id=tenant_id)

    patched = await client.patch(
        f"/baskets/{basket.uid}", json={"meta_data": {"source": "test"}}
    )
    read = await client.get(f"/baskets/{basket.uid}")
    deleted = await client.delete(f"/baskets/{basket.uid}")

    assert patched.status_code == 200, patched.text
    assert patched.json()["meta_data"] == {"source": "test"}
    assert read.status_code == 200, read.text
    assert deleted.status_code == 200, deleted.text
    assert await Basket.get_by_uid(basket.uid) is None  # soft-deleted


@pytest.mark.asyncio
async def test_owner_cannot_delete_a_checked_out_basket(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    product = await coin_product(tenant_id)
    basket = await basket_with(product, owner="owner-1")
    basket.status = "locked"
    await basket.save()
    act_as(monkeypatch, user_id="owner-1", tenant_id=tenant_id)

    response = await client.delete(f"/baskets/{basket.uid}")

    assert response.status_code == 400, response.text
    assert not (await Basket.get_by_uid(basket.uid)).is_deleted


@pytest.mark.asyncio
async def test_add_item_without_basket_uses_the_callers_own_basket(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    product = await coin_product(tenant_id)
    others = await basket_with(product, owner="owner-1")
    act_as(monkeypatch, user_id="buyer-2", tenant_id=tenant_id)

    response = await client.post(
        "/baskets/items", json={"uid": product.uid, "quantity": "1"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["user_id"] == "buyer-2"
    assert response.json()["uid"] != others.uid


async def purchase_of(owner: str, tenant_id: str) -> Purchase:
    return await Purchase(
        tenant_id=tenant_id,
        user_id=owner,
        wallet_id="w1",
        amount=Decimal(50000),
        description="test",
        callback_url="https://getmirza.ir/x",
    ).save()


@pytest.mark.asyncio
async def test_stranger_cannot_read_someone_elses_purchase(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    purchase = await purchase_of("owner-1", tenant_id)
    act_as(monkeypatch, user_id="stranger-1", tenant_id=tenant_id)

    response = await client.get(f"/purchases/{purchase.uid}")

    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_owner_reads_their_own_purchase(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    purchase = await purchase_of("owner-1", tenant_id)
    act_as(monkeypatch, user_id="owner-1", tenant_id=tenant_id)

    monkeypatch.setattr(purchase_routes, "AccountingClient", _NoAccounting)
    monkeypatch.setattr(purchase_routes, "get_wallets", _no_wallets)

    response = await client.get(f"/purchases/{purchase.uid}")

    assert response.status_code == 200, response.text
    assert response.json()["uid"] == purchase.uid


@pytest.mark.asyncio
async def test_shop_admin_scope_can_read_any_purchase(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    purchase = await purchase_of("owner-1", tenant_id)
    act_as(
        monkeypatch,
        user_id="support-1",
        tenant_id=tenant_id,
        scopes=[f"read:{purchase_routes.PurchaseRouter().resource_path}"],
    )
    monkeypatch.setattr(purchase_routes, "get_wallets", _no_wallets)
    monkeypatch.setattr(purchase_routes, "AccountingClient", _NoAccounting)

    response = await client.get(f"/purchases/{purchase.uid}")

    assert response.status_code == 200, response.text


class _NoAccounting:
    def __init__(self, tenant_id: str) -> None:
        del tenant_id

    async def __aenter__(self) -> "_NoAccounting":
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *args: object) -> None:
        await asyncio.sleep(0)

    async def get_token(self, scopes: object) -> None:
        await asyncio.sleep(0)


async def _no_wallets(client: object, **kwargs: object) -> list[object]:
    await asyncio.sleep(0)
    return []
