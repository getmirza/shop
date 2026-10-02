"""Idempotently publish the small payment-flow test package."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

from pymongo import MongoClient

from apps.product.payment_test_pack import PAYMENT_TEST_PACK

logger = logging.getLogger(__name__)


def main() -> None:
    now = datetime.now(UTC)
    body = {**PAYMENT_TEST_PACK, "updated_at": now}
    collection = MongoClient(os.getenv("MONGO_URI", "mongodb://mongo:27017/"))[
        "shop"
    ]["Product"]
    collection.update_one(
        {"uid": PAYMENT_TEST_PACK["uid"], "tenant_id": PAYMENT_TEST_PACK["tenant_id"]},
        {"$set": body, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    logger.info("Payment test package is ready.")


if __name__ == "__main__":
    main()
