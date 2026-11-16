"""
Cafe Bazaar developer API: the state of a subscription purchase.

``GET {base}/applications/{package}/subscriptions/{sku}/purchases/{token}/``
with the app's Pishkhan API token in the ``CAFEBAZAAR-PISHKHAN-API-SECRET``
header (developers.cafebazaar.ir, in-app-billing/api/subscription and
setting-up-new). The token is per app; it comes only from the environment.

Only ``404 not_found`` means "no such purchase". Bazaar returns expired
subscriptions too, so the caller compares ``validUntilTimestampMsec`` with
the time. The method answers only for the first token of a subscription,
which is the one stored.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from server.config import Settings

logger = logging.getLogger("shop.bazaar")

TIMEOUT_SECONDS = 10.0


class NotConfiguredError(Exception):
    """No Pishkhan API token: purchases cannot be checked."""


class PurchaseNotFoundError(Exception):
    """Bazaar says the purchase does not exist (``not_found``)."""


class BazaarUnavailableError(Exception):
    """No clear answer (network, 5xx, another 4xx): try again later."""


@dataclass(frozen=True)
class SubscriptionState:
    valid_until: datetime
    initiated_at: datetime | None
    auto_renewing: bool
    linked_token: str | None


def _when(msec: object) -> datetime | None:
    if not isinstance(msec, int | float) or msec <= 0:
        return None
    return datetime.fromtimestamp(msec / 1000, tz=UTC)


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS)


def configured() -> bool:
    return bool(Settings.bazaar_api_secret)


async def subscription(sku: str, token: str) -> SubscriptionState:
    """Ask Bazaar about one subscription purchase."""
    if not configured():
        raise NotConfiguredError
    url = (
        f"{Settings.bazaar_api_base.rstrip('/')}/applications/"
        f"{quote(Settings.bazaar_package_name, safe='')}/subscriptions/"
        f"{quote(sku, safe='')}/purchases/{quote(token, safe='')}/"
    )
    headers = {"CAFEBAZAAR-PISHKHAN-API-SECRET": Settings.bazaar_api_secret}
    try:
        async with _http() as client:
            response = await client.get(url, headers=headers)
    except httpx.HTTPError as error:
        raise BazaarUnavailableError(type(error).__name__) from error
    if response.status_code == httpx.codes.NOT_FOUND:
        error = _error_code(response)
        if error == "not_found":
            raise PurchaseNotFoundError
        raise BazaarUnavailableError(f"404 {error}")
    if response.status_code != httpx.codes.OK:
        raise BazaarUnavailableError(f"{response.status_code} {_error_code(response)}")
    try:
        body = response.json()
    except ValueError as error:
        raise BazaarUnavailableError("unreadable answer") from error
    if not isinstance(body, dict):
        raise BazaarUnavailableError("answer is not an object")
    valid_until = _when(body.get("validUntilTimestampMsec"))
    if valid_until is None:
        raise BazaarUnavailableError("no validUntilTimestampMsec")
    return SubscriptionState(
        valid_until=valid_until,
        initiated_at=_when(body.get("initiationTimestampMsec")),
        auto_renewing=bool(body.get("autoRenewing")),
        linked_token=body.get("linkedSubscriptionToken") or None,
    )


def _error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
        return str(body.get("error") or "") if isinstance(body, dict) else ""
    except ValueError:
        return ""
