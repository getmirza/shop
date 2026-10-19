from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from apps.purchase.crypto import (
    CRYPTO_IPG_NAME,
    checkout_url_for_purchase,
    convert_to_crypto_amount,
    is_crypto_configured,
    is_crypto_ipg,
    map_crypto_status,
    merge_available_ipgs,
    panel_checkout_url,
    payment_from_crypto_response,
)
from utils.ipg import PaymentStatus


@pytest.fixture(autouse=True)
def enable_crypto_for_integration_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("apps.purchase.crypto.Settings.crypto_ipg_enabled", True)


def test_is_crypto_ipg() -> None:
    assert is_crypto_ipg("crypto") is True
    assert is_crypto_ipg("CRYPTO") is True
    assert is_crypto_ipg("ipg") is False


def test_map_crypto_status() -> None:
    assert map_crypto_status("PAID") is PaymentStatus.SUCCESS
    assert map_crypto_status("paid") is PaymentStatus.SUCCESS
    assert map_crypto_status("FAILED") is PaymentStatus.FAILED
    assert map_crypto_status("EXPIRED") is PaymentStatus.FAILED
    assert map_crypto_status("WAITING_PAYMENT") is PaymentStatus.PENDING
    assert map_crypto_status("PAYMENT_DETECTED") is PaymentStatus.PENDING
    assert map_crypto_status("CONFIRMING") is PaymentStatus.PENDING
    assert map_crypto_status("CREATED") is PaymentStatus.PENDING


def test_convert_usdt_passthrough() -> None:
    amount, currency = convert_to_crypto_amount(Decimal("12.5"), "USDT")
    assert amount == Decimal("12.50")
    assert currency == "USDT"


def test_convert_bnb_passthrough_keeps_small_amount() -> None:
    amount, currency = convert_to_crypto_amount(Decimal("0.00017"), "BNB")
    assert currency == "BNB"
    assert amount == Decimal("0.00017")


def test_convert_rejects_fiat_without_ipg_quote() -> None:
    with pytest.raises(BaseHTTPException) as exc:
        convert_to_crypto_amount(Decimal("2000000"), "IRR")
    assert exc.value.error_code == "unsupported_crypto_currency"


def test_convert_rejects_unknown_currency() -> None:
    with pytest.raises(BaseHTTPException) as exc:
        convert_to_crypto_amount(Decimal("1"), "EUR")
    assert exc.value.error_code == "unsupported_crypto_currency"


def test_merge_available_ipgs_appends_crypto_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.crypto_ipg_api_key", "test-key"
    )
    assert merge_available_ipgs(["ipg"]) == ["ipg", "crypto"]
    assert merge_available_ipgs(["ipg", "crypto"]) == ["ipg", "crypto"]
    assert merge_available_ipgs(None) == ["crypto"]


def test_merge_available_ipgs_skips_crypto_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("apps.purchase.crypto.Settings.crypto_ipg_api_key", "")
    assert merge_available_ipgs(["ipg"]) == ["ipg"]
    assert is_crypto_configured() is False


def test_panel_checkout_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.panel_url", "https://panel.uln.me"
    )
    assert panel_checkout_url("abc") == (
        "https://panel.uln.me/dashboard/account/billing/checkout/?purchase_id=abc"
    )


def test_checkout_url_uses_panel_when_crypto_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.panel_url", "https://panel.uln.me"
    )
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.core_url", "https://saas.uln.me"
    )
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.base_path", "/api/shop/v1"
    )
    purchase = MagicMock()
    purchase.uid = "buy-1"
    purchase.available_ipgs = ["ipg", "crypto"]
    assert checkout_url_for_purchase(purchase).endswith("purchase_id=buy-1")

    purchase.available_ipgs = ["ipg"]
    assert checkout_url_for_purchase(purchase) == (
        "https://saas.uln.me/api/shop/v1/purchases/buy-1/start"
    )


def test_payment_from_crypto_response() -> None:
    expires = datetime.now(UTC) + timedelta(minutes=30)
    payment = payment_from_crypto_response({
        "id": "pay_abc",
        "payment_url": "https://crypto.uln.me/pay/pay_abc",
        "amount": "5.00",
        "currency": "USDT",
        "network": "TRON",
        "wallet_address": "TXYZ",
        "status": "WAITING_PAYMENT",
        "expires_at": expires.isoformat(),
    })
    assert payment.uid == "pay_abc"
    assert payment.ipg == CRYPTO_IPG_NAME
    assert payment.status is PaymentStatus.PENDING
    assert payment.wallet_address == "TXYZ"
    assert payment.network == "TRON"
    assert payment.crypto_amount == Decimal("5.00")
    assert payment.crypto_currency == "USDT"


