from html import escape

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from fastapi_mongo_base.utils import usso_routes
from pydantic import BaseModel, Field

from apps.basket.models import Basket

from . import services


class PurchaseRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=100)


class CreditRequest(BaseModel):
    minutes: int = Field(ge=1, le=100_000)


class CreditQuote(BaseModel):
    minutes: int
    price_irr: int


class PurchaseLink(BaseModel):
    redirect_url: str
    purchase_id: str | None = None


class KeyboardRouter(usso_routes.AbstractTenantUSSORouter):
    """
    Keyboard packages bought on the site (site build of the app).

    ``POST /keyboard/purchases`` gives the payment gateway link of one package;
    the app opens it in the browser.
    """

    model = Basket
    schema = PurchaseLink

    def config_routes(self, **kwargs: object) -> None:
        self.router.add_api_route(
            "/purchases",
            self.purchase,
            methods=["POST"],
            response_model=PurchaseLink,
        )
        self.router.add_api_route(
            "/credit-quote",
            self.credit_quote,
            methods=["GET"],
            response_model=CreditQuote,
        )
        self.router.add_api_route(
            "/credit-purchases",
            self.credit_purchase,
            methods=["POST"],
            response_model=PurchaseLink,
        )

    async def purchase(self, request: Request, data: PurchaseRequest) -> PurchaseLink:
        user = await self.get_user(request)
        url, purchase_id = await services.start_purchase(
            tenant_id=user.tenant_id, user_id=user.user_id, sku=data.sku
        )
        return PurchaseLink(redirect_url=url, purchase_id=purchase_id)

    async def credit_quote(
        self, request: Request, minutes: int = Query(ge=1)
    ) -> CreditQuote:
        await self.get_user(request)
        price = await services.credit_price_irr(minutes)
        return CreditQuote(minutes=minutes, price_irr=int(price))

    async def credit_purchase(
        self, request: Request, data: CreditRequest
    ) -> PurchaseLink:
        user = await self.get_user(request)
        url, purchase_id, _ = await services.start_credit_purchase(
            tenant_id=user.tenant_id, user_id=user.user_id, minutes=data.minutes
        )
        return PurchaseLink(redirect_url=url, purchase_id=purchase_id)


router = KeyboardRouter(prefix="/keyboard", tags=["keyboard"]).router

# The gateway's return page: no sign-in (the browser has none), shows only
# what the query says; the app reads the real hours left itself.
public_router = APIRouter()

# The keyboard app's own link (its sign-in return scheme): opens its settings,
# where the hours left are shown.
APP_LINK = "app.getmirza.keyboard:/paid"

PAGE = """<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>میرزا: {title}</title>
<style>
body{{font-family:Vazirmatn,Tahoma,sans-serif;background:#f6f7fb;color:#1c1c28;
margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center;
padding:16px;box-sizing:border-box}}
main{{background:#fff;border-radius:16px;padding:28px 22px;max-width:420px;
width:100%;text-align:center;box-shadow:0 2px 12px rgba(0,0,0,.06)}}
h1{{font-size:1.3rem;margin:0 0 12px}}
p{{line-height:1.9;margin:0 0 20px;color:#4a4a5a}}
a{{display:block;background:#4f46e5;color:#fff;text-decoration:none;
border-radius:12px;padding:14px;font-weight:bold}}
</style></head>
<body><main><h1>{title}</h1><p>{text}</p>
<a href="{link}">بازگشت به کیبورد میرزا</a></main></body></html>"""


@public_router.get(
    services.RETURN_PATH,
    response_class=HTMLResponse,
    tags=["keyboard"],
    include_in_schema=False,
)
async def paid_page(status: str | None = Query(None, max_length=20)) -> HTMLResponse:
    if status == "SUCCESS":
        title = "پرداخت انجام شد"
        text = (
            "بستهٔ شما تا چند دقیقهٔ دیگر به حسابتان اضافه می‌شود. "
            "به کیبورد برگردید تا ساعت‌های باقی‌مانده را ببینید."
        )
    elif status in ("INIT", "PENDING"):
        title = "پرداخت هنوز قطعی نشده"
        text = (
            "اگر پولی از حسابتان کم شده، چند دقیقهٔ دیگر بسته به حسابتان اضافه می‌شود. "
            "اگر نشد، پولتان به حسابتان برمی‌گردد."
        )
    else:
        title = "پرداخت انجام نشد"
        text = (
            "اگر پولی از حسابتان کم شده، تا چند دقیقهٔ دیگر بسته اضافه می‌شود "
            "یا پول به حسابتان برمی‌گردد. می‌توانید از کیبورد دوباره خرید کنید."
        )
    return HTMLResponse(
        PAGE.format(title=escape(title), text=escape(text), link=APP_LINK)
    )
