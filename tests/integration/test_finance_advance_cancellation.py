"""Advance cancellation through HTTP and guarded PostgreSQL."""

import asyncio
from typing import Any, cast
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, ReadError, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from core_console.modules.finance import advance_corrections
from core_console.modules.users.models import User
from integration.finance_submission_helpers import create_finance_resource, submission_headers
from integration.test_finance_advance_cash_corrections import share_correction
from integration.test_finance_advance_corrections import correct
from integration.test_finance_advance_forgiveness_corrections import _combined, _settle
from integration.test_finance_advances import advance_client as advance_client
from integration.test_finance_api import _user, finance_client
from integration.test_finance_credit_applications import application, apply_credit, retain_credit
from integration.test_finance_credit_returns import credit_return, return_credit
from integration.test_finance_forgiveness import forgiveness
from integration.test_finance_settlement_account_corrections import read
from integration.test_finance_settlement_corrections import money
from integration.test_finance_settlements import advance, confirm, repayment
from integration.test_finance_shared_advances import shared_client as shared_client
from integration.test_finance_surplus import accepted, confirm_income

pytestmark = pytest.mark.anyio


def cancellation(advance_id: str) -> dict[str, str]:
    return {"advanceId": advance_id, "kind": "cancel", "reason": "Duplicate purchase"}


async def preview_cancellation(
    client: AsyncClient, base: str, draft: dict[str, str]
) -> dict[str, Any]:
    response = await client.post(f"{base}/advance-corrections/preview", json=draft)
    assert response.status_code == 200, response.text
    return cast(dict[str, Any], response.json())


@pytest.mark.parametrize("nature", ["asset", "liability"])
async def test_cancel_duplicate_shared_advance(
    shared_client: tuple[AsyncClient, User, str, dict[str, Any]], nature: str
) -> None:
    client, actor, base, draft = shared_client
    if nature == "liability":
        funding = await create_finance_resource(
            client,
            f"{base}/accounts",
            owner_id=actor.id,
            json={
                "name": "Card",
                "nature": nature,
                "currency": "CNY",
                "openingBalance": money("0.00"),
                "trackingStartDate": "2026-10-01",
            },
        )
        assert funding.status_code == 201, funding.text
        draft["fundingAccountId"] = funding.json()["id"]
    draft["amount"] = money("100.00")
    draft["ownerShare"] = money("20.00")
    for share, amount in zip(draft["participantShares"], ("50.00", "30.00"), strict=True):
        share["amount"] = money(amount)
    preview = await client.post(f"{base}/advances/preview", json=draft)
    assert preview.status_code == 200, preview.text
    creation_key = submission_headers(actor.id) | {"Finance-Command-Version": "2"}
    creation_body = draft | {"previewToken": preview.json()["previewToken"]}
    created = await client.post(f"{base}/advances", json=creation_body, headers=creation_key)
    assert created.status_code == 201, created.text
    advance_id = created.json()["outcome"]["resource"]["id"]
    route = f"{base}/advances/{advance_id}"
    original = await read(client, route)
    cancel = cancellation(advance_id)
    plan = await preview_cancellation(client, base, cancel)
    assert plan["before"] == original
    assert plan["after"]["cancelled"] is True
    assert plan["after"]["transactionIds"] == []
    account = next(a for a in plan["accountEffects"] if a["accountId"] == draft["fundingAccountId"])
    assert account["balanceAfter"] == money("100.00" if nature == "asset" else "0.00")
    confirmed = await client.post(
        f"{base}/advance-corrections",
        json=cancel | {"previewToken": plan["previewToken"]},
        headers=submission_headers(actor.id) | {"Finance-Command-Version": "4"},
    )
    assert confirmed.status_code == 201, confirmed.text
    assert await read(client, route) == plan["after"]
    history = await read(client, f"{route}/corrections")
    assert history[0]["before"] == original
    assert history[0]["financialEffectsBefore"] == plan["financialEffectsBefore"]
    assert len(history[0]["financialEffectsBefore"]) == 3
    accounts = {a["id"]: a for a in await read(client, f"{base}/accounts")}
    assert accounts[draft["fundingAccountId"]]["currentBalance"] == account["balanceAfter"]
    for obligation in original["obligations"]:
        assert accounts[obligation["receivableAccountId"]]["currentBalance"] == money("0.00")
    assert (await read(client, f"{base}/transactions"))["items"] == []
    [summary] = (await read(client, f"{base}/overview", month="2026-10"))["monthSummaryByCurrency"]
    assert summary["expense"] == money("0.00")
    replay = await client.post(f"{base}/advances", json=creation_body, headers=creation_key)
    assert replay.json() == created.json()


