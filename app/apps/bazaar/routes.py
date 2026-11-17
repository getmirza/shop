from datetime import datetime
from typing import Literal

from fastapi import Request
from fastapi_mongo_base.utils import usso_routes
from pydantic import BaseModel, Field

from . import services
from .catalog import PLANS
from .models import BazaarSubscription


class VerifyRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=100)
    purchase_token: str = Field(min_length=8, max_length=500)


class SubscriptionView(BaseModel):
    sku: str
    status: Literal["active", "expired", "revoked"]
    valid_until: datetime
    auto_renewing: bool
    seconds_per_period: int
    periods: int


def view(record: BazaarSubscription) -> SubscriptionView:
    return SubscriptionView(
        sku=record.sku,
        status=record.status,
        valid_until=services._aware(record.valid_until),
        auto_renewing=record.auto_renewing,
        seconds_per_period=PLANS[record.sku].seconds,
        periods=len(record.periods),
    )


class BazaarRouter(usso_routes.AbstractTenantUSSORouter):
    """
    Cafe Bazaar subscriptions of the keyboard (Bazaar build of the app).

    ``POST /stores/bazaar/subscriptions`` after a purchase and on restore:
    safe to repeat.
    """

    model = BazaarSubscription
    schema = SubscriptionView

    def config_routes(self, **kwargs: object) -> None:
        self.router.add_api_route(
            "/subscriptions",
            self.verify,
            methods=["POST"],
            response_model=SubscriptionView,
        )

    async def verify(self, request: Request, data: VerifyRequest) -> SubscriptionView:
        user = await self.get_user(request)
        record = await services.verify(
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            sku=data.sku,
            purchase_token=data.purchase_token,
        )
        return view(record)


router = BazaarRouter(prefix="/stores/bazaar", tags=["bazaar"]).router
