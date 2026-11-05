import logging
from decimal import Decimal

import httpx
from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi_mongo_base.core.exceptions import BaseHTTPException
from fastapi_mongo_base.errors.status import ForbiddenError
from fastapi_mongo_base.utils import usso_routes
from usso import UserData, authorization

from apps.tenant.models import Tenant
from server.config import Settings
from utils.accounting import AccountingClient
from utils.currency import Currency
from utils.ownership import find_owned
from utils.phone import gateway_mobile
from utils.schemas import CryptoPaymentView, RedirectUrlSchema
from utils.texttools import add_query_params
from utils.tracing import adopt_trace_id, stamp_meta
from utils.usso import fetch_user_phone, get_usso
from utils.wallets import get_wallets

from .crypto import is_crypto_ipg, merge_available_ipgs
from .models import Purchase
from .schemas import (
    PurchaseCreateSchema,
    PurchaseRetrieveSchema,
    PurchaseSchema,
    PurchaseStatus,
)
from .services import (
    create_proposal,
    fulfill_paid_purchase,
    refresh_crypto_tries,
    start_purchase,
    verify_purchase,
)
from .settlement import SOURCE_CALLBACK, settle_purchase, uses_legacy_settlement


def require_ipg_payment_create_scope(user: UserData) -> None:
    if not authorization.check_access(
        user_scopes=user.scopes or [],
        resource_path="finance/ipg/payment",
        action="create",
    ):
        raise ForbiddenError(
            detail="User is not authorized to create finance/ipg/payment"
        )


async def basket_return_url(purchase: Purchase) -> str | None:
    """The callback the buyer's basket was created with, if there is one."""
    if not purchase.basket_id:
        return None
    from apps.basket.models import Basket

    basket = await Basket.get_item(
        uid=purchase.basket_id,
        tenant_id=purchase.tenant_id,
        user_id=purchase.user_id,
    )
    return basket.callback_url if basket else None