async def cancel(
    client: AsyncClient, actor: User, base: str, source: dict[str, Any]
) -> dict[str, Any]:
    body = cancellation(source["id"])
    plan = await preview_cancellation(client, base, body)
    response = await client.post(
        f"{base}/advance-corrections",
        json=body | {"previewToken": plan["previewToken"]},
        headers=submission_headers(actor.id) | {"Finance-Command-Version": "4"},
    )
    assert response.status_code == 201, response.text
    after = await read(client, f"{base}/advances/{source['id']}")
    assert after == plan["after"] and after["cancelled"]
    assert all(
        o[field] == money("0.00")
        for o in after["obligations"]
        for field in ("principal", "remaining", "cashPaid", "forgiven", "creditApplied")
    )
    return plan


@pytest.mark.parametrize("kind", ["standalone", "combined"])
async def test_preserve_repayment_and_remove_forgiveness_expense(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]], kind: str
) -> None:
    client, actor, base, draft = advance_client
    duplicate = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    unrelated = await advance(client, actor, base, draft, "75.00", "2026-11-02")
    if kind == "standalone":
        receipt = await confirm(client, actor, base, repayment(draft, "60.00"))
        waiver = await _settle(
            client,
            actor,
            base,
            forgiveness(draft, [duplicate["obligation"]["id"]], "40.00")
            | {"transactionDate": "2026-11-01"},
        )
    else:
        receipt = waiver = await _settle(client, actor, base, _combined(draft, duplicate))
    plan = await cancel(client, actor, base, duplicate)
    [forgiveness_effect] = plan["forgivenessRestatements"]
    assert forgiveness_effect["transactionDate"] == "2026-11-01"
    assert forgiveness_effect["forgivenBefore"] == money("40.00")
    assert forgiveness_effect["forgivenAfter"] == money("0.00")
    waiver_now = await read(client, f"{base}/settlements/{waiver['id']}")
    assert waiver_now["effectiveForgivenessAmount"] == money("0.00")
    receipt_now = await read(client, f"{base}/settlements/{receipt['id']}")
    assert receipt_now["amount"] == money("60.00")
    assert receipt_now["receivingAccountId"] == receipt["receivingAccountId"]
    assert receipt_now["creditOrigin"]["available"] == money("60.00")
    assert (await read(client, f"{base}/advances/{unrelated['id']}")) == unrelated
    position = (await read(client, f"{base}/participants/{draft['participantId']}/positions"))[0]
    assert position["outstandingReceivables"] == money("75.00")
    accounts = {a["id"]: a for a in await read(client, f"{base}/accounts")}
    assert accounts[receipt["receivingAccountId"]]["currentBalance"] == money("85.00")
    summary = (await read(client, f"{base}/overview", month="2026-11"))["monthSummaryByCurrency"]
    assert summary[0]["expense"] == money("0.00")


