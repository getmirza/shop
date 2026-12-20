import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal

from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.basket.notify import notify_bot_charged, notify_owner_payment
from apps.basket.pricing import reprice_coin_items
from apps.product.models import Product
from apps.product.schemas import is_for_sale
from apps.purchase.crypto import checkout_url_for_purchase, merge_available_ipgs
from apps.purchase.models import Purchase, PurchaseStatus
from apps.tenant.models import Tenant
from server.config import Settings
from utils.accounting import AccountingClient
from utils.currency import Currency
from utils.fx import coin_rate
from utils.saas import (
    AcquisitionType,
    EnrollmentCreateSchema,
    EnrollmentSchema,
    InvoiceSchema,
    InvoiceStatus,
)
from utils.wallets import get_or_create_user_wallet

from .models import Basket
from .schemas import (
    BasketItemSchema,
    BasketStatusEnum,
    DiscountSchema,
    ItemType,
    VoucherSchema,
    whole_quantity,
)

# from ufaas.apps.saas.schemas import EnrollmentCreateSchema, EnrollmentSchema


async def reserve_basket(basket: Basket, *, save: bool = True) -> Basket:
    reserve_tasks = [item.reserve_product() for item in basket.items.values()]
    asyncio.gather(*reserve_tasks)
    basket.status = BasketStatusEnum.reserved
    if save:
        return await basket.save()
    return basket


async def _claim_basket(basket: Basket) -> bool:
    """
    Mark the basket paid in the database, once.

    The update only matches a basket that is not paid yet, so a reloaded return
    link or two simultaneous requests cannot both get the claim.
    """
    if basket.id is None:
        return basket.status != BasketStatusEnum.paid
    claimed_at = datetime.now(UTC)
    claimed = await Basket.get_pymongo_collection().find_one_and_update(
        {"_id": basket.id, "status": {"$ne": BasketStatusEnum.paid.value}},
        {
            "$set": {
                "status": BasketStatusEnum.paid.value,
                "paid_claimed_at": claimed_at,
            }
        },
    )
    if claimed is not None:
        # Keep the in-memory copy in step: a later save() replaces the document.
        basket.paid_claimed_at = claimed_at
    return claimed is not None


async def _release_basket_claim(basket: Basket, previous: BasketStatusEnum) -> None:
    """Undo the claim after a failed purchase so the payment can be retried."""
    basket.status = previous
    basket.paid_claimed_at = None
    if basket.id is not None:
        await Basket.get_pymongo_collection().update_one(
            {"_id": basket.id, "status": BasketStatusEnum.paid.value},
            {"$set": {"status": previous.value, "paid_claimed_at": None}},
        )


async def fulfil_basket(basket: Basket, *, save: bool = True) -> bool:
    """
    Deliver a paid basket once. Returns True when this call delivered it.

    False means another call already claimed the basket (delivered it, or is
    delivering it right now).
    """
    previous = basket.status
    if not await _claim_basket(basket):
        logging.info("Basket %s is already paid; nothing to fulfil", basket.uid)
        basket.status = BasketStatusEnum.paid
        return False

    basket.status = BasketStatusEnum.paid
    try:
        buy_tasks = [item.buy_product() for item in basket.items.values()]
        asyncio.gather(*buy_tasks)
        await purchase_basket_saas(basket, basket.tenant_id)
    except Exception:
        await _release_basket_claim(basket, previous)
        raise
    if save:
        await basket.save()
    await notify_bot_charged(basket)
    await notify_owner_payment(basket)
    return True


async def buy_basket(basket: Basket, *, save: bool = True) -> Basket:
    await fulfil_basket(basket, save=save)
    return basket


async def cancel_basket(basket: Basket, *, save: bool = True) -> Basket:
    release_tasks = [item.release_product() for item in basket.items.values()]
    await asyncio.gather(*release_tasks)
    basket.status = BasketStatusEnum.cancelled
    if save:
        return await basket.save()
    return basket


async def refresh_items_from_catalog(basket: Basket) -> None:
    """
    Make every basket line match the catalog before the buyer pays.

    Price, coins and package details come from the product as it is now, never
    from what is stored in the basket, and each quantity must be 1 to 10 whole
    packages. An invoice settlement is priced by the shop itself when it is
    created, so its single line is kept.
    """
    for key, item in list(basket.items.items()):
        try:
            quantity = whole_quantity(item.quantity)
        except ValueError as error:
            raise BaseHTTPException(400, "invalid_quantity", str(error)) from error
        if basket.invoice_id or (item.meta_data or {}).get("invoice_id"):
            continue
        product = await Product.get_by_uid(item.uid)
        if product is None or product.is_deleted or not is_for_sale(product):
            raise BaseHTTPException(
                400,
                "invalid_product",
                f"The product {item.uid} is no longer for sale",
            )
        fresh = BasketItemSchema.model_validate(product.model_dump())
        fresh.quantity = quantity
        basket.items[key] = fresh


