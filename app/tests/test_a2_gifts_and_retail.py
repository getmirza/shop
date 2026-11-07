"""
Step A-2 (shop rows of docs/finance/PLAN_2026-10.md).

Gifts:
- if SaaS fails while a gift code is redeemed, the code is given back, so the
  user can try again instead of being told "already redeemed";
- gift code, signup and referral enrollments carry a fixed idempotency key, so a
  retry after SaaS already saved the gift returns that gift instead of a second.

Retail products:
- nothing delivers a retail product yet, so it cannot be added to a basket,
  checked out, bought through the bot route, or seen in the public catalog;
- coin packages are still bought as before.
"""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import ClassVar, Self
from uuid import uuid4

import httpx
import pytest
from fastapi import Request
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.utils import usso_routes
from usso import UserData

from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import BasketItemCreateSchema, BasketItemSchema
from apps.product.models import Product
from apps.product.schemas import ItemType
from apps.rewards import services, webhooks
from apps.rewards.models import GiftCode, GiftCodeRedemption, SignupRewardGrant
from apps.rewards.schemas import USSOReferWebhookSchema, USSOUserWebhookSchema


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://core.test/api/saas/v1/enrollments")
    return httpx.HTTPStatusError(
        "saas error", request=request, response=httpx.Response(status, request=request)
    )


class _Response:
    def __init__(self, status: int = 201) -> None:
        self.status = status

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise _status_error(self.status)


class FakeSaas:
    """Records enrollment posts; ``plan`` says how each next post ends."""

    posts: ClassVar[list[dict[str, object]]] = []
    # Each entry: "ok", "fail" (nothing saved), "saved_then_timeout"
    # (SaaS saved it but the answer was lost), or an HTTP status code.
    plan: ClassVar[list[object]] = []

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get_token(self, scope: object) -> None:
        return None

    async def post(self, *, url: str, json: dict[str, object]) -> _Response:
        await asyncio.sleep(0)
        outcome = self.plan.pop(0) if self.plan else "ok"
        if outcome == "fail":
            raise httpx.ConnectError("saas down")
        if "enrollments" in url:
            self.posts.append(json)
        if outcome == "saved_then_timeout":
            raise httpx.ReadTimeout("answer lost")
        if isinstance(outcome, int):
            return _Response(outcome)
        return _Response()


def saas_gifts() -> int:
    """Gifts SaaS really holds: posts with the same key count once."""
    keys = [p.get("idempotency_key") for p in FakeSaas.posts]
    assert all(keys), "every gift enrollment must carry an idempotency key"
    return len(set(keys))


@pytest.fixture(autouse=True)
def fake_saas(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSaas.posts = []
    FakeSaas.plan = []
    monkeypatch.setattr(services, "AccountingClient", FakeSaas)
    monkeypatch.setattr(webhooks, "AccountingClient", FakeSaas)

    async def quiet(**kwargs: object) -> None:  # ruff: ignore[unused-async]
        return None

    monkeypatch.setattr(webhooks, "notify_user_gift", quiet)
    monkeypatch.setattr(webhooks, "notify_bot_referral_reward", quiet)


async def gift_code(tenant_id: str, *, max_uses: int = 1) -> GiftCode:
    return await GiftCode(
        tenant_id=tenant_id,
        code=f"gift-{uuid4()}",
        max_uses=max_uses,
        reward_coins=Decimal(30),
        reward_days=7,
        created_by="admin",
    ).save()


# -- gift code is given back when SaaS fails ----------------------------------


@pytest.mark.asyncio
async def test_saas_error_leaves_gift_code_unused_and_retry_works() -> None:
    tenant_id = f"tenant-{uuid4()}"
    code = await gift_code(tenant_id)
    FakeSaas.plan = ["fail"]

    with pytest.raises(httpx.HTTPError):
        await services.redeem_gift_code(tenant_id, code.code, "user-1")

    stored = await GiftCode.get_by_code(tenant_id, code.code)
    assert stored.redeemed_count == 0
    assert (
        await GiftCodeRedemption.find_one({
            "tenant_id": tenant_id,
            "code": code.code,
            "redeemed_by_user_id": "user-1",
        })
        is None
    )

    result = await services.redeem_gift_code(tenant_id, code.code, "user-1")
    assert result.status == "rewarded"
    assert saas_gifts() == 1


@pytest.mark.asyncio
async def test_saas_refusal_gives_the_code_back() -> None:
    tenant_id = f"tenant-{uuid4()}"
    code = await gift_code(tenant_id)
    FakeSaas.plan = [400]

    with pytest.raises(httpx.HTTPStatusError):
        await services.redeem_gift_code(tenant_id, code.code, "user-1")

    stored = await GiftCode.get_by_code(tenant_id, code.code)
    assert stored.redeemed_count == 0
    other = await services.redeem_gift_code(tenant_id, code.code, "user-2")
    assert other.status == "rewarded"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["saved_then_timeout", 500, 503])
