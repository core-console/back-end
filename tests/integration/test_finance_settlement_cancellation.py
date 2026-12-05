"""Settlement cancellation through the owner API on guarded PostgreSQL."""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, ReadError, Request, Response
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from core_console.modules.finance import credit_applications, settlement_cancellation
from core_console.modules.users.models import User
from integration.finance_submission_helpers import submission_headers
from integration.test_finance_advance_cancellation import cancel as cancel_advance
from integration.test_finance_api import finance_client
from integration.test_finance_attribution_corrections import (
    correct_attribution,
    participant,
    settlement_attribution,
)
from integration.test_finance_combined_settlements import combined
from integration.test_finance_credit_applications import application, apply_credit, retain_credit
from integration.test_finance_credit_returns import credit_return, return_credit
from integration.test_finance_date_corrections import correct_settlement
from integration.test_finance_forgiveness import forgiveness
from integration.test_finance_forgiveness_settlement_corrections import (
    correction_headers,
    intent,
    settle,
)
from integration.test_finance_nested_submission_persistence import _migrate
from integration.test_finance_settlement_account_corrections import account, read
from integration.test_finance_settlement_account_corrections import intent as account_intent
from integration.test_finance_settlement_corrections import correct, correction, money
from integration.test_finance_settlements import advance, advance_client, confirm, repayment
from integration.test_finance_surplus import accepted, confirm_income

pytestmark = pytest.mark.anyio
__all__ = ["advance_client"]


@dataclass
class Finance:
    client: AsyncClient
    actor: User
    base: str
    draft: dict[str, object]
    receiving: str
    paying: str

    @property
    def participant(self) -> str:
        return f"{self.base}/participants/{self.draft['participantId']}"

    async def advance(self, amount: str, date: str = "2026-10-20") -> dict[str, Any]:
        return await advance(self.client, self.actor, self.base, self.draft, amount, date)

    def receipt(self, amount: str) -> dict[str, Any]:
        return repayment(self.draft, amount) | {"receivingAccountId": self.receiving}

    async def cash(self, amount: str) -> dict[str, Any]:
        return await confirm(self.client, self.actor, self.base, self.receipt(amount))

    async def credit(self, amount: str) -> dict[str, Any]:
        return await retain_credit(
            self.client,
            self.actor,
            self.base,
            self.draft | {"fundingAccountId": self.receiving},
            amount,
        )

    async def returned(self, amount: str) -> dict[str, Any]:
        return await return_credit(
            self.client,
            self.actor,
            self.base,
            credit_return(self.draft, amount) | {"payingAccountId": self.paying},
        )

    async def applied(self, amount: str, *debts: dict[str, Any]) -> dict[str, Any]:
        return await apply_credit(
            self.client,
            self.actor,
            self.base,
            application(self.draft, [debt["obligation"]["id"] for debt in debts], amount),
        )

    def source_path(self, source: dict[str, Any]) -> str:
        return f"{self.base}/settlements/{source['id']}"

    def headers(self) -> dict[str, str]:
        return submission_headers(self.actor.id) | {"Finance-Command-Version": "6"}

    async def preview(
        self, source: dict[str, Any], *, false_cash: bool = True
    ) -> tuple[dict[str, Any], Any]:
        draft = {
            "settlementId": source["id"],
            "kind": "cancel",
            "reason": "Incorrect confirmed entry",
            "cashDidNotOccur": false_cash,
        }
        response = await self.client.post(f"{self.base}/settlement-corrections/preview", json=draft)
        assert response.status_code == 200, response.text
        plan = response.json()
        return draft | {"previewToken": plan["previewToken"]}, plan

    async def submit(
        self, command: dict[str, Any], headers: dict[str, str] | None = None
    ) -> Response:
        return await self.client.post(
            f"{self.base}/settlement-corrections",
            headers=headers or self.headers(),
            json=command,
        )

    async def cancel(self, source: dict[str, Any]) -> Any:
        command, plan = await self.preview(source)
        assert not plan["cancellation"]["blockedReasons"], plan["cancellation"]["blockedReasons"]
        result = await self.submit(command)
        assert result.status_code == 201, result.text
        history = await read(self.client, self.source_path(source) + "/corrections")
        retained = history[-1]
        assert retained["id"] == result.json()["outcome"]["resource"]["id"]
        assert {k: retained[k] for k in plan} == plan
        detail = await read(self.client, self.source_path(source))
        assert detail["cancelled"] is True
        assert detail["effectiveAmount"] == money("0.00")
        for field in ("id", "confirmedAt", "confirmationOrder", "selectedObligationIds"):
            assert detail.get(field) == source.get(field)
        return retained

    async def reconcile(
        self,
        *,
        debt: list[tuple[dict[str, Any], str]],
        credit: list[tuple[dict[str, Any], str]],
        receiving: str,
        paying: str = "500.00",
        income: str = "0.00",
        expense: str = "0.00",
        month: str = "2026-10",
    ) -> None:
        accounts = {row["id"]: row for row in await read(self.client, f"{self.base}/accounts")}
        assert accounts[self.receiving]["currentBalance"] == money(receiving)
        assert accounts[self.paying]["currentBalance"] == money(paying)
        debts = {o["id"]: o for o in await read(self.client, f"{self.participant}/obligations")}
        credits = {
            o["settlementId"]: o for o in await read(self.client, f"{self.participant}/credits")
        }
        for source, expected in debt:
            ob = source["obligation"]
            assert debts[ob["id"]]["remaining"] == money(expected)
            assert accounts[ob["receivableAccountId"]]["currentBalance"] == money(expected)
        for source, expected in credit:
            origin = credits[source["id"]]
            assert origin["available"] == money(expected)
            assert accounts[origin["liabilityAccountId"]]["currentBalance"] == money(expected)
        [position] = await read(self.client, f"{self.participant}/positions")
        assert Decimal(position["outstandingReceivables"]["amount"]) == sum(
            Decimal(expected) for _, expected in debt
        )
        assert Decimal(position["availableCredits"]["amount"]) == sum(
            Decimal(expected) for _, expected in credit
        )
        [summary] = (await read(self.client, f"{self.base}/overview", month=month))[
            "monthSummaryByCurrency"
        ]
        assert summary["income"] == money(income)
        assert summary["expense"] == money(expense)


