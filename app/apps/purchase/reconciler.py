"""
Supervised background loop that settles payments the payer never finished.

Every pass:

* open purchases (INIT/PENDING) older than ``SHOP_RECONCILER_MIN_AGE_MINUTES``
  and younger than ``SHOP_RECONCILER_LOOKBACK_DAYS`` go through the same
  ``settle_purchase`` path as the payment callback, in "active" mode: each
  gateway adapter checks with its provider (Zibal verify, PayPing verify with
  the stored callback reference) and records success, failure or expiry;
* successful purchases whose ledger or delivery step is still pending are
  completed;
* an open purchase still unresolved after
  ``SHOP_RECONCILER_REVIEW_AFTER_HOURS`` is flagged ``manual_review`` (its
  status is never guessed).

A failing pass is logged and retried with exponential backoff; the loop never
dies on an error. Metrics are kept in memory and exposed in Prometheus text
format by ``reconciler_routes``.
"""

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError

from server.config import Settings
from utils.ipg import PaymentStatus
from utils.tracing import bind_trace_id, reset_trace_id

from . import settlement
from .crypto import is_crypto_ipg
from .models import Purchase

logger = logging.getLogger("shop.reconciler")

MAX_BACKOFF_SECONDS = 15 * 60
START_DELAY_SECONDS = 30
# Leave a just-paid purchase to the request that is completing it.
PAID_GRACE = timedelta(minutes=2)
# A paid purchase whose ledger or delivery is still pending after this long
# is flagged for review (it keeps being retried).
PAID_STUCK_AFTER = timedelta(hours=1)
# Failed purchases are read once more in this age window, after every gateway
# expiry window has passed, in case a late success's redirect was lost.
LATE_RECHECK_MIN_AGE = timedelta(hours=3)
LATE_RECHECK_MAX_AGE = timedelta(hours=24)


@dataclass
class ReconcilerState:
    started_at: float | None = None
    last_run_at: float | None = None
    last_success_at: float | None = None
    last_error_at: float | None = None
    consecutive_failures: int = 0
    passes: int = 0
    outcomes: Counter = field(default_factory=Counter)
    oldest_open_payment_age_seconds: float = 0.0
    open_payments: int = 0
    manual_review: int = 0
    ledger_pending: int = 0
    delivery_pending: int = 0
    paid_stuck: int = 0
    duplicate_payments: int = 0
    unreadable: int = 0

    def reset(self) -> None:
        self.__init__()


state = ReconcilerState()
# Purchase uids already warned about as unreadable (one WARNING each).
_warned_unreadable: set[object] = set()


def _age_seconds(purchase: Purchase) -> float:
    created = settlement.as_utc(purchase.created_at)
    return (settlement.now_utc() - created).total_seconds() if created else 0.0


def _outcome(purchase: Purchase) -> str:
    if purchase.status == PaymentStatus.SUCCESS:
        return "completed"
    if purchase.status == PaymentStatus.FAILED:
        return "expired" if "expired" in (purchase.failure_reason or "") else "failed"
    return "still_pending"


async def reconcile_open_purchase(purchase: Purchase) -> str:
    """Settle one open purchase; returns the outcome label."""
    review_after = Settings.reconciler_review_after_hours * 3600
    if purchase.amount == 0:
        # Free purchases are completed by their verify call; nothing to settle.
        return "skipped_free"
    if purchase.tries and settlement.uses_legacy_settlement(purchase):
        # Crypto keeps its own callback/verify path (checkout is paused) and
        # other gateways have no reconcile endpoint: never guess their state.
        crypto = any(is_crypto_ipg(trial.ipg) for trial in purchase.tries.values())
        label = "crypto" if crypto else "unsupported_gateway"
        if _age_seconds(purchase) > review_after:
            await settlement.flag_for_review(
                purchase, f"{label}_unresolved", source=settlement.SOURCE_RECONCILER
            )
            return "manual_review"
        return f"skipped_{label}"
    purchase = await settlement.settle_purchase(
        purchase, source=settlement.SOURCE_RECONCILER
    )
    await Purchase.get_pymongo_collection().update_one(
        {"_id": purchase.id}, {"$set": {"last_reconciled_at": settlement.now_utc()}}
    )
    outcome = _outcome(purchase)
    if outcome == "still_pending" and _age_seconds(purchase) > review_after:
        await settlement.flag_for_review(
            purchase, "unresolved", source=settlement.SOURCE_RECONCILER
        )
        return "manual_review"
    return outcome


