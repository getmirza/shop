"""
Background job: re-check Bazaar subscriptions before each period ends.

Every ``BAZAAR_RENEWAL_INTERVAL_SECONDS`` it takes the active subscriptions
whose ``next_check_at`` has come and asks Bazaar about each
(``services.recheck``). A failing pass is logged and retried with backoff; the
loop never dies on an error. Off without a Pishkhan API token, and when
``BAZAAR_RENEWAL_ENABLED`` is false.
"""

import asyncio
import contextlib
import logging
from collections import Counter

from server.config import Settings
from utils.tracing import trace_scope

from . import client, services

logger = logging.getLogger("shop.bazaar")

START_DELAY_SECONDS = 45
MAX_BACKOFF_SECONDS = 15 * 60


async def run_once() -> Counter:
    """One pass over the due subscriptions."""
    counts: Counter = Counter()
    for record in await services.due():
        with trace_scope(record.trace_id):
            try:
                counts[await services.recheck(record)] += 1
            except Exception:
                counts["error"] += 1
                logger.exception("bazaar.recheck_error subscription=%s", record.uid)
    if counts:
        logger.info("bazaar.renewal_pass outcomes=%s", dict(counts))
    return counts


async def supervise() -> None:
    interval = Settings.bazaar_renewal_interval_seconds
    delay = interval
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            delay = min(max(delay, interval) * 2, MAX_BACKOFF_SECONDS)
            logger.exception("bazaar.renewal_pass_failed retry_in=%ss", delay)
        else:
            delay = interval
        await asyncio.sleep(delay)


async def _delayed() -> None:
    await asyncio.sleep(START_DELAY_SECONDS)
    await supervise()


def start() -> asyncio.Task | None:
    if not Settings.bazaar_renewal_enabled or not client.configured():
        logger.info("bazaar renewal job off (no token or BAZAAR_RENEWAL_ENABLED)")
        return None
    return asyncio.create_task(_delayed(), name="bazaar-renewal")


async def stop(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