@pytest.fixture
async def finance(advance_client: tuple[AsyncClient, User, str, dict[str, object]]) -> Finance:
    client, actor, base, draft = advance_client
    receiving = await account(client, actor, base, "Receiving", "1000.00")
    paying = await account(client, actor, base, "Paying", "500.00")
    return Finance(client, actor, base, draft, receiving, paying)


async def test_1a_and_9_cancel_receipt_and_reject_repeated_actions(finance: Finance) -> None:
    debt = await finance.advance("100.00")
    source = await finance.cash("60.00")
    await finance.reconcile(debt=[(debt, "40.00")], credit=[], receiving="1060.00")
    command, _ = await finance.preview(source)
    headers = finance.headers()
    receipt = await finance.submit(command, headers)
    assert receipt.status_code == 201, receipt.text
    assert (await finance.submit(command, headers)).json() == receipt.json()
    assert (
        await finance.submit(command | {"reason": "Changed intent"}, headers)
    ).status_code == 409
    assert (await finance.submit(command)).status_code == 409
    conflict = await finance.client.post(
        f"{finance.base}/settlement-corrections/preview", json=correction(source, "55.00")
    )
    assert conflict.status_code == 409
    source_path = finance.source_path(source)
    [history] = await read(finance.client, f"{source_path}/corrections")
    assert history["cancellation"]["original"]["amount"] == money("60.00")
    assert history["after"]["amount"] == money("0.00")
    assert (
        await finance.client.get(f"{finance.base}/transactions/{source['transactionIds'][0]}")
    ).status_code == 404
    await finance.reconcile(debt=[(debt, "100.00")], credit=[], receiving="1000.00")


async def test_1b_cancel_standalone_forgiveness_and_its_effective_expense(finance: Finance) -> None:
    debt = await finance.advance("100.00")
    source = await settle(
        finance.client,
        finance.actor,
        finance.base,
        forgiveness(finance.draft, [debt["obligation"]["id"]], "35.00")
        | {"transactionDate": "2026-10-22"},
    )
    await finance.reconcile(debt=[(debt, "65.00")], credit=[], receiving="1000.00", expense="35.00")
    plan = await finance.cancel(source)
    assert plan["before"]["forgivenessAmount"] == money("35.00")
    assert plan["after"]["forgivenessAmount"] == money("0.00")
    assert plan["financialEffectsBefore"][0]["expense"] == money("35.00")
    calendar = await read(finance.client, f"{finance.base}/overview", month="2026-10")
    assert all(day["date"] != "2026-10-22" for day in calendar["days"])
    await finance.reconcile(debt=[(debt, "100.00")], credit=[], receiving="1000.00")


async def test_1c_cancel_unallocated_receipt(finance: Finance) -> None:
    source = await finance.credit("35.00")
    await finance.reconcile(debt=[], credit=[(source, "35.00")], receiving="1035.00")
    plan = await finance.cancel(source)
    [credit] = plan["cancellation"]["origins"]
    assert credit["originalAmount"] == money("35.00")
    assert credit["retainedAfter"] == money("0.00")
    await finance.reconcile(debt=[], credit=[(source, "0.00")], receiving="1000.00")


