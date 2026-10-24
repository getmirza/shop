"""
Payment settlement and reconciliation: every transition, the callback/reconciler
race, idempotency of the ledger and of delivery, gateway errors and expiry.

Gateways, Accounting and SaaS are faked in-process; nothing leaves the test.
"""

import asyncio
import types
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from apps.basket import services as basket_services
from apps.basket.models import Basket
from apps.basket.schemas import BasketItemSchema, BasketStatusEnum
from apps.purchase import reconciler, services, settlement
from apps.purchase.models import Purchase
from apps.tenant.models import Tenant
from server.config import Settings
from utils.ipg import PaymentSchema, PaymentStatus

ZIBAL = "http://zibal:8000/api/zibal/v1/payments"
BOT_URL = "https://t.me/mirzabenevisbot"
AMOUNT = Decimal(50000)


# ----------------------------------------------------------------- fakes


class FakeGateway:
    """Zibal/PayPing adapters. ``answers[try_uid]`` is the adapter's reply."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {}
        self.requests: list[tuple[str, str]] = []
        self.delay = 0.0

    async def respond(self, method: str, url: str) -> httpx.Response:
        self.requests.append((method, url))
        if self.delay:
            await asyncio.sleep(self.delay)
        uid = url.removeprefix(f"{ZIBAL}/").removesuffix("/reconcile")
        answer = self.answers.get(uid)
        request = httpx.Request(method, url)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, request=request)
        if answer is None:
            return httpx.Response(404, request=request)
        return httpx.Response(200, json=answer, request=request)

    def module(self) -> types.SimpleNamespace:
        """Stand-in for the ``httpx`` module that settlement uses."""
        return types.SimpleNamespace(
            AsyncClient=lambda **kwargs: FakeGatewayClient(self),
            HTTPError=httpx.HTTPError,
        )


class FakeGatewayClient:
    def __init__(self, gateway: FakeGateway) -> None:
        self.gateway = gateway

    async def __aenter__(self) -> "FakeGatewayClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, url: str) -> httpx.Response:
        return await self.gateway.respond("GET", url)

    async def post(self, url: str) -> httpx.Response:
        return await self.gateway.respond("POST", url)


class FakeAccounting:
    """Accounting's idempotent compound-proposal endpoint."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.scopes: list[object] = []
        self.proposals: dict[str, dict[str, Any]] = {}
        self.fail_next = 0
        self.status = "completed"

    def __call__(self, tenant_id: str, **kwargs: object) -> "FakeAccounting._Client":
        del tenant_id, kwargs
        return FakeAccounting._Client(self)

    @property
    def ledger_entries(self) -> int:
        return sum(p["status"] == "completed" for p in self.proposals.values())

    class _Client:
        def __init__(self, accounting: "FakeAccounting") -> None:
            self.accounting = accounting

        async def __aenter__(self) -> "FakeAccounting._Client":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get_token(self, scopes: object) -> str:
            self.accounting.scopes.append(scopes)
            return "token"

        async def post(self, url: str, json: dict[str, Any]) -> httpx.Response:
            accounting = self.accounting
            accounting.posts.append(json)
            await asyncio.sleep(0)
            if accounting.fail_next:
                accounting.fail_next -= 1
                raise httpx.ConnectError("accounting down")
            key = json["idempotency_key"]
            proposal = accounting.proposals.get(key)
            if proposal is None:
                proposal = {
                    "uid": f"cp-{len(accounting.proposals) + 1}",
                    "status": accounting.status,
                    "legs": json["legs"],
                    "meta_data": json["meta_data"],
                }
                accounting.proposals[key] = proposal
            elif proposal["status"] != "completed":
                proposal["status"] = accounting.status
            return httpx.Response(
                201, json=proposal, request=httpx.Request("POST", f"http://acc{url}")
            )


