import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from fastapi_mongo_base.schemas import TenantScopedEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BaseModel, ConfigDict, Field, field_validator


class GiftCodeCreateSchema(BaseModel):
    code: str = Field(
        default_factory=lambda: secrets.token_urlsafe(8),
        description="Unique gift code",
    )
    max_uses: int = Field(ge=1)
    reward_coins: Decimal | None = Field(default=None, gt=0)
    reward_days: int | None = Field(default=None, ge=1)
    expires_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC) + timedelta(days=7),
        description="UTC expiration time; defaults to seven days from creation",
    )

    @field_validator("reward_coins", mode="before")
    @classmethod
    def validate_reward_coins(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        return decimal_amount(value)


class GiftCodeSchema(GiftCodeCreateSchema, TenantScopedEntitySchema):
    redeemed_count: int = Field(default=0, ge=0)
    created_by: str
    is_active: bool = True


class GiftCodeRedeemSchema(BaseModel):
    code: str
    redeeming_user_id: str
    workspace_id: str | None = None


class RewardSettingsSchema(TenantScopedEntitySchema):
    reward_coins: Decimal
    reward_days: int
    referral_invitee_coins: Decimal
    referral_referrer_coins: Decimal
    referral_days: int
    signup_coins: Decimal
    signup_days: int

    @field_validator(
        "reward_coins",
        "referral_invitee_coins",
        "referral_referrer_coins",
        "signup_coins",
        mode="before",
    )
    @classmethod
    def validate_reward_coins(cls, value: Decimal) -> Decimal:
        return decimal_amount(value)


class RewardSettingsUpdateSchema(BaseModel):
    reward_coins: Decimal | None = Field(default=None, gt=0)
    reward_days: int | None = Field(default=None, ge=1)
    referral_invitee_coins: Decimal | None = Field(default=None, gt=0)
    referral_referrer_coins: Decimal | None = Field(default=None, gt=0)
    referral_days: int | None = Field(default=None, ge=1)
    signup_coins: Decimal | None = Field(default=None, gt=0)
    signup_days: int | None = Field(default=None, ge=1)
    # Total coins the referral campaign may pay out; 0 stops payouts.
    referral_budget_coins: Decimal | None = Field(default=None, ge=0)

    @field_validator(
        "reward_coins",
        "referral_invitee_coins",
        "referral_referrer_coins",
        "signup_coins",
        "referral_budget_coins",
        mode="before",
    )
    @classmethod
    def validate_reward_coins(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        return decimal_amount(value)


class RedeemResult(BaseModel):
    status: Literal[
        "invalid_code",
        "code_exhausted",
        "already_redeemed",
        "rewarded",
    ]
    reward_coins: Decimal | None = None
    reward_days: int | None = None


class USSOUserWebhookSchema(BaseModel):
    event: Literal["user.activated"] = "user.activated"
    tenant_id: str
    user_id: str

    model_config = ConfigDict(extra="allow")


class USSOReferWebhookSchema(BaseModel):
    event: Literal["referral.used", "referral_registered"] = "referral_registered"
    tenant_id: str
    referral_code: str
    referrer_user_id: str
    invitee_user_id: str
    usage_count: int | None = None

    model_config = ConfigDict(extra="allow")