class PurchaseRouter(usso_routes.AbstractTenantUSSORouter):
    model = Purchase
    schema = PurchaseSchema

    def get_user_or_none(self, request: Request, **kwargs: object) -> UserData | None:
        usso = get_usso(raise_exception=False)
        return usso(request)

    def config_schemas(self, schema: type, **kwargs: object) -> None:
        super().config_schemas(schema)
        self.create_request_schema = PurchaseCreateSchema
        self.retrieve_response_schema = PurchaseRetrieveSchema

    def config_routes(self, **kwargs: object) -> None:
        super().config_routes(update_route=False, delete_route=False, **kwargs)
        self.router.add_api_route(
            "/start",
            self.start_direct_purchase,
            methods=["GET"],
            # response_model=self.retrieve_response_schema,
        )
        self.router.add_api_route(
            "/{uid}/start",
            self.start_purchase,
            methods=["GET"],
            # response_model=self.retrieve_response_schema,
        )
        self.router.add_api_route(
            "/{uid}/start",
            self.start_purchase_url,
            methods=["POST"],
            response_model=RedirectUrlSchema,
        )
        self.router.add_api_route(
            "/{uid}/verify",
            self.verify_purchase,
            methods=["GET"],
            response_model=None,
        )
        self.router.add_api_route(
            "/{uid}/verify",
            self.verify_purchase,
            methods=["POST"],
            response_model=None,
        )
        self.router.add_api_route(
            "/{uid}/crypto-callback",
            self.crypto_callback,
            methods=["POST"],
        )

    async def retrieve_item(self, request: Request, uid: str) -> PurchaseRetrieveSchema:
        user = await self.get_user(request)
        # Only the buyer (or a shop support/admin scope) sees a purchase. The
        # shareable pay link is /purchases/{uid}/start, which needs no read.
        item: Purchase = await find_owned(self, Purchase, user, uid, "read")
        item = await refresh_crypto_tries(item)
        if user.user_id:
            async with AccountingClient(user.tenant_id) as client:
                await client.get_token("read:finance/accounting/wallet")
                wallets = await get_wallets(
                    client,
                    workspace_id=getattr(user, "workspace_id", None),
                    user_id=user.user_id,
                )
        else:
            wallets = None
        return self.retrieve_response_schema(
            **item.model_dump(),
            ipgs=merge_available_ipgs(item.available_ipgs),
            wallets=wallets,
            return_url=await basket_return_url(item),
        )

    async def create_item(
        self, request: Request, data: PurchaseCreateSchema
    ) -> PurchaseSchema:
        user = await self.get_user(request)
        tenant = await Tenant.get_by_tenant_id(user.tenant_id)

        if "currency" not in data.model_fields_set:
            data.currency = Currency(Settings.currency)

        if not data.available_ipgs:
            data.available_ipgs = tenant.ipgs
        data.available_ipgs = merge_available_ipgs(data.available_ipgs)

        if data.user_id:
            await self.authorize(
                action="create",
                user=user,
                filter_data=data.model_dump(exclude_none=True),
            )

        if data.basket_id:
            # A basket is paid only through its own checkout purchase (created
            # server side with the basket's price). A client-chosen basket_id
            # would let a cheap purchase claim an expensive basket.
            logging.warning(
                "ignoring client basket_id on purchase create basket=%s",
                data.basket_id,
            )
        item = Purchase(
            tenant_id=user.tenant_id,
            user_id=data.user_id or user.user_id,
            meta_data=stamp_meta()
            or None,  # lets the payment callback resume this trace
            **data.model_dump(exclude=["user_id", "basket_id"]),
        )  # type: ignore[missing-argument]
        await item.save()
        return item

        # return await super().create_item(request, item.model_dump())

    async def start_direct_purchase(
        self,
        request: Request,
        wallet_id: str,
        amount: Decimal,
        description: str,
        user_id: str,
        callback_url: str,
    ) -> dict:
        purchase: Purchase = await self.create_item(
            request,
            PurchaseCreateSchema(
                user_id=user_id,
                wallet_id=wallet_id,
                amount=amount,
                description=description,
                callback_url=callback_url,
            ),
        )
        return await self.start_purchase(request, purchase.uid)

    async def start_purchase_url(
        self,
        request: Request,
        uid: str,
        ipg: str | None = None,
        amount: Decimal | None = None,
        network: str | None = None,
    ) -> RedirectUrlSchema:
        user = await self.get_user(request)
        require_ipg_payment_create_scope(user)
        return await self._start_purchase_url(request, uid, ipg, amount, network, user)

    async def _start_purchase_url(
        self,
        request: Request,
        uid: str,
        ipg: str | None,
        amount: Decimal | None,
        network: str | None,
        user: UserData | None,
    ) -> RedirectUrlSchema:
        item = await self.model.get_by_uid(uid)

        if ipg is None:
            candidates = merge_available_ipgs(item.available_ipgs)
            if not candidates:
                raise BaseHTTPException(
                    503, "payment_method_unavailable", "No payment method is available"
                )
        else:
            candidates = [ipg]

        phone = gateway_mobile(user.phone if user else None) or gateway_mobile(
            await fetch_user_phone(request, item.user_id)
        )
        # With no gateway chosen, a gateway that cannot create the payment (not
        # activated, down) must not stop the buyer: the next one is tried.
        for index, ipg in enumerate(candidates):
            try:
                start_data = await start_purchase(
                    purchase=item,
                    tenant_id=item.tenant_id,
                    ipg=ipg,
                    amount=amount,
                    user_id=item.user_id,
                    phone=phone,
                    network=network,
                )
                break
            except (BaseHTTPException, httpx.HTTPError) as error:
                status = getattr(error, "status_code", None) or 0
                gateway_down = isinstance(error, httpx.HTTPError) or status >= 500
                if not gateway_down or index == len(candidates) - 1:
                    raise
                logging.warning(
                    "gateway %s could not start purchase %s, trying %s: %s",
                    ipg,
                    item.uid,
                    candidates[index + 1],
                    error,
                )

        if start_data["status"]:
            crypto_payload = start_data.get("crypto")
            return RedirectUrlSchema(
                redirect_url=start_data["url"],
                purchase_id=item.uid,
                ipgs=merge_available_ipgs(item.available_ipgs),
                ipg=str(start_data.get("ipg") or ipg),
                crypto=(
                    CryptoPaymentView.model_validate(crypto_payload)
                    if crypto_payload
                    else None
                ),
            )

        error = start_data.pop("error")
        raise BaseHTTPException(status_code=400, error=error, **start_data)

    async def start_purchase(
        self,
        request: Request,
        uid: str,
        ipg: str | None = None,
        amount: Decimal | None = None,
        network: str | None = None,
    ) -> RedirectResponse:
        # The shareable pay link: the purchase id alone identifies the payment,
        # so anyone holding it can pay without signing in. The price, owner and
        # gateway list come from the stored purchase, never from the request.
        redirect_dict = await self._start_purchase_url(
            request,
            uid,
            ipg,
            None,
            network,
            self.get_user_or_none(request),
        )
        return RedirectResponse(url=redirect_dict.redirect_url)

    async def verify_purchase(
        self,
        request: Request,
        uid: str,
    ) -> object:
        item: Purchase = await self.model.get_by_uid(uid)
        # The gateway redirect cannot send X-Trace-ID: continue the purchase's trace.
        adopt_trace_id((item.meta_data or {}).get("trace_id"))

        if uses_legacy_settlement(item):
            purchase = await self._verify_legacy(item)
        else:
            # Same path as the reconciler: success, ledger and delivery happen
            # exactly once whichever of the two gets there first.
            purchase = await settle_purchase(item, source=SOURCE_CALLBACK)

        accept = request.headers.get("accept", "")
        if "application/json" in accept and "text/html" not in accept:
            return purchase

        target = purchase.callback_url
        if purchase.status != PurchaseStatus.SUCCESS:
            # The basket's validate link only accepts a paid purchase: send an
            # unpaid (failed or still pending) buyer straight back to where the
            # basket was started from, with the purchase status.
            target = await basket_return_url(purchase) or target
        purchase_redirect_url = add_query_params(
            target,
            {"purchase_id": purchase.uid, "status": purchase.status.value},
        )
        return RedirectResponse(url=purchase_redirect_url, status_code=303)

    async def _verify_legacy(self, item: Purchase) -> Purchase:
        """Free, crypto and other-gateway purchases: the pre-reconciler path."""
        purchase_status = item.status
        purchase: Purchase = await verify_purchase(
            tenant_id=item.tenant_id, purchase=item
        )
        if purchase.status == PurchaseStatus.SUCCESS:
            if purchase_status == PurchaseStatus.PENDING:
                if is_crypto_ipg(
                    next(
                        (
                            trial.ipg
                            for trial in purchase.tries.values()
                            if trial.status == PurchaseStatus.SUCCESS
                        ),
                        "",
                    )
                ):
                    await fulfill_paid_purchase(purchase)
                else:
                    await create_proposal(purchase)
            else:
                logging.info("purchase was not pending %s", purchase_status)
        return purchase

    async def crypto_callback(self, uid: str, request: Request) -> dict[str, str]:
        from apps.purchase.crypto import handle_crypto_callback

        payload: dict[str, object] = {}
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if isinstance(body, dict):
            payload = body
        purchase = await handle_crypto_callback(uid, payload)
        return {"status": purchase.status.value, "purchase_id": purchase.uid}


router = PurchaseRouter().router
