"""
Keyboard packages bought on the site (the site build of the keyboard app).

- **Packages.** The same three monthly packages Bazaar sells
  (``bazaar.catalog.PLANS``): same SKUs, hours and prices. Each is a shop
  Product kept apart from the coin packages: its ``meta_data`` names the
  ``keyboard_sku`` and has no ``catalog`` flag, so the coin list on the site
  (``/products/public``) never shows it. The Product is made from the plan the
  first time it is bought, and its price follows the plan.
- **Purchase.** The ordinary basket and payment gateway. Delivery is the usual
  saas enrollment: the package's ``dictation_seconds`` for 30 days, personal
  (no workspace), once per purchase.
- **Return.** The gateway sends the buyer to ``RETURN_PATH``, a page that says
  how the payment went and opens the keyboard app again; the app then reads
  the hours left itself.
"""

import logging
from decimal import Decimal

from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema, BasketStatusEnum
from apps.basket.services import create_checkout_basket_url
from apps.bazaar.catalog import ASSET, PLANS, Plan
from apps.keyboard.coins import COIN_PACKS, CoinPack
from apps.product.models import Product
from apps.product.schemas import ItemType
from server.config import Settings

logger = logging.getLogger("shop.keyboard")

PLAN_DAYS = 30
RETURN_PATH = "/keyboard/paid"
_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def return_url() -> str:
    # The same root as the rest of the purchase's links (basket validate).
    return f"{Settings.core_url.rstrip('/')}{Settings.base_path}{RETURN_PATH}"


def plan_of(sku: str) -> Plan:
    plan = PLANS.get(sku)
    if plan is None:
        raise BaseHTTPException(
            status_code=400,
            error_code="unknown_product",
            detail=f"Unknown keyboard package {sku!r}",
            message={"en": "Unknown package", "fa": "این بسته شناخته نشد"},
        )
    return plan


def product_fields(plan: Plan) -> dict[str, object]:
    hours = str(plan.seconds // 3600).translate(_FA_DIGITS)
    return {
        "name": f"اشتراک دیکتهٔ آنلاین کیبرد، {hours} ساعت در ماه",
        "unit_price": plan.price_irr,
        "currency": "IRR",
        "item_type": ItemType.saas_package,
        "plan_duration": PLAN_DAYS,
        "bundles": [{"asset": ASSET, "quota": plan.seconds, "unit": "second"}],
        "meta_data": {"keyboard_sku": plan.sku},
    }


async def product_for(tenant_id: str, plan: Plan) -> Product:
    """The tenant's Product for ``plan``: made on first use, kept equal to it."""
    fields = product_fields(plan)
    products = await Product.find({
        "tenant_id": tenant_id,
        "meta_data.keyboard_sku": plan.sku,
        "is_deleted": False,
    }).to_list()
    if not products:
        return await Product(tenant_id=tenant_id, user_id="shop", **fields).save()
    # Two first purchases at once may each make one: keep every copy equal to
    # the plan, so none is left at an old price.
    for product in products:
        stale = (
            product.unit_price != plan.price_irr
            or product.plan_duration != PLAN_DAYS
            or [(b.asset, b.quota) for b in product.bundles or []]
            != [(ASSET, Decimal(plan.seconds))]
        )
        if stale:
            for name, value in fields.items():
                setattr(product, name, value)
            await product.save()
    return products[0]


async def coin_product_for(tenant_id: str, pack: CoinPack) -> Product:
    """The catalog coin package of ``pack`` (the site's own product and price)."""
    products = await Product.find({
        "tenant_id": tenant_id,
        "status": "active",
        "is_deleted": False,
        "meta_data.catalog": True,
        "item_type": ItemType.saas_package.value,
    }).to_list()
    for product in products:
        bundles = product.bundles or []
        if [(b.asset, Decimal(str(b.quota))) for b in bundles] == [
            ("coin", Decimal(pack.coins))
        ]:
            return product
    raise BaseHTTPException(
        404,
        "package_not_on_sale",
        f"No catalog coin package of {pack.coins} coins",
        message={"en": "This package is not on sale", "fa": "این بسته فروخته نمی‌شود"},
    )


async def start_purchase(
    *, tenant_id: str, user_id: str, sku: str
) -> tuple[str, str | None]:
    """A basket of one keyboard package and its gateway link: (url, purchase id)."""
    if sku in COIN_PACKS:
        product = await coin_product_for(tenant_id, COIN_PACKS[sku])
    else:
        product = await product_for(tenant_id, plan_of(sku))
    item = BasketItemSchema.model_validate(product.model_dump())
    basket = await Basket(
        tenant_id=tenant_id,
        user_id=user_id,
        callback_url=return_url(),
        status=BasketStatusEnum.active,
    ).save()
    await basket.add_basket_item(item, exclusive=True)
    url = await create_checkout_basket_url(basket, return_url())
    logger.info(
        "keyboard site purchase started user=%s sku=%s basket=%s purchase=%s",
        user_id,
        sku,
        basket.uid,
        basket.purchase_id,
    )
    return url, basket.purchase_id
