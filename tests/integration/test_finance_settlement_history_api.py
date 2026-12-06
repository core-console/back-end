"""Batched Repayment History through HTTP on guarded PostgreSQL."""

from typing import Any

import pytest

from integration.test_finance_forgiveness import forgiveness
from integration.test_finance_forgiveness_settlement_corrections import settle
from integration.test_finance_history_api import _finance_client
from integration.test_finance_settlement_cancellation import (
    Finance,
    advance_client,
    combined_and_correct,
    finance,
)
from integration.test_finance_settlement_corrections import correct, correction, money
from integration.test_finance_settlements import confirm

pytestmark = pytest.mark.anyio
__all__ = ["advance_client", "finance"]


def summary(
    source: dict[str, Any], kind: str, amount: str, *, cancelled: bool = False, **amounts: str
) -> dict[str, Any]:
    return {
        **{
            field: source[field]
            for field in ("id", "ledgerId", "participantId", "transactionDate", "confirmationOrder")
        },
        "kind": kind,
        "amount": money(amount),
        "cancelled": cancelled,
        **{name: money(value) for name, value in amounts.items()},
    }


async def test_repayment_history_summarizes_growing_mixed_activity(
    finance: Finance, postgres_database_url: str
) -> None:
    client, actor, base, draft = finance.client, finance.actor, finance.base, finance.draft
    debt = await finance.advance("100.00")
    combined, combined_revision = await combined_and_correct(finance, debt)
    path = f"{finance.participant}/settlements"

    statements: list[str] = []
    async with _finance_client(
        database_url=postgres_database_url, actor=actor, statement_log=statements
    ) as reader:
        small = await reader.get(path)
        small_count = len(statements)
        waived = await settle(
            client, actor, base, forgiveness(draft, [debt["obligation"]["id"]], "5.00")
        )
        cash = await finance.cash("10.00")
        await correct(client, actor, base, correction(cash, "8.00"))
        origin = await finance.credit("22.00")
        credit_only = await finance.credit("30.00")
        later_debt = await finance.advance("100.00", "2026-10-23")
        applied = await finance.applied("35.00", later_debt)
        await correct(client, actor, base, correction(origin, "12.00", "retainCredit"))
        returned = await finance.returned("5.00")
        payments = [
            await confirm(
                client, actor, base, finance.receipt("1.00") | {"transactionDate": "2026-10-26"}
            )
            for _ in range(5)
        ]
        cancelled_revision = await finance.cancel(payments[-1])
        assert (await client.post(f"{finance.participant}/archive")).status_code == 200

        statements.clear()
        large = await reader.get(path)
        large_count = len(statements)

    assert small.status_code == large.status_code == 200
    assert small_count == large_count <= 5
    combined_summary = summary(combined, "combined", "60.00", forgivenessAmount="25.00")
    assert small.json() == [combined_summary]
    expected = [
        combined_summary,
        summary(waived, "forgiveness", "5.00"),
        summary(cash, "cashReceipt", "8.00"),
        summary(origin, "cashReceipt", "12.00"),
        summary(credit_only, "cashReceipt", "30.00"),
        summary(applied, "creditApplication", "25.00", originalCreditApplied="35.00"),
        summary(returned, "creditReturn", "5.00"),
        *(summary(payment, "cashReceipt", "1.00") for payment in payments[:-1]),
        summary(payments[-1], "cashReceipt", "0.00", cancelled=True),
    ]
    assert large.json() == sorted(
        expected, key=lambda row: (row["transactionDate"], row["confirmationOrder"])
    )
    current_application = (await client.get(finance.source_path(applied))).json()
    assert current_application["amount"] == money("35.00")
    assert current_application["effectiveAmount"] == money("25.00")
    assert len(current_application["allocations"]) == len(current_application["origins"]) == 2
    assert (await client.get(finance.source_path(combined) + "/corrections")).json() == [
        combined_revision
    ]
    assert (await client.get(finance.source_path(payments[-1]) + "/corrections")).json() == [
        cancelled_revision
    ]
