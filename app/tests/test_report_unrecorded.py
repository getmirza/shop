"""The read-only ledger report classifies payments without writing anything."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import mongomock
import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "report_unrecorded_gateway_payments.py"
)


@pytest.fixture(scope="module")
def report() -> object:
    spec = importlib.util.spec_from_file_location("ledger_report", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _purchase(uid: str, ipg: str, *, status: str = "SUCCESS", **extra: object) -> dict:
    return {
        "uid": uid,
        "status": status,
        "amount": 50000,
        "currency": "IRR",
        "wallet_id": f"wallet-{uid}",
        "description": f"basket id = {uid}",
        "created_at": datetime.now(UTC) - timedelta(days=3),
        "tries": {f"try-{uid}": {"ipg": ipg, "status": status}},
    } | extra


@pytest.fixture
def databases() -> tuple:
    client = mongomock.MongoClient()
    shop, accounting = client["shop"], client["accounting"]
    zibal, payping = client["zibal"], client["payping"]
    shop["Purchase"].insert_many([
        _purchase("ok-new", "zibal", ledger_status="posted"),
        _purchase("ok-backfilled", "zibal"),
        _purchase("debit-only", "zibal"),
        _purchase("nothing", "zibal"),
        _purchase("legacy-ipg", "ipg"),
        _purchase("crypto", "crypto"),
        _purchase("open", "zibal", status="PENDING"),
    ])
    accounting["CompoundProposal"].insert_many([
        {"idempotency_key": "shop-purchase:ok-new", "status": "completed"},
        {"meta_data": {"purchase_id": "ok-backfilled"}, "status": "completed"},
    ])
    accounting["Proposal"].insert_many([
        {
            "status": "completed",
            "description": f"basket id = {uid}",
            "participants": [{"wallet_id": f"wallet-{uid}", "amount": -50000}],
        }
        for uid in ("ok-backfilled", "debit-only")
    ])
    zibal["payments"].insert_many([
        {"uid": "try-ok-new", "status": "SUCCESS", "amount": 50000},
        {"uid": "try-open", "status": "SUCCESS", "amount": 50000},
        {"uid": "unknown", "status": "SUCCESS", "amount": 1000},
    ])
    return shop, accounting, {"zibal": zibal, "payping": payping}


def test_successful_purchases_are_classified(report: object, databases: tuple) -> None:
    shop, accounting, _ = databases
    rows, totals = report.report_successful(shop, accounting)
    verdicts = {row["purchase"]: row["verdict"] for row in rows}
    assert verdicts == {
        "ok-new": "OK",
        "ok-backfilled": "OK",
        "debit-only": "MISSING_TOPUP",
        "nothing": "MISSING_BOTH",
        "legacy-ipg": "MISSING_BOTH",
    }
    assert totals["MISSING_BOTH"] == 2
    assert totals["MISSING_BOTH_amount"] == 100000


def test_gateway_successes_not_completed_in_shop(
    report: object, databases: tuple
) -> None:
    shop, _, adapters = databases
    orphans = {
        row["payment"]: row["purchase"] for row in report.report_orphans(shop, adapters)
    }
    assert orphans == {"try-open": "open", "unknown": None}


def test_open_purchases_by_gateway_and_age(report: object, databases: tuple) -> None:
    shop, _, _ = databases
    counts = report.report_open(shop, datetime.now(UTC))
    assert counts == {"PENDING zibal 1d-7d": 1}


def test_report_never_writes(report: object, databases: tuple) -> None:
    shop, accounting, adapters = databases
    before = {
        name: list(db[collection].find())
        for name, db, collection in [
            ("purchases", shop, "Purchase"),
            ("compound", accounting, "CompoundProposal"),
            ("proposals", accounting, "Proposal"),
        ]
    }
    report.report_successful(shop, accounting)
    report.report_orphans(shop, adapters)
    report.report_open(shop, datetime.now(UTC))
    after = {
        name: list(db[collection].find())
        for name, db, collection in [
            ("purchases", shop, "Purchase"),
            ("compound", accounting, "CompoundProposal"),
            ("proposals", accounting, "Proposal"),
        ]
    }
    assert before == after
