"""Tell the bot a purchase made from a bot chat was charged."""

import logging
import re
from decimal import Decimal
from urllib.parse import urlparse

import httpx

from server.config import Settings

logger = logging.getLogger(__name__)

_BOT_HOSTS = {
    "t.me": "telegram",
    "telegram.me": "telegram",
    "ble.ir": "bale",
    "bale.ai": "bale",
}
_BOT_NAME = re.compile(r"^[A-Za-z0-9_]{3,64}$")


def bot_target(callback_url: str | None) -> tuple[str, str] | None:
    """``(platform, bot_name)`` when the basket came back to a bot chat."""
    parsed = urlparse(callback_url or "")
    platform = _BOT_HOSTS.get((parsed.hostname or "").lower())
    name = parsed.path.strip("/").split("/")[0]
    if platform is None or not _BOT_NAME.match(name):
        return None
    return platform, name


def charged_coins(basket: object) -> Decimal:
    total = Decimal(0)
    for item in basket.items.values():
        for bundle in item.bundles or []:
            if isinstance(bundle, dict) and bundle.get("asset") == "coin":
                total += Decimal(str(bundle["quota"])) * item.quantity
    return total


async def notify_bot_charged(basket: object) -> None:
    """Best effort: the payment is already done, so a failure is only logged."""
    target = bot_target(basket.callback_url)
    if target is None:
        return
    if not Settings.bot_webhook_api_key:
        logger.warning("BOT_WEBHOOK_API_KEY is not set; bot not notified")
        return
    platform, bot_name = target
    payload = {
        "user_id": basket.user_id,
        "workspace_id": basket.workspace_id,
        "platform": platform,
        "bot_name": bot_name,
        "purchase_id": basket.purchase_id,
        "coins": format(charged_coins(basket), "f"),
    }
    try:
        async with httpx.AsyncClient(
            base_url=Settings.bot_base_url.rstrip("/"),
            headers={"x-api-key": Settings.bot_webhook_api_key},
            timeout=10,
        ) as client:
            response = await client.post("/billing/purchase-charged", json=payload)
            response.raise_for_status()
    except httpx.HTTPError:
        logger.exception(
            "Could not notify the bot about purchase %s", basket.purchase_id
        )


def _item_quantity(quantity: Decimal) -> str:
    text = format(Decimal(quantity), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


async def _post_owner_notice(payload: dict[str, object], purchase_id: str) -> None:
    """Best effort: the payment is already done, so a failure is only logged."""
    if not Settings.bot_webhook_api_key:
        logger.warning("BOT_WEBHOOK_API_KEY is not set; owner not notified")
        return
    try:
        async with httpx.AsyncClient(
            base_url=Settings.bot_base_url.rstrip("/"),
            headers={"x-api-key": Settings.bot_webhook_api_key},
            timeout=10,
        ) as client:
            response = await client.post("/billing/owner-payment-notice", json=payload)
            response.raise_for_status()
    except Exception:
        logger.exception("Could not notify the owner about payment %s", purchase_id)


async def notify_owner_payment(basket: object) -> None:
    """Tell the owner who paid, how much and for what (paid baskets only)."""
    if Decimal(basket.amount) <= 0:
        return
    purchase_id = basket.purchase_id or basket.uid
    await _post_owner_notice(
        {
            "user_id": basket.user_id,
            "purchase_id": purchase_id,
            "amount": format(Decimal(basket.amount), "f"),
            "currency": str(basket.currency),
            "items": [
                {"name": item.name, "quantity": _item_quantity(item.quantity)}
                for item in basket.items.values()
            ],
        },
        purchase_id,
    )


async def notify_owner_store_payment(
    *,
    source: str,
    user_id: str,
    purchase_id: str,
    item_name: str,
    amount: Decimal | None = None,
) -> None:
    """
    Tell the owner about a Bazaar or Myket purchase.

    ``source`` is the store's Persian name. ``amount`` is in rials; ``None``
    when the store's price is not known (Myket coin packs).
    """
    await _post_owner_notice(
        {
            "user_id": user_id,
            "purchase_id": purchase_id,
            "amount": "" if amount is None else format(amount, "f"),
            "currency": "IRR",
            "source": source,
            "items": [{"name": item_name, "quantity": "1"}],
        },
        purchase_id,
    )
