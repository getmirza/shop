from datetime import datetime
from typing import ClassVar, Literal

from fastapi_mongo_base.models import BaseEntity, TenantUserEntity
from pydantic import BaseModel, Field
from pymongo import ASCENDING, IndexModel

Status = Literal["active", "expired", "revoked"]


class Period(BaseModel):
    """One paid period of the subscription and the enrollment it granted."""

    valid_until: datetime
    enrollment_id: str | None = None
    idempotency_key: str
    granted_at: datetime


class BazaarSubscription(TenantUserEntity):
    """
    A Bazaar subscription purchase, owned by the first user who sent it.

    ``purchase_token`` is the subscription's first token: the key of the
    record and of every grant. ``next_check_at`` is when the renewal job asks
    Bazaar again; it is cleared when the subscription is over.
    """

    workspace_id: str | None = None
    sku: str
    purchase_token: str
    linked_token: str | None = None
    status: Status = "active"
    valid_until: datetime
    auto_renewing: bool = True
    periods: list[Period] = Field(default_factory=list)
    next_check_at: datetime | None = None
    last_checked_at: datetime | None = None
    check_failures: int = 0
    trace_id: str | None = None

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        name = "bazaar_subscriptions"
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("purchase_token", ASCENDING)],
                unique=True,
                name="bazaar_token_once",
            ),
            IndexModel(
                [("status", ASCENDING), ("next_check_at", ASCENDING)],
                name="bazaar_due",
            ),
        ]