async def test_2_reverse_original_allocation_order_and_preserve_later_receipt(
    finance: Finance,
) -> None:
    first = await finance.advance("40.00")
    last = await finance.advance("100.00", "2026-10-21")
    source = await finance.cash("100.00")
    later = await finance.cash("10.00")
    await finance.reconcile(debt=[(first, "0.00"), (last, "30.00")], credit=[], receiving="1110.00")
    plan = await finance.cancel(source)
    assert plan["cancellation"]["allocationReleaseOrder"] == [2, 1]
    detail = await read(finance.client, finance.source_path(later))
    assert detail["confirmationOrder"] == later["confirmationOrder"]
    assert detail["allocations"][0]["cashPaid"] == money("10.00")
    assert detail["allocations"][0]["remainingAfter"] == money("90.00")
    await finance.reconcile(
        debt=[(first, "40.00"), (last, "90.00")], credit=[], receiving="1010.00"
    )


async def combined_and_correct(
    finance: Finance, debt: dict[str, Any]
) -> tuple[dict[str, Any], Any]:
    source = await settle(
        finance.client,
        finance.actor,
        finance.base,
        combined(finance.draft, [debt["obligation"]["id"]], "60.00", "40.00")
        | {"receivingAccountId": finance.receiving},
    )
    body = intent(source, "60.00", "25.00")
    plan = await finance.client.post(f"{finance.base}/settlement-corrections/preview", json=body)
    assert plan.status_code == 200, plan.text
    receipt = await finance.client.post(
        f"{finance.base}/settlement-corrections",
        headers=correction_headers(finance.actor),
        json=body | {"previewToken": plan.json()["previewToken"]},
    )
    assert receipt.status_code == 201, receipt.text
    [prior] = await read(finance.client, finance.source_path(source) + "/corrections")
    return source, prior


async def test_3_cancel_latest_corrected_forgiveness(finance: Finance) -> None:
    debt = await finance.advance("100.00")
    source, earlier = await combined_and_correct(finance, debt)
    await finance.reconcile(debt=[(debt, "15.00")], credit=[], receiving="1060.00", expense="25.00")
    plan = await finance.cancel(source)
    assert plan["cancellation"]["original"]["forgivenessAmount"] == money("40.00")
    assert plan["before"]["forgivenessAmount"] == money("25.00")
    assert plan["after"]["forgivenessAmount"] == money("0.00")
    assert await read(finance.client, finance.source_path(source) + "/corrections") == [
        earlier,
        plan,
    ]
    await finance.reconcile(debt=[(debt, "100.00")], credit=[], receiving="1000.00")


async def test_4_release_only_the_false_origin_from_a_shared_application(finance: Finance) -> None:
    original = await finance.credit("20.00")
    a = await finance.advance("40.00")
    source = await finance.credit("70.00")
    b = await finance.advance("50.00", "2026-10-23")
    applied = await finance.applied("35.00", b)
    await finance.reconcile(
        debt=[(a, "0.00"), (b, "15.00")],
        credit=[(original, "0.00"), (source, "15.00")],
        receiving="1090.00",
    )
    plan = await finance.cancel(source)
    assert [
        (row["originSettlementId"], row["released"]["amount"])
        for row in plan["cancellation"]["applications"]
    ] == [(source["id"], "15.00"), (original["id"], "0.00")]
    current = await read(finance.client, finance.source_path(applied))
    assert [row["creditApplied"] for row in current["allocations"]] == [
        money("20.00"),
        money("15.00"),
    ]
    assert current["allocations"][1]["effectiveCreditApplied"] == money("0.00")
    await finance.reconcile(
        debt=[(a, "40.00"), (b, "30.00")],
        credit=[(original, "0.00"), (source, "0.00")],
        receiving="1020.00",
    )


async def test_5_actual_return_blocks_even_with_credit_on_another_receipt(finance: Finance) -> None:
    debt = await finance.advance("60.00")
    source = await finance.credit("80.00")
    returned = await finance.returned("10.00")
    await finance.reconcile(
        debt=[(debt, "0.00")], credit=[(source, "10.00")], receiving="1080.00", paying="490.00"
    )
    command, plan = await finance.preview(source)
    assert any(
        "actual Credit Returns" in blocker for blocker in plan["cancellation"]["blockedReasons"]
    )
    assert plan["cancellation"]["returns"][0]["returnedAfter"] == money("10.00")
    assert (await finance.submit(command)).status_code == 409

    assert await read(finance.client, finance.source_path(returned)) == returned
    control = await correct(
        finance.client, finance.actor, finance.base, correction(source, "55.00", "retainCredit")
    )
    assert control["after"]["retainedCredit"] == money("10.00")
    await finance.reconcile(
        debt=[(debt, "15.00")], credit=[(source, "0.00")], receiving="1055.00", paying="490.00"
    )
    other = await finance.credit("35.00")
    assert other["creditOrigin"]["available"] == money("20.00")
    command, plan = await finance.preview(source)
    assert plan["cancellation"]["blockedReasons"]
    assert (await finance.submit(command)).status_code == 409