async def complete_paid(purchase: Purchase) -> str:
    purchase = await settlement.complete_paid_purchase(
        purchase, source=settlement.SOURCE_RECONCILER
    )
    pending = [
        step
        for step, status in (
            ("ledger", purchase.ledger_status),
            ("delivery", purchase.delivery_status),
        )
        if status == "pending"
    ]
    if not pending:
        return "paid_completed"
    verified_at = settlement.as_utc(purchase.verified_at)
    if verified_at and settlement.now_utc() - verified_at > PAID_STUCK_AFTER:
        # Customer first: delivery is never held back for the ledger, but a
        # step that keeps failing must be seen by a human.
        await settlement.flag_for_review(
            purchase,
            "_".join(pending) + "_stuck",
            source=settlement.SOURCE_RECONCILER,
        )
    return "paid_incomplete"


async def recheck_failed(purchase: Purchase) -> str:
    """Read a recently failed purchase's attempts once more (late success)."""
    await Purchase.get_pymongo_collection().update_one(
        {"_id": purchase.id}, {"$set": {"late_recheck_at": settlement.now_utc()}}
    )
    if settlement.uses_legacy_settlement(purchase):
        return "late_recheck_skipped"
    purchase = await settlement.settle_purchase(
        purchase, source=settlement.SOURCE_LATE_RECHECK
    )
    if purchase.status == PaymentStatus.SUCCESS:
        return "late_success"
    return "late_recheck_failed"


async def _each(
    purchases: list[Purchase],
    handler: Callable[[Purchase], Awaitable[str]],
    counts: Counter,
) -> None:
    for purchase in purchases:
        # Each item gets its own trace, linked in the log to the purchase's.
        token = bind_trace_id()
        try:
            logger.info(
                "reconciling purchase=%s status=%s parent_trace=%s",
                purchase.uid,
                purchase.status,
                (purchase.meta_data or {}).get("trace_id"),
            )
            outcome = await handler(purchase)
        except Exception:
            logger.exception("reconcile failed purchase=%s", purchase.uid)
            outcome = "error"
        finally:
            reset_trace_id(token)
        counts[outcome] += 1


async def mark_unreadable(raw: dict[str, Any], error: Exception) -> None:
    """
    Take a purchase the model cannot load out of the loop, once, for a human.

    A plain update on the raw document: loading it is what fails.
    """
    uid = raw.get("uid")
    if uid not in _warned_unreadable:
        _warned_unreadable.add(uid)
        where = (
            error.errors()[0]["loc"]
            if isinstance(error, ValidationError) and error.error_count()
            else None
        )
        logger.warning(
            "unreadable purchase skipped purchase=%s error_type=%s field=%s",
            uid,
            type(error).__name__,
            where,
        )
    entry = settlement.audit_entry(
        raw.get("status"),
        raw.get("status"),
        reason="unreadable_document",
        source=settlement.SOURCE_RECONCILER,
    )
    entry["review"] = True
    await Purchase.get_pymongo_collection().update_one(
        {"_id": raw["_id"], "reconcile_unreadable": {"$ne": True}},
        {
            "$set": {
                "reconcile_state": "manual_review",
                "reconcile_unreadable": True,
            },
            "$push": {"transitions": entry},
        },
    )


