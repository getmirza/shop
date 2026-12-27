from fastapi import Header, Request
from fastapi_mongo_base.errors.status import ForbiddenError
from fastapi_mongo_base.utils import usso_routes
from fastapi_mongo_base.utils.usso.principals import (
    is_service_request,
    is_service_user,
)
from usso import authorization

from . import client_gifts, services, webhooks
from .budget import REFERRAL_CAMPAIGN, set_cap
from .models import GiftCode, RewardSettings
from .schemas import (
    ClientGiftResult,
    GiftCodeCreateSchema,
    GiftCodeRedeemSchema,
    GiftCodeSchema,
    RedeemResult,
    RewardSettingsSchema,
    RewardSettingsUpdateSchema,
    SignupGiftRequest,
    SignupGiftResult,
    USSOClientWebhookSchema,
    USSOReferWebhookSchema,
    USSOUserWebhookSchema,
)


class RewardsRouter(usso_routes.AbstractTenantUSSORouter):
    model = GiftCode
    schema = GiftCodeSchema
    resource = "reward"

    def config_routes(self, **kwargs: object) -> None:
        self.router.add_api_route(
            "/gift-codes",
            self.create_gift_code,
            methods=["POST"],
            response_model=GiftCodeSchema,
            status_code=201,
        )
        self.router.add_api_route(
            "/gift-codes/redeem",
            self.redeem_gift_code,
            methods=["POST"],
            response_model=RedeemResult,
        )
        self.router.add_api_route(
            "/signup-gifts",
            self.grant_signup_gift,
            methods=["POST"],
            response_model=SignupGiftResult,
        )
        self.router.add_api_route(
            "/settings",
            self.get_reward_settings,
            methods=["GET"],
            response_model=RewardSettingsSchema,
        )
        self.router.add_api_route(
            "/settings",
            self.update_reward_settings,
            methods=["PATCH"],
            response_model=RewardSettingsSchema,
        )
        self.router.add_api_route(
            "/webhooks/usso-refer",
            self.receive_usso_referral,
            methods=["POST"],
            status_code=204,
        )
        self.router.add_api_route(
            "/webhooks/usso-signup",
            self.receive_usso_signup,
            methods=["POST"],
            status_code=204,
        )
        self.router.add_api_route(
            "/webhooks/usso-client",
            self.receive_usso_client,
            methods=["POST"],
            response_model=ClientGiftResult,
        )

    async def create_gift_code(
        self,
        request: Request,
        data: GiftCodeCreateSchema,
    ) -> GiftCode:
        user = await self.get_user(request)
        await self.authorize(action="admin", user=user, filter_data=None)
        gift_code = GiftCode(
            tenant_id=user.tenant_id,
            created_by=user.user_id,
            **data.model_dump(),
        )
        await gift_code.save()
        return gift_code

    async def redeem_gift_code(
        self,
        request: Request,
        data: GiftCodeRedeemSchema,
    ) -> RedeemResult:
        user = await self.get_user(request)
        if not (is_service_request(request) or is_service_user(user)):
            raise ForbiddenError()
        await self.authorize(
            action="create",
            user=user,
            filter_data={"user_id": data.redeeming_user_id},
        )
        return await services.redeem_gift_code(
            tenant_id=user.tenant_id,
            code=data.code,
            redeeming_user_id=data.redeeming_user_id,
            workspace_id=data.workspace_id,
        )

    async def grant_signup_gift(
        self,
        request: Request,
        data: SignupGiftRequest,
    ) -> SignupGiftResult:
        """
        Give the signup gift to an account a service created.

        USSO announces a new account only after a login it verified itself.
        The bot makes accounts from a messenger id, with no such login, so
        those accounts never got the gift; the bot asks for it here instead.
        The user is told as for any signup gift (in the app and by the bot).

        Only a caller holding the ``create`` scope may ask. The owner rule of
        ``authorize`` is left out on purpose: with it a signed-in user could
        ask for their own gift without the verified login USSO waits for.
        """
        user = await self.get_user(request)
        if not authorization.check_access(
            user_scopes=user.scopes or [],
            resource_path=self.resource_path,
            action="create",
            filters={"user_id": data.user_id},
        ):
            raise ForbiddenError()
        gift = await webhooks.grant_signup_reward(
            user.tenant_id,
            USSOUserWebhookSchema(tenant_id=user.tenant_id, user_id=data.user_id),
        )
        if gift is None:
            return SignupGiftResult(granted=False)
        return SignupGiftResult(granted=True, coins=gift[0], days=gift[1])

    async def get_reward_settings(self, request: Request) -> RewardSettings:
        user = await self.get_user(request)
        await self.authorize(action="admin", user=user, filter_data=None)
        return await RewardSettings.get_or_create(user.tenant_id)

    async def update_reward_settings(
        self,
        request: Request,
        data: RewardSettingsUpdateSchema,
    ) -> RewardSettings:
        user = await self.get_user(request)
        await self.authorize(action="admin", user=user, filter_data=None)
        settings = await RewardSettings.get_or_create(user.tenant_id)
        changes = data.model_dump(exclude_none=True, exclude_unset=True)
        budget = changes.pop("referral_budget_coins", None)
        if budget is not None:
            await set_cap(user.tenant_id, REFERRAL_CAMPAIGN, budget)
        for field, value in changes.items():
            setattr(settings, field, value)
        await settings.save()
        return settings

    async def receive_usso_referral(
        self,
        data: USSOReferWebhookSchema,
        x_webhook_secret: str | None = Header(
            default=None,
            alias="X-Webhook-Secret",
        ),
    ) -> None:
        # USSO is configured per tenant to send this custom shared-secret header.
        webhooks.verify_usso_webhook_secret(x_webhook_secret)
        await webhooks.grant_referral_reward(data.tenant_id, data)

    async def receive_usso_signup(
        self,
        data: USSOUserWebhookSchema,
        x_webhook_secret: str | None = Header(
            default=None,
            alias="X-Webhook-Secret",
        ),
    ) -> None:
        webhooks.verify_usso_webhook_secret(x_webhook_secret)
        await webhooks.grant_signup_reward(data.tenant_id, data)

    async def receive_usso_client(
        self,
        data: USSOClientWebhookSchema,
        x_webhook_secret: str | None = Header(
            default=None,
            alias="X-Webhook-Secret",
        ),
    ) -> ClientGiftResult:
        webhooks.verify_usso_webhook_secret(x_webhook_secret)
        return await client_gifts.grant_client_gift(data)


router = RewardsRouter(prefix="/rewards").router
