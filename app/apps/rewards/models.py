from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar, Self

from fastapi_mongo_base.models import BaseEntity, TenantScopedEntity
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import Field, field_validator
from pymongo import ASCENDING, IndexModel

from server.config import Settings

from .schemas import ClientGift, check_client_gifts


class GiftCode(TenantScopedEntity):
    code: str
    max_uses: int
    redeemed_count: int = 0
    reward_coins: Decimal | None = None
    reward_days: int | None = None
    expires_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC) + timedelta(days=7)
    )
    created_by: str
    is_active: bool = True

    @field_validator("reward_coins", mode="before")
    @classmethod
    def validate_reward_coins(cls, value: Decimal | None) -> Decimal | None:
        return decimal_amount(value)

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("code", ASCENDING)],
                unique=True,
                # Scoped to GiftCode docs only -- this collection is shared
                # with GiftCodeRedemption, which also has a `code` field but
                # must allow many redemptions of the same code (by
                # different users).
                partialFilterExpression={
                    "code": {"$exists": True},
                    "max_uses": {"$exists": True},
                },
            ),
        ]

    @classmethod
    async def get_by_code(cls, tenant_id: str, code: str) -> Self | None:
        query = cls.get_queryset(tenant_id=tenant_id, code=code)
        return await cls.find_one(query)


class GiftCodeRedemption(TenantScopedEntity):
    code: str
    redeemed_by_user_id: str
    # True while SaaS has not confirmed the gift. The use stays held for this
    # user, and their next redeem sends the same gift again (same key).
    # Rows saved before this field existed were given, so the default is False.
    gift_pending: bool = False

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [
                    ("tenant_id", ASCENDING),
                    ("code", ASCENDING),
                    ("redeemed_by_user_id", ASCENDING),
                ],
                unique=True,
                partialFilterExpression={"redeemed_by_user_id": {"$exists": True}},
            ),
        ]


class ReferralRewardGrant(TenantScopedEntity):
    referrer_user_id: str
    referee_user_id: str

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("referee_user_id", ASCENDING)],
                unique=True,
                partialFilterExpression={"referee_user_id": {"$exists": True}},
            ),
        ]


class SignupRewardGrant(TenantScopedEntity):
    """One row per rewarded user; its unique index makes redelivery harmless."""

    user_id: str

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("user_id", ASCENDING)],
                unique=True,
                partialFilterExpression={"user_id": {"$exists": True}},
            ),
        ]


class ClientGiftGrant(TenantScopedEntity):
    """
    One row per person and app whose gift took a place in the app's budget.

    It only keeps the budget count exact when USSO repeats an event. Whether
    the person has the gift is SaaS's answer (its idempotency key), not this.
    """

    client_id: str
    user_id: str

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [
                    ("tenant_id", ASCENDING),
                    ("client_id", ASCENDING),
                    ("user_id", ASCENDING),
                ],
                unique=True,
            ),
        ]


class RewardBudget(TenantScopedEntity):
    """Spending cap and running total (coins) of one reward campaign."""

    campaign_id: str
    cap: Decimal | None = None  # None means unlimited
    spent: Decimal = Decimal(0)

    @field_validator("cap", "spent", mode="before")
    @classmethod
    def validate_amount(cls, value: Decimal | None) -> Decimal | None:
        return None if value is None else decimal_amount(value)

    class Settings(BaseEntity.Settings):
        __abstract__ = False
        indexes: ClassVar[list[IndexModel]] = [
            *BaseEntity.Settings.indexes,
            IndexModel(
                [("tenant_id", ASCENDING), ("campaign_id", ASCENDING)],
                unique=True,
                partialFilterExpression={"campaign_id": {"$exists": True}},
            ),
        ]


class RewardSettings(TenantScopedEntity):
    reward_coins: Decimal = Decimal(50)
    reward_days: int = 7
    # Referral loop: the invitee's signup bonus and the referrer's reward.
    referral_invitee_coins: Decimal = Field(
        default_factory=lambda: Decimal(Settings.referral_invitee_coins)
    )
    referral_referrer_coins: Decimal = Field(
        default_factory=lambda: Decimal(Settings.referral_referrer_coins)
    )

    referral_days: int = Field(default_factory=lambda: int(Settings.referral_days))
    # Gift for every newly activated account.
    signup_coins: Decimal = Field(
        default_factory=lambda: Decimal(Settings.signup_coins)
    )
    signup_days: int = Field(default_factory=lambda: int(Settings.signup_days))
    # Gift for the first sign-in to an app, by USSO client id. Empty by
    # default: which app gives what is data, set through the settings API.
    client_gifts: dict[str, ClientGift] = Field(default_factory=dict)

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

    @field_validator("client_gifts")
    @classmethod
    def validate_client_gifts(cls, value: dict[str, ClientGift]) -> dict:
        check_client_gifts(value)
        return value

    @classmethod
    async def get_or_create(cls, tenant_id: str) -> Self:
        settings = await cls.find_one({"tenant_id": tenant_id})
        if settings is None:
            settings = cls(tenant_id=tenant_id)
            await settings.save()
        return settings
