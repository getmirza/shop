import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi_mongo_base.core import app_factory

from apps.basket.routes import router as basket_router
from apps.product.pricing import create_catalog_pricing_scheduler
from apps.product.routes import public_router as product_public_router
from apps.product.routes import router as product_router
from apps.purchase.routes import router as purchase_router
from apps.rewards.routes import router as rewards_router
from apps.tenant.routes import router as tenant_router
from apps.voucher.routes import router as voucher_router

from . import config

settings = config.Settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    async with app_factory.lifespan(app=app, settings=settings):
        enabled = os.getenv("SHOP_PRICING_SCHEDULER_ENABLED", "true").strip().lower()
        testing = os.getenv("TESTING", "").strip().lower() in {"1", "true", "yes"}
        scheduler = None
        if enabled not in {"0", "false", "no", "off"} and not testing:
            scheduler = create_catalog_pricing_scheduler()
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)


app = app_factory.create_app(settings=settings, lifespan_func=lifespan)
server_router = APIRouter()

for router in [
    product_router,
    basket_router,
    voucher_router,
    purchase_router,
    tenant_router,
    rewards_router,
]:
    server_router.include_router(router)

app.include_router(product_public_router, prefix=config.Settings.base_path)
app.include_router(server_router, prefix=config.Settings.base_path)