async def create_basket_payment(
    basket: Basket, callback_url: str | None = None
) -> Purchase:
    async with AccountingClient(basket.tenant_id) as client:
        await client.get_token([
            "create:finance/accounting/wallet",
            "create:finance/cashier/payment",
        ])
        wallet = await get_or_create_user_wallet(
            client,
            basket.user_id,
            workspace_id=getattr(basket, "workspace_id", None),
        )
        tenant = await Tenant.get_by_tenant_id(basket.tenant_id)

        callback_url = (
            f"{Settings.core_url}{Settings.base_path}/baskets/{basket.uid}/validate"
        )
        payment = await Purchase(
            tenant_id=basket.tenant_id,
            user_id=basket.user_id,
            wallet_id=wallet.uid,
            basket_id=basket.uid,
            amount=basket.amount,
            currency=basket.currency,
            description=basket.description,
            callback_url=callback_url,
            available_ipgs=merge_available_ipgs(tenant.ipgs if tenant else None),
            accept_wallet=True,
            voucher_code=basket.voucher.code if basket.voucher else None,
        ).save()
    return payment


async def create_checkout_basket_url(
    basket: Basket,
    callback_url: str | None = None,
) -> str:
    if basket.status in [BasketStatusEnum.locked, BasketStatusEnum.reserved]:
        if not basket.purchase_id:
            raise BaseHTTPException(400, "invalid_payment", "Payment not found")
        existing = await Purchase.get_item(
            uid=basket.purchase_id,
            tenant_id=basket.tenant_id,
            user_id=basket.user_id,
        )
        if existing is None:
            raise BaseHTTPException(400, "invalid_payment", "Payment not found")
        return checkout_url_for_purchase(existing)
    if basket.status != BasketStatusEnum.active:
        raise BaseHTTPException(
            400,
            "invalid_status",
            f"Basket is not active. Basket status: {basket.status.value}",
        )
    if callback_url is not None:
        basket.callback_url = callback_url
    await refresh_items_from_catalog(basket)
    # Fix the rial price now, at the dollar rate of the moment of purchase.
    await reprice_coin_items(basket.items.values())
    await refresh_discount(basket)
    await basket.save()

    await reserve_basket(basket, save=False)

    payment = await create_basket_payment(basket, callback_url)
    basket.purchase_id = payment.uid
    basket.status = BasketStatusEnum.locked
    await basket.save()
    return checkout_url_for_purchase(payment)


async def create_invoice_settlement_checkout(
    *,
    invoice_id: str,
    tenant_id: str,
    user_id: str,
    workspace_id: str | None = None,
    callback_url: str | None = None,
) -> str:
    async with AccountingClient(tenant_id) as client:
        await client.get_token("read:finance/saas/invoice")
        response = await client.get(
            url=f"{Settings.core_url}/api/saas/v1/invoices/{invoice_id}"
        )
        response.raise_for_status()
        invoice = InvoiceSchema.model_validate(response.json())

    if invoice.tenant_id != tenant_id:
        raise BaseHTTPException(403, "invoice_access_denied", "Invoice access denied")
    owns_invoice = invoice.user_id == user_id
    shares_workspace = bool(
        invoice.workspace_id and invoice.workspace_id == workspace_id
    )
    if not (owns_invoice or shares_workspace):
        raise BaseHTTPException(403, "invoice_access_denied", "Invoice access denied")
    if invoice.status != InvoiceStatus.pending:
        raise BaseHTTPException(
            409,
            "invoice_not_pending",
            f"Invoice is {invoice.status.value}",
        )

    # Debt is owed in coins; the rial price is fixed now, at the live dollar rate,
    # not at the (informational) irr_amount stamped when the invoice was issued.
    rate = await coin_rate()
    item = BasketItemSchema(
        uid=invoice.uid,
        name=f"تسویه بدهی پس‌پرداخت {invoice.period_jalali}",
        unit_price=rate.irr_price(invoice.coin_amount),
        currency=Currency.IRR,
        quantity=Decimal(1),
        item_type=ItemType.saas_package,
        bundles=[{"asset": "coin", "quota": invoice.coin_amount}],
        meta_data={
            "invoice_id": invoice.uid,
            "usd_irr_rate": str(rate.usd_irr),
            "coin_usd": str(rate.coin_usd),
        },
    )
    basket = await Basket(
        tenant_id=tenant_id,
        user_id=user_id,
        workspace_id=invoice.workspace_id,
        callback_url=callback_url,
        invoice_id=invoice.uid,
        currency=Currency.IRR,
        items={item.uid: item},
    ).save()
    return await create_checkout_basket_url(basket, callback_url)