@pytest.mark.parametrize("surplus", ["credit", "income"])
async def test_release_cash_to_receipt_without_changing_its_other_effects(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]], surplus: str
) -> None:
    client, actor, base, draft = advance_client
    real = await advance(client, actor, base, draft, "40.00", "2026-10-19")
    duplicate = await advance(client, actor, base, draft, "60.00", "2026-10-20")
    if surplus == "income":
        classified = await create_finance_resource(
            client,
            f"{base}/categories",
            owner_id=actor.id,
            json={"name": "Surplus"},
        )
        assert classified.status_code == 201, classified.text
        receipt = await confirm_income(
            client,
            actor,
            base,
            accepted(draft, "130.00", "30.00")
            | {
                "categoryAllocations": [
                    {"amount": money("30.00"), "categoryId": classified.json()["id"]}
                ],
            },
        )
    else:
        receipt = await retain_credit(client, actor, base, draft, "130.00")
        later = await advance(client, actor, base, draft, "30.00", "2026-10-23")
        applied = await apply_credit(
            client, actor, base, application(draft, [later["obligation"]["id"]], "12.00")
        )
        returned = await return_credit(client, actor, base, credit_return(draft, "8.00"))
    plan = await cancel(client, actor, base, duplicate)
    [release] = plan["cashReleases"]
    assert release["released"] == money("60.00")
    effective = await read(client, f"{base}/settlements/{receipt['id']}")
    assert effective["amount"] == money("130.00")
    assert effective["allocations"][0]["obligationId"] == real["obligation"]["id"]
    assert effective["allocations"][0]["cashPaid"] == money("40.00")
    assert effective["allocations"][1]["cashPaid"] == money("0.00")
    assert effective["allocations"][1]["originalCashPaid"] == money("60.00")
    origin = effective["creditOrigin"]
    if surplus == "income":
        assert origin["available"] == money("60.00")
        assert effective["acceptedSurplus"] == money("30.00")
        assert effective["incomeTransactionId"] == receipt["incomeTransactionId"]
        income = await read(client, f"{base}/transactions/{receipt['incomeTransactionId']}")
        assert income["transactionDate"] == receipt["transactionDate"]
        assert income["categoryAllocations"][0]["category"]["id"] == classified.json()["id"]
        assert release["preservedSurplusIncome"]["amount"] == money("30.00")
    else:
        [lifecycle] = plan["returnedCreditOrigins"]
        assert lifecycle["origin"]["available"] == money("10.00")
        assert lifecycle["retainedAfter"] == origin["amount"] == money("90.00")
        assert lifecycle["availableAfter"] == origin["available"] == money("70.00")
        assert await read(client, f"{base}/settlements/{returned['id']}") == returned
        assert await read(client, f"{base}/settlements/{applied['id']}") == applied


