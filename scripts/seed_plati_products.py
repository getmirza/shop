"""Seed plati license-market products into the shop public catalog tenant.

Converts Persian-formatted prices (e.g. "۱٫۰۱۹٫۰۰۰ تومان") to integer
tomans and inserts/updates Product documents for SHOP_PUBLIC_TENANT.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from pymongo import MongoClient

TENANT_ID = os.getenv("SHOP_PUBLIC_TENANT", "01a085e0-3122-73c3-abcc-adc3cec98f2f")
USER_ID = os.getenv("SHOP_SEED_USER_ID", "01a085e1-6904-7415-a4ec-c4644b1ca89b")
DATA_PATH = Path(os.getenv("SEED_DATA_PATH", "/home/mahdi/Projects/plati/data/license-market-products.json"))

PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹"
ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩"


def to_english_digits(value: str) -> str:
    for fa, en in zip(PERSIAN_DIGITS, "0123456789"):
        value = value.replace(fa, en)
    for ar, en in zip(ARABIC_DIGITS, "0123456789"):
        value = value.replace(ar, en)
    return value


def parse_price(text: str | None) -> int | None:
    """Parse '۱٫۰۱۹٫۰۰۰ تومان' (tomans) to integer tomans."""
    if not text:
        return None
    cleaned = to_english_digits(text.strip())
    # Persian thousand separator "٫" (U+066B) and full stop "." and comma
    cleaned = cleaned.replace("٫", "").replace(",", "").replace(".", "")
    m = re.search(r"([0-9]+)", cleaned)
    if not m:
        return None
    amount = int(m.group(1))
    if "ریال" in cleaned:
        amount = amount // 10
    return amount


def slugify(text: str) -> str:
    return (
        text.replace("،", "")
        .replace(",", "")
        .replace(" ", "-")
        .replace("ـ", "-")
    )


def main() -> None:
    now = datetime.now(UTC)
    col = MongoClient(os.getenv("MONGO_URI", "mongodb://mongo:27017/"))["shop"]["Product"]

    with open(DATA_PATH, encoding="utf-8") as fh:
        raw = json.load(fh)

    created = updated = skipped = 0
    for item in raw:
        name = item.get("name") or ""
        price = parse_price(item.get("price"))
        if price is None or price <= 0:
            skipped += 1
            continue

        uid = item.get("source_url", "").split("/")[-1] or slugify(name)[:40]
        body = {
            "tenant_id": TENANT_ID,
            "user_id": USER_ID,
            "name": name,
            "description": item.get("description") or "",
            "unit_price": str(price),
            "currency": "IRR",
            "item_type": "retail_product",
            "status": "active",
            "is_deleted": False,
            "meta_data": {
                "catalog": True,
                "category": item.get("category") or "",
                "image_url": item.get("image_url") or "",
                "source_url": item.get("source_url") or "",
            },
            "updated_at": now,
        }
        existing = col.find_one({"uid": uid, "tenant_id": TENANT_ID})
        if existing:
            col.update_one({"_id": existing["_id"]}, {"$set": body})
            updated += 1
        else:
            body["uid"] = uid
            body["created_at"] = now
            col.insert_one(body)
            created += 1

    total = col.count_documents({"tenant_id": TENANT_ID, "is_deleted": {"$ne": True}})
    print(f"created={created} updated={updated} skipped={skipped} total_in_tenant={total}")


if __name__ == "__main__":
    main()