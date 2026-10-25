from fastapi_mongo_base.schemas import TenantScopedEntitySchema
from pydantic import BaseModel, Field


class TenantCreateSchema(BaseModel):
    tenant_id: str | None = None
    name: str
    description: str | None = None
    ipgs: list[str] = Field(default_factory=list)
    wallet_id: str
    # Accounting treasury wallet debited when a gateway payment tops up the
    # buyer's wallet. Falls back to ``SHOP_TREASURY_WALLET_ID``.
    treasury_wallet_id: str | None = None


class TenantSchema(TenantCreateSchema, TenantScopedEntitySchema):
    pass
