"""
READ-ONLY report: gateway payments that are missing from the accounting ledger.

It never writes. It only runs ``find``/``count_documents`` against the Shop,
Accounting and gateway-adapter databases and prints what it finds, so the
owner can decide on a backfill. No personal data is printed: purchase and
payment ids, dates, gateway, amounts and ledger state only.

A successful non-crypto gateway purchase (Zibal, PayPing and older gateways;
amount > 0) should have, in Accounting:

* a top-up: the gateway receipt credited to the buyer from the treasury
  (a CompoundProposal whose ``meta_data.purchase_id`` is the purchase, or the
  ``shop-purchase:<uid>`` settlement written by the reconciler), and
* a debit: the buyer paying the Shop wallet (the same settlement, or a
  completed Proposal from the pre-reconciler flow, which used the purchase
  description).

Sections:
  1. successful gateway purchases and whether each ledger leg exists;
  2. adapter payments recorded SUCCESS that no successful purchase accounts
     for (paid at the gateway, not completed in Shop);
  3. open purchases by gateway and age.

Usage (inside the Mirza network, e.g. ``docker exec shop-app-1``):
    python scripts/report_unrecorded_gateway_payments.py [--mongo-uri URI]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pymongo import MongoClient
from pymongo.database import Database

CRYPTO = ("crypto",)
AGE_BUCKETS = ((1, "<1h"), (24, "1h-24h"), (24 * 7, "1d-7d"), (24 * 30, "7d-30d"))


def _amount(value: object) -> Decimal:
    if value is None:
        return Decimal(0)
    return Decimal(str(value.to_decimal() if hasattr(value, "to_decimal") else value))


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _tries(purchase: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        dict(trial, uid=trial.get("uid") or key)
        for key, trial in (purchase.get("tries") or {}).items()
    ]


def successful_gateway_try(purchase: dict[str, Any]) -> dict[str, Any] | None:
    for trial in _tries(purchase):
        if (
            str(trial.get("ipg", "")).lower() not in CRYPTO
            and trial.get("status") == "SUCCESS"
        ):
            return trial
    return None


def ledger_legs(accounting: Database, purchase: dict[str, Any]) -> tuple[bool, bool]:
    """Return (top-up recorded, debit recorded) for one purchase."""
    uid = purchase["uid"]
    settlement = accounting["CompoundProposal"].find_one({
        "idempotency_key": f"shop-purchase:{uid}",
        "status": "completed",
    })
    if settlement is not None:
        return True, True
    topup = (
        accounting["CompoundProposal"].count_documents({
            "meta_data.purchase_id": uid,
            "status": "completed",
        })
        > 0
    )
    debit_filter: dict[str, Any] = {
        "status": "completed",
        "participants.wallet_id": purchase.get("wallet_id"),
    }
    if purchase.get("description"):
        debit_filter["description"] = purchase["description"]
    debit = accounting["Proposal"].count_documents(debit_filter) > 0
    return topup, debit


def report_successful(
    shop: Database, accounting: Database
) -> tuple[list[dict[str, Any]], Counter]:
    rows: list[dict[str, Any]] = []
    totals: Counter = Counter()
    query = {"status": "SUCCESS", "is_deleted": {"$ne": True}}
    for purchase in shop["Purchase"].find(query).sort("created_at", 1):
        trial = successful_gateway_try(purchase)
        amount = _amount(purchase.get("amount"))
        if trial is None or amount <= 0:
            continue
        topup, debit = ledger_legs(accounting, purchase)
        verdict = {
            (True, True): "OK",
            (False, True): "MISSING_TOPUP",
            (True, False): "MISSING_DEBIT",
            (False, False): "MISSING_BOTH",
        }[topup, debit]
        totals[verdict] += 1
        totals[f"{verdict}_amount"] += int(amount)
        rows.append({
            "purchase": purchase["uid"],
            "created_at": purchase.get("created_at"),
            "ipg": trial.get("ipg"),
            "payment": trial["uid"],
            "amount": amount,
            "currency": purchase.get("currency"),
            "ledger_status": purchase.get("ledger_status") or "legacy",
            "topup": topup,
            "debit": debit,
            "verdict": verdict,
        })
    return rows, totals


def report_orphans(
    shop: Database, adapters: dict[str, Database]
) -> list[dict[str, Any]]:
    """Adapter payments marked SUCCESS whose Shop purchase is not SUCCESS."""
    by_try: dict[str, dict[str, Any]] = {}
    for purchase in shop["Purchase"].find({}, {"uid": 1, "status": 1, "tries": 1}):
        for trial in _tries(purchase):
            by_try[trial["uid"]] = purchase
    rows = []
    for ipg, database in adapters.items():
        for payment in database["payments"].find({"status": "SUCCESS"}):
            purchase = by_try.get(payment["uid"])
            if purchase is not None and purchase.get("status") == "SUCCESS":
                continue
            rows.append({
                "ipg": ipg,
                "payment": payment["uid"],
                "created_at": payment.get("created_at"),
                "amount": payment.get("amount"),
                "purchase": purchase["uid"] if purchase else None,
                "purchase_status": purchase.get("status") if purchase else None,
            })
    return rows


def _bucket(age_hours: float) -> str:
    for limit, label in AGE_BUCKETS:
        if age_hours < limit:
            return label
    return ">30d"


def report_open(shop: Database, now: datetime) -> Counter:
    counts: Counter = Counter()
    query = {"status": {"$in": ["INIT", "PENDING"]}, "is_deleted": {"$ne": True}}
    for purchase in shop["Purchase"].find(query):
        created = _as_utc(purchase.get("created_at")) or now
        age = (now - created).total_seconds() / 3600
        gateways = sorted({str(t.get("ipg")) for t in _tries(purchase)}) or ["none"]
        review = " review" if purchase.get("reconcile_state") == "manual_review" else ""
        counts[f"{purchase['status']} {'+'.join(gateways)} {_bucket(age)}{review}"] += 1
    return counts


def _out(line: str) -> None:
    sys.stdout.write(line + "\n")


def _print_rows(rows: Iterable[dict[str, Any]]) -> None:
    for row in rows:
        _out("  " + "  ".join(f"{key}={value}" for key, value in row.items()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--mongo-uri", default=os.getenv("MONGO_URI", "mongodb://mongo:27017/")
    )
    parser.add_argument("--shop-db", default="shop")
    parser.add_argument("--accounting-db", default="accounting")
    parser.add_argument("--zibal-db", default="mirza_zibal")
    parser.add_argument("--payping-db", default="mirza_payping")
    args = parser.parse_args()

    client: MongoClient = MongoClient(args.mongo_uri, serverSelectionTimeoutMS=5000)
    shop = client[args.shop_db]
    accounting = client[args.accounting_db]
    adapters = {"zibal": client[args.zibal_db], "payping": client[args.payping_db]}
    now = datetime.now(UTC)

    rows, totals = report_successful(shop, accounting)
    _out(f"1. Successful gateway purchases: {len(rows)}")
    _print_rows(rows)
    _out(f"   totals: {dict(totals)}")

    orphans = report_orphans(shop, adapters)
    _out(f"2. Adapter SUCCESS payments not completed in Shop: {len(orphans)}")
    _print_rows(orphans)

    _out("3. Open purchases by status, gateway and age:")
    for key, count in sorted(report_open(shop, now).items()):
        _out(f"  {key}: {count}")
    client.close()


if __name__ == "__main__":
    main()
