from datetime import datetime
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.errors.handlers import base_http_exception_handler
from fastapi_mongo_base.utils import usso_routes
from pydantic import BaseModel, Field

from apps.bazaar.catalog import PLANS

from . import services
from .models import MyketPurchase


class VerifyRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=100)
    purchase_token: str = Field(min_length=8, max_length=500)


class PurchaseView(BaseModel):
    sku: str
    status: Literal["granted"]
    seconds: int
    expires_at: datetime
    enrollment_id: str


def view(record: MyketPurchase) -> PurchaseView:
    return PurchaseView(
        sku=record.sku,
        status="granted",
        seconds=PLANS[record.sku].seconds,
        expires_at=services._aware(record.purchase_time) + services.PURCHASE_DURATION,
        enrollment_id=record.enrollment_id,
    )


class MyketRouter(usso_routes.AbstractTenantUSSORouter):
    """Myket keyboard dictation-pack purchases."""

    model = MyketPurchase
    schema = PurchaseView

    def config_routes(self, **kwargs: object) -> None:
        self.router.add_api_route(
            "/purchases",
            self.verify,
            methods=["POST"],
            response_model=PurchaseView,
        )

    async def verify(
        self, request: Request, data: VerifyRequest
    ) -> PurchaseView | JSONResponse:
        user = await self.get_user(request)
        try:
            record = await services.verify(
                tenant_id=user.tenant_id,
                user_id=user.user_id,
                sku=data.sku,
                purchase_token=data.purchase_token,
            )
        except BaseHTTPException as error:
            return base_http_exception_handler(request, error)
        return view(record)


router = MyketRouter(prefix="/stores/myket", tags=["myket"]).router
