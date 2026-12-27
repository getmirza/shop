import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from string import Formatter
from typing import Literal

from fastapi_mongo_base.schemas import TenantScopedEntitySchema
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BaseModel, ConfigDict, Field, field_validator

from utils.saas import Bundle

# SaaS accepts an idempotency key of 8 to 255 characters.
_KEY_MIN_LENGTH = 8
_KEY_MAX_LENGTH = 255
_KEY_FIELDS = {"user_id", "client_id"}
# A user id is a UUID: the longest key is measured with one of that length.
_LONGEST_USER_ID = "u" * 36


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


class SignupGiftRequest(BaseModel):
    """A service (the bot) asks for the signup gift of an account it created."""

    # A USSO user id is a UUID (36 characters).
    user_id: str = Field(min_length=1, max_length=64)


class SignupGiftResult(BaseModel):
    """``granted`` is False when the user already has the gift or none is left."""

    granted: bool
    coins: Decimal | None = None
    days: int | None = None


class ClientGift(BaseModel):
    """What a person gets the first time they sign in to one app (USSO client)."""

    bundles: list[Bundle] = Field(min_length=1)
    duration_days: int = Field(ge=1)
    # The SaaS idempotency key: the gift is given once per key. It may use
    # {user_id} and {client_id}, written just so (no width, no conversion);
    # two apps with the same key share one gift.
    idempotency_key_template: str
    # The most gifts this app may give in total; None means no limit.
    budget: int | None = Field(default=None, ge=0)

    @field_validator("idempotency_key_template")
    @classmethod
    def validate_key_template(cls, value: str) -> str:
        try:
            parts = [part for part in Formatter().parse(value) if part[1] is not None]
        except ValueError as error:
            raise ValueError("The key template is not a valid format") from error
        plain = all(
            name in _KEY_FIELDS and not spec and conversion is None
            for _, name, spec, conversion in parts
        )
        if not plain or "user_id" not in {name for _, name, _, _ in parts}:
            raise ValueError(
                "The key template must use {user_id} and may use {client_id}, "
                "with nothing else inside the braces"
            )
        if len(value.format(user_id="u", client_id="c")) < _KEY_MIN_LENGTH:
            raise ValueError("The key template is too short")
        if len(value.format(user_id=_LONGEST_USER_ID, client_id="")) > _KEY_MAX_LENGTH:
            raise ValueError("The key template is too long")
        return value

    def key_for(self, *, user_id: str, client_id: str) -> str:
        return self.idempotency_key_template.format(
            user_id=user_id, client_id=client_id
        )


def check_client_gifts(gifts: dict[str, ClientGift] | None) -> None:
    """Refuse a client id that cannot be stored, or whose key SaaS refuses."""
    for client_id, gift in (gifts or {}).items():
        # Client ids are keys of a stored document: no dot, no leading dollar.
        if not client_id or "." in client_id or client_id.startswith("$"):
            raise ValueError(f"Client id {client_id!r} cannot be used as a key")
        key = gift.key_for(user_id=_LONGEST_USER_ID, client_id=client_id)
        if len(key) > _KEY_MAX_LENGTH:
            raise ValueError(f"The key of client {client_id!r} is too long")


class RewardSettingsSchema(TenantScopedEntitySchema):
    reward_coins: Decimal
    reward_days: int
    referral_invitee_coins: Decimal
    referral_referrer_coins: Decimal
    referral_days: int
    signup_coins: Decimal
    signup_days: int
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
    # The gift of each app, by USSO client id. Replaces the whole map: send
    # every app's gift, or {} to have none.
    client_gifts: dict[str, ClientGift] | None = None

    @field_validator("client_gifts")
    @classmethod
    def validate_client_gifts(
        cls, value: dict[str, ClientGift] | None
    ) -> dict[str, ClientGift] | None:
        check_client_gifts(value)
        return value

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


class USSOClientWebhookSchema(BaseModel):
    """
    A USSO event about one app (OIDC client).

    Only ``client.first_authorized`` is acted on, so only ``event`` is
    required: any other event is answered without being read further. The
    fields that are not used (``client_name``, ``at``) are accepted as sent.
    """

    event: str
    event_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    client_id: str | None = None

    model_config = ConfigDict(extra="allow")


class ClientGiftResult(BaseModel):
    status: Literal["granted", "skipped"]
    reason: str
