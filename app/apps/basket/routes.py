import logging

from fastapi import Query, Request
from fastapi.responses import RedirectResponse
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.schemas import PaginatedResponse
from fastapi_mongo_base.utils import usso_routes

from apps.purchase.models import Purchase
from apps.purchase.settlement import deliver
from server.config import Settings
from utils.ownership import find_owned
from utils.schemas import RedirectUrlSchema
from utils.texttools import add_query_params

from .models import Basket
from .schemas import (
    BasketCreateSchema,
    BasketDetailSchema,
    BasketItemChangeSchema,
    BasketItemCreateSchema,
    BasketStatusEnum,
    BasketUpdateSchema,
    InvoiceSettlementSchema,
)
from .services import (
    apply_discount,
    buy_basket,
    create_checkout_basket_url,
    create_invoice_settlement_checkout,
    validate_basket,
)


def item_error(error: ValueError) -> BaseHTTPException:
    return BaseHTTPException(400, "invalid_basket_item", str(error))


class BasketRouter(usso_routes.AbstractTenantUSSORouter):
    model = Basket
    schema = BasketDetailSchema

    async def owned_basket(self, request: Request, uid: str, action: str) -> Basket:
        user = await self.get_user(request)
        return await find_owned(self, Basket, user, uid, action)

    def config_routes(self, **kwargs: object) -> None:
        super().config_routes(**kwargs)

        self.router.add_api_route(
            "/settle-invoice",
            self.settle_invoice,
            methods=["POST"],
            response_model=RedirectUrlSchema,
        )
        self.router.add_api_route(
            "/items/purchase",
            self.purchasse_exclusive_item,
            methods=["POST"],
            response_model=RedirectUrlSchema,
        )
        self.router.add_api_route(
            "/{uid}/items",
            self.add_basket_item,
            methods=["POST"],
            response_model=self.retrieve_response_schema,
        )
        self.router.add_api_route(
            "/items",
            self.add_basket_item,
            methods=["POST"],
            response_model=self.retrieve_response_schema,
        )
        self.router.add_api_route(
            "/{uid}/items/{item_uid}",
            self.update_basket_item,
            methods=["PATCH"],
            response_model=self.retrieve_response_schema,
        )
        self.router.add_api_route(
            "/{uid}/items/{item_uid}",
            self.delete_basket_item,
            methods=["DELETE"],
            response_model=self.retrieve_response_schema,
        )

        self.router.add_api_route(
            "/{uid}/checkout",
            self.checkout,
            methods=["GET"],
        )
        self.router.add_api_route(
            "/{uid}/checkout",
            self.checkout_url,
            methods=["POST"],
            response_model=RedirectUrlSchema,
        )
        self.router.add_api_route(
            "/{uid}/validate",
            self.validate,
            methods=["GET"],
        )
        self.router.add_api_route(
            "/{uid}/validate",
            self.validate_url,
            methods=["POST"],
            response_model=RedirectUrlSchema,
        )

    async def get_or_create_for_user(
        self,
        user_id: str,
        tenant_id: str,
        callback_url: str | None = None,
        **kwargs: object,
    ) -> Basket:
        items = await Basket.list_items(
            user_id=user_id, tenant_id=tenant_id, status="active", **kwargs
        )
        if items:
            return items[0]

        item = Basket(
            tenant_id=tenant_id,
            user_id=user_id,
            callback_url=callback_url,
            status=BasketStatusEnum.active,
        )
        await item.save()

        return item

    async def retrieve_item(self, request: Request, uid: str) -> BasketDetailSchema:
        basket = await self.owned_basket(request, uid, "read")
        return basket.detail

    async def list_items(
        self,
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int = Query(10, ge=0, le=Settings.page_max_limit),
        status: BasketStatusEnum | None = None,
        sort_field: str = "created_at",
        sort_direction: int = -1,
    ) -> PaginatedResponse[BasketDetailSchema]:
        user = await self.get_user(request)
        items, total = await Basket.list_total_combined(
            user_id=user.user_id,
            tenant_id=user.tenant_id,
            offset=offset,
            limit=limit,
            status=status,
            sort_field=sort_field,
            sort_direction=sort_direction,
        )

        items_in_schema = [basket.detail for basket in items]

        return PaginatedResponse(
            items=items_in_schema, offset=offset, limit=limit, total=total
        )

    async def create_item(
        self, request: Request, data: BasketCreateSchema
    ) -> BasketDetailSchema:
        user = await self.get_user(request)
        if data.user_id:
            await self.authorize(
                action="create",
                user=user,
                filter_data=data.model_dump(exclude_none=True),
            )

        # workspace_id is always the requester's own -- no on-behalf caller
        # exists for baskets today, so (unlike user_id above) it is never
        # taken from client input, only stamped from the session.
        basket: Basket = await Basket.create_item({
            "tenant_id": user.tenant_id,
            "user_id": data.user_id or user.user_id,
            "workspace_id": getattr(user, "workspace_id", None),
            **data.model_dump(exclude=["user_id", "workspace_id"]),
        })
        return basket.detail

    async def update_item(
        self, request: Request, uid: str, data: BasketUpdateSchema
    ) -> BasketDetailSchema:
        basket = await self.owned_basket(request, uid, "update")
        basket = await Basket.update_item(basket, data.model_dump(exclude_unset=True))
        basket = await apply_discount(basket, data.voucher)

        return basket.detail

    async def delete_item(self, request: Request, uid: str) -> BasketDetailSchema:
        basket = await self.owned_basket(request, uid, "delete")
        if not basket.is_modifiable:
            # A checked-out basket is still needed to deliver its payment.
            raise BaseHTTPException(400, "Basket is not active")
        basket = await Basket.delete_item(basket)
        return basket.detail

    async def settle_invoice(
        self,
        request: Request,
        data: InvoiceSettlementSchema,
    ) -> RedirectUrlSchema:
        user = await self.get_user(request)
        url = await create_invoice_settlement_checkout(
            invoice_id=data.invoice_id,
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            workspace_id=getattr(user, "workspace_id", None),
            callback_url=data.callback_url,
        )
        # purchase_id is stamped on the basket during checkout creation
        from .models import Basket as BasketModel

        basket = await BasketModel.find_one({
            "tenant_id": user.tenant_id,
            "invoice_id": data.invoice_id,
            "is_deleted": False,
        })
        return RedirectUrlSchema(
            redirect_url=url,
            purchase_id=basket.purchase_id if basket else None,
        )

    async def purchasse_exclusive_item(
        self,
        request: Request,
        data: BasketItemCreateSchema,
        user_id: str | None = None,
        callback_url: str | None = None,
    ) -> RedirectUrlSchema:
        try:
            user = await self.get_user(request)
            if user_id:
                await self.authorize(
                    action="create",
                    user=user,
                    filter_data=data.model_dump(exclude_none=True)
                    | {"user_id": user_id},
                )
            try:
                item = await data.get_basket_item()
            except ValueError as error:
                raise item_error(error) from error
            basket: Basket = await Basket(
                tenant_id=user.tenant_id,
                user_id=user_id or user.user_id,
                callback_url=callback_url,
                status=BasketStatusEnum.active,
            ).save()
            await basket.add_basket_item(item, exclusive=True)
            url = await create_checkout_basket_url(basket, callback_url)
            return RedirectUrlSchema(
                redirect_url=url,
                purchase_id=basket.purchase_id,
            )
        except Exception:
            logging.exception("Error purchasing exclusive item")
            raise

    async def add_basket_item(
        self,
        request: Request,
        data: BasketItemCreateSchema,
        uid: str | None = None,
        exclusive: bool = False,
        callback_url: str | None = None,
    ) -> BasketDetailSchema:
        if uid is None:
            # No basket given: the caller's own open basket, made if needed.
            user = await self.get_user(request)
            basket = await self.get_or_create_for_user(
                user.user_id, user.tenant_id, callback_url=callback_url
            )
        else:
            basket = await self.owned_basket(request, uid, "update")
        if not basket.is_modifiable:
            raise BaseHTTPException(400, "Basket is not active")
        try:
            await basket.add_basket_item(
                await data.get_basket_item(), exclusive=exclusive
            )
        except ValueError as error:
            raise item_error(error) from error
        return basket.detail

    async def update_basket_item(
        self,
        request: Request,
        uid: str,
        item_uid: str,
        data: BasketItemChangeSchema,
    ) -> BasketDetailSchema:
        basket = await self.owned_basket(request, uid, "update")
        if not basket.is_modifiable:
            raise BaseHTTPException(400, "Basket is not active")
        try:
            await basket.update_basket_item(item_uid, data)
        except ValueError as error:
            raise item_error(error) from error
        return basket.detail

    async def delete_basket_item(
        self, request: Request, uid: str, item_uid: str
    ) -> BasketDetailSchema:
        basket = await self.owned_basket(request, uid, "update")
        if not basket.is_modifiable:
            raise BaseHTTPException(400, "Basket is not active")
        await basket.delete_basket_item(item_uid)
        return basket.detail

    async def checkout_url(
        self,
        request: Request,
        uid: str,
        callback_url: str | None = None,
    ) -> RedirectUrlSchema:
        basket = await self.owned_basket(request, uid, "update")
        url = await create_checkout_basket_url(basket, callback_url)
        return RedirectUrlSchema(
            redirect_url=url,
            purchase_id=basket.purchase_id,
        )

    async def checkout(
        self,
        request: Request,
        uid: str,
        callback_url: str | None = None,
    ) -> RedirectResponse:
        redirect_dict = await self.checkout_url(request, uid, callback_url)
        return RedirectResponse(url=redirect_dict.redirect_url)

    async def validate_url(self, request: Request, uid: str) -> RedirectUrlSchema:
        # await self.get_user(request)
        basket = await Basket.get_by_uid(uid)
        if not basket:
            raise BaseHTTPException(404, "basket_not_found", "Basket not found")
        await validate_basket(basket)
        purchase = await Purchase.get_item(
            uid=basket.purchase_id, tenant_id=basket.tenant_id, user_id=basket.user_id
        )
        if purchase is not None and purchase.delivery_status is not None:
            # Settled by the shared settlement path: deliver through it so the
            # purchase records the delivery (a no-op when already delivered).
            if purchase.delivery_status == "pending":
                await deliver(purchase, source="return_link")
        else:
            await buy_basket(basket)
        if not basket.callback_url:
            raise BaseHTTPException(
                400, "invalid_callback_url", "Callback URL not found"
            )
        redirect_url = add_query_params(basket.callback_url, dict(request.query_params))

        return RedirectUrlSchema(redirect_url=redirect_url)

    async def validate(self, request: Request, uid: str) -> RedirectResponse:
        redirect_dict = await self.validate_url(request, uid)
        return RedirectResponse(url=redirect_dict.redirect_url)


router = BasketRouter().router