async def test_unclear_saas_answer_holds_the_use_for_the_same_user(
    outcome: object,
) -> None:
    """SaaS may hold the gift: nobody else takes the use; the retry finishes."""
    tenant_id = f"tenant-{uuid4()}"
    code = await gift_code(tenant_id)
    FakeSaas.plan = [outcome]

    with pytest.raises(httpx.HTTPError):
        await services.redeem_gift_code(tenant_id, code.code, "user-1")
    other = await services.redeem_gift_code(tenant_id, code.code, "user-2")
    retry = await services.redeem_gift_code(tenant_id, code.code, "user-1")
    again = await services.redeem_gift_code(tenant_id, code.code, "user-1")

    assert other.status == "code_exhausted"
    assert retry.status == "rewarded"
    # A used-up code answers "exhausted" to everyone, as before this change.
    assert again.status == "code_exhausted"
    assert saas_gifts() == 1
    stored = await GiftCode.get_by_code(tenant_id, code.code)
    assert stored.redeemed_count == 1


@pytest.mark.asyncio
async def test_unclear_answer_on_a_code_with_free_uses_is_retried_once() -> None:
    tenant_id = f"tenant-{uuid4()}"
    code = await gift_code(tenant_id, max_uses=5)
    FakeSaas.plan = ["saved_then_timeout"]

    with pytest.raises(httpx.HTTPError):
        await services.redeem_gift_code(tenant_id, code.code, "user-1")
    retry = await services.redeem_gift_code(tenant_id, code.code, "user-1")

    assert retry.status == "rewarded"
    assert saas_gifts() == 1
    stored = await GiftCode.get_by_code(tenant_id, code.code)
    assert stored.redeemed_count == 1


@pytest.mark.asyncio
async def test_failed_give_back_keeps_the_saas_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    code = await gift_code(tenant_id)
    FakeSaas.plan = ["fail"]

    async def db_down(self: object) -> None:
        await asyncio.sleep(0)
        raise RuntimeError("mongo down")

    monkeypatch.setattr(GiftCodeRedemption, "delete", db_down)

    with pytest.raises(httpx.ConnectError):
        await services.redeem_gift_code(tenant_id, code.code, "user-1")


@pytest.mark.asyncio
async def test_two_users_get_two_different_gift_keys() -> None:
    tenant_id = f"tenant-{uuid4()}"
    code = await gift_code(tenant_id, max_uses=2)

    await services.redeem_gift_code(tenant_id, code.code, "user-1")
    await services.redeem_gift_code(tenant_id, code.code, "user-2")

    assert saas_gifts() == 2


@pytest.mark.asyncio
async def test_key_conflict_means_the_gift_was_already_given() -> None:
    """SaaS 409: this key already holds a gift, so it is not given back."""
    tenant_id = f"tenant-{uuid4()}"
    code = await gift_code(tenant_id)
    FakeSaas.plan = [409]

    result = await services.redeem_gift_code(tenant_id, code.code, "user-1")

    assert result.status == "already_redeemed"
    stored = await GiftCode.get_by_code(tenant_id, code.code)
    assert stored.redeemed_count == 1


# -- signup and referral keys -------------------------------------------------


@pytest.mark.asyncio
async def test_signup_retry_after_lost_answer_gives_one_gift() -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = USSOUserWebhookSchema(tenant_id=tenant_id, user_id="user-1")
    FakeSaas.plan = ["saved_then_timeout"]

    with pytest.raises(httpx.HTTPError):
        await webhooks.grant_signup_reward(tenant_id, payload)
    assert await SignupRewardGrant.find_one({"tenant_id": tenant_id}) is None
    await webhooks.grant_signup_reward(tenant_id, payload)  # USSO redelivers

    assert len(FakeSaas.posts) == 2
    assert saas_gifts() == 1


@pytest.mark.asyncio
async def test_cancelled_signup_frees_the_grant_for_redelivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = USSOUserWebhookSchema(tenant_id=tenant_id, user_id="user-1")

    class Cancelled(FakeSaas):
        async def post(self, *, url: str, json: dict[str, object]) -> _Response:
            await asyncio.sleep(0)
            raise asyncio.CancelledError

    monkeypatch.setattr(webhooks, "AccountingClient", Cancelled)
    with pytest.raises(asyncio.CancelledError):
        await webhooks.grant_signup_reward(tenant_id, payload)

    assert await SignupRewardGrant.find_one({"tenant_id": tenant_id}) is None