async def test_cancel_shared_application_after_origin_attribution(finance: Finance) -> None:
    blair = await participant(finance.client, finance.base, "Blair")
    first_debt = await finance.advance("30.00")
    x = await finance.credit("60.00")
    y = await finance.credit("20.00")
    other_debt = await finance.advance("40.00", "2026-10-23")
    applied = await finance.applied("40.00", other_debt)
    await correct_attribution(
        finance.client,
        finance.actor,
        finance.base,
        "settlement-corrections",
        settlement_attribution(x, blair),
        "3",
    )
    [blair_before] = await read(finance.client, f"{finance.base}/participants/{blair}/credits")
    assert blair_before["settlementId"] == x["id"]
    assert blair_before["available"] == money("60.00")
    plan = await finance.cancel(applied)
    changes = {row["originSettlementId"]: row for row in plan["cancellation"]["applications"]}
    assert changes[x["id"]]["originalApplied"] == money("30.00")
    assert changes[x["id"]]["appliedBefore"] == changes[x["id"]]["released"] == money("0.00")
    assert changes[y["id"]]["released"] == money("10.00")
    assert changes[y["id"]]["appliedAfter"] == money("0.00")
    origins = {row["origin"]["settlementId"]: row for row in plan["cancellation"]["origins"]}
    assert origins[x["id"]]["originalAmount"] == money("30.00")
    assert origins[x["id"]]["origin"]["participantId"] == blair
    assert origins[y["id"]]["availableAfter"] == money("20.00")
    assert await read(finance.client, f"{finance.base}/participants/{blair}/credits") == [
        blair_before
    ]
    accounts = {a["id"]: a for a in await read(finance.client, f"{finance.base}/accounts")}
    assert accounts[blair_before["liabilityAccountId"]]["currentBalance"] == money("60.00")
    await finance.reconcile(
        debt=[(first_debt, "30.00"), (other_debt, "40.00")],
        credit=[(y, "20.00")],
        receiving="1080.00",
    )


async def test_6a_cancel_application_in_reverse_order_preserving_actual_return(
    finance: Finance,
) -> None:
    x = await finance.credit("20.00")
    y = await finance.credit("30.00")
    a = await finance.advance("25.00")
    b = await finance.advance("20.00", "2026-10-21")
    source = await finance.applied("30.00", a, b)
    returned = await finance.returned("8.00")
    await finance.reconcile(
        debt=[(a, "0.00"), (b, "15.00")],
        credit=[(x, "0.00"), (y, "12.00")],
        receiving="1050.00",
        paying="492.00",
    )
    plan = await finance.cancel(source)
    assert [row["position"] for row in plan["cancellation"]["applications"]] == [3, 2, 1]
    assert [row["released"] for row in plan["cancellation"]["applications"]] == [
        money("5.00"),
        money("5.00"),
        money("20.00"),
    ]
    assert await read(finance.client, finance.source_path(returned)) == returned
    await finance.reconcile(
        debt=[(a, "25.00"), (b, "20.00")],
        credit=[(x, "20.00"), (y, "22.00")],
        receiving="1050.00",
        paying="492.00",
    )


async def test_6b_false_return_restores_fragments_only_with_explicit_cash_fact(
    finance: Finance,
) -> None:
    x = await finance.credit("20.00")
    y = await finance.credit("30.00")
    source = await finance.returned("25.00")
    await finance.reconcile(
        debt=[], credit=[(x, "0.00"), (y, "25.00")], receiving="1050.00", paying="475.00"
    )
    blocked, plan = await finance.preview(source, false_cash=False)
    assert "cash outflow" in plan["cancellation"]["blockedReasons"][0]
    assert (await finance.submit(blocked)).status_code == 409
    assert await read(finance.client, finance.source_path(source)) == source
    plan = await finance.cancel(source)
    assert [row["originAmount"] for row in plan["cancellation"]["returns"]] == [
        money("20.00"),
        money("5.00"),
    ]
    assert all(row["returnedAfter"] == money("0.00") for row in plan["cancellation"]["returns"])
    assert [
        row["effectiveAmount"]
        for row in (await read(finance.client, finance.source_path(source)))["origins"]
    ] == [money("0.00"), money("0.00")]
    await finance.reconcile(debt=[], credit=[(x, "20.00"), (y, "30.00")], receiving="1050.00")


