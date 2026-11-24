"""FastAPI server configuration."""

import dataclasses
import json
import os
from pathlib import Path
from typing import ClassVar

import dotenv
from fastapi_mongo_base.core import config

from apps.bazaar.catalog import PLANS
from apps.keyboard.coins import COIN_PACKS

dotenv.load_dotenv()


def _myket_sku_map() -> dict[str, str]:
    raw = os.getenv("MYKET_SKU_MAP", "").strip()
    if not raw:
        return {sku: sku for sku in (*PLANS, *COIN_PACKS)}
    # A wrong map would sell the wrong hours: refuse to start instead of guessing.
    configured = json.loads(raw)
    if not isinstance(configured, dict) or not all(
        isinstance(key, str) and (value in PLANS or value in COIN_PACKS)
        for key, value in configured.items()
    ):
        raise ValueError("MYKET_SKU_MAP must map Myket SKUs to catalog SKUs")
    return configured


@dataclasses.dataclass
class Settings(config.Settings):
    """Server config settings."""

    base_dir: Path = Path(__file__).resolve().parent.parent
    base_path: str = "/api/shop/v1"
    core_url: str = os.getenv("CORE_URL", "https://getmirza.ir")
    usso_webhook_secret: str = os.getenv("USSO_WEBHOOK_SECRET", "")
    # Default referral rewards (coins); per-tenant RewardSettings can override.
    referral_invitee_coins: str = os.getenv("REFERRAL_INVITEE_COINS", "50")
    referral_referrer_coins: str = os.getenv("REFERRAL_REFERRER_COINS", "50")
    referral_days: str = os.getenv("REFERRAL_DAYS", "14")
    # Gift for every newly activated account.
    signup_coins: str = os.getenv("SIGNUP_COINS", "50")
    signup_days: str = os.getenv("SIGNUP_DAYS", "14")
    notification_url: str = os.getenv(
        "NOTIFICATION_URL", "https://getmirza.ir/api/notification/v1"
    )

    coverage_dir: Path = base_dir / "htmlcov"
    currency: str = "IRR"
    shop_public_url: str = os.getenv("SHOP_PUBLIC_URL", "https://getmirza.ir")
    panel_url: str = os.getenv("PANEL_URL", "https://getmirza.ir")
    crypto_ipg_url: str = os.getenv(
        "CRYPTO_IPG_URL", "https://getmirza.ir/api/crypto/v1"
    )
    crypto_ipg_api_key: str = os.getenv("CRYPTO_IPG_API_KEY", "")
    crypto_ipg_enabled: bool = os.getenv("CRYPTO_IPG_ENABLED", "false").lower() in {
        "1",
        "true",
        "yes",
    }
    jibit_ipg_enabled: bool = os.getenv("JIBIT_IPG_ENABLED", "false").lower() in {
        "1",
        "true",
        "yes",
    }
    payping_ipg_internal_url: str = os.getenv(
        "PAYPING_IPG_INTERNAL_URL", "http://payping:8000/api/payping/v1/payments"
    )
    zibal_ipg_internal_url: str = os.getenv(
        "ZIBAL_IPG_INTERNAL_URL", "http://zibal:8000/api/zibal/v1/payments"
    )
    crypto_default_network: str = os.getenv("CRYPTO_DEFAULT_NETWORK", "TRON")
    # Provisional list price: 1 coin = 1 US cent. FX conversion lives in crypto-ipg.
    coin_usd: str = os.getenv("COIN_USD", "0.01")
    # Internal bot API that sends the "charged" message after a bot purchase.
    bot_base_url: str = os.getenv(
        "BOT_BASE_URL", "http://mirza-bot-app-1:8000/api/bot/v1"
    )
    bot_webhook_api_key: str = os.getenv("BOT_WEBHOOK_API_KEY", "")
    # Tenant whose active products are exposed on the public catalog endpoint.
    shop_public_tenant: str = os.getenv("SHOP_PUBLIC_TENANT", "")
    # Accounting treasury wallet that funds the buyer's top-up for a gateway
    # payment (a per-tenant ``Tenant.treasury_wallet_id`` takes precedence).
    shop_treasury_wallet_id: str = os.getenv("SHOP_TREASURY_WALLET_ID", "")
    # Cafe Bazaar subscriptions (apps/bazaar). The Pishkhan API token is a
    # secret: it comes only from the environment.
    bazaar_api_base: str = os.getenv(
        "BAZAAR_API_BASE", "https://pardakht.cafebazaar.ir/devapi/v2/api"
    )
    bazaar_package_name: str = os.getenv("BAZAAR_PACKAGE_NAME", "app.getmirza.keyboard")
    bazaar_api_secret: str = os.getenv("BAZAAR_PISHKHAN_API_SECRET", "")
    bazaar_renewal_enabled: bool = os.getenv(
        "BAZAAR_RENEWAL_ENABLED", "true"
    ).lower() in {"1", "true", "yes"}
    bazaar_renewal_interval_seconds: int = int(
        os.getenv("BAZAAR_RENEWAL_INTERVAL_SECONDS", "300")
    )
    # Myket consumable keyboard packs (apps/myket). The access token is a
    # server-only secret.
    myket_api_base: str = os.getenv(
        "MYKET_API_BASE", "https://developer.myket.ir/api/partners"
    )
    myket_package_name: str = os.getenv("MYKET_PACKAGE_NAME", "app.getmirza.keyboard")
    myket_access_token: str = os.getenv("MYKET_ACCESS_TOKEN", "")
    myket_sku_map: ClassVar[dict[str, str]] = _myket_sku_map()
    # Payment reconciler: settles purchases whose payer never came back.
    reconciler_enabled: bool = os.getenv("SHOP_RECONCILER_ENABLED", "true").lower() in {
        "1",
        "true",
        "yes",
    }
    reconciler_interval_seconds: float = float(
        os.getenv("SHOP_RECONCILER_INTERVAL_SECONDS", "60")
    )
    # Leave a payment to its callback for this long before asking the gateway.
    reconciler_min_age_minutes: float = float(
        os.getenv("SHOP_RECONCILER_MIN_AGE_MINUTES", "10")
    )
    # Only purchases created within this window are reconciled automatically.
    reconciler_lookback_days: float = float(
        os.getenv("SHOP_RECONCILER_LOOKBACK_DAYS", "30")
    )
    # An open purchase still unresolved after this long is flagged for review.
    reconciler_review_after_hours: float = float(
        os.getenv("SHOP_RECONCILER_REVIEW_AFTER_HOURS", "24")
    )
    reconciler_batch_size: int = int(os.getenv("SHOP_RECONCILER_BATCH_SIZE", "50"))

    @classmethod
    def get_log_config(cls, console_level: str = "INFO", **kwargs: object) -> dict:
        log_config = {
            "formatters": {
                "standard": {
                    "format": "[{levelname} {name} : {filename}:{lineno} : {asctime} -> {funcName:10}] [trace={trace_id}] {message}",  # ruff: ignore[line-too-long]
                    "style": "{",
                    "defaults": {"trace_id": "-"},
                }
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "level": console_level,
                    "formatter": "standard",
                },
                "file": {
                    "class": "logging.FileHandler",
                    "level": "INFO",
                    "formatter": "standard",
                    "filename": "logs/app.log",
                },
            },
            "loggers": {
                "": {
                    "handlers": [
                        "console",
                        "file",
                    ],
                    "level": console_level,
                    "propagate": True,
                },
            },
            "version": 1,
        }
        return log_config
