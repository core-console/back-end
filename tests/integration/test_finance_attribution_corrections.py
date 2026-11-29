"""Participant attribution Corrections through the Finance HTTP contract."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, ReadError, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from core_console.modules.finance.advance_correction_models import (
    FinanceAdvanceCorrectionTransaction,
)
from core_console.modules.finance.queries import get_finance_account_balance
from core_console.modules.finance.settlement_models import FinanceCreditOrigin, FinanceSettlement
from core_console.modules.users.models import User
from integration.finance_submission_helpers import submission_headers
from integration.test_finance_advance_cash_corrections import share_correction
from integration.test_finance_advance_forgiveness_corrections import _settle
from integration.test_finance_api import finance_client
from integration.test_finance_credit_applications import application, apply_credit, retain_credit
from integration.test_finance_credit_returns import credit_return, return_credit
from integration.test_finance_forgiveness import forgiveness
from integration.test_finance_settlement_corrections import money
from integration.test_finance_settlements import advance, advance_client, confirm, repayment

pytestmark = pytest.mark.anyio
__all__ = ["advance_client"]


async def participant(client: AsyncClient, base: str, name: str) -> str:
    response = await client.post(f"{base}/participants", json={"name": name})
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def correct_attribution(
    client: AsyncClient,
    actor: User,
    base: str,
    route: str,
    body: dict[str, Any],
    version: str,
) -> Any:
    preview = await client.post(f"{base}/{route}/preview", json=body)
    assert preview.status_code == 200, preview.text
    receipt = await client.post(
        f"{base}/{route}",
        json=body | {"previewToken": preview.json()["previewToken"]},
        headers=submission_headers(actor.id) | {"Finance-Command-Version": version},
    )
    assert receipt.status_code == 201, receipt.text
    correction_id = receipt.json()["outcome"]["resource"]["id"]
    detail = await client.get(f"{base}/{route}/{correction_id}")
    assert detail.status_code == 200, detail.text
    return detail.json()


def debtor_correction(
    source: dict[str, Any], blair: str, reassigned: str, retained: str = "0.00"
) -> dict[str, Any]:
    original = source["obligation"]["participantId"]
    shares = [{"participantId": blair, "amount": money(reassigned)}]
    if retained != "0.00":
        shares.insert(0, {"participantId": original, "amount": money(retained)})
    return share_correction(source, source["amount"]["amount"], "0.00") | {
        "participantShares": shares,
        "debtorAttribution": {"originalParticipantId": original, "correctedParticipantId": blair},
        "reason": "Blair incurred the attributed share",
    }


def settlement_attribution(receipt: dict[str, Any], blair: str) -> dict[str, Any]:
    return {
        "settlementId": receipt["id"],
        "amount": receipt["amount"],
        "correctedParticipantId": blair,
        "reason": "Blair actually paid the receipt",
        "excessDisposition": "retainCredit",
        "categoryId": None,
    }


async def test_released_credit_allocation_keeps_debtor_correction_eligible(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    casey = await participant(client, base, "Casey")
    await advance(client, actor, base, draft, "30.00", "2026-10-20")
    receipt = await retain_credit(client, actor, base, draft, "60.00")
    debt = await advance(client, actor, base, draft, "40.00", "2026-10-23")
    applied = await apply_credit(
        client, actor, base, application(draft, [debt["obligation"]["id"]], "20.00")
    )
    await correct_attribution(
        client, actor, base, "settlement-corrections", settlement_attribution(receipt, blair), "3"
    )
    source = (await client.get(f"{base}/advances/{debt['id']}")).json()
    assert source["obligation"]["creditApplied"] == money("0.00")
    application_url = f"{base}/settlements/{applied['id']}"
    history = (await client.get(application_url)).json()
    plan = await correct_attribution(
        client, actor, base, "advance-corrections", debtor_correction(debt, casey, "40.00"), "2"
    )
    assert source["hasConfirmedAllocations"] is True
    assert plan["after"]["hasConfirmedAllocations"] is True
    assert not plan.get("creditApplications")
    assert next(o for o in plan["after"]["obligations"] if o["participantId"] == casey)[
        "remaining"
    ] == money("40.00")
    assert (await client.get(application_url)).json() == history
    [allocation] = history["allocations"]
    assert allocation["creditApplied"] == money("20.00")
    assert allocation["effectiveCreditApplied"] == money("0.00")
    assert allocation["originSettlementId"] == receipt["id"]
    assert history["confirmationOrder"] == applied["confirmationOrder"]


async def test_later_receipt_retains_original_and_restated_debt_at_its_confirmation(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    await advance(client, actor, base, draft, "100.00", "2026-10-20")
    first = await confirm(client, actor, base, repayment(draft, "60.00"))
    later = await confirm(client, actor, base, repayment(draft, "20.00"))
    assert later["allocations"][0]["remainingAfter"] == money("20.00")
    await confirm(client, actor, base, repayment(draft, "10.00"))
    await correct_attribution(
        client, actor, base, "settlement-corrections", settlement_attribution(first, blair), "3"
    )
    historical = (await client.get(f"{base}/settlements/{later['id']}")).json()
    [allocation] = historical["allocations"]
    assert allocation["remainingAfter"] == money("80.00")
    assert allocation["originalRemainingAfter"] == money("20.00")
    assert allocation["cashPaid"] == money("20.00")
    for key in ("amount", "receivingAccountId", "transactionIds", "confirmationOrder"):
        assert historical[key] == later[key]


async def test_correcting_debtor_preserves_truthful_payer_and_receipt(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    original = str(draft["participantId"])
    blair = await participant(client, base, "Blair")
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "60.00"))
    result = await correct_attribution(
        client, actor, base, "advance-corrections", debtor_correction(source, blair, "100.00"), "2"
    )
    positions = {p["participantId"]: p for p in result["participantPositions"]}
    assert positions[original]["outstandingReceivablesAfter"] == money("0.00")
    assert positions[original]["availableCreditAfter"] == money("60.00")
    assert positions[blair]["outstandingReceivablesAfter"] == money("100.00")
    assert positions[blair]["availableCreditAfter"] == money("0.00")
    assert result["fundingChanged"] is False
    assert result["cashReleases"][0]["settlementId"] == receipt["id"]
    current = (await client.get(f"{base}/settlements/{receipt['id']}")).json()
    assert current["participantId"] == original
    assert current["amount"] == money("60.00")
    assert current["confirmationOrder"] == receipt["confirmationOrder"]


@pytest.mark.parametrize("other_debt", [False, True])
async def test_wrong_payer_reopens_same_debt_and_retains_credit_with_no_target_replacement(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]], other_debt: bool
) -> None:
    client, actor, base, draft = advance_client
    alex = str(draft["participantId"])
    blair = await participant(client, base, "Blair")
    debt = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    obligation = debt["obligation"]["id"]
    blair_draft = draft | {"participantId": blair}
    blair_debt = (
        await advance(client, actor, base, blair_draft, "100.00", "2026-10-20")
        if other_debt
        else None
    )
    pay = repayment(draft, "60.00") | {"selectedObligationIds": [obligation]}
    payment_preview = await client.post(f"{base}/settlements/preview", json=pay)
    assert payment_preview.status_code == 200, payment_preview.text
    payment = await client.post(
        f"{base}/settlements",
        json=pay | {"previewToken": payment_preview.json()["previewToken"]},
        headers=submission_headers(actor.id) | {"Finance-Command-Version": "4"},
    )
    assert payment.status_code == 201, payment.text
    receipt_id = payment.json()["outcome"]["resource"]["id"]
    receipt = (await client.get(f"{base}/settlements/{receipt_id}")).json()
    bank = f"{base}/accounts/{draft['fundingAccountId']}"
    before_bank = (await client.get(bank)).json()
    result = await correct_attribution(
        client, actor, base, "settlement-corrections", settlement_attribution(receipt, blair), "3"
    )
    assert result["participantId"] == alex
    assert result["correctedParticipantId"] == blair
    assert result["selectedObligationIds"] == [obligation]
    [allocation] = result["after"]["allocations"]
    assert allocation["obligationId"] == obligation
    assert allocation["originalCashPaid"] == money("60.00")
    assert allocation["cashPaid"] == money("0.00")
    assert result["after"]["retainedCredit"] == money("60.00")
    a = (await client.get(f"{base}/participants/{alex}/positions")).json()[0]
    b = (await client.get(f"{base}/participants/{blair}/positions")).json()[0]
    assert a["outstandingReceivables"] == money("100.00")
    assert a["availableCredits"] == money("0.00")
    assert b["outstandingReceivables"] == money("100.00" if other_debt else "0.00")
    assert b["availableCredits"] == money("60.00")
    assert b["netExposure"] == money("40.00" if other_debt else "-60.00")
    current = (await client.get(f"{base}/settlements/{receipt['id']}")).json()
    assert current["originalParticipantId"] == alex
    assert current["participantId"] == current["creditOrigin"]["participantId"] == blair
    assert current["creditOrigin"]["settlementId"] == receipt["id"]
    for field in ("amount", "transactionDate", "receivingAccountId", "confirmationOrder"):
        assert current[field] == receipt[field]
    assert (await client.get(bank)).json() == before_bank
    accounts = {a["id"]: a for a in (await client.get(f"{base}/accounts")).json()}
    assert accounts[debt["obligation"]["receivableAccountId"]]["currentBalance"] == money("100.00")
    credit_id = current["creditOrigin"]["liabilityAccountId"]
    assert accounts[credit_id]["currentBalance"] == money("60.00")
    if blair_debt:
        entry = {
            "kind": "income",
            "accountId": credit_id,
            "transactionDate": "2026-10-28",
            "economicAmount": money("1.00"),
            "categoryAllocations": [{"amount": money("1.00"), "categoryId": None}],
        }
        linked = f"{base}/transactions/{current['creditOrigin']['transactionId']}"
        for blocked in (
            await client.delete(linked),
            await client.put(linked, json=entry),
            await client.patch(
                f"{base}/accounts/{credit_id}", json={"openingBalance": money("1.00")}
            ),
            await client.post(
                f"{base}/transactions", json=entry, headers=submission_headers(actor.id)
            ),
            await client.post(
                f"{base}/balance-adjustments",
                json={
                    "accountId": credit_id,
                    "transactionDate": "2026-10-28",
                    "expectedAccountNature": "liability",
                    "expectedDerivedBalance": money("60.00"),
                    "targetBalance": money("1.00"),
                },
                headers=submission_headers(actor.id),
            ),
        ):
            assert (
                blocked.status_code == 409
                and blocked.json()["code"] == "finance_linked_record_protected"
            )
        later = await apply_credit(
            client,
            actor,
            base,
            application(blair_draft, [blair_debt["obligation"]["id"]], "60.00")
            | {"transactionDate": "2026-10-28"},
        )
        assert later["transactionDate"] == "2026-10-28"
        assert later["confirmationOrder"] > current["confirmationOrder"]
        [remaining] = (await client.get(f"{base}/participants/{blair}/positions")).json()
        assert remaining["outstandingReceivables"] == money("40.00")
        assert remaining["availableCredits"] == money("0.00")


async def test_debtor_correction_restates_forgiveness_and_restores_credit_after_return(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    alex = str(draft["participantId"])
    blair = await participant(client, base, "Blair")
    origin = await retain_credit(client, actor, base, draft, "30.00")
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "60.00"))
    selected = [source["obligation"]["id"]]
    applied = await apply_credit(client, actor, base, application(draft, selected, "10.00"))
    returned = await return_credit(client, actor, base, credit_return(draft, "15.00"))
    forgiven = await _settle(client, actor, base, forgiveness(draft, selected, "20.00"))
    result = await correct_attribution(
        client, actor, base, "advance-corrections", debtor_correction(source, blair, "100.00"), "2"
    )
    positions = {p["participantId"]: p for p in result["participantPositions"]}
    assert positions[alex]["outstandingReceivablesBefore"] == money("10.00")
    assert positions[alex]["availableCreditBefore"] == money("5.00")
    assert positions[alex]["availableCreditAfter"] == money("75.00")
    assert positions[blair]["outstandingReceivablesAfter"] == money("100.00")
    assert result["cashReleases"][0]["settlementId"] == receipt["id"]
    assert result["cashReleases"][0]["payerParticipantId"] == alex
    assert result["creditApplications"][0]["settlementId"] == applied["id"]
    lifecycle = result["returnedCreditOrigins"][0]
    assert lifecycle["origin"]["settlementId"] == origin["id"]
    assert lifecycle["availableAfter"] == money("15.00")
    assert lifecycle["returns"][0]["settlementId"] == returned["id"]
    assert result["forgivenessRestatements"][0]["settlementId"] == forgiven["id"]
    [month] = (await client.get(f"{base}/overview", params={"month": "2026-10"})).json()[
        "monthSummaryByCurrency"
    ]
    assert month["expense"] == money("0.00")
    assert (await client.get(f"{base}/settlements/{returned['id']}")).json() == returned


async def test_wrong_settlement_owner_releases_applications_and_preserves_other_origins(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    original_debt = await advance(client, actor, base, draft, "30.00", "2026-10-20")
    origin = await retain_credit(client, actor, base, draft, "60.00")
    unrelated = await retain_credit(client, actor, base, draft, "20.00")
    later = await advance(client, actor, base, draft, "40.00", "2026-10-23")
    applied = await apply_credit(
        client, actor, base, application(draft, [later["obligation"]["id"]], "40.00")
    )
    result = await correct_attribution(
        client, actor, base, "settlement-corrections", settlement_attribution(origin, blair), "3"
    )
    [impact] = result["creditCorrection"]["applications"]
    assert impact["settlementId"] == applied["id"] and impact["released"] == money("30.00")
    assert result["creditCorrection"]["availableAfter"] == money("60.00")
    assert result["creditCorrection"]["origin"]["participantId"] == draft["participantId"]
    old = (await client.get(f"{base}/advances/{original_debt['id']}")).json()["obligation"]
    new = (await client.get(f"{base}/advances/{later['id']}")).json()["obligation"]
    assert old["remaining"] == new["remaining"] == money("30.00")
    assert new["creditApplied"] == money("10.00")
    actual = (await client.get(f"{base}/settlements/{applied['id']}")).json()["allocations"]
    assert actual[0]["creditApplied"] == money("30.00")
    assert actual[0]["effectiveCreditApplied"] == money("0.00")
    other_origin = (await client.get(f"{base}/settlements/{unrelated['id']}")).json()[
        "creditOrigin"
    ]
    assert other_origin["available"] == money("10.00")


async def test_forgiveness_attribution_preserves_scope_without_new_expense(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    ids = [source["obligation"]["id"]]
    forgiven = await _settle(client, actor, base, forgiveness(draft, ids, "20.00"))
    plan = await correct_attribution(
        client,
        actor,
        base,
        "settlement-corrections",
        settlement_attribution(forgiven, blair)
        | {"amount": money("0.00"), "excessDisposition": "none"},
        "3",
    )
    assert plan["selectedObligationIds"] == ids
    assert plan["obligationsAfter"][0]["remaining"] == money("100.00")
    assert plan["after"]["retainedCredit"] == money("0.00")
    actual = (await client.get(f"{base}/settlements/{forgiven['id']}")).json()
    assert actual["originalParticipantId"] == draft["participantId"]
    assert actual["participantId"] == blair
    assert actual["allocations"][0]["forgiven"] == money("20.00")
    assert actual["allocations"][0]["effectiveForgiven"] == money("0.00")
    assert actual["transactionIds"] == []


async def test_debtor_correction_preserves_other_applications_of_released_cash_origin(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    source = await advance(client, actor, base, draft, "30.00", "2026-10-20")
    origin = await retain_credit(client, actor, base, draft, "60.00")
    debt = await advance(client, actor, base, draft, "40.00", "2026-10-23")
    applied = await apply_credit(
        client, actor, base, application(draft, [debt["obligation"]["id"]], "20.00")
    )
    result = await correct_attribution(
        client, actor, base, "advance-corrections", debtor_correction(source, blair, "30.00"), "2"
    )
    [lifecycle] = result["appliedCreditOrigins"]
    assert lifecycle["origin"]["settlementId"] == origin["id"]
    assert lifecycle["retainedAfter"] == money("60.00")
    assert lifecycle["availableAfter"] == money("40.00")
    [unchanged] = lifecycle["applications"]
    assert unchanged["settlementId"] == applied["id"]
    assert unchanged["originalApplied"] == unchanged["appliedAfter"] == money("20.00")
    assert unchanged["released"] == money("0.00")
    assert (await client.get(f"{base}/settlements/{applied['id']}")).json() == applied


async def test_partial_debtor_correction_keeps_older_cash_and_releases_only_shortfall(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    first = await confirm(client, actor, base, repayment(draft, "50.00"))
    last = await confirm(client, actor, base, repayment(draft, "40.00"))
    result = await correct_attribution(
        client,
        actor,
        base,
        "advance-corrections",
        debtor_correction(source, blair, "40.00", "60.00"),
        "2",
    )
    [release] = result["cashReleases"]
    assert release["settlementId"] == last["id"]
    assert release["cashAfter"] == money("10.00")
    assert release["released"] == money("30.00")
    original = (await client.get(f"{base}/settlements/{first['id']}")).json()
    assert original["transactionIds"] == first["transactionIds"]
    assert original["allocations"][0]["cashPaid"] == money("50.00")
    assert original["allocations"][0]["remainingAfter"] == money("10.00")


async def test_wrong_payer_conflicting_actual_return_is_rejected(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    await advance(client, actor, base, draft, "25.00", "2026-10-20")
    source = await retain_credit(client, actor, base, draft, "40.00")
    returned = await return_credit(client, actor, base, credit_return(draft, "15.00"))
    receipt_url = f"{base}/settlements/{source['id']}"
    before = (await client.get(receipt_url)).json()
    rejected = await client.post(
        f"{base}/settlement-corrections/preview", json=settlement_attribution(source, blair)
    )
    assert rejected.status_code == 409, rejected.text
    assert "actual Credit return" in rejected.json()["detail"]
    assert (await client.get(receipt_url)).json() == before
    assert (await client.get(f"{base}/settlements/{returned['id']}")).json() == returned


@pytest.mark.parametrize("route", ["advance-corrections", "settlement-corrections"])
async def test_attribution_rejects_stale_preview_and_recovers_one_durable_outcome(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
    postgres_session: AsyncSession,
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "60.00"))
    debtor = route == "advance-corrections"
    path = f"{base}/{route}"
    body = (
        debtor_correction(source, blair, "100.00")
        if debtor
        else settlement_attribution(receipt, blair)
    )
    version = "2" if debtor else "3"

    def headers() -> dict[str, str]:
        return submission_headers(actor.id) | {"Finance-Command-Version": version}

    before = await client.post(f"{path}/preview", json=body)
    assert before.status_code == 200, before.text
    await advance(client, actor, base, draft | {"participantId": blair}, "10.00", "2026-10-23")
    stale = await client.post(
        path, json=body | {"previewToken": before.json()["previewToken"]}, headers=headers()
    )
    assert stale.status_code == 409 and stale.json()["code"].endswith("preview_stale")
    assert stale.json()["submissionReceipt"]["outcome"]["kind"] == "rejected"
    preview = await client.post(f"{path}/preview", json=body)
    assert preview.status_code == 200, preview.text
    command = body | {"previewToken": preview.json()["previewToken"]}
    key = headers()
    origin_id, ledger_id = UUID(receipt["id"]), UUID(receipt["ledgerId"])
    account_id = UUID(source["obligation"]["receivableAccountId"])

    async def observe(committed: bool) -> None:
        row = await postgres_session.get(FinanceSettlement, origin_id)
        assert row is not None
        assert str(row.participant_id) == (
            blair if committed and not debtor else draft["participantId"]
        )
        origin = await postgres_session.get(FinanceCreditOrigin, origin_id)
        assert (origin is not None) == committed
        if origin is not None:
            assert (origin.effective_amount or origin.amount) == Decimal("60.00")
        balance = await get_finance_account_balance(
            postgres_session, ledger_id=ledger_id, account_id=account_id
        )
        assert balance is not None
        assert balance.current_balance == Decimal(("0" if debtor else "100") if committed else "40")
        await postgres_session.rollback()

    real_flush, real_handle = Session.flush, ASGITransport.handle_async_request

    def fail_after_writing(session: Session, objects: Any = None) -> None:
        writing = any(
            isinstance(row, FinanceAdvanceCorrectionTransaction if debtor else FinanceCreditOrigin)
            for row in session.new
        )
        real_flush(session, objects)
        if writing:
            raise RuntimeError("Injected failure after writing attribution effects")

    async def lose_response(transport: ASGITransport, request: Request) -> Response:
        response = await real_handle(transport, request)
        assert response.status_code == 201, response.text
        await observe(True)
        raise ReadError("Committed attribution response lost", request=request)

    with monkeypatch.context() as fault:
        fault.setattr(Session, "flush", fail_after_writing)
        failed = await client.post(path, json=command, headers=key)
    assert failed.status_code == 500
    await observe(False)
    lookup_path = f"/api/finance/submissions/{key['Idempotency-Key']}"
    assert (await client.get(lookup_path, headers=key)).json()["state"] == "unfinished"
    with monkeypatch.context() as fault:
        fault.setattr(ASGITransport, "handle_async_request", lose_response)
        with pytest.raises(ReadError):
            await client.post(path, json=command, headers=key)
    await postgres_session.refresh(actor)
    async with finance_client(database_url=postgres_database_url, actor=actor) as restarted:
        recovered = (await restarted.get(lookup_path, headers=key)).json()
        assert recovered["state"] == "terminal"
        resent = await restarted.post(path, json=command, headers=key)
        assert resent.status_code == 201 and resent.json() == recovered["receipt"]
        source_path = f"advances/{source['id']}" if debtor else f"settlements/{receipt['id']}"
        [history] = (await restarted.get(f"{base}/{source_path}/corrections")).json()
        assert (
            history["revision"] == 1 and history["previewToken"] == preview.json()["previewToken"]
        )
    await observe(True)
