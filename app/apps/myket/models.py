from datetime import datetime
from typing import ClassVar

from fastapi_mongo_base.models import BaseEntity, TenantUserEntity
from pymongo import ASCENDING, IndexModel


class MyketPurchase(TenantUserEntity):
    """A Myket product purchase owned by the first user who submits its token."""

    sku: str
    purchase_token: str
    purchase_time: datetime
    enrollment_id: str | None = None
    idempotency_key: str
    granted_at: datetime | None = None
    trace_id: str | None = None

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        name = "myket_purchases"
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("purchase_token", ASCENDING)],
                unique=True,
                name="myket_token_once",
            ),
        ]