async def test_liability_cash_accounts_use_account_relative_effects(finance: Finance) -> None:
    finance.receiving = await account(
        finance.client, finance.actor, finance.base, "Receiving card", "0.00", nature="liability"
    )
    finance.paying = await account(
        finance.client, finance.actor, finance.base, "Paying card", "0.00", nature="liability"
    )
    receipt = await finance.credit("20.00")
    returned = await finance.returned("8.00")
    await finance.reconcile(debt=[], credit=[(receipt, "12.00")], receiving="-20.00", paying="8.00")
    await finance.cancel(returned)
    await finance.reconcile(debt=[], credit=[(receipt, "20.00")], receiving="-20.00", paying="0.00")
    await finance.cancel(receipt)
    await finance.reconcile(debt=[], credit=[(receipt, "0.00")], receiving="0.00", paying="0.00")


async def test_7a_amount_account_and_date_corrections_are_retained(finance: Finance) -> None:
    debt = await finance.advance("100.00")
    source = await finance.cash("100.00")
    restated = await correct(
        finance.client, finance.actor, finance.base, correction(source, "70.00")
    )
    r2 = await account(finance.client, finance.actor, finance.base, "R2", "1000.00")
    moved = await correct_attribution(
        finance.client,
        finance.actor,
        finance.base,
        "settlement-corrections",
        account_intent(source, r2),
        "4",
    )
    redated = await correct_settlement(
        finance.client, finance.actor, finance.base, source, "2026-10-24"
    )
    await finance.reconcile(debt=[(debt, "30.00")], credit=[], receiving="1000.00")
    plan = await finance.cancel(source)
    assert plan["cancellation"]["original"]["amount"] == money("100.00")
    assert plan["cancellation"]["originalReceivingAccountId"] == finance.receiving
    assert plan["before"]["amount"] == money("70.00")
    assert plan["receivingAccountId"] == r2
    assert plan["transactionDate"] == "2026-10-24"
    r2_effect = next(row for row in plan["accountEffects"] if row["accountId"] == r2)
    assert r2_effect["balanceBefore"] == money("1070.00")
    assert r2_effect["balanceAfter"] == money("1000.00")
    assert await read(finance.client, finance.source_path(source) + "/corrections") == [
        restated,
        moved,
        redated,
        plan,
    ]
    await finance.reconcile(debt=[(debt, "100.00")], credit=[], receiving="1000.00")


async def test_7b_truthful_cash_released_by_advance_cancellation_is_preserved(
    finance: Finance,
) -> None:
    debt = await finance.advance("40.00")
    receipt = await finance.cash("40.00")
    await cancel_advance(finance.client, finance.actor, finance.base, debt)
    command, plan = await finance.preview(receipt, false_cash=False)
    assert "actual or unverified receipt" in plan["cancellation"]["blockedReasons"][0]
    original = plan["cancellation"]["original"]
    assert original["amount"] == original["allocations"][0]["cashPaid"] == money("40.00")
    assert original["retainedCredit"] == money("0.00")
    assert plan["before"]["allocations"][0]["cashPaid"] == money("0.00")
    assert plan["before"]["retainedCredit"] == money("40.00")
    [origin] = plan["cancellation"]["origins"]
    assert origin["originalAmount"] == money("0.00")
    assert origin["origin"]["amount"] == money("40.00")
    assert (await finance.submit(command)).status_code == 409
    await finance.reconcile(debt=[(debt, "0.00")], credit=[(receipt, "40.00")], receiving="1040.00")


async def test_8_reverse_only_false_income(finance: Finance) -> None:
    debt = await finance.advance("100.00")
    source = await confirm_income(
        finance.client,
        finance.actor,
        finance.base,
        accepted(finance.draft) | {"receivingAccountId": finance.receiving},
    )
    await finance.reconcile(debt=[(debt, "0.00")], credit=[], receiving="1102.00", income="2.00")
    plan = await finance.cancel(source)
    assert plan["before"]["acceptedSurplus"] == money("2.00")
    assert plan["after"]["acceptedSurplus"] == money("0.00")
    await finance.reconcile(debt=[(debt, "100.00")], credit=[], receiving="1000.00")
    truthful = await confirm_income(
        finance.client,
        finance.actor,
        finance.base,
        accepted(finance.draft) | {"receivingAccountId": finance.receiving},
    )
    command, plan = await finance.preview(truthful, false_cash=False)
    assert plan["cancellation"]["blockedReasons"]
    assert (await finance.submit(command)).status_code == 409
    await finance.reconcile(debt=[(debt, "0.00")], credit=[], receiving="1102.00", income="2.00")


