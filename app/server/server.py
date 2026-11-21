from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi_mongo_base.core import app_factory

from apps.basket.routes import router as basket_router
from apps.bazaar import renewal as bazaar_renewal
from apps.bazaar.routes import router as bazaar_router
from apps.keyboard.routes import public_router as keyboard_public_router
from apps.keyboard.routes import router as keyboard_router
from apps.myket.routes import router as myket_router
from apps.product.routes import public_router as product_public_router
from apps.product.routes import router as product_router
from apps.purchase import reconciler as payment_reconciler
from apps.purchase.reconciler_routes import router as reconciler_router
from apps.purchase.routes import router as purchase_router
from apps.rewards.routes import router as rewards_router
from apps.tenant.routes import router as tenant_router
from apps.voucher.routes import router as voucher_router
from utils.sentry_filters import install_sentry_filters, mark_lifespan_startup_complete
from utils.tracing import install_tracing

from . import config

settings = config.Settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Run the base lifespan and record when startup has finished."""
    async with app_factory.lifespan(app=app, settings=settings):
        mark_lifespan_startup_complete()
        reconciler_task = payment_reconciler.start()
        bazaar_task = bazaar_renewal.start()
        try:
            yield
        finally:
            await bazaar_renewal.stop(bazaar_task)
            await payment_reconciler.stop(reconciler_task)


# create_app initialises Sentry; the filters attach to that client.
app = app_factory.create_app(settings=settings, lifespan_func=lifespan)
install_sentry_filters()
install_tracing(app)
server_router = APIRouter()

for router in [
    product_router,
    basket_router,
    voucher_router,
    purchase_router,
    tenant_router,
    rewards_router,
    reconciler_router,
    bazaar_router,
    myket_router,
    keyboard_router,
]:
    server_router.include_router(router)

app.include_router(product_public_router, prefix=config.Settings.base_path)
app.include_router(keyboard_public_router, prefix=config.Settings.base_path)
app.include_router(server_router, prefix=config.Settings.base_path)

_openapi_schema = app.openapi()
_security_schemes = _openapi_schema.setdefault("components", {}).setdefault(
    "securitySchemes", {}
)
_security_schemes.update(
    {
        "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "x-api-key"},
        "BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
        "USSOWebhookSecret": {
            "type": "apiKey",
            "in": "header",
            "name": "X-Webhook-Secret",
        },
    }
)
_openapi_schema["security"] = [{"ApiKeyAuth": []}, {"BearerAuth": []}]
for _path in (
    "/api/shop/v1/health",
    "/api/shop/v1/ready",
    "/api/shop/v1/products/public",
    "/api/shop/v1/purchases/{uid}/verify",
    "/api/shop/v1/purchases/{uid}/crypto-callback",
):
    for _method in _openapi_schema["paths"].get(_path, {}):
        if _method in {"get", "post", "put", "patch", "delete"}:
            _openapi_schema["paths"][_path][_method]["security"] = []

_referral_webhook = (
    _openapi_schema["paths"]
    .get("/api/shop/v1/rewards/webhooks/usso-refer", {})
    .get("post")
)
if _referral_webhook is not None:
    _referral_webhook["security"] = [{"USSOWebhookSecret": []}]
app.openapi_schema = _openapi_schema
