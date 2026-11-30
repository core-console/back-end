"""Receiving Account restatement through HTTP and guarded PostgreSQL."""

import asyncio
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, ReadError, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.dml import Update

from core_console.modules.finance import settlements
from core_console.modules.finance.models import FinanceAccount, FinanceAccountMovement
from core_console.modules.finance.queries import get_finance_account_for_update
from core_console.modules.finance.settlement_models import FinanceSettlement
from core_console.modules.finance.submission_models import FinanceSubmission
from core_console.modules.users.models import User
from integration.finance_submission_helpers import create_finance_resource, submission_headers
from integration.test_finance_api import finance_client
from integration.test_finance_attribution_corrections import (
    correct_attribution,
    participant,
    settlement_attribution,
)
from integration.test_finance_combined_settlements import combined
from integration.test_finance_credit_applications import application, apply_credit, retain_credit
from integration.test_finance_credit_returns import credit_return, return_credit
from integration.test_finance_forgiveness_settlement_corrections import settle
from integration.test_finance_settlement_corrections import correct, correction, money
from integration.test_finance_settlements import advance, advance_client, confirm, repayment
from integration.test_finance_surplus import accepted, confirm_income

pytestmark = pytest.mark.anyio
__all__ = ["advance_client"]


async def account(
    client: AsyncClient,
    actor: User,
    base: str,
    name: str,
    opening: str = "200.00",
    *,
    nature: str = "asset",
    currency: str = "CNY",
    start: str = "2026-10-01",
) -> str:
    response = await create_finance_resource(
        client,
        f"{base}/accounts",
        owner_id=actor.id,
        json={
            "name": name,
            "nature": nature,
            "currency": currency,
            "openingBalance": money(opening, currency),
            "trackingStartDate": start,
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def read(client: AsyncClient, path: str, **params: str) -> Any:
    response = await client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def intent(source: dict[str, Any], target: str) -> dict[str, Any]:
    return {
        "settlementId": source["id"],
        "correctedReceivingAccountId": target,
        "reason": "Cash originally arrived in this Account",
    }


async def command(client: AsyncClient, base: str, body: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(f"{base}/settlement-corrections/preview", json=body)
    assert response.status_code == 200, response.text
    return body | {"previewToken": response.json()["previewToken"]}


async def adjustment(
    client: AsyncClient, actor: User, base: str, id: str, expected: str, target: str
) -> Any:
    response = await create_finance_resource(
        client,
        f"{base}/balance-adjustments",
        owner_id=actor.id,
        json={
            "accountId": id,
            "transactionDate": "2026-10-25",
            "expectedAccountNature": "asset",
            "expectedDerivedBalance": money(expected),
            "targetBalance": money(target),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["transaction"]


async def test_receiving_account_correction_serializes_with_repayment_on_same_obligation(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
    postgres_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, actor, base, draft = advance_client
    new = await account(client, actor, base, "Correct receiving")
    next_receiving = await account(client, actor, base, "Separate repayment receiving")
    debt = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receivable_id = UUID(debt["obligation"]["receivableAccountId"])
    receipt = await confirm(client, actor, base, repayment(draft, "40.00"))
    body = await command(client, base, intent(receipt, new))
    next_payment = repayment(draft, "30.00") | {"receivingAccountId": next_receiving}
    next_preview = await client.post(f"{base}/settlements/preview", json=next_payment)
    assert next_preview.status_code == 200, next_preview.text

    before_move = asyncio.Event()
    resume_correction = asyncio.Event()
    repayment_attempted = asyncio.Event()
    execute = AsyncSession.execute

    async def pause_movement_update(
        session: AsyncSession, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if (
            isinstance(statement, Update)
            and statement.entity_description.get("entity") is FinanceAccountMovement
        ):
            before_move.set()
            await resume_correction.wait()
        return await execute(session, statement, *args, **kwargs)

    async def observe_repayment_lock(
        session: AsyncSession, *, ledger_id: UUID, account_id: UUID
    ) -> FinanceAccount | None:
        if account_id == receivable_id:
            repayment_attempted.set()
        return await get_finance_account_for_update(
            session, ledger_id=ledger_id, account_id=account_id
        )

    monkeypatch.setattr(AsyncSession, "execute", pause_movement_update)
    monkeypatch.setattr(settlements, "get_finance_account_for_update", observe_repayment_lock)
    correction_task = asyncio.create_task(
        client.post(
            f"{base}/settlement-corrections",
            json=body,
            headers=submission_headers(actor.id) | {"Finance-Command-Version": "4"},
        )
    )
    repayment_task = None
    counterpart_was_locked = False
    try:
        await asyncio.wait_for(before_move.wait(), timeout=5)
        try:
            await postgres_session.scalar(
                select(FinanceAccount.id)
                .where(FinanceAccount.id == receivable_id)
                .with_for_update(nowait=True)
            )
        except DBAPIError as error:
            assert getattr(error.orig, "sqlstate", None) == "55P03"
            counterpart_was_locked = True
        finally:
            await postgres_session.rollback()
        await postgres_session.refresh(actor)
        repayment_task = asyncio.create_task(
            client.post(
                f"{base}/settlements",
                json=next_payment | {"previewToken": next_preview.json()["previewToken"]},
                headers=submission_headers(actor.id),
            )
        )
        await asyncio.wait_for(repayment_attempted.wait(), timeout=5)
    finally:
        resume_correction.set()
        corrected = await correction_task
        if repayment_task:
            paid = await repayment_task

    assert counterpart_was_locked, (
        "The Correction reached its movement write without locking the receivable"
    )
    assert corrected.status_code == paid.status_code == 201, (corrected.text, paid.text)
    accounts = {a["id"]: a["currentBalance"] for a in await read(client, f"{base}/accounts")}
    assert accounts[str(draft["fundingAccountId"])] == money("0.00")
    assert accounts[new] == money("240.00")
    assert accounts[next_receiving] == money("230.00")
    assert accounts[str(receivable_id)] == money("30.00")
    assert len(await read(client, f"{base}/settlements/{receipt['id']}/corrections")) == 1


async def test_reassigns_70_in_confirmed_order_and_preserves_later_fixed_adjustment(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    old = await account(client, actor, base, "A", "500.00")
    new = await account(client, actor, base, "B")
    for amount, date in [("40.00", "2026-10-20"), ("60.00", "2026-10-21")]:
        await advance(client, actor, base, draft, amount, date)
    receipt = await confirm(
        client, actor, base, repayment(draft, "70.00") | {"receivingAccountId": old}
    )
    assert [a["cashPaid"] for a in receipt["allocations"]] == [money("40.00"), money("30.00")]
    summary = await read(client, f"{base}/overview", month="2026-10")
    body = intent(receipt, new)
    plan = await correct_attribution(client, actor, base, "settlement-corrections", body, "4")
    assert [(a["balanceBefore"], a["balanceAfter"]) for a in plan["accountEffects"]] == [
        (money("570.00"), money("500.00")),
        (money("200.00"), money("270.00")),
    ]
    assert plan["before"] == plan["after"]
    assert await read(client, f"{base}/settlements/{receipt['id']}") == (
        receipt | {"receivingAccountId": new}
    )
    assert (await read(client, f"{base}/overview", month="2026-10"))["monthSummaryByCurrency"] == (
        summary["monthSummaryByCurrency"]
    )
    for id in receipt["transactionIds"]:
        detail = await read(client, f"{base}/transactions/{id}")
        assert detail["destinationAccount"]["id"] == new
        assert detail["transactionDate"] == receipt["transactionDate"]
        blocked = await client.delete(f"{base}/transactions/{id}")
        assert blocked.json()["code"] == "finance_linked_record_protected"
        replacement = await client.put(
            f"{base}/transactions/{id}",
            json={
                "kind": "internalTransfer",
                "sourceAccountId": detail["sourceAccount"]["id"],
                "destinationAccountId": old,
                "transactionDate": receipt["transactionDate"],
                "amount": detail["destinationAmount"],
            },
        )
        assert replacement.json()["code"] == "finance_linked_record_protected"
    adjusted = await adjustment(client, actor, base, new, "270.00", "285.00")
    reversed_plan = await correct_attribution(
        client, actor, base, "settlement-corrections", intent(receipt, old), "4"
    )
    assert [(a["balanceBefore"], a["balanceAfter"]) for a in reversed_plan["accountEffects"]] == [
        (money("285.00"), money("215.00")),
        (money("500.00"), money("570.00")),
    ]
    assert await read(client, f"{base}/transactions/{adjusted['id']}") == adjusted
    assert [
        t["id"] for t in (await read(client, f"{base}/transactions", accountId=new))["items"]
    ] == [
        adjusted["id"],
    ]
    assert {
        t["id"] for t in (await read(client, f"{base}/transactions", accountId=old))["items"]
    } == (set(receipt["transactionIds"]))
    history = await read(client, f"{base}/settlements/{receipt['id']}/corrections")
    assert history == [plan, reversed_plan]


async def test_combined_cash_60_reduces_liability_and_keeps_40_expense(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    new = await account(client, actor, base, "Card", "250.00", nature="liability")
    debt = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await settle(
        client, actor, base, combined(draft, [debt["obligation"]["id"]], "60.00", "40.00")
    )
    plan = await correct_attribution(
        client, actor, base, "settlement-corrections", intent(receipt, new), "4"
    )
    assert plan["accountEffects"][1]["balanceAfter"] == money("190.00")
    assert plan["after"]["forgivenessAmount"] == money("40.00")
    assert [o["remaining"] for o in plan["obligationsAfter"]] == [money("0.00")]
    assert next(e for e in plan["financialEffectsBefore"] if e["kind"] == "expense") == (
        next(e for e in plan["financialEffectsAfter"] if e["kind"] == "expense")
    )
    summary = await read(client, f"{base}/overview", month="2026-10")
    assert summary["monthSummaryByCurrency"][0]["expense"] == money("40.00")


async def test_accepted_surplus_reclassifies_receiving_account_and_preserves_income_category(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    new = await account(client, actor, base, "Correct cash")
    category = await create_finance_resource(
        client,
        f"{base}/categories",
        owner_id=actor.id,
        json={"name": "Surplus"},
    )
    category_id = category.json()["id"]
    await advance(client, actor, base, draft, "100.00", "2026-10-20")
    body = accepted(draft) | {
        "categoryAllocations": [{"amount": money("2.00"), "categoryId": category_id}],
    }
    receipt = await confirm_income(client, actor, base, body)
    assert (await client.post(f"{base}/categories/{category_id}/archive")).status_code == 200
    plan = await correct_attribution(
        client, actor, base, "settlement-corrections", intent(receipt, new), "4"
    )
    assert plan["accountEffects"][1]["balanceAfter"] == money("302.00")
    assert plan["after"]["acceptedSurplus"] == money("2.00")
    assert plan["after"]["categoryId"] == category_id
    summary = await read(client, f"{base}/overview", month="2026-10")
    assert summary["monthSummaryByCurrency"][0]["income"] == money("2.00")
    income_id = next(
        e["transactionId"] for e in plan["financialEffectsAfter"] if e["kind"] == "income"
    )
    detail = await read(client, f"{base}/transactions/{income_id}")
    assert detail["account"]["id"] == new
    assert detail["economicAmount"] == money("2.00")
    assert detail["categoryAllocations"][0]["category"]["id"] == category_id


async def test_credit_origin_120_keeps_12_applied_and_actual_return_8_on_original_account(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    new = await account(client, actor, base, "Correct cash")
    await advance(client, actor, base, draft, "90.00", "2026-10-20")
    receipt = await retain_credit(client, actor, base, draft, "120.00")
    debt = await advance(client, actor, base, draft, "50.00", "2026-10-23")
    applied = await apply_credit(
        client, actor, base, application(draft, [debt["obligation"]["id"]], "12.00")
    )
    returned = await return_credit(client, actor, base, credit_return(draft, "8.00"))
    positions_path = f"{base}/participants/{draft['participantId']}/positions"
    positions = await read(client, positions_path)
    plan = await correct_attribution(
        client, actor, base, "settlement-corrections", intent(receipt, new), "4"
    )
    assert plan["accountEffects"][1]["balanceAfter"] == money("320.00")
    credit = plan["creditCorrection"]
    assert credit["origin"]["amount"] == money("30.00")
    assert credit["availableAfter"] == money("10.00")
    assert credit["applications"][0]["appliedAfter"] == money("12.00")
    assert credit["returns"][0]["originAmount"] == money("8.00")
    assert await read(client, positions_path) == positions
    for source in (applied, returned):
        assert await read(client, f"{base}/settlements/{source['id']}") == source
    return_tx = await read(client, f"{base}/transactions/{returned['transactionIds'][0]}")
    assert return_tx["sourceAccount"]["id"] == draft["fundingAccountId"]
    assert return_tx["transactionDate"] == returned["transactionDate"]


@pytest.mark.parametrize("prior", ["amount", "attribution", "unallocated"])
async def test_preserves_prior_corrections_and_all_cash_legs(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
    prior: str,
) -> None:
    client, actor, base, draft = advance_client
    new = await account(client, actor, base, "Correct cash")
    prior_plan = None
    if prior == "unallocated":
        receipt = await retain_credit(client, actor, base, draft, "80.00")
    else:
        await advance(client, actor, base, draft, "100.00", "2026-10-20")
        receipt = await confirm(client, actor, base, repayment(draft, "80.00"))
        if prior == "amount":
            prior_plan = await correct(client, actor, base, correction(receipt, "70.00"))
        else:
            blair = await participant(client, base, "Blair")
            prior_plan = await correct_attribution(
                client,
                actor,
                base,
                "settlement-corrections",
                settlement_attribution(receipt, blair),
                "3",
            )
    plan = await correct_attribution(
        client, actor, base, "settlement-corrections", intent(receipt, new), "4"
    )
    assert plan["accountEffects"][1]["balanceAfter"] == money(
        "270.00" if prior == "amount" else "280.00"
    )
    cash = [
        m["amount"]
        for e in plan["financialEffectsAfter"]
        for m in e["movements"]
        if m["accountId"] == new
    ]
    assert sorted(m["amount"] for m in cash) == (
        ["-10.00", "80.00"] if prior == "amount" else ["80.00"]
    )
    history = await read(client, f"{base}/settlements/{receipt['id']}/corrections")
    assert history == ([prior_plan] if prior_plan else []) + [plan]


async def test_archive_tracking_date_currency_managed_and_ledger_boundaries(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    old = await account(client, actor, base, "Old Account")
    new = await account(client, actor, base, "Eligible", start="2026-11-10")
    late = await account(client, actor, base, "Too late", start="2026-11-11")
    archived = await account(client, actor, base, "Archived")
    usd = await account(client, actor, base, "USD", currency="USD")
    debt = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await confirm(
        client,
        actor,
        base,
        repayment(draft, "70.00")
        | {
            "receivingAccountId": old,
            "transactionDate": "2026-11-10",
        },
    )
    for id in (archived, old):
        assert (await client.post(f"{base}/accounts/{id}/archive")).status_code == 200
    ledger = await client.post(
        "/api/finance/ledgers", json={"name": "Other"}, headers=submission_headers(actor.id)
    )
    other = await account(
        client,
        actor,
        f"/api/finance/ledgers/{ledger.json()['outcome']['resource']['id']}",
        "Foreign",
    )
    for id, status, code in [
        (late, 422, "validation_error"),
        (usd, 422, "validation_error"),
        (old, 422, "validation_error"),
        (archived, 409, "finance_account_archived"),
        (debt["obligation"]["receivableAccountId"], 409, "finance_linked_record_protected"),
        (other, 404, "finance_account_not_found"),
    ]:
        response = await client.post(
            f"{base}/settlement-corrections/preview", json=intent(receipt, id)
        )
        assert response.status_code == status, response.text
        assert response.json()["code"] == code
    mixed = await client.post(
        f"{base}/settlement-corrections/preview",
        json=intent(receipt, new) | {"amount": money("70.00")},
    )
    assert mixed.status_code == 422
    assert await read(client, f"{base}/settlements/{receipt['id']}/corrections") == []
    plan = await correct_attribution(
        client, actor, base, "settlement-corrections", intent(receipt, new), "4"
    )
    assert plan["receivingAccountChange"]["before"] == {"id": old, "name": "Old Account"}
    assert plan["receivingAccountChange"]["after"] == {"id": new, "name": "Eligible"}


@pytest.mark.parametrize("failure", ["rollback", "response_loss"])
async def test_stale_preview_and_durable_confirmation_recovery(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
    postgres_session: AsyncSession,
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    client, actor, base, draft = advance_client
    new = await account(client, actor, base, "Correct cash")
    await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "70.00"))
    path = f"{base}/settlement-corrections"
    history_path = f"{base}/settlements/{receipt['id']}/corrections"
    body = intent(receipt, new)
    stale = await command(client, base, body)
    await adjustment(client, actor, base, new, "200.00", "215.00")
    headers = submission_headers(actor.id) | {"Finance-Command-Version": "4"}
    rejected = await client.post(path, json=stale, headers=headers)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "finance_settlement_correction_preview_stale"
    assert await read(client, history_path) == []

    fresh = await command(client, base, body)
    headers = submission_headers(actor.id) | {"Finance-Command-Version": "4"}
    real_flush = AsyncSession.flush
    real_request = ASGITransport.handle_async_request

    async def fail_after_movement(session: AsyncSession, objects: Any = None) -> None:
        changed = any(isinstance(row, FinanceSettlement) for row in session.dirty)
        await real_flush(session, objects)
        if changed:
            raise RuntimeError("Injected failure after receiving Account and movement writes")

    async def lose_response(transport: ASGITransport, request: Request) -> Response:
        response = await real_request(transport, request)
        assert response.status_code == 201, response.text
        row = await postgres_session.get(FinanceSettlement, UUID(receipt["id"]))
        assert row is not None and str(row.receiving_account_id) == new
        submission = await postgres_session.get(
            FinanceSubmission, (actor.id, UUID(headers["Idempotency-Key"]))
        )
        assert submission is not None and submission.terminal_outcome is not None
        await postgres_session.rollback()
        raise ReadError("Committed receiving Account Correction response lost", request=request)

    with monkeypatch.context() as fault:
        if failure == "rollback":
            before = await read(client, f"{base}/accounts")
            fault.setattr(AsyncSession, "flush", fail_after_movement)
            response = await client.post(path, json=fresh, headers=headers)
            assert response.status_code == 500, response.text
            assert await read(client, f"{base}/accounts") == before
            assert await read(client, history_path) == []
        else:
            fault.setattr(ASGITransport, "handle_async_request", lose_response)
            with pytest.raises(ReadError):
                await client.post(path, json=fresh, headers=headers)
    await postgres_session.refresh(actor)
    async with finance_client(database_url=postgres_database_url, actor=actor) as restarted:
        lookup = await restarted.get(
            f"/api/finance/submissions/{headers['Idempotency-Key']}", headers=headers
        )
        assert lookup.json()["state"] == (
            "terminal" if failure == "response_loss" else "unfinished"
        )
        response = await restarted.post(path, json=fresh, headers=headers)
        assert response.status_code == 201, response.text
        if failure == "response_loss":
            assert response.json() == lookup.json()["receipt"]
        assert (await restarted.post(path, json=fresh, headers=headers)).json() == response.json()
        [history] = await read(restarted, history_path)
        assert history["accountEffects"][1]["balanceAfter"] == money("285.00")
