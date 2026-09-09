"""One-off seed for the three public coin catalog products."""

from __future__ import annotations

from datetime import UTC, datetime

from pymongo import MongoClient

TENANT_ID = "0197f464-46c8-72a1-8b23-0819b8622a0c"
USER_ID = "0197f464-46e0-7392-a54f-b08f07be6926"


def main() -> None:
    import os

    now = datetime.now(UTC)
    col = MongoClient(os.getenv("MONGO_URI", "mongodb://mongo:27017/"))["shop"][
        "Product"
    ]

    for doc in col.find({"tenant_id": TENANT_ID, "is_deleted": {"$ne": True}}):
        meta = dict(doc.get("meta_data") or {})
        if not meta.get("catalog"):
            meta["hidden"] = True
            col.update_one(
                {"_id": doc["_id"]},
                {"$set": {"meta_data": meta, "updated_at": now}},
            )

    packs = [
        {
            "uid": "01a01800-1000-7000-8000-000000000100",
            "name": "۱۰۰ سکه",
            "description": "پکیج شروع — برای آشنایی با سرویس",
            "unit_price": "2000000",
            "quota": "100",
            "sort": 1,
            "image": "/assets/billing/packages/coins-100.webp",
            "bonus": 0,
            "best": False,
        },
        {
            "uid": "01a01800-3000-7000-8000-000000000300",
            "name": "۳۰۰ سکه",
            "description": "پکیج روزمره — مناسب استفادهٔ معمول",
            "unit_price": "6000000",
            "quota": "300",
            "sort": 2,
            "image": "/assets/billing/packages/coins-300.webp",
            "bonus": 0,
            "best": False,
        },
        {
            "uid": "01a01800-1200-7000-8000-0000012000",
            "name": "۱۲۰۰ سکه",
            "description": "۱۰۰۰ سکه + ۲۰۰ سکه هدیه — به‌صرفه‌ترین قیمت",
            "unit_price": "20000000",
            "quota": "1200",
            "sort": 3,
            "image": "/assets/billing/packages/coins-1200.webp",
            "bonus": 200,
            "best": True,
        },
    ]

    for pack in packs:
        body = {
            "uid": pack["uid"],
            "tenant_id": TENANT_ID,
            "user_id": USER_ID,
            "name": pack["name"],
            "description": pack["description"],
            "unit_price": pack["unit_price"],
            "currency": "IRR",
            "item_type": "saas_package",
            "plan_duration": 365,
            "bundles": [{"asset": "coin", "quota": pack["quota"], "order": 1}],
            "status": "active",
            "is_deleted": False,
            "meta_data": {
                "catalog": True,
                "sort": pack["sort"],
                "image_url": pack["image"],
                "bonus_coins": pack["bonus"],
                "best_value": pack["best"],
                "coin_usd": "0.01",
                "usd_irt": "200000",
            },
            "updated_at": now,
        }
        existing = col.find_one({"uid": pack["uid"], "tenant_id": TENANT_ID})
        if existing:
            col.update_one({"_id": existing["_id"]}, {"$set": body})
            print("updated", pack["uid"], pack["name"])
        else:
            body["created_at"] = now
            col.insert_one(body)
            print("created", pack["uid"], pack["name"])

    print("--- catalog ---")
    for doc in col.find(
        {"tenant_id": TENANT_ID, "meta_data.catalog": True}
    ).sort("meta_data.sort", 1):
        print(
            doc["uid"],
            doc["name"],
            doc["unit_price"],
            doc["bundles"],
            doc.get("meta_data"),
        )


if __name__ == "__main__":
    main()