class FakeSaas:
    """SaaS enrollment endpoint, deduplicating by idempotency key like saas does."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.enrollments: dict[str, dict[str, Any]] = {}
        self.fail_next = 0

    def __call__(self, tenant_id: str, **kwargs: object) -> "FakeSaas._Client":
        return FakeSaas._Client(self, tenant_id)

    class _Client:
        def __init__(self, saas: "FakeSaas", tenant_id: str) -> None:
            self.saas = saas
            self.tenant_id = tenant_id

        async def __aenter__(self) -> "FakeSaas._Client":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get_token(self, scopes: object) -> str:
            return "token"

        async def post(self, url: str, json: dict[str, Any]) -> httpx.Response:
            saas = self.saas
            saas.requests.append(json)
            await asyncio.sleep(0)
            if saas.fail_next:
                saas.fail_next -= 1
                return httpx.Response(503, request=httpx.Request("POST", url))
            key = json.get("idempotency_key") or str(uuid.uuid4())
            enrollment = saas.enrollments.setdefault(
                key, json | {"uid": str(uuid.uuid4()), "tenant_id": self.tenant_id}
            )
            return httpx.Response(
                201, json=enrollment, request=httpx.Request("POST", url)
            )


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> FakeGateway:
    fake = FakeGateway()
    monkeypatch.setattr(settlement, "httpx", fake.module())
    monkeypatch.setattr(Settings, "zibal_ipg_internal_url", ZIBAL)
    return fake


@pytest.fixture
def accounting(monkeypatch: pytest.MonkeyPatch) -> FakeAccounting:
    fake = FakeAccounting()
    monkeypatch.setattr(settlement, "AccountingClient", fake)
    return fake


@pytest.fixture
def saas(monkeypatch: pytest.MonkeyPatch) -> FakeSaas:
    fake = FakeSaas()
    monkeypatch.setattr(basket_services, "AccountingClient", fake)
    return fake


@pytest.fixture
def notify(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(basket_services, "notify_bot_charged", mock)
    return mock


@pytest_asyncio.fixture
async def tenant() -> Tenant:
    tenant = await Tenant(
        tenant_id=f"tenant-{uuid.uuid4()}",
        name="Mirza",
        wallet_id="shop-wallet",
        treasury_wallet_id="treasury-wallet",
        ipgs=["zibal"],
    ).save()
    yield tenant
    await tenant.delete()


@pytest_asyncio.fixture(autouse=True)
async def clean_purchases() -> None:
    await Purchase.get_pymongo_collection().delete_many({})
    await Basket.get_pymongo_collection().delete_many({})
    reconciler.state.reset()


@pytest.fixture
def make_purchase(tenant: Tenant) -> Callable[..., Any]:
    async def make(
        *,
        age_minutes: float = 15,
        status: PaymentStatus = PaymentStatus.PENDING,
        try_status: PaymentStatus | None = PaymentStatus.PENDING,
        ipg: str = "zibal",
        basket: bool = True,
        amount: Decimal = AMOUNT,
        **fields: object,
    ) -> tuple[Purchase, str | None]:
        created = datetime.now(UTC) - timedelta(minutes=age_minutes)
        purchase_uid = str(uuid.uuid4())
        basket_doc = None
        if basket:
            item = BasketItemSchema(
                uid="item-1",
                name="100 coins",
                unit_price=amount,
                bundles=[{"asset": "coin", "quota": "100"}],
            )
            basket_doc = await Basket(
                tenant_id=tenant.tenant_id,
                user_id="buyer-1",
                purchase_id=purchase_uid,
                callback_url=BOT_URL,
                status=BasketStatusEnum.locked,
                items={"item-1": item},
            ).save()
        try_uid = str(uuid.uuid4()) if try_status else None
        tries = (
            {try_uid: PaymentSchema(uid=try_uid, ipg=ipg, status=try_status)}
            if try_uid
            else {}
        )
        purchase = await Purchase(
            uid=purchase_uid,
            tenant_id=tenant.tenant_id,
            user_id="buyer-1",
            wallet_id="buyer-wallet",
            basket_id=basket_doc.uid if basket_doc else None,
            amount=amount,
            description=f"basket id = {purchase_uid}",
            callback_url=f"https://getmirza.ir/api/shop/v1/baskets/{purchase_uid}/validate",
            status=status,
            tries=tries,
            created_at=created,
            updated_at=created,
            **fields,
        ).save()
        return purchase, try_uid

    return make


def paid(amount: Decimal = AMOUNT) -> dict[str, Any]:
    return {"status": "SUCCESS", "amount": int(amount)}


async def stored(purchase: Purchase) -> Purchase:
    fresh = await Purchase.find_one({"uid": purchase.uid})
    assert fresh is not None
    return fresh


def purchase_transitions(purchase: Purchase, to: str) -> list[dict[str, Any]]:
    return [
        entry
        for entry in purchase.transitions
        if entry["to"] == to and "try_uid" not in entry
    ]


# ------------------------------------------------------------- success


@pytest.mark.asyncio
async def test_callback_success_posts_ledger_and_delivers_once(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()

    result = await settlement.settle_purchase(purchase, source="callback")

    assert result.status == PaymentStatus.SUCCESS
    assert result.ledger_status == "posted"
    assert result.ledger_proposal_id == "cp-1"
    assert result.delivery_status == "delivered"
    assert accounting.ledger_entries == 1
    assert accounting.scopes == ["create:finance/accounting/compoundproposal"]
    assert len(saas.enrollments) == 1
    assert saas.requests[0]["idempotency_key"] == f"shop:{purchase.uid}:item-1"
    assert notify.await_count == 1
    # The callback reads the adapter's recorded status; it does not re-verify.
    assert gateway.requests == [("GET", f"{ZIBAL}/{try_uid}")]
    entry = purchase_transitions(result, "SUCCESS")[0]
    assert entry["from"] == "PENDING"
    assert entry["source"] == "callback"
    assert entry["reason"] == "gateway_verified:zibal"
    basket = await Basket.find_one({"uid": purchase.basket_id})
    assert basket.status == BasketStatusEnum.paid


@pytest.mark.asyncio
async def test_ledger_records_the_gateway_receipt_and_the_debit(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    """Regression: the old flow debited the buyer without crediting the receipt."""
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()

    await settlement.settle_purchase(purchase, source="callback")

    payload = accounting.posts[0]
    assert payload["idempotency_key"] == f"shop-purchase:{purchase.uid}"
    assert payload["meta_data"] == {
        "source": "shop_gateway_settlement",
        "purchase_id": purchase.uid,
        "payment_id": try_uid,
        "ipg": "zibal",
    }
    topup, debit = payload["legs"]
    assert topup["participants"] == [
        {"wallet_id": "treasury-wallet", "amount": "-50000"},
        {"wallet_id": "buyer-wallet", "amount": "50000"},
    ]
    assert debit["participants"] == [
        {"wallet_id": "buyer-wallet", "amount": "-50000"},
        {"wallet_id": "shop-wallet", "amount": "50000"},
    ]
    assert topup["currency"] == debit["currency"] == "IRR"


@pytest.mark.asyncio
async def test_reconciler_settles_a_paid_purchase_whose_payer_left(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    """Regression: without the payer's return the purchase stayed PENDING forever."""
    purchase, try_uid = await make_purchase(age_minutes=15)
    gateway.answers[try_uid] = paid()

    counts = await reconciler.run_once()

    result = await stored(purchase)
    assert counts["completed"] == 1
    assert result.status == PaymentStatus.SUCCESS
    assert result.ledger_status == "posted"
    assert result.delivery_status == "delivered"
    assert result.last_reconciled_at is not None
    assert gateway.requests == [("POST", f"{ZIBAL}/{try_uid}/reconcile")]
    assert purchase_transitions(result, "SUCCESS")[0]["source"] == "reconciler"