async def load_purchases(
    query: dict[str, Any], sort_field: str, batch: int, counts: Counter
) -> list[Purchase]:
    """
    Load purchases one document at a time.

    A document the model rejects (old or foreign data) is flagged and skipped:
    one bad document must never stop the pass.
    """
    cursor = (
        Purchase
        .get_pymongo_collection()
        .find(query | {"reconcile_unreadable": {"$ne": True}})
        .sort(sort_field, 1)
        .limit(batch)
    )
    purchases: list[Purchase] = []
    async for raw in cursor:
        try:
            purchases.append(Purchase.model_validate(raw))
        except Exception as error:  # any bad document: flag it, keep going
            await mark_unreadable(raw, error)
            counts["unreadable"] += 1
    return purchases


async def run_once() -> Counter:
    """One reconciliation pass. Raises only if the database cannot be queried."""
    now = settlement.now_utc()
    lookback = now - timedelta(days=Settings.reconciler_lookback_days)
    min_age = now - timedelta(minutes=Settings.reconciler_min_age_minutes)
    batch = Settings.reconciler_batch_size
    counts: Counter = Counter()

    open_purchases = await load_purchases(
        {
            "is_deleted": False,
            "status": {"$in": settlement.OPEN_STATUSES},
            "created_at": {"$gte": lookback, "$lte": min_age},
            "reconcile_state": {"$ne": "manual_review"},
        },
        "created_at",
        batch,
        counts,
    )
    await _each(open_purchases, reconcile_open_purchase, counts)

    paid = await load_purchases(
        {
            "is_deleted": False,
            "status": PaymentStatus.SUCCESS.value,
            "$or": [{"ledger_status": "pending"}, {"delivery_status": "pending"}],
            "updated_at": {"$lte": now - PAID_GRACE},
        },
        "updated_at",
        batch,
        counts,
    )
    await _each(paid, complete_paid, counts)

    failed = await load_purchases(
        {
            "is_deleted": False,
            "status": PaymentStatus.FAILED.value,
            "created_at": {
                "$gte": now - LATE_RECHECK_MAX_AGE,
                "$lte": now - LATE_RECHECK_MIN_AGE,
            },
            "late_recheck_at": None,
            "tries": {"$ne": {}},
        },
        "created_at",
        batch,
        counts,
    )
    await _each(failed, recheck_failed, counts)

    await refresh_gauges(lookback)
    return counts


async def _count(query: dict[str, Any]) -> int:
    return await Purchase.get_pymongo_collection().count_documents(query)


async def refresh_gauges(lookback: datetime) -> None:
    """Gauges from raw counts and projections: never loads whole documents."""
    open_query = {
        "is_deleted": False,
        "status": {"$in": settlement.OPEN_STATUSES},
        "created_at": {"$gte": lookback},
        "reconcile_state": {"$ne": "manual_review"},
        "tries": {"$ne": {}},
    }
    collection = Purchase.get_pymongo_collection()
    state.open_payments = await _count(open_query)
    oldest = await collection.find_one(
        open_query, {"created_at": 1}, sort=[("created_at", 1)]
    )
    created = settlement.as_utc(oldest.get("created_at")) if oldest else None
    state.oldest_open_payment_age_seconds = (
        (settlement.now_utc() - created).total_seconds() if created else 0.0
    )
    state.manual_review = await _count({
        "is_deleted": False,
        "reconcile_state": "manual_review",
    })
    state.unreadable = await _count({"reconcile_unreadable": True})
    stuck_before = settlement.now_utc() - PAID_STUCK_AFTER
    state.paid_stuck = await _count({
        "status": PaymentStatus.SUCCESS.value,
        "$or": [{"ledger_status": "pending"}, {"delivery_status": "pending"}],
        "verified_at": {"$lte": stuck_before},
    })
    state.duplicate_payments = await _count({"duplicate_payment_count": {"$gt": 0}})
    state.ledger_pending = await _count({
        "status": PaymentStatus.SUCCESS.value,
        "ledger_status": "pending",
    })
    state.delivery_pending = await _count({
        "status": PaymentStatus.SUCCESS.value,
        "delivery_status": "pending",
    })