@pytest.mark.asyncio
async def test_referral_retry_after_lost_answers_pays_each_side_once() -> None:
    tenant_id = f"tenant-{uuid4()}"
    payload = USSOReferWebhookSchema(
        tenant_id=tenant_id,
        referral_code="ABC",
        referrer_user_id="referrer-1",
        invitee_user_id=f"invitee-{uuid4()}",
    )
    FakeSaas.plan = ["saved_then_timeout", "saved_then_timeout"]

    with pytest.raises(httpx.HTTPError):
        await webhooks.grant_referral_reward(tenant_id, payload)
    await webhooks.grant_referral_reward(tenant_id, payload)  # USSO redelivers

    assert len(FakeSaas.posts) == 4
    assert saas_gifts() == 2


# -- retail products cannot be bought -----------------------------------------


async def product(
    tenant_id: str, item_type: ItemType, *, test_pack: bool = True
) -> Product:
    coins = item_type == ItemType.saas_package
    return await Product(
        tenant_id=tenant_id,
        user_id="admin",
        name="item",
        unit_price=Decimal(50000),
        currency="IRR",
        item_type=item_type,
        bundles=[{"asset": "coin", "quota": "100"}] if coins else None,
        # A fixed-price test pack needs no live dollar rate, but the public
        # catalog leaves test packs out.
        meta_data={"catalog": True} | ({"test_pack": True} if test_pack else {}),
    ).save()


def act_as(monkeypatch: pytest.MonkeyPatch, *, user_id: str, tenant_id: str) -> None:
    user = UserData(sub=user_id, tenant_id=tenant_id)

    async def fake_get_user(
        self: object, request: Request, **kwargs: object
    ) -> UserData:
        await asyncio.sleep(0)
        return user

    monkeypatch.setattr(usso_routes.AbstractUSSORouterBase, "get_user", fake_get_user)


@pytest.fixture
def fake_payment(monkeypatch: pytest.MonkeyPatch) -> list[Basket]:
    """Checkout up to the gateway, without calling Accounting."""
    paid: list[Basket] = []

    async def create_basket_payment(  # ruff: ignore[unused-async]
        basket: Basket, callback_url: str | None = None
    ) -> SimpleNamespace:
        paid.append(basket)
        return SimpleNamespace(uid=f"purchase-{uuid4()}")

    monkeypatch.setattr(basket_services, "create_basket_payment", create_basket_payment)
    monkeypatch.setattr(
        basket_services,
        "checkout_url_for_purchase",
        lambda purchase: f"https://pay.test/{purchase.uid}",
    )
    return paid


@pytest.mark.asyncio
async def test_retail_product_cannot_be_added_to_a_basket() -> None:
    retail = await product(f"tenant-{uuid4()}", ItemType.retail_product)

    with pytest.raises(ValueError, match="not for sale"):
        await BasketItemCreateSchema(uid=retail.uid).get_basket_item()


@pytest.mark.asyncio
async def test_basket_holding_a_retail_item_cannot_check_out() -> None:
    retail = await product(f"tenant-{uuid4()}", ItemType.retail_product)
    item = BasketItemSchema.model_validate(retail.model_dump())
    basket = await Basket(
        tenant_id=retail.tenant_id, user_id="u1", items={item.uid: item}
    ).save()

    with pytest.raises(BaseHTTPException) as caught:
        await basket_services.refresh_items_from_catalog(basket)

    assert caught.value.status_code == 400


@pytest.mark.asyncio
async def test_bot_buy_route_refuses_retail(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    fake_payment: list[Basket],
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    retail = await product(tenant_id, ItemType.retail_product)
    act_as(monkeypatch, user_id="u1", tenant_id=tenant_id)

    response = await client.post("/baskets/items/purchase", json={"uid": retail.uid})

    assert response.status_code == 400
    assert fake_payment == []


@pytest.mark.asyncio
async def test_bot_buy_route_still_sells_coin_packages(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    fake_payment: list[Basket],
) -> None:
    tenant_id = f"tenant-{uuid4()}"
    coins = await product(tenant_id, ItemType.saas_package)
    act_as(monkeypatch, user_id="u1", tenant_id=tenant_id)

    response = await client.post("/baskets/items/purchase", json={"uid": coins.uid})

    assert response.status_code == 200, response.text
    assert response.json()["redirect_url"].startswith("https://pay.test/")
    assert len(fake_payment) == 1


@pytest.mark.asyncio
async def test_public_catalog_hides_retail(client: httpx.AsyncClient) -> None:
    tenant_id = f"tenant-{uuid4()}"
    coins = await product(tenant_id, ItemType.saas_package, test_pack=False)
    await product(tenant_id, ItemType.retail_product, test_pack=False)

    listed = await client.get("/products/public", params={"tenant_id": tenant_id})
    asked = await client.get(
        "/products/public",
        params={"tenant_id": tenant_id, "item_type": "retail_product"},
    )

    assert [p["uid"] for p in listed.json()["items"]] == [coins.uid]
    assert asked.json()["items"] == []