async def create_saas_enrollment(
    client: AccountingClient, basket: Basket, item: BasketItemSchema
) -> EnrollmentSchema | None:
    if item.item_type != ItemType.saas_package or not item.bundles:
        return None
    product_variant = item.variant
    if isinstance(product_variant, dict):
        product_variant = product_variant.get("name") or next(
            iter(product_variant.values()), None
        )
    if not isinstance(product_variant, str):
        product_variant = None
    enrollment_data = EnrollmentCreateSchema(
        user_id=basket.user_id,
        workspace_id=basket.workspace_id,
        # Quantity 2 of a 100-coin package is one enrollment of 200 coins.
        bundles=item.scaled_bundles(),
        price=item.price,
        invoice_id=basket.invoice_id,
        purchase_id=basket.purchase_id,
        duration=item.plan_duration,
        status="active",
        acquisition_type=AcquisitionType.purchased,
        variant=product_variant,
        # One enrollment per purchase and basket item, however often delivery
        # is retried (callback, return link and reconciler may all deliver).
        idempotency_key=(
            f"shop:{basket.purchase_id}:{item.uid}" if basket.purchase_id else None
        ),
    )
    logging.info("enrollment_data %s", enrollment_data)
    enrollment_response = await client.post(
        url=f"{Settings.core_url}/api/saas/v1/enrollments",
        json=enrollment_data.model_dump(mode="json"),
    )
    enrollment_response.raise_for_status()
    enrollment = EnrollmentSchema.model_validate(enrollment_response.json())
    return enrollment


async def purchase_basket_saas(
    basket: Basket, tenant_id: str
) -> list[EnrollmentSchema]:
    try:
        async with AccountingClient(tenant_id) as client:
            await client.get_token("create:finance/saas/enrollment")
            enrollments = await asyncio.gather(*[
                create_saas_enrollment(client, basket, item)
                for item in basket.items.values()
            ])
            return [enrollment for enrollment in enrollments if enrollment]
    except Exception:
        logging.exception("Error purchasing basket saas")
        raise


async def apply_discount(basket: Basket, voucher_code: VoucherSchema | None) -> Basket:
    from apps.voucher.models import Voucher
    from apps.voucher.schemas import VoucherStatus

    if not voucher_code:
        return basket

    discount_code = voucher_code.code
    if basket.discount:
        prev_discount = await Voucher.get_by_code(
            basket.tenant_id, basket.discount.code
        )
        if prev_discount:
            prev_discount.redeemed -= 1
            await prev_discount.save()

    if not discount_code:
        basket.discount = None
        await basket.save()
        return basket

    logging.info(
        "Applying discount %s to basket %s %s",
        discount_code,
        basket.uid,
        basket.user_id,
    )

    voucher: Voucher | None = await Voucher.get_by_code(
        basket.tenant_id, discount_code, basket.user_id
    )
    if not voucher:
        logging.error("Voucher %s not found for user %s", discount_code, basket.user_id)
        raise BaseHTTPException(
            404, "invalid_voucher", f"Voucher {discount_code} not found for user"
        )

    if voucher.status != VoucherStatus.ACTIVE:
        return basket

    # TODO check if voucher is limited products
    discount_value = voucher.calculate_discount(basket.subtotal)
    basket.discount = DiscountSchema(
        code=voucher.code, discount=discount_value, user_id=basket.user_id
    )
    await basket.save()

    voucher.redeemed += 1
    await voucher.save()

    return basket


async def refresh_discount(basket: Basket) -> None:
    """Recompute the voucher discount after the items were repriced.

    The amount stored by ``apply_discount`` was computed on the old subtotal.
    The redeemed counter is untouched: the voucher was already counted.
    """
    if not basket.discount:
        return
    from apps.voucher.models import Voucher

    voucher = await Voucher.get_by_code(
        basket.tenant_id, basket.discount.code, basket.user_id
    )
    subtotal = basket.subtotal
    discount = (
        voucher.calculate_discount(subtotal)
        if voucher is not None
        else basket.discount.discount
    )
    basket.discount = basket.discount.model_copy(
        update={"discount": min(discount, subtotal)}
    )


async def validate_basket(basket: Basket) -> None:
    if not basket.purchase_id:
        raise BaseHTTPException(400, "invalid_payment", "Payment not found")

    payment = await Purchase.get_item(
        uid=basket.purchase_id, tenant_id=basket.tenant_id, user_id=basket.user_id
    )

    if payment is None:
        raise BaseHTTPException(404, "invalid_payment", "Payment not found")
    if payment.status != PurchaseStatus.SUCCESS:
        raise BaseHTTPException(400, "invalid_payment", "Payment is not successful")
