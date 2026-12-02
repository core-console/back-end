"""Effective date Corrections through HTTP and guarded PostgreSQL."""

from typing import Any, cast
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient, ReadError, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from core_console.modules.finance import settlement_corrections
from core_console.modules.finance.settlement_models import FinanceSettlement
from core_console.modules.finance.submission_models import FinanceSubmission
from core_console.modules.users.models import User
from integration.finance_submission_helpers import submission_headers
from integration.test_finance_advance_corrections import correct as correct_advance
from integration.test_finance_api import finance_client
from integration.test_finance_attribution_corrections import (
    correct_attribution,
    participant,
    settlement_attribution,
)
from integration.test_finance_combined_settlements import combined
from integration.test_finance_credit_applications import application, apply_credit, retain_credit
from integration.test_finance_credit_returns import credit_return, return_credit
from integration.test_finance_forgiveness import forgiveness
from integration.test_finance_forgiveness_settlement_corrections import settle
from integration.test_finance_settlement_account_corrections import adjustment, command, read
from integration.test_finance_settlement_corrections import money
from integration.test_finance_settlements import advance, advance_client, confirm, repayment

pytestmark = pytest.mark.anyio
__all__ = ["advance_client"]


def advance_date(source: dict[str, Any], corrected: str) -> dict[str, Any]:
    obligations = source["obligations"] if "obligations" in source else [source["obligation"]]
    return {
        "advanceId": source["id"],
        "fundingAccountId": source["fundingAccountId"],
        "amount": source["amount"],
        "ownerShare": source["ownerShare"],
        "participantShares": [
            {"participantId": o["participantId"], "amount": o["principal"]} for o in obligations
        ],
        "note": source["note"],
        "transactionDate": corrected,
        "reason": "Use the date on the purchase record",
    }


def settlement_date(receipt: dict[str, Any], corrected: str) -> dict[str, str]:
    return {
        "settlementId": receipt["id"],
        "correctedTransactionDate": corrected,
        "reason": "Use the date on the original statement",
    }


async def correct_settlement(
    client: AsyncClient, actor: User, base: str, source: dict[str, Any], corrected: str
) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        await correct_attribution(
            client, actor, base, "settlement-corrections", settlement_date(source, corrected), "5"
        ),
    )