async def test_restore_credit_in_origin_order_without_changing_actual_returns(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    old = await retain_credit(client, actor, base, draft, "50.00", "2026-10-24")
    new = await retain_credit(client, actor, base, draft, "30.00", "2026-10-23")
    returned = await return_credit(client, actor, base, credit_return(draft, "15.00"))
    duplicate = await advance(client, actor, base, draft, "25.00", "2026-10-25")
    other = await advance(client, actor, base, draft, "12.00", "2026-10-26")
    await apply_credit(
        client, actor, base, application(draft, [duplicate["obligation"]["id"]], "20.00")
    )
    unchanged = await apply_credit(
        client, actor, base, application(draft, [other["obligation"]["id"]], "10.00")
    )
    plan = await cancel(client, actor, base, duplicate)
    [origin] = plan["returnedCreditOrigins"]
    assert origin["origin"]["settlementId"] == old["id"]
    assert origin["origin"]["available"] == money("5.00")
    assert origin["availableAfter"] == money("25.00")
    credits = await read(client, f"{base}/participants/{draft['participantId']}/credits")
    assert [o["available"] for o in credits] == [money("25.00"), money("30.00")]
    upcoming = await return_credit(client, actor, base, credit_return(draft, "30.00"))
    assert [(o["originSettlementId"], o["amount"]) for o in upcoming["origins"]] == [
        (old["id"], money("25.00")),
        (new["id"], money("5.00")),
    ]
    assert await read(client, f"{base}/settlements/{returned['id']}") == returned
    assert await read(client, f"{base}/settlements/{unchanged['id']}") == unchanged


async def test_cancel_uses_latest_funding_and_effective_allocation_without_releasing_twice(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    source = await advance(client, actor, base, draft, "100.00", "2026-10-19")
    card = await create_finance_resource(
        client,
        f"{base}/accounts",
        owner_id=actor.id,
        json={
            "name": "Card",
            "nature": "liability",
            "currency": "CNY",
            "openingBalance": money("0.00"),
            "trackingStartDate": "2026-10-01",
        },
    )
    assert card.status_code == 201, card.text
    corrected = await correct(
        client,
        actor,
        base,
        share_correction(source, "100.00", "0.00")
        | {
            "fundingAccountId": card.json()["id"],
            "transactionDate": "2026-10-20",
        },
    )
    receipt = await confirm(client, actor, base, repayment(draft, "100.00"))
    shares = await correct(
        client,
        actor,
        base,
        share_correction(source, "90.00", "10.00")
        | {
            "fundingAccountId": corrected["after"]["fundingAccountId"],
            "transactionDate": corrected["after"]["transactionDate"],
        },
    )
    returned = await return_credit(client, actor, base, credit_return(draft, "4.00"))
    other = await advance(client, actor, base, draft, "12.00", "2026-10-26")
    await apply_credit(client, actor, base, application(draft, [other["obligation"]["id"]], "3.00"))
    plan = await cancel(client, actor, base, source)
    assert plan["before"]["fundingAccountId"] == card.json()["id"]
    assert {e["transactionDate"] for e in plan["financialEffectsBefore"]} == {"2026-10-20"}
    assert plan["cashReleases"][0]["released"] == money("90.00")
    origin = (await read(client, f"{base}/settlements/{receipt['id']}"))["creditOrigin"]
    assert origin["amount"] == money("100.00")
    assert origin["available"] == money("93.00")
    assert await read(client, f"{base}/settlements/{returned['id']}") == returned
    history = await read(client, f"{base}/advances/{source['id']}/corrections")
    assert history[:2] == [corrected, shares]
    assert len(history) == 3


async def test_stale_cancellation_cannot_overwrite_a_concurrent_receipt(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
) -> None:
    client, actor, base, draft = advance_client
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    route = f"{base}/advances/{source['id']}"
    path = f"{base}/advance-corrections"
    cancellation_draft = cancellation(source["id"])
    cancellation_preview = await preview_cancellation(client, base, cancellation_draft)
    receipt_draft = repayment(draft, "60.00")
    receipt_preview = await client.post(f"{base}/settlements/preview", json=receipt_draft)
    assert receipt_preview.status_code == 200, receipt_preview.text
    receipt, cancellation_response = await asyncio.gather(
        client.post(
            f"{base}/settlements",
            headers=submission_headers(actor.id),
            json=receipt_draft | {"previewToken": receipt_preview.json()["previewToken"]},
        ),
        client.post(
            path,
            headers=submission_headers(actor.id) | {"Finance-Command-Version": "4"},
            json=cancellation_draft | {"previewToken": cancellation_preview["previewToken"]},
        ),
    )
    assert sorted((receipt.status_code, cancellation_response.status_code)) == [201, 409]
    if receipt.status_code == 201:
        assert cancellation_response.json()["code"] == "finance_advance_correction_preview_stale"
        assert await read(client, f"{route}/corrections") == []
        assert (await read(client, route))["obligation"]["cashPaid"] == money("60.00")
        assert (await cancel(client, actor, base, source))["cashReleases"][0]["released"] == money(
            "60.00"
        )
    else:
        assert (await read(client, route))["cancelled"]
        assert await read(client, f"{base}/participants/{draft['participantId']}/settlements") == []
    response = await client.post(f"{path}/preview", json=cancellation_draft)
    assert response.status_code == 409
    response = await client.post(f"{path}/preview", json=cancellation(str(uuid4())))
    assert response.status_code == 404
    response = await client.post(f"{path}/preview", json=cancellation_draft | {"reason": " "})
    assert response.status_code == 422


@pytest.mark.parametrize("failure", ["rollback", "committed_response_loss"])
async def test_cancellation_recovers_original_terminal_outcome_once(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
    postgres_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    client, actor, base, draft = advance_client
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "60.00"))
    path = f"{base}/advance-corrections"
    source_path = f"{base}/advances/{source['id']}"
    receipt_path = f"{base}/settlements/{receipt['id']}"
    header = submission_headers(actor.id) | {"Finance-Command-Version": "4"}
    body = cancellation(source["id"])
    plan = await preview_cancellation(client, base, body)
    command_body = body | {"previewToken": plan["previewToken"]}
    accounts = await read(client, f"{base}/accounts")
    effective_before = await read(client, source_path)
    inspect = advance_corrections.inspect_advance_correction
    handle = ASGITransport.handle_async_request

    async def fail_before_commit(*args: Any, **kwargs: Any) -> None:
        assert (await inspect(*args, **kwargs)).after.cancelled
        raise RuntimeError("Injected cancellation failure before commit")

    async def lose_response(transport: ASGITransport, request: Request) -> Response:
        response = await handle(transport, request)
        if request.method == "POST" and request.url.path == path:
            assert response.status_code == 201, response.text
            async with finance_client(database_url=postgres_database_url, actor=actor) as observer:
                assert (await read(observer, source_path))["cancelled"]
                assert (await read(observer, receipt_path))["creditOrigin"]["available"] == money(
                    "60.00"
                )
                assert len(await read(observer, f"{source_path}/corrections")) == 1
            raise ReadError("Committed cancellation response lost", request=request)
        return response

    with monkeypatch.context() as fault:
        if failure == "rollback":
            fault.setattr(advance_corrections, "inspect_advance_correction", fail_before_commit)
            response = await client.post(path, headers=header, json=command_body)
            assert response.status_code == 500, response.text
            assert await read(client, source_path) == effective_before
            assert await read(client, receipt_path) == receipt
            assert await read(client, f"{base}/accounts") == accounts
            assert await read(client, f"{source_path}/corrections") == []
        else:
            fault.setattr(ASGITransport, "handle_async_request", lose_response)
            with pytest.raises(ReadError):
                await client.post(path, headers=header, json=command_body)

    async with finance_client(database_url=postgres_database_url, actor=actor) as restarted:
        lookup = await restarted.get(
            f"/api/finance/submissions/{header['Idempotency-Key']}", headers=header
        )
        assert lookup.json()["state"] == ("unfinished" if failure == "rollback" else "terminal")
        response = await restarted.post(path, headers=header, json=command_body)
        assert response.status_code == 201, response.text
        if failure != "rollback":
            assert response.json() == lookup.json()["receipt"]
        assert (
            await restarted.post(path, headers=header, json=command_body)
        ).json() == response.json()
        assert len(await read(restarted, f"{source_path}/corrections")) == 1
        effective_receipt = await read(restarted, receipt_path)
        assert effective_receipt["creditOrigin"]["available"] == money("60.00")
        liability = effective_receipt["creditOrigin"]["liabilityAccountId"]
        rejected = await restarted.post(
            f"{base}/balance-adjustments",
            json={
                "accountId": liability,
                "transactionDate": "2026-10-29",
                "expectedDerivedBalance": money("60.00"),
                "expectedAccountNature": "liability",
                "targetBalance": money("0.00"),
            },
            headers=submission_headers(actor.id),
        )
        assert rejected.status_code == 409
        assert rejected.json()["code"] == "finance_linked_record_protected"
        linked_id = effective_receipt["creditOrigin"]["transactionId"]
        assert (await restarted.delete(f"{base}/transactions/{linked_id}")).status_code == 409
        assert (
            await restarted.delete(f"{base}/transactions/{source['transactionId']}")
        ).status_code in (404, 409)


async def test_cancellation_rejects_a_settlement_and_cross_owner_or_ledger_targets(
    advance_client: tuple[AsyncClient, User, str, dict[str, object]],
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    client, actor, base, draft = advance_client
    source = await advance(client, actor, base, draft, "100.00", "2026-10-20")
    receipt = await confirm(client, actor, base, repayment(draft, "60.00"))
    body = cancellation(source["id"])
    preview = f"{base}/advance-corrections/preview"
    wrong_kind = await client.post(preview, json=cancellation(receipt["id"]))
    assert wrong_kind.status_code == 404
    ledger = await client.post(
        "/api/finance/ledgers",
        headers=submission_headers(actor.id),
        json={"name": "Another owned Ledger"},
    )
    assert ledger.status_code == 201, ledger.text
    wrong_ledger = await client.post(
        f"/api/finance/ledgers/{ledger.json()['outcome']['resource']['id']}/advance-corrections/preview",
        json=body,
    )
    assert wrong_ledger.status_code == 404
    other_user = _user("other-cancellation-owner")
    postgres_session.add(other_user)
    await postgres_session.commit()
    async with finance_client(database_url=postgres_database_url, actor=other_user) as other:
        assert (await other.post(preview, json=body)).status_code == 404
    assert await read(client, f"{base}/advances/{source['id']}/corrections") == []
    assert await read(client, f"{base}/settlements/{receipt['id']}") == receipt