async def test_truthful_receipt_can_correct_false_forgiveness_without_cancelling_cash(
    finance: Finance,
) -> None:
    debt = await finance.advance("100.00")
    source = await settle(
        finance.client,
        finance.actor,
        finance.base,
        combined(finance.draft, [debt["obligation"]["id"]], "98.00", "2.00")
        | {"receivingAccountId": finance.receiving},
    )
    await finance.reconcile(debt=[(debt, "0.00")], credit=[], receiving="1098.00", expense="2.00")
    command, _ = await finance.preview(source, false_cash=False)
    assert (await finance.submit(command)).status_code == 409
    restatement = await correct_attribution(
        finance.client,
        finance.actor,
        finance.base,
        "settlement-corrections",
        intent(source, "98.00", "0.00"),
        "2",
    )
    assert restatement["after"]["forgivenessAmount"] == money("0.00")
    await finance.reconcile(debt=[(debt, "2.00")], credit=[], receiving="1098.00")


async def test_migration_round_trip_preserves_populated_history_and_refuses_loss(
    finance: Finance, postgres_engine: AsyncEngine
) -> None:
    await finance.advance("100.00")
    source = await finance.cash("100.00")
    prior = await correct(finance.client, finance.actor, finance.base, correction(source, "70.00"))
    path = finance.source_path(source)
    effective = await read(finance.client, path)
    await _migrate(postgres_engine, revision="20261203_01", downgrade=True)
    async with postgres_engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "20261203_01"
        )
    await _migrate(postgres_engine, revision="head", downgrade=False)
    assert await read(finance.client, path) == effective
    assert await read(finance.client, f"{path}/corrections") == [prior]

    plan = await finance.cancel(source)
    with pytest.raises(DBAPIError, match="Settlement cancellations have been admitted"):
        await _migrate(postgres_engine, revision="20261203_01", downgrade=True)
    async with postgres_engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "20261204_01"
        )
    assert await read(finance.client, f"{path}/corrections") == [prior, plan]


@pytest.mark.parametrize("cancel_origin", [True, False])
async def test_previous_application_release_stays_at_its_original_fragment(
    finance: Finance, cancel_origin: bool
) -> None:
    origin = await finance.credit("30.00")
    debt = await finance.advance("25.00", "2026-10-23")
    applied = await finance.applied("20.00", debt)
    prior = await correct(
        finance.client, finance.actor, finance.base, correction(origin, "15.00", "retainCredit")
    )
    await finance.reconcile(debt=[(debt, "10.00")], credit=[(origin, "0.00")], receiving="1015.00")
    plan = await finance.cancel(origin if cancel_origin else applied)
    [fragment] = plan["cancellation"]["applications"]
    assert fragment["originalApplied"] == money("20.00")
    assert fragment["appliedBefore"] == money("15.00")
    assert fragment["released"] == money("15.00")
    assert fragment["originSettlementId"] == origin["id"]
    history = await read(finance.client, finance.source_path(origin) + "/corrections")
    assert history[0] == prior
    old_release = prior["creditCorrection"]["applications"][0]["restatementTransactionId"]
    before = {effect["transactionId"] for effect in plan["financialEffectsBefore"]}
    after = {effect["transactionId"] for effect in plan["financialEffectsAfter"]}
    assert {old_release, fragment["applicationTransactionId"]} <= before - after
    await finance.reconcile(
        debt=[(debt, "25.00")],
        credit=[(origin, "0.00" if cancel_origin else "15.00")],
        receiving="1000.00" if cancel_origin else "1015.00",
    )


async def test_integrated_prior_corrections_multiple_origins_and_actual_return(
    finance: Finance,
) -> None:
    x = await finance.credit("20.00")
    y = await finance.credit("30.00")
    a = await finance.advance("100.00")
    source, earlier = await combined_and_correct(finance, a)
    redated = await correct_settlement(
        finance.client, finance.actor, finance.base, source, "2026-10-24"
    )
    b = await finance.advance("50.00", "2026-10-23")
    applied = await finance.applied("30.00", a, b)
    returned = await finance.returned("8.00")
    await finance.reconcile(
        debt=[(a, "0.00"), (b, "35.00")],
        credit=[(x, "0.00"), (y, "12.00")],
        receiving="1110.00",
        paying="492.00",
        expense="25.00",
    )
    plan = await finance.cancel(source)
    assert plan["before"]["forgivenessAmount"] == money("25.00")
    assert {row["originSettlementId"] for row in plan["cancellation"]["applications"]} == {
        x["id"],
        y["id"],
    }
    assert all(
        row["appliedBefore"] == row["appliedAfter"] for row in plan["cancellation"]["applications"]
    )
    assert plan["cancellation"]["returns"][0]["returnedAfter"] == money("8.00")
    assert await read(finance.client, finance.source_path(source) + "/corrections") == [
        earlier,
        redated,
        plan,
    ]
    assert await read(finance.client, finance.source_path(applied)) == applied
    assert await read(finance.client, finance.source_path(returned)) == returned
    await finance.reconcile(
        debt=[(a, "85.00"), (b, "35.00")],
        credit=[(x, "0.00"), (y, "12.00")],
        receiving="1050.00",
        paying="492.00",
    )