async def supervise(interval: float | None = None) -> None:
    """Run passes forever; errors are logged and retried with backoff."""
    interval = interval or Settings.reconciler_interval_seconds
    state.started_at = time.time()
    delay = interval
    while True:
        state.last_run_at = time.time()
        try:
            counts = await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            state.consecutive_failures += 1
            state.last_error_at = time.time()
            delay = min(max(delay, interval) * 2, MAX_BACKOFF_SECONDS)
            logger.exception(
                "reconciler pass failed consecutive_failures=%s retry_in=%ss",
                state.consecutive_failures,
                delay,
            )
        else:
            state.passes += 1
            state.consecutive_failures = 0
            state.last_success_at = time.time()
            state.outcomes.update(counts)
            delay = interval
            if counts:
                logger.info(
                    "reconciler pass done outcomes=%s oldest_open_age_s=%d "
                    "manual_review=%d",
                    dict(counts),
                    state.oldest_open_payment_age_seconds,
                    state.manual_review,
                )
        await asyncio.sleep(delay)


async def _delayed_supervise() -> None:
    await asyncio.sleep(START_DELAY_SECONDS)
    await supervise()


def start() -> asyncio.Task | None:
    if not Settings.reconciler_enabled:
        logger.info("payment reconciler disabled (SHOP_RECONCILER_ENABLED)")
        return None
    logger.info(
        "payment reconciler starting interval=%ss min_age=%smin lookback=%sd",
        Settings.reconciler_interval_seconds,
        Settings.reconciler_min_age_minutes,
        Settings.reconciler_lookback_days,
    )
    return asyncio.create_task(_delayed_supervise(), name="payment-reconciler")


async def stop(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _metric(name: str, kind: str, help_text: str, samples: list[str]) -> list[str]:
    return [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}", *samples]


def metrics_text() -> str:
    """Prometheus text exposition of the reconciler state."""
    outcomes = [
        f'shop_reconciler_purchases_total{{outcome="{outcome}"}} {count}'
        for outcome, count in sorted(state.outcomes.items())
    ]
    metrics = [
        (
            "shop_reconciler_up",
            "gauge",
            "1 while the reconciler loop runs.",
            1 if state.started_at else 0,
        ),
        (
            "shop_reconciler_last_success_timestamp_seconds",
            "gauge",
            "End of the last successful pass.",
            state.last_success_at or 0,
        ),
        (
            "shop_reconciler_consecutive_failures",
            "gauge",
            "Failed passes in a row.",
            state.consecutive_failures,
        ),
        (
            "shop_reconciler_passes_total",
            "counter",
            "Successful passes since start.",
            state.passes,
        ),
        (
            "shop_oldest_open_payment_age_seconds",
            "gauge",
            "Age of the oldest open gateway payment not flagged for review.",
            round(state.oldest_open_payment_age_seconds),
        ),
        (
            "shop_open_payments",
            "gauge",
            "Open gateway payments inside the lookback window.",
            state.open_payments,
        ),
        (
            "shop_payments_manual_review",
            "gauge",
            "Open purchases flagged for manual review.",
            state.manual_review,
        ),
        (
            "shop_paid_ledger_pending",
            "gauge",
            "Paid purchases not yet in the ledger.",
            state.ledger_pending,
        ),
        (
            "shop_paid_delivery_pending",
            "gauge",
            "Paid purchases not yet delivered.",
            state.delivery_pending,
        ),
    ]
    metrics += [
        (
            "shop_paid_stuck",
            "gauge",
            "Paid purchases with ledger or delivery pending for over an hour.",
            state.paid_stuck,
        ),
        (
            "shop_duplicate_payments",
            "gauge",
            "Purchases with a second captured payment to refund.",
            state.duplicate_payments,
        ),
        (
            "shop_unreadable_purchases",
            "gauge",
            "Purchases the model cannot load, skipped and flagged for review.",
            state.unreadable,
        ),
    ]
    lines: list[str] = []
    for name, kind, help_text, value in metrics:
        lines += _metric(name, kind, help_text, [f"{name} {value}"])
    lines += _metric(
        "shop_reconciler_purchases_total",
        "counter",
        "Purchases handled by the reconciler, by outcome.",
        outcomes,
    )
    return "\n".join(lines) + "\n"