@pytest.mark.asyncio
async def test_create_crypto_payment_posts_native_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.purchase.crypto import create_crypto_payment

    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.crypto_ipg_url",
        "https://crypto.uln.me/api/crypto/v1",
    )
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.crypto_ipg_api_key", "secret-key"
    )
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.shop_public_url", "https://shop.uln.me"
    )
    monkeypatch.setattr("apps.purchase.crypto.Settings.base_path", "/api/shop/v1")

    captured: dict[str, object] = {}

    class QuoteResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "from": "IRR",
                "to": "USDT",
                "amount_in": "1000000",
                "amount_out": "1.00",
                "rate": "0.000001",
                "stale": False,
                "source": "nobitex",
            }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "id": "pay_1",
                "payment_url": "https://crypto.uln.me/pay/pay_1",
                "amount": "1.00",
                "currency": "USDT",
                "network": "TRON",
                "wallet_address": "TADDR",
                "status": "WAITING_PAYMENT",
                "expires_at": datetime.now(UTC).isoformat(),
            }

    class FakeClient:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get(
            self, path: str, params: dict[str, str] | None = None
        ) -> QuoteResponse:
            captured["quote_path"] = path
            captured["quote_params"] = params
            return QuoteResponse()

        async def post(self, path: str, *, json: dict, headers: dict) -> FakeResponse:
            captured["path"] = path
            captured["json"] = json
            captured["headers"] = headers
            return FakeResponse()

    purchase = MagicMock()
    purchase.uid = "purchase-1"
    purchase.amount = Decimal("1000000")
    purchase.currency = "IRR"

    with patch("apps.purchase.crypto.httpx.AsyncClient", return_value=FakeClient()):
        payment = await create_crypto_payment(purchase=purchase, network="TRON")

    assert captured["quote_path"] == "/rates/quote"
    assert captured["quote_params"] == {
        "from": "IRR",
        "to": "USDT",
        "amount": "1000000",
    }
    assert captured["path"] == "/payments"
    assert captured["json"]["currency"] == "USDT"
    assert captured["json"]["network"] == "TRON"
    assert captured["json"]["amount"] == "1.00"
    assert captured["json"]["callback_url"].endswith(
        "/purchases/purchase-1/crypto-callback"
    )
    assert captured["headers"]["Idempotency-Key"] == "shop-purchase-1-TRON-USDT"
    assert payment.wallet_address == "TADDR"
    assert payment.status is PaymentStatus.PENDING


@pytest.mark.asyncio
async def test_get_crypto_payment_maps_paid() -> None:
    from apps.purchase.crypto import get_crypto_payment

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "id": "pay_1",
                "payment_url": "https://crypto.uln.me/pay/pay_1",
                "amount": "1.00",
                "currency": "USDT",
                "network": "TRON",
                "wallet_address": "TADDR",
                "status": "PAID",
                "expires_at": datetime.now(UTC).isoformat(),
                "tx_hash": "0xabc",
            }

    class FakeClient:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get(self, path: str) -> FakeResponse:
            assert path == "/payments/pay_1"
            return FakeResponse()

    with (
        patch(
            "apps.purchase.crypto.Settings.crypto_ipg_url",
            "https://crypto.uln.me/api/crypto/v1",
        ),
        patch("apps.purchase.crypto.Settings.crypto_ipg_api_key", "secret-key"),
        patch("apps.purchase.crypto.httpx.AsyncClient", return_value=FakeClient()),
    ):
        payment = await get_crypto_payment("pay_1")

    assert payment.status is PaymentStatus.SUCCESS
    assert payment.uid == "pay_1"


@pytest.mark.asyncio
async def test_create_crypto_payment_requires_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.purchase.crypto import create_crypto_payment

    monkeypatch.setattr("apps.purchase.crypto.Settings.crypto_ipg_api_key", "")
    with pytest.raises(BaseHTTPException) as exc:
        await create_crypto_payment(purchase=MagicMock(), network="TRON")
    assert exc.value.error_code == "crypto_not_configured"


@pytest.mark.asyncio
async def test_create_crypto_payment_propagates_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.purchase.crypto import create_crypto_payment

    monkeypatch.setattr("apps.purchase.crypto.Settings.crypto_ipg_api_key", "k")
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.crypto_ipg_url",
        "https://crypto.uln.me/api/crypto/v1",
    )
    monkeypatch.setattr(
        "apps.purchase.crypto.Settings.shop_public_url", "https://shop.uln.me"
    )

    class FakeResponse:
        def raise_for_status(self) -> None:
            raise httpx.HTTPStatusError(
                "bad", request=MagicMock(), response=MagicMock(status_code=401)
            )

    class FakeClient:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def post(self, *args: object, **kwargs: object) -> FakeResponse:
            return FakeResponse()

    purchase = MagicMock()
    purchase.uid = "p1"
    purchase.amount = Decimal("1")
    purchase.currency = "USDT"

    with (
        patch("apps.purchase.crypto.httpx.AsyncClient", return_value=FakeClient()),
        pytest.raises(BaseHTTPException) as exc,
    ):
        await create_crypto_payment(purchase=purchase, network="TRON")
    assert exc.value.error_code == "crypto_ipg_error"
