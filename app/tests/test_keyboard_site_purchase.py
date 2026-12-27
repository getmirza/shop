"""
Keyboard packages bought on the site (apps/keyboard).

The payment gateway and saas are faked at their edge: the gateway returns a
pending purchase, saas creates one enrollment per idempotency key.
"""

import asyncio
from decimal import Decimal
from typing import ClassVar, Self
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Request
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.keyboard import services
from apps.product.models import Product
from apps.product.schemas import ItemType
from apps.purchase.models import Purchase


def as_user(monkeypatch: pytest.MonkeyPatch, tenant_id: str, user_id: str) -> None:
    user = UserData(sub=user_id, tenant_id=tenant_id)

    async def fake_get_user(
        self: object, request: Request, **kwargs: object
    ) -> UserData:
        await asyncio.sleep(0)
        return user

    monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", fake_get_user)


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> list[Basket]:
    """The payment gateway: a pending purchase for every basket checked out."""
    checked_out: list[Basket] = []

    async def create_basket_payment(
        basket: Basket, callback_url: str | None = None
    ) -> Purchase:
        checked_out.append(basket)
        return await Purchase(
            tenant_id=basket.tenant_id,
            user_id=basket.user_id,
            basket_id=basket.uid,
            amount=basket.amount,
            currency=basket.currency,
            callback_url=callback_url,
            wallet_id="wallet-1",
            description=basket.description,
        ).save()

    monkeypatch.setattr(basket_services, "create_basket_payment", create_basket_payment)
    monkeypatch.setattr(
        basket_services,
        "checkout_url_for_purchase",
        lambda p: f"https://pay.test/{p.uid}",
    )
    return checked_out


class FakeSaas:
    posts: ClassVar[list[dict[str, object]]] = []

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get_token(self, scope: object) -> None:
        return None

    async def post(self, *, url: str, json: dict[str, object]) -> httpx.Response:
        FakeSaas.posts.append(json)
        body = {**json, "uid": f"enr-{uuid4()}", "tenant_id": self.tenant_id}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))