@pytest.mark.parametrize("failure", ["rollback", "committed_response_loss"])
async def test_10_stale_atomic_and_durable_original_action(
    finance: Finance, postgres_database_url: str, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    a = await finance.advance("40.00")
    source = await finance.credit("70.00")
    b = await finance.advance("50.00", "2026-10-23")
    stale, _ = await finance.preview(source)
    await finance.applied("20.00", b)
    rejected = await finance.submit(stale)
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "finance_settlement_correction_preview_stale"
    await finance.reconcile(
        debt=[(a, "0.00"), (b, "30.00")], credit=[(source, "10.00")], receiving="1070.00"
    )
    command, _ = await finance.preview(source)
    headers = finance.headers()
    check = settlement_cancellation._verify_effects
    handle = ASGITransport.handle_async_request
    path = finance.source_path(source)
    post_path = f"{finance.base}/settlement-corrections"

    async def abort(*args: Any, **kwargs: Any) -> None:
        await check(*args, **kwargs)
        raise RuntimeError("Injected failure after financial writes")

    async def lost(transport: ASGITransport, request: Request) -> Response:
        response = await handle(transport, request)
        if request.method == "POST" and request.url.path == post_path:
            await response.aread()
            assert response.status_code == 201, response.text
            async with finance_client(
                database_url=postgres_database_url, actor=finance.actor
            ) as observer:
                assert (await read(observer, path))["cancelled"]
                [record] = await read(observer, f"{path}/corrections")
                assert record["id"] == response.json()["outcome"]["resource"]["id"]
                assert (await read(observer, f"{finance.participant}/positions"))[0][
                    "outstandingReceivables"
                ] == money("90.00")
            raise ReadError("Committed response lost", request=request)
        return response

    with monkeypatch.context() as fault:
        if failure == "rollback":
            fault.setattr(settlement_cancellation, "_verify_effects", abort)
            assert (await finance.submit(command, headers)).status_code == 500
            assert await read(finance.client, f"{path}/corrections") == []
            assert await read(finance.client, path) == source | {
                "creditOrigin": (await read(finance.client, path))["creditOrigin"]
            }
            await finance.reconcile(
                debt=[(a, "0.00"), (b, "30.00")], credit=[(source, "10.00")], receiving="1070.00"
            )
        else:
            fault.setattr(ASGITransport, "handle_async_request", lost)
            with pytest.raises(ReadError):
                await finance.submit(command, headers)
    async with finance_client(database_url=postgres_database_url, actor=finance.actor) as observer:
        lookup = await observer.get(
            f"/api/finance/submissions/{headers['Idempotency-Key']}", headers=headers
        )
        assert lookup.json()["state"] == ("unfinished" if failure == "rollback" else "terminal")
    receipt = await finance.submit(command, headers)
    assert receipt.status_code == 201, receipt.text
    if failure != "rollback":
        assert lookup.json()["receipt"] == receipt.json()
    assert (await finance.submit(command, headers)).json() == receipt.json()
    assert (await finance.submit(command | {"reason": str(uuid4())}, headers)).status_code == 409
    assert (await finance.submit(command)).status_code == 409
    await finance.reconcile(
        debt=[(a, "40.00"), (b, "50.00")], credit=[(source, "0.00")], receiving="1000.00"
    )


@pytest.mark.parametrize("winner", ["cancellation", "application"])
async def test_application_and_cancellation_serialize_in_both_orders(
    finance: Finance, monkeypatch: pytest.MonkeyPatch, winner: str
) -> None:
    a = await finance.advance("40.00")
    source = await finance.credit("70.00")
    b = await finance.advance("50.00", "2026-10-23")
    cancel, _ = await finance.preview(source)
    draft = application(finance.draft, [b["obligation"]["id"]], "20.00")
    preview = await finance.client.post(f"{finance.base}/settlements/preview", json=draft)
    assert preview.status_code == 200, preview.text
    apply = draft | {"previewToken": preview.json()["previewToken"]}

    leader_module: ModuleType
    follower_module: ModuleType
    if winner == "cancellation":
        leader_module, leader_method = settlement_cancellation, "_affected_graph"
        follower_module = credit_applications
    else:
        leader_module, leader_method = credit_applications, "preview_credit_application"
        follower_module = settlement_cancellation
    leader_read = getattr(leader_module, leader_method)
    follower_lock = follower_module.get_finance_account_for_update
    leader_locked = asyncio.Event()
    follower_started_locking = asyncio.Event()

    async def hold_leader(*args: Any, **kwargs: Any) -> Any:
        result = await leader_read(*args, **kwargs)
        leader_locked.set()
        await asyncio.wait_for(follower_started_locking.wait(), timeout=10)
        return result

    async def observe_follower(*args: Any, **kwargs: Any) -> Any:
        follower_started_locking.set()
        return await follower_lock(*args, **kwargs)

    async def cancel_receipt() -> Response:
        if winner != "cancellation":
            await asyncio.wait_for(leader_locked.wait(), timeout=10)
        return await finance.submit(cancel)

    async def apply_credit_command() -> Response:
        if winner != "application":
            await asyncio.wait_for(leader_locked.wait(), timeout=10)
        return await finance.client.post(
            f"{finance.base}/settlements",
            json=apply,
            headers=submission_headers(finance.actor.id) | {"Finance-Command-Version": "7"},
        )

    with monkeypatch.context() as race:
        race.setattr(leader_module, leader_method, hold_leader)
        race.setattr(follower_module, "get_finance_account_for_update", observe_follower)
        async with asyncio.TaskGroup() as tasks:
            cancellation_task = tasks.create_task(cancel_receipt())
            application_task = tasks.create_task(apply_credit_command())
    cancellation, applied = cancellation_task.result(), application_task.result()
    detail = await read(finance.client, finance.source_path(source))
    if winner == "cancellation":
        assert cancellation.status_code == 201, cancellation.text
        assert applied.status_code == 409, applied.text
        assert applied.json()["code"] == "finance_settlement_preview_stale"
        assert detail["cancelled"] is True
        await finance.reconcile(
            debt=[(a, "40.00"), (b, "50.00")], credit=[(source, "0.00")], receiving="1000.00"
        )
    else:
        assert applied.status_code == 201, applied.text
        assert cancellation.status_code == 409, cancellation.text
        assert cancellation.json()["code"] == "finance_settlement_correction_preview_stale"
        assert not detail.get("cancelled")
        application_id = applied.json()["outcome"]["resource"]["id"]
        [fragment] = (await read(finance.client, finance.source_path({"id": application_id})))[
            "allocations"
        ]
        assert fragment["originSettlementId"] == source["id"]
        assert fragment["creditApplied"] == money("20.00")
        await finance.reconcile(
            debt=[(a, "0.00"), (b, "30.00")], credit=[(source, "10.00")], receiving="1070.00"
        )


@pytest.mark.parametrize(
    "competitor", ["application", "return", "settlement", "advance", "account"]
)
async def test_cancellation_rechecks_graph_after_competing_write(
    finance: Finance, competitor: str
) -> None:
    a = await finance.advance("40.00")
    source = await finance.credit("70.00")
    b = await finance.advance("50.00", "2026-10-23")
    command, _ = await finance.preview(source)
    if competitor == "account":
        change, cancellation = await asyncio.gather(
            finance.client.patch(
                f"{finance.base}/accounts/{finance.receiving}", json={"name": "Updated receiving"}
            ),
            finance.submit(command),
        )
        assert change.status_code == 200, change.text
        assert cancellation.status_code in (201, 409), cancellation.text
        if cancellation.status_code == 409:
            assert cancellation.json()["code"] == "finance_settlement_correction_preview_stale"
        return
    path, body, version = {
        "application": (
            "/settlements",
            application(finance.draft, [b["obligation"]["id"]], "20.00"),
            "7",
        ),
        "return": (
            "/settlements",
            credit_return(finance.draft, "10.00") | {"payingAccountId": finance.paying},
            "8",
        ),
        "settlement": ("/settlement-corrections", correction(source, "65.00", "retainCredit"), "1"),
        "advance": (
            "/advance-corrections",
            {
                "advanceId": a["id"],
                "correctedTransactionDate": "2026-10-21",
                "reason": "Correct Advance date",
            },
            "3",
        ),
    }[competitor]
    preview = await finance.client.post(f"{finance.base}{path}/preview", json=body)
    assert preview.status_code == 200, preview.text
    other, cancellation = await asyncio.gather(
        finance.client.post(
            f"{finance.base}{path}",
            json=body | {"previewToken": preview.json()["previewToken"]},
            headers=submission_headers(finance.actor.id) | {"Finance-Command-Version": version},
        ),
        finance.submit(command),
    )
    assert cancellation.status_code in (201, 409), cancellation.text
    assert other.status_code in (201, 409), other.text
    if cancellation.status_code == 409:
        assert other.status_code == 201
        assert cancellation.json()["code"] == "finance_settlement_correction_preview_stale"
    else:
        assert (await read(finance.client, finance.source_path(source)))["cancelled"]
