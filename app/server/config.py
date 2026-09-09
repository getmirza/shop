"""FastAPI server configuration."""

import dataclasses
import os
from pathlib import Path

import dotenv
from fastapi_mongo_base.core import config

dotenv.load_dotenv()


@dataclasses.dataclass
class Settings(config.Settings):
    """Server config settings."""

    base_dir: Path = Path(__file__).resolve().parent.parent
    base_path: str = "/api/shop/v1"
    core_url: str = os.getenv("CORE_URL", "https://saas.uln.me")
    accounting_service_url: str = os.getenv(
        "ACCOUNTING_SERVICE_URL", default="https://wallets.uln.me"
    )
    usso_webhook_secret: str = os.getenv("USSO_WEBHOOK_SECRET", "")

    coverage_dir: Path = base_dir / "htmlcov"
    currency: str = "IRR"
    shop_public_url: str = os.getenv("SHOP_PUBLIC_URL", "https://shop.uln.me")
    panel_url: str = os.getenv("PANEL_URL", "https://panel.uln.me")
    crypto_ipg_url: str = os.getenv(
        "CRYPTO_IPG_URL", "https://crypto.uln.me/api/crypto/v1"
    )
    crypto_ipg_api_key: str = os.getenv("CRYPTO_IPG_API_KEY", "")
    crypto_default_network: str = os.getenv("CRYPTO_DEFAULT_NETWORK", "TRON")
    # Provisional list price: 1 coin = 1 US cent. FX conversion lives in crypto-ipg.
    coin_usd: str = os.getenv("COIN_USD", "0.01")

    @classmethod
    def get_log_config(cls, console_level: str = "INFO", **kwargs: object) -> dict:
        log_config = {
            "formatters": {
                "standard": {
                    "format": "[{levelname} {name} : {filename}:{lineno} : {asctime} -> {funcName:10}] {message}",  # ruff: ignore[line-too-long]
                    "style": "{",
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