@pytest.mark.asyncio
async def test_reconciler_leaves_young_payments_to_their_callback(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    purchase, try_uid = await make_purchase(age_minutes=2)
    gateway.answers[try_uid] = paid()

    counts = await reconciler.run_once()

    assert not counts
    assert gateway.requests == []
    assert (await stored(purchase)).status == PaymentStatus.PENDING


# ---------------------------------------------------------- idempotency


@pytest.mark.asyncio
async def test_callback_and_reconciler_racing_settle_once(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()
    gateway.delay = 0.01
    copies = [await stored(purchase) for _ in range(4)]

    results = await asyncio.gather(
        settlement.settle_purchase(copies[0], source="callback"),
        settlement.settle_purchase(copies[1], source="reconciler"),
        settlement.settle_purchase(copies[2], source="callback"),
        settlement.settle_purchase(copies[3], source="reconciler"),
    )
    await settlement.settle_purchase(await stored(purchase), source="reconciler")

    result = await stored(purchase)
    assert all(r.status == PaymentStatus.SUCCESS for r in results)
    assert len(purchase_transitions(result, "SUCCESS")) == 1
    assert accounting.ledger_entries == 1
    assert len(accounting.proposals) == 1
    assert len(saas.enrollments) == 1
    assert notify.await_count == 1
    assert result.ledger_status == "posted"
    assert result.delivery_status == "delivered"


@pytest.mark.asyncio
async def test_settling_again_makes_no_ledger_or_delivery_call(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()
    await settlement.settle_purchase(purchase, source="callback")
    posts, requests = len(accounting.posts), len(saas.requests)

    await settlement.settle_purchase(await stored(purchase), source="callback")
    await settlement.settle_purchase(await stored(purchase), source="reconciler")

    assert len(accounting.posts) == posts
    assert len(saas.requests) == requests


@pytest.mark.asyncio
async def test_legacy_successful_purchase_is_never_charged_again(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, _ = await make_purchase(
        status=PaymentStatus.SUCCESS, try_status=PaymentStatus.SUCCESS
    )

    await settlement.settle_purchase(purchase, source="callback")
    await reconciler.run_once()

    assert accounting.posts == []
    assert saas.requests == []


# ----------------------------------------------------- partial failures


@pytest.mark.asyncio
async def test_accounting_outage_delivers_now_and_posts_ledger_later(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()
    accounting.fail_next = 1

    first = await settlement.settle_purchase(purchase, source="callback")

    assert first.status == PaymentStatus.SUCCESS
    assert first.ledger_status == "pending"
    assert first.ledger_error == "ConnectError"
    assert first.delivery_status == "delivered"

    await Purchase.get_pymongo_collection().update_one(
        {"uid": purchase.uid},
        {"$set": {"updated_at": datetime.now(UTC) - timedelta(minutes=5)}},
    )
    counts = await reconciler.run_once()

    result = await stored(purchase)
    assert counts["paid_completed"] == 1
    assert result.ledger_status == "posted"
    assert result.ledger_error is None
    assert accounting.ledger_entries == 1
    assert len(saas.enrollments) == 1


@pytest.mark.asyncio
async def test_proposal_in_error_is_retried_under_the_same_key(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()
    accounting.status = "error"

    first = await settlement.settle_purchase(purchase, source="callback")
    assert first.ledger_status == "pending"
    assert first.ledger_error == "proposal_error"

    accounting.status = "completed"
    result = await settlement.settle_purchase(first, source="reconciler")

    assert result.ledger_status == "posted"
    assert len(accounting.proposals) == 1
    assert {p["idempotency_key"] for p in accounting.posts} == {
        f"shop-purchase:{purchase.uid}"
    }


@pytest.mark.asyncio
async def test_missing_treasury_wallet_keeps_ledger_pending(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    tenant: Tenant,
    make_purchase: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant.treasury_wallet_id = None
    await tenant.save()
    monkeypatch.setattr(Settings, "shop_treasury_wallet_id", "")
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()

    result = await settlement.settle_purchase(purchase, source="callback")

    assert result.status == PaymentStatus.SUCCESS
    assert result.ledger_status == "pending"
    assert result.ledger_error == "treasury_wallet_not_configured"
    assert accounting.posts == []

    monkeypatch.setattr(Settings, "shop_treasury_wallet_id", "env-treasury")
    result = await settlement.settle_purchase(result, source="reconciler")
    assert result.ledger_status == "posted"
    assert accounting.posts[0]["legs"][0]["participants"][0]["wallet_id"] == (
        "env-treasury"
    )


@pytest.mark.asyncio
async def test_saas_outage_keeps_delivery_pending_until_retry(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()
    saas.fail_next = 1

    first = await settlement.settle_purchase(purchase, source="callback")
    assert first.delivery_status == "pending"
    assert first.delivery_error == "HTTPStatusError"
    basket = await Basket.find_one({"uid": purchase.basket_id})
    assert basket.status == BasketStatusEnum.locked  # claim released

    result = await settlement.settle_purchase(first, source="reconciler")
    assert result.delivery_status == "delivered"
    assert len(saas.enrollments) == 1
    assert notify.await_count == 1


@pytest.mark.asyncio
async def test_interrupted_delivery_is_redelivered_with_the_same_keys(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()
    # A previous process claimed the basket and enrolled, then died before
    # recording the delivery.
    basket = await Basket.find_one({"uid": purchase.basket_id})
    await basket_services.purchase_basket_saas(basket, basket.tenant_id)
    claimed = datetime.now(UTC) - timedelta(minutes=20)
    await Basket.get_pymongo_collection().update_one(
        {"uid": basket.uid}, {"$set": {"status": "paid", "paid_claimed_at": claimed}}
    )

    result = await settlement.settle_purchase(purchase, source="reconciler")

    assert result.delivery_status == "delivered"
    assert len(saas.requests) == 2  # the retry reached SaaS ...
    assert len(saas.enrollments) == 1  # ... which kept a single enrollment
    assert result.transitions[-1]["reason"] == "interrupted_redelivered"


@pytest.mark.asyncio
async def test_a_fresh_claim_is_left_to_the_request_holding_it(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()
    await Basket.get_pymongo_collection().update_one(
        {"uid": purchase.basket_id},
        {"$set": {"status": "paid", "paid_claimed_at": datetime.now(UTC)}},
    )

    result = await settlement.settle_purchase(purchase, source="reconciler")

    assert result.delivery_status == "pending"
    assert saas.requests == []


# ------------------------------------------------------ failure & expiry


@pytest.mark.asyncio
async def test_gateway_failure_is_recorded_and_purchase_fails_when_overdue(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    young, young_try = await make_purchase(age_minutes=15)
    old, old_try = await make_purchase(age_minutes=90)
    failure = {
        "status": "FAILED",
        "amount": 50000,
        "failure_reason": "cancelled_by_user",
        "failure_code": "3",
    }
    gateway.answers[young_try] = failure
    gateway.answers[old_try] = failure

    counts = await reconciler.run_once()

    young_result, old_result = await stored(young), await stored(old)
    # Inside the purchase window the payer may still retry another attempt.
    assert young_result.status == PaymentStatus.PENDING
    assert young_result.tries[young_try].status == PaymentStatus.FAILED
    assert young_result.tries[young_try].failure_reason == "cancelled_by_user"
    assert old_result.status == PaymentStatus.FAILED
    assert old_result.failure_reason == "cancelled_by_user"
    try_entry = next(e for e in old_result.transitions if e.get("try_uid"))
    assert try_entry["gateway_code"] == "3"
    assert try_entry["to"] == "FAILED"
    assert counts["failed"] == 1
    assert counts["still_pending"] == 1


@pytest.mark.asyncio
async def test_expired_gateway_payment_expires_the_purchase(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    purchase, try_uid = await make_purchase(age_minutes=90)
    gateway.answers[try_uid] = {
        "status": "FAILED",
        "amount": 50000,
        "failure_reason": "expired",
        "failure_code": "expired",
    }

    counts = await reconciler.run_once()

    result = await stored(purchase)
    assert result.status == PaymentStatus.FAILED
    assert result.failure_reason == "expired"
    assert counts["expired"] == 1


@pytest.mark.asyncio
async def test_unstarted_purchase_expires_only_through_the_reconciler(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    purchase, _ = await make_purchase(
        age_minutes=90, status=PaymentStatus.INIT, try_status=None
    )

    await settlement.settle_purchase(purchase, source="callback")
    assert (await stored(purchase)).status == PaymentStatus.INIT

    counts = await reconciler.run_once()
    result = await stored(purchase)
    assert result.status == PaymentStatus.FAILED
    assert result.failure_reason == "expired_unstarted"
    assert counts["expired"] == 1


@pytest.mark.parametrize(
    "answer",
    [httpx.ReadTimeout("slow"), httpx.ConnectError("down"), 500, 503, 404],
    ids=["timeout", "connect", "500", "503", "404"],
)
@pytest.mark.asyncio
async def test_gateway_errors_change_nothing(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    make_purchase: Callable[..., Any],
    answer: object,
) -> None:
    purchase, try_uid = await make_purchase(age_minutes=600)
    gateway.answers[try_uid] = answer

    counts = await reconciler.run_once()

    result = await stored(purchase)
    assert counts["still_pending"] == 1
    assert result.status == PaymentStatus.PENDING
    assert result.tries[try_uid].status == PaymentStatus.PENDING
    assert result.transitions == []
    assert accounting.posts == []


@pytest.mark.asyncio
async def test_still_pending_gateway_answer_changes_nothing(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    purchase, try_uid = await make_purchase(age_minutes=600)
    gateway.answers[try_uid] = {"status": "PENDING", "amount": 50000}
    await reconciler.run_once()
    assert (await stored(purchase)).status == PaymentStatus.PENDING


@pytest.mark.asyncio
async def test_amount_mismatch_is_never_success(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid(Decimal(1000))

    await settlement.settle_purchase(purchase, source="reconciler")

    result = await stored(purchase)
    assert result.status == PaymentStatus.PENDING
    assert result.reconcile_state == "manual_review"
    assert accounting.posts == []
    assert saas.requests == []


@pytest.mark.asyncio
async def test_payping_amount_is_compared_in_toman(
    monkeypatch: pytest.MonkeyPatch,
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    monkeypatch.setattr(Settings, "payping_ipg_internal_url", ZIBAL)
    purchase, try_uid = await make_purchase(ipg="payping")
    gateway.answers[try_uid] = paid(AMOUNT / 10)

    result = await settlement.settle_purchase(purchase, source="reconciler")

    assert result.status == PaymentStatus.SUCCESS


@pytest.mark.asyncio
async def test_late_genuine_payment_after_failure_is_completed(
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase(
        age_minutes=90, status=PaymentStatus.FAILED, try_status=PaymentStatus.FAILED
    )
    gateway.answers[try_uid] = paid()

    result = await settlement.settle_purchase(purchase, source="callback")

    assert result.status == PaymentStatus.SUCCESS
    assert purchase_transitions(result, "SUCCESS")[0]["from"] == "FAILED"
    assert result.ledger_status == "posted"
    assert result.delivery_status == "delivered"


@pytest.mark.asyncio
async def test_unresolved_purchase_is_flagged_for_review(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    purchase, try_uid = await make_purchase(age_minutes=25 * 60)
    gateway.answers[try_uid] = 503

    counts = await reconciler.run_once()

    result = await stored(purchase)
    assert counts["manual_review"] == 1
    assert result.reconcile_state == "manual_review"
    assert result.status == PaymentStatus.PENDING
    assert reconciler.state.manual_review == 1
    assert reconciler.state.oldest_open_payment_age_seconds == 0
    # Flagged purchases leave the loop.
    gateway.requests.clear()
    await reconciler.run_once()
    assert gateway.requests == []


@pytest.mark.asyncio
async def test_crypto_and_unsupported_gateways_are_skipped(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    await make_purchase(ipg="crypto")
    await make_purchase(ipg="zarinpal")

    counts = await reconciler.run_once()

    assert counts == {"skipped_crypto": 1, "skipped_unsupported_gateway": 1}
    assert gateway.requests == []


@pytest.mark.asyncio
async def test_gauges_report_the_oldest_open_payment(
    gateway: FakeGateway, make_purchase: Callable[..., Any]
) -> None:
    await make_purchase(age_minutes=30)
    await make_purchase(age_minutes=120)
    await reconciler.run_once()
    assert reconciler.state.open_payments == 2
    assert 119 * 60 < reconciler.state.oldest_open_payment_age_seconds < 121 * 60


# ------------------------------------------------------------ the loop


@pytest.mark.asyncio
async def test_supervisor_survives_failures_and_records_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    async def flaky() -> reconciler.Counter:
        calls["n"] += 1
        await asyncio.sleep(0)
        if calls["n"] == 1:
            raise RuntimeError("mongo blip")
        return reconciler.Counter({"completed": 1})

    monkeypatch.setattr(reconciler, "run_once", flaky)
    monkeypatch.setattr(reconciler, "MAX_BACKOFF_SECONDS", 0.02)
    task = asyncio.create_task(reconciler.supervise(interval=0.01))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if reconciler.state.passes:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls["n"] >= 2
    assert reconciler.state.last_error_at is not None
    assert reconciler.state.last_success_at is not None
    assert reconciler.state.consecutive_failures == 0
    assert reconciler.state.outcomes["completed"] >= 1


@pytest.mark.asyncio
async def test_reconciler_task_is_off_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Settings, "reconciler_enabled", False)
    assert reconciler.start() is None
    monkeypatch.setattr(Settings, "reconciler_enabled", True)
    task = reconciler.start()
    assert task is not None
    await reconciler.stop(task)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_metrics_are_internal_only(client: httpx.AsyncClient) -> None:
    reconciler.state.outcomes.update({"completed": 2})
    internal = await client.get("/reconciler/metrics")
    public = await client.get(
        "/reconciler/metrics", headers={"X-Forwarded-For": "1.2.3.4"}
    )
    assert internal.status_code == 200
    assert 'shop_reconciler_purchases_total{outcome="completed"} 2' in internal.text
    assert "shop_oldest_open_payment_age_seconds" in internal.text
    assert "shop_reconciler_last_success_timestamp_seconds" in internal.text
    assert public.status_code == 404


# ------------------------------------------------------------- routes


@pytest.mark.asyncio
async def test_verify_route_settles_and_redirects_to_basket_validation(
    client: httpx.AsyncClient,
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase()
    gateway.answers[try_uid] = paid()

    response = await client.get(f"/purchases/{purchase.uid}/verify")

    assert response.status_code == 303
    assert response.headers["location"].startswith(purchase.callback_url)
    assert "status=SUCCESS" in response.headers["location"]
    result = await stored(purchase)
    assert result.ledger_status == "posted"
    assert result.delivery_status == "delivered"

    # The browser then follows the validate link: no second delivery.
    validate = await client.get(f"/baskets/{purchase.basket_id}/validate")
    assert validate.status_code == 307
    assert validate.headers["location"].startswith(BOT_URL)
    assert len(saas.requests) == 1
    assert notify.await_count == 1


@pytest.mark.asyncio
async def test_failed_payment_returns_the_buyer_to_the_basket_origin(
    client: httpx.AsyncClient,
    gateway: FakeGateway,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, try_uid = await make_purchase(age_minutes=90)
    gateway.answers[try_uid] = {
        "status": "FAILED",
        "amount": 50000,
        "failure_reason": "cancelled_by_user",
    }

    response = await client.get(f"/purchases/{purchase.uid}/verify")

    assert response.status_code == 303
    assert response.headers["location"].startswith(BOT_URL)
    assert "status=FAILED" in response.headers["location"]


@pytest.mark.asyncio
async def test_validate_link_delivers_a_purchase_settled_by_the_reconciler(
    client: httpx.AsyncClient,
    gateway: FakeGateway,
    accounting: FakeAccounting,
    saas: FakeSaas,
    notify: AsyncMock,
    make_purchase: Callable[..., Any],
) -> None:
    purchase, _ = await make_purchase(
        status=PaymentStatus.SUCCESS,
        try_status=PaymentStatus.SUCCESS,
        ledger_status="posted",
        delivery_status="pending",
    )

    response = await client.get(f"/baskets/{purchase.basket_id}/validate")

    assert response.status_code == 307
    assert (await stored(purchase)).delivery_status == "delivered"
    assert len(saas.enrollments) == 1


@pytest.mark.asyncio
async def test_start_rejects_an_amount_other_than_the_purchase_amount(
    make_purchase: Callable[..., Any],
) -> None:
    """Regression: a payer-chosen amount let a cheaper payment complete a purchase."""
    purchase, _ = await make_purchase(status=PaymentStatus.INIT, try_status=None)

    result = await services.start_purchase(
        purchase, purchase.tenant_id, "zibal", amount=Decimal(1000)
    )

    assert result["status"] is False
    assert result["error"] == "invalid_amount"
    assert (await stored(purchase)).tries == {}
