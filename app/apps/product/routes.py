from decimal import Decimal

from fastapi import APIRouter, Query, Request
from fastapi_mongo_base.errors.status import UnauthorizedError
from fastapi_mongo_base.utils import usso_routes
from pydantic import BaseModel, ConfigDict
from usso import UserData

import utils.usso
from utils.saas import Bundle

from .models import Product
from .schemas import ItemType, ProductCreateSchema, ProductSchema, ProductUpdateSchema


class PublicProductSchema(BaseModel):
    uid: str
    name: str
    description: str | None = None
    unit_price: Decimal
    currency: str
    item_type: str | None = None
    plan_duration: int | None = None
    bundles: list[Bundle] | None = None
    variant: str | None = None
    meta_data: dict | None = None

    model_config = ConfigDict(from_attributes=True)


public_router = APIRouter()


@public_router.get("/products/public", tags=["products"])
async def list_public_products(
    offset: int = Query(0, ge=0),
    limit: int = Query(24, ge=1, le=100),
    tenant_id: str | None = Query(None, description="Optional tenant filter"),
    item_type: ItemType | None = Query(
        None, description="Optional product type filter"
    ),
) -> dict[str, object]:
    from server.config import Settings as ShopSettings

    settings = ShopSettings()
    public_tenant = tenant_id or settings.shop_public_tenant

    query = {
        "status": "active",
        "is_deleted": False,
        "meta_data.catalog": True,
        "meta_data.hidden": {"$ne": True},
        "meta_data.test": {"$ne": True},
        "meta_data.test_pack": {"$ne": True},
    }
    if public_tenant:
        query["tenant_id"] = public_tenant
    # Only coin packages are for sale; retail products have no delivery yet.
    if item_type not in (None, ItemType.saas_package):
        return {"items": [], "total": 0, "offset": offset, "limit": limit}
    query["item_type"] = ItemType.saas_package.value

    items = (
        await Product.find(query)
        .skip(offset)
        .limit(limit)
        .sort("-created_at")
        .to_list()
    )
    total = await Product.find(query).count()

    return {
        "items": [PublicProductSchema.model_validate(item) for item in items],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


class ProductsRouter(usso_routes.AbstractTenantUSSORouter):
    model = Product
    schema = ProductSchema

    async def get_user(self, request: Request, **kwargs: object) -> UserData:
        # raise_exception=True: missing auth raises 401 instead of logging
        # ERROR and returning None (shop get_usso defaults to False).
        usso = utils.usso.get_usso(raise_exception=True)
        user = usso(request)
        if user is None:
            raise UnauthorizedError()
        return user

    async def retrieve_item(self, request: Request, uid: str) -> Product:
        item = await self.get_item(uid=uid)
        return item

    async def create_item(self, request: Request, data: ProductCreateSchema) -> Product:
        return await super().create_item(request, data.model_dump())

    async def update_item(
        self, request: Request, uid: str, data: ProductUpdateSchema
    ) -> Product:
        return await super().update_item(
            request, uid, data.model_dump(exclude_none=True)
        )


router = ProductsRouter().router