async def test_date_only_advance_confirmation_uses_latest_confirmed_facts(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    source = await advance(client, actor, base, draft, "50.00", "2026-10-20")
    path = f"{base}/advance-corrections"
    date_only = {
        "advanceId": source["id"],
        "correctedTransactionDate": "2026-10-21",
        "reason": "Correct purchase date only",
    }
    preview = await client.post(f"{path}/preview", json=date_only)
    assert preview.status_code == 200, preview.text
    facts = advance_date(source, source["transactionDate"])
    facts["ownerShare"] = money("10.00")
    facts["participantShares"][0]["amount"] = money("40.00")
    facts["note"] = "Corrected purchase note"
    other_session = await correct_advance(client, actor, base, facts)

    rejected = await client.post(
        path,
        json=date_only | {"previewToken": preview.json()["previewToken"]},
        headers=submission_headers(actor.id) | {"Finance-Command-Version": "3"},
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "finance_advance_correction_preview_stale"
    confirmed = await correct_attribution(
        client, actor, base, "advance-corrections", date_only, "3"
    )
    assert confirmed["before"] == other_session["after"]
    after = confirmed["after"]
    assert after["transactionDate"] == "2026-10-21"
    assert after["fundingAccountId"] == source["fundingAccountId"]
    assert after["amount"] == money("50.00")
    assert after["ownerShare"] == money("10.00")
    assert after["obligations"][0]["principal"] == money("40.00")
    assert after["note"] == facts["note"]
    assert (await read(client, f"{base}/advances/{source['id']}")) == after


async def test_later_repayment_counts_an_earlier_date_release_at_its_own_boundary(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    await advance(client, actor, base, draft, "100.00", "2026-10-20")
    first = await confirm(client, actor, base, repayment(draft, "60.00"))
    second = await confirm(client, actor, base, repayment(draft, "20.00"))
    await confirm(client, actor, base, repayment(draft, "10.00"))
    assert second["allocations"][0]["remainingAfter"] == money("20.00")

    await correct_settlement(client, actor, base, first, "2026-10-19")
    corrected = await read(client, f"{base}/settlements/{second['id']}")
    assert corrected["confirmationOrder"] == second["confirmationOrder"]
    assert corrected["transactionIds"] == second["transactionIds"]
    [allocation] = corrected["allocations"]
    assert allocation["cashPaid"] == money("20.00")
    assert allocation["originalRemainingAfter"] == money("20.00")
    assert allocation["remainingAfter"] == money("80.00")


async def test_advance_same_day_future_release_and_successive_repayment(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    first = await advance(client, actor, base, draft, "50.00", "2026-10-12")
    second = await advance(client, actor, base, draft, "40.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "60.00"))
    first_path = f"{base}/advances/{first['id']}"
    receipt_path = f"{base}/settlements/{receipt['id']}"
    first_id = first["obligation"]["id"]
    second_id = second["obligation"]["id"]

    same_day = await correct_advance(client, actor, base, advance_date(first, "2026-10-22"))
    assert not same_day.get("cashReleases")
    assert same_day["after"]["obligations"][0]["cashPaid"] == money("50.00")
    assert (await read(client, receipt_path))["allocations"] == [
        receipt["allocations"][0] | {"sourceDate": "2026-10-22"},
        receipt["allocations"][1],
    ]

    future = await correct_advance(
        client, actor, base, advance_date(same_day["after"], "2099-11-03")
    )
    [release] = future["cashReleases"]
    assert release["obligationId"] == first_id
    assert release["released"] == money("50.00")
    assert release["transactionDate"] == "2026-10-22"
    assert future["after"]["originalTransactionDate"] == "2026-10-12"
    assert future["after"]["obligations"][0]["remaining"] == money("50.00")
    assert (await read(client, receipt_path))["amount"] == money("60.00")
    origin = (await read(client, receipt_path))["creditOrigin"]
    assert origin["available"] == money("50.00")
    accounts = {a["id"]: a for a in await read(client, f"{base}/accounts")}
    assert accounts[draft["fundingAccountId"]]["currentBalance"] == money("70.00")
    assert accounts[origin["liabilityAccountId"]]["currentBalance"] == money("50.00")
    assert all(e["transactionDate"] == "2099-11-03" for e in future["financialEffectsAfter"])

    back = await correct_advance(client, actor, base, advance_date(future["after"], "2026-10-21"))
    assert not back.get("cashReleases")
    assert back["after"]["obligations"][0]["remaining"] == money("50.00")
    assert (await read(client, receipt_path))["allocations"][0]["cashPaid"] == money("0.00")
    later = await confirm(client, actor, base, repayment(draft, "35.00"))
    assert [(a["obligationId"], a["cashPaid"]) for a in later["allocations"]] == [
        (second_id, money("30.00")),
        (first_id, money("5.00")),
    ]
    applied = await apply_credit(client, actor, base, application(draft, [first_id], "10.00"))
    assert applied["allocations"][0]["originSettlementId"] == receipt["id"]
    assert (await read(client, first_path))["obligations"][0]["remaining"] == money("35.00")
    assert [
        r["after"]["transactionDate"] for r in await read(client, f"{first_path}/corrections")
    ] == [
        "2026-10-22",
        "2099-11-03",
        "2026-10-21",
    ]


@pytest.mark.parametrize("standalone", [False, True])
async def test_settlement_partial_scope_and_forgiveness_expense_restatement(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]], *, standalone: bool
) -> None:
    client, actor, base, draft = advance_client
    first = await advance(client, actor, base, draft, "40.00", "2026-10-20")
    second = await advance(client, actor, base, draft, "60.00", "2026-11-02")
    ids = [first["obligation"]["id"], second["obligation"]["id"]]
    if standalone:
        body = forgiveness(draft, ids, "50.00")
    else:
        body = combined(draft, ids, cash="20.00", forgiven="50.00")
    receipt = await settle(client, actor, base, body | {"transactionDate": "2026-11-09"})
    path = f"{base}/settlements/{receipt['id']}"
    before = await read(client, f"{base}/overview", month="2026-11")
    assert before["monthSummaryByCurrency"][0]["expense"] == money("50.00")
    if not standalone:
        blocked = await client.post(
            f"{base}/settlement-corrections/preview", json=settlement_date(receipt, "2026-09-30")
        )
        assert blocked.status_code == 422 and "Tracking Start Date" in blocked.json()["detail"]

    correction = await correct_settlement(client, actor, base, receipt, "2026-10-20")
    assert correction["originalTransactionDate"] == "2026-11-09"
    assert correction["transactionDate"] == "2026-11-09"
    assert correction["correctedTransactionDate"] == "2026-10-20"
    assert correction["after"]["amount"] == correction["before"]["amount"]
    assert [(a["position"], a["obligationId"]) for a in correction["before"]["allocations"]] == [
        (a["position"], a["obligationId"]) for a in correction["after"]["allocations"]
    ]
    assert correction["after"]["forgivenessAmount"] == money("40.00" if standalone else "20.00")
    assert (await read(client, path))["confirmationOrder"] == receipt["confirmationOrder"]
    assert (await read(client, path))["transactionDate"] == "2026-10-20"
    assert (await read(client, path))["originalTransactionDate"] == "2026-11-09"
    second_after = await read(client, f"{base}/advances/{second['id']}")
    assert second_after["obligation"]["remaining"] == money("60.00")
    october = await read(client, f"{base}/overview", month="2026-10")
    november = await read(client, f"{base}/overview", month="2026-11")
    assert (
        october["monthSummaryByCurrency"][0]["expense"] == correction["after"]["forgivenessAmount"]
    )
    assert november["monthSummaryByCurrency"][0]["expense"] == money("0.00")
    assert all(e["transactionDate"] == "2026-10-20" for e in correction["financialEffectsAfter"])
    renewed = await correct_settlement(client, actor, base, receipt, "2026-11-10")
    assert renewed["after"] == correction["after"]
    assert renewed["originalTransactionDate"] == "2026-11-09"


async def test_advance_date_restores_applied_credit_and_keeps_returns_and_origin_order(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    origin = await retain_credit(client, actor, base, draft, "30.00", "2026-10-20")
    newer = await retain_credit(client, actor, base, draft, "20.00", "2026-10-21")
    source = await advance(client, actor, base, draft, "30.00", "2026-10-23")
    ids = [source["obligation"]["id"]]
    applied = await apply_credit(client, actor, base, application(draft, ids, "20.00"))
    returned = await return_credit(client, actor, base, credit_return(draft, "5.00"))
    returned_path = f"{base}/settlements/{returned['id']}"
    # The linked confirmation dates and ordering survive correcting the earlier receipt.
    await correct_settlement(client, actor, base, origin, "2026-10-22")
    blocked = await client.post(
        f"{base}/settlement-corrections/preview", json=settlement_date(origin, "2026-11-01")
    )
    assert blocked.status_code == 409 and "without backing" in blocked.json()["detail"]
    for linked in [applied, returned]:
        response = await client.post(
            f"{base}/settlement-corrections/preview", json=settlement_date(linked, "2026-10-30")
        )
        assert response.status_code == 409

    restored = await correct_advance(client, actor, base, advance_date(source, "2026-10-28"))
    [released] = restored["creditApplications"]
    assert released["origin"]["settlementId"] == origin["id"]
    assert released["restored"] == money("20.00")
    [backing] = restored["returnedCreditOrigins"]
    assert backing["availableAfter"] == money("25.00")
    assert backing["returns"][0]["transactionDate"] == returned["transactionDate"]
    assert backing["returns"][0]["payingAccountId"] == returned["payingAccountId"]
    returned_after = await read(client, returned_path)
    assert returned_after == returned | {
        "origins": [returned["origins"][0] | {"originDate": "2026-10-22"}]
    }
    applied_after = await read(client, f"{base}/settlements/{applied['id']}")
    assert applied_after["transactionDate"] == applied["transactionDate"]
    assert applied_after["allocations"][0]["effectiveCreditApplied"] == money("0.00")
    again = await correct_advance(
        client, actor, base, advance_date(restored["after"], "2026-10-25")
    )
    assert again["after"]["obligations"][0]["remaining"] == money("30.00")
    explicit = await apply_credit(
        client, actor, base, application(draft, ids, "28.00") | {"transactionDate": "2026-10-30"}
    )
    assert [a["originSettlementId"] for a in explicit["allocations"]] == [origin["id"], newer["id"]]
    assert [a["creditApplied"] for a in explicit["allocations"]] == [money("25.00"), money("3.00")]


async def test_date_correction_keeps_released_attribution_and_new_owners_return(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    blair = await participant(client, base, "Blair")
    source = await advance(client, actor, base, draft, "50.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "30.00"))
    await correct_attribution(
        client, actor, base, "settlement-corrections", settlement_attribution(receipt, blair), "3"
    )
    returned = await return_credit(
        client, actor, base, credit_return(draft | {"participantId": blair}, "5.00")
    )
    corrected = await correct_advance(client, actor, base, advance_date(source, "2026-10-24"))
    assert not corrected.get("cashReleases")
    assert corrected["after"]["obligations"][0]["remaining"] == money("50.00")
    assert await read(client, f"{base}/settlements/{returned['id']}") == returned
    effective = await read(client, f"{base}/settlements/{receipt['id']}")
    assert effective["creditOrigin"]["participantId"] == blair
    assert effective["creditOrigin"]["available"] == money("25.00")


@pytest.mark.parametrize("failure", ["rollback", "response_loss"])
async def test_settlement_date_staleness_and_atomic_recovery(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
    postgres_session: AsyncSession,
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    failure: str,
) -> None:
    client, actor, base, draft = advance_client
    old = await advance(client, actor, base, draft, "40.00", "2026-10-19")
    recent = await advance(client, actor, base, draft, "60.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "70.00"))
    receipt_path = f"{base}/settlements/{receipt['id']}"
    correction_path = f"{base}/settlement-corrections"
    body = settlement_date(receipt, "2026-10-19")
    stale = await command(client, base, body)
    await adjustment(client, actor, base, str(draft["fundingAccountId"]), "70.00", "85.00")
    headers = submission_headers(actor.id) | {"Finance-Command-Version": "5"}
    rejected = await client.post(correction_path, json=stale, headers=headers)
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "finance_settlement_correction_preview_stale"

    fresh = await command(client, base, body)
    headers = submission_headers(actor.id) | {"Finance-Command-Version": "5"}
    owner = actor.id
    inspect_correction = settlement_corrections.inspect_settlement_correction
    real_request = ASGITransport.handle_async_request

    async def fail_after_restatement(*args: Any, **kwargs: Any) -> None:
        recorded = await inspect_correction(*args, **kwargs)
        assert recorded.corrected_transaction_date is not None
        assert recorded.after.retained_credit.amount == "30.00"
        raise RuntimeError("Injected failure after all date Correction effects were written")

    async def lose_response(transport: ASGITransport, request: Request) -> Response:
        response = await real_request(transport, request)
        assert response.status_code == 201, response.text
        row = await postgres_session.get(FinanceSettlement, UUID(receipt["id"]))
        assert row is not None and row.transaction_date.isoformat() == "2026-10-19"
        submission = await postgres_session.get(
            FinanceSubmission, (owner, UUID(headers["Idempotency-Key"]))
        )
        assert submission is not None and submission.terminal_outcome is not None
        await postgres_session.rollback()
        raise ReadError("Committed date Correction response lost", request=request)

    accounts_before = await read(client, f"{base}/accounts")
    with monkeypatch.context() as fault:
        if failure == "rollback":
            fault.setattr(
                settlement_corrections, "inspect_settlement_correction", fail_after_restatement
            )
            failed = await client.post(correction_path, json=fresh, headers=headers)
            assert failed.status_code == 500, failed.text
            assert await read(client, receipt_path) == receipt
            assert await read(client, f"{base}/accounts") == accounts_before
            assert await read(client, f"{receipt_path}/corrections") == []
        else:
            fault.setattr(ASGITransport, "handle_async_request", lose_response)
            with pytest.raises(ReadError):
                await client.post(correction_path, json=fresh, headers=headers)
    await postgres_session.refresh(actor)
    async with finance_client(database_url=postgres_database_url, actor=actor) as restarted:
        lookup = await restarted.get(
            f"/api/finance/submissions/{headers['Idempotency-Key']}", headers=headers
        )
        assert lookup.json()["state"] == (
            "terminal" if failure == "response_loss" else "unfinished"
        )
        confirmed = await restarted.post(correction_path, json=fresh, headers=headers)
        assert confirmed.status_code == 201, confirmed.text
        if failure == "response_loss":
            assert confirmed.json() == lookup.json()["receipt"]
        assert (await restarted.post(correction_path, json=fresh, headers=headers)).json() == (
            confirmed.json()
        )
        [history] = await read(restarted, f"{receipt_path}/corrections")
        assert history["after"]["retainedCredit"] == money("30.00")
        effective = await read(restarted, receipt_path)
        assert [(a["obligationId"], a["cashPaid"]) for a in effective["allocations"]] == [
            (old["obligation"]["id"], money("40.00")),
            (recent["obligation"]["id"], money("0.00")),
        ]
        assert effective["creditOrigin"]["available"] == money("30.00")
        movement = effective["transactionIds"][0]
        assert (await restarted.delete(f"{base}/transactions/{movement}")).status_code == 409