@pytest.mark.asyncio
async def test_buying_a_package_gives_its_gateway_link(
    gateway: list[Basket], client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    as_user(monkeypatch, tenant_id, "buyer")

    response = await client.post(
        "/keyboard/purchases", json={"sku": "dictation_5h_monthly"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["redirect_url"] == f"https://pay.test/{body['purchase_id']}"
    [basket] = gateway
    assert basket.user_id == "buyer"
    assert basket.workspace_id is None  # a personal package
    assert basket.callback_url == services.return_url()
    assert basket.amount == Decimal(1_990_000)
    [item] = basket.items.values()
    assert item.plan_duration == 30
    assert [(b["asset"], Decimal(str(b["quota"]))) for b in item.bundles] == [
        ("dictation_seconds", Decimal(18000))
    ]


@pytest.mark.asyncio
async def test_an_unknown_package_is_refused(
    gateway: list[Basket], client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(monkeypatch, f"tenant-{uuid4()}", "buyer")

    response = await client.post(
        "/keyboard/purchases", json={"sku": "dictation_99h_monthly"}
    )

    assert response.status_code == 400
    assert gateway == []


@pytest.fixture
def live_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.basket import pricing
    from utils.fx import CoinRate

    rate = CoinRate(usd_irr=Decimal("2700000"), coin_usd=Decimal("0.01"))
    monkeypatch.setattr(pricing, "coin_rate", AsyncMock(return_value=rate))


@pytest.mark.asyncio
async def test_a_coin_pack_is_bought_at_the_catalog_price(
    gateway: list[Basket],
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    live_rate: None,
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    as_user(monkeypatch, tenant_id, "buyer")
    pack = await Product(
        tenant_id=tenant_id,
        user_id="shop",
        name="1200 coins",
        unit_price=Decimal(1),
        currency="IRR",
        item_type=ItemType.saas_package,
        bundles=[{"asset": "coin", "quota": 1200}],
        meta_data={"catalog": True, "bonus_coins": 200},
    ).save()

    response = await client.post("/keyboard/purchases", json={"sku": "coins_1200"})

    assert response.status_code == 200, response.text
    [basket] = gateway
    [item] = basket.items.values()
    assert item.uid == pack.uid
    # The paid 1000 coins at the live rate, the site's own price (bonus is free).
    assert basket.amount == Decimal(27_000_000)


@pytest.mark.asyncio
async def test_a_coin_pack_not_on_sale_is_404(
    gateway: list[Basket], client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_user(monkeypatch, f"tenant-{uuid4()}", "buyer")

    response = await client.post("/keyboard/purchases", json={"sku": "coins_300"})

    assert response.status_code == 404
    assert gateway == []


@pytest.mark.asyncio
async def test_keyboard_packages_stay_out_of_the_coin_list(
    gateway: list[Basket], client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    as_user(monkeypatch, tenant_id, "buyer")
    for _ in range(2):
        response = await client.post(
            "/keyboard/purchases", json={"sku": "dictation_1h_monthly"}
        )
        assert response.status_code == 200, response.text

    products = await Product.find({"tenant_id": tenant_id}).to_list()
    assert [p.meta_data for p in products] == [{"keyboard_sku": "dictation_1h_monthly"}]
    listed = await client.get("/products/public", params={"tenant_id": tenant_id})
    assert listed.json()["items"] == []


@pytest.mark.asyncio
async def test_a_changed_plan_price_reaches_the_product(gateway: list[Basket]) -> None:
    tenant_id = f"tenant-{uuid4()}"
    plan = services.plan_of("dictation_10h_monthly")
    product = await services.product_for(tenant_id, plan)
    product.unit_price = Decimal(1)
    await product.save()

    again = await services.product_for(tenant_id, plan)

    assert again.uid == product.uid
    assert again.unit_price == Decimal(3_490_000)


@pytest.mark.asyncio
async def test_a_paid_package_adds_its_hours_for_30_days(
    gateway: list[Basket], client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    as_user(monkeypatch, tenant_id, "buyer")
    response = await client.post(
        "/keyboard/purchases", json={"sku": "dictation_1h_monthly"}
    )
    [basket] = gateway
    basket = await Basket.get_by_uid(basket.uid)
    monkeypatch.setattr(basket_services, "AccountingClient", FakeSaas)
    FakeSaas.posts = []

    await basket_services.purchase_basket_saas(basket, tenant_id)

    [enrollment] = FakeSaas.posts
    assert enrollment["user_id"] == "buyer"
    assert enrollment["workspace_id"] is None
    assert enrollment["duration"] == 30
    assert [(b["asset"], Decimal(str(b["quota"]))) for b in enrollment["bundles"]] == [
        ("dictation_seconds", Decimal(3600))
    ]
    assert enrollment["idempotency_key"].startswith(
        f"shop:{response.json()['purchase_id']}:"
    )


@pytest.mark.asyncio
async def test_signing_in_is_needed(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/keyboard/purchases", json={"sku": "dictation_1h_monthly"}
    )
    assert response.status_code in (401, 403)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "title"),
    [
        ("SUCCESS", "پرداخت انجام شد"),
        ("PENDING", "پرداخت هنوز قطعی نشده"),
        ("FAILED", "پرداخت انجام نشد"),
        (None, "پرداخت انجام نشد"),
        ("<script>", "پرداخت انجام نشد"),
    ],
)
async def test_the_return_page_says_how_the_payment_went(
    client: httpx.AsyncClient, status: str | None, title: str
) -> None:
    response = await client.get(
        "/keyboard/paid", params={"status": status} if status else {}
    )

    assert response.status_code == 200
    assert f"<h1>{title}</h1>" in response.text
    assert 'href="app.getmirza.keyboard:/paid"' in response.text
    assert "<script>" not in response.text


@pytest.mark.asyncio
async def test_every_copy_of_a_package_follows_the_plan() -> None:
    tenant_id = f"tenant-{uuid4()}"
    plan = services.plan_of("dictation_1h_monthly")
    fields = services.product_fields(plan) | {"unit_price": Decimal(1)}
    copies = [
        await Product(tenant_id=tenant_id, user_id="shop", **fields).save()
        for _ in range(2)
    ]

    await services.product_for(tenant_id, plan)

    for copy in copies:
        assert (await Product.get_by_uid(copy.uid)).unit_price == Decimal(990_000)


@pytest.fixture
def dollar(monkeypatch: pytest.MonkeyPatch) -> None:
    """USD = 2 700 000 rial, a coin = 1 cent: one coin costs 27 000 rial."""
    from utils.fx import CoinRate

    async def rate() -> CoinRate:
        await asyncio.sleep(0)
        return CoinRate(usd_irr=Decimal(2_700_000), coin_usd=Decimal("0.01"))

    from apps.basket import pricing

    monkeypatch.setattr(services, "coin_rate", rate)
    monkeypatch.setattr(pricing, "coin_rate", rate)


@pytest.mark.asyncio
async def test_custom_credit_is_a_year_of_minutes_at_1_2_coins_each(
    gateway: list[Basket],
    dollar: None,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_user(monkeypatch, f"tenant-{uuid4()}", "buyer")

    quote = await client.get("/keyboard/credit-quote", params={"minutes": 100})
    response = await client.post("/keyboard/credit-purchases", json={"minutes": 100})

    assert quote.json() == {"minutes": 100, "price_irr": 3_240_000}  # 120 coins
    assert response.status_code == 200, response.text
    [basket] = gateway
    assert basket.amount == Decimal(3_240_000)
    assert basket.workspace_id is None
    [item] = basket.items.values()
    assert item.plan_duration == 365
    assert [(b["asset"], Decimal(str(b["quota"]))) for b in item.bundles] == [
        ("dictation_seconds", Decimal(6000))
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [0, 29, 6001])
async def test_custom_credit_outside_the_range_is_refused(
    gateway: list[Basket],
    dollar: None,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    minutes: int,
) -> None:
    as_user(monkeypatch, f"tenant-{uuid4()}", "buyer")

    response = await client.post("/keyboard/credit-purchases", json={"minutes": minutes})

    assert response.status_code in {400, 422}
    assert gateway == []


@pytest.mark.asyncio
async def test_custom_credit_is_priced_from_the_rate_at_each_checkout(
    gateway: list[Basket],
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.basket import pricing
    from utils.fx import CoinRate

    tenant = f"tenant-{uuid4()}"
    as_user(monkeypatch, tenant, "buyer")
    usd = {"irr": Decimal(2_700_000)}

    async def rate() -> CoinRate:
        await asyncio.sleep(0)
        return CoinRate(usd_irr=usd["irr"], coin_usd=Decimal("0.01"))

    monkeypatch.setattr(services, "coin_rate", rate)
    monkeypatch.setattr(pricing, "coin_rate", rate)
    await client.post("/keyboard/credit-purchases", json={"minutes": 50})
    usd["irr"] = Decimal(3_000_000)
    await client.post("/keyboard/credit-purchases", json={"minutes": 50})

    assert [b.amount for b in gateway] == [Decimal(1_620_000), Decimal(1_800_000)]
    products = await Product.find({"tenant_id": tenant}).to_list()
    assert len(products) == 1


@pytest.mark.asyncio
async def test_a_kept_basket_of_custom_credit_is_repriced_at_checkout(
    gateway: list[Basket],
    dollar: None,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.basket import pricing

    tenant = f"tenant-{uuid4()}"
    as_user(monkeypatch, tenant, "buyer")
    await client.post("/keyboard/credit-purchases", json={"minutes": 100})
    [basket] = gateway
    [item] = basket.items.values()
    item.unit_price = Decimal(1)  # a stale price kept in an old basket

    await pricing.reprice_coin_items(basket.items.values())

    assert item.unit_price == Decimal(3_240_000)
