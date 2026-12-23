"""Protected PostgreSQL coverage for participant Credit reads and PERF-01 1A query behavior."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any, cast
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from core_console.app import create_app
from core_console.config import AuthMode, Environment, Settings
from core_console.modules.users.models import User
from core_console.resources import get_application_resources
from integration.finance_submission_helpers import create_finance_resource, submission_headers

pytestmark = pytest.mark.anyio

_CREDIT_ORIGIN_KEYS = [
    "settlementId",
    "ledgerId",
    "participantId",
    "receivingAccountId",
    "liabilityAccountId",
    "transactionId",
    "transactionDate",
    "confirmedAt",
    "confirmationOrder",
    "amount",
    "available",
]
_CREDIT_ORIGIN_KEYS_WITH_RETURN = [*_CREDIT_ORIGIN_KEYS, "hasReturnedCredit"]


@asynccontextmanager
async def _finance_client(
    *,
    database_url: str,
    actor: User,
    statement_log: list[str],
) -> AsyncIterator[AsyncClient]:
    app = create_app(
        Settings(
            environment=Environment.TEST,
            auth_mode=AuthMode.DEVELOPMENT,
            dev_identity_issuer=actor.identity_issuer,
            dev_identity_subject=actor.identity_subject,
            database_url=SecretStr(database_url),
            database_connect_timeout_seconds=0.1,
        )
    )
    async with app.router.lifespan_context(app):
        database = get_application_resources(app).database

        def record_statement(
            _connection: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            statement_log.append(statement)

        assert database is not None
        event.listen(database.engine.sync_engine, "before_cursor_execute", record_statement)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                yield client
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", record_statement)


def _finance_statements(statement_log: list[str]) -> list[str]:
    return [statement for statement in statement_log if "finance_" in statement]


def _assert_credit_lookup_omits_obligations(
    statement_log: list[str], *, expect_origin_aggregates: bool = True
) -> None:
    statements = _finance_statements(statement_log)
    assert len(statements) == (5 if expect_origin_aggregates else 3)
    assert all(statement.lstrip().startswith(("SELECT", "WITH")) for statement in statements)
    assert all("FOR UPDATE" not in statement for statement in statements)
    assert sum("FROM finance_ledgers" in statement for statement in statements) == 1
    assert sum("FROM finance_participants" in statement for statement in statements) == 1
    # No Obligation detail select or Obligation-keyed resolution aggregates.
    assert not any("finance_obligations" in statement for statement in statements)
    assert not any("FROM finance_settlement_allocations" in statement for statement in statements)
    assert not any(
        "GROUP BY finance_credit_application_allocations.obligation_id" in statement
        for statement in statements
    )
    # The Credit origin source statement remains; empty results also drop the two aggregates.
    assert (
        sum(
            "FROM finance_credit_origins JOIN finance_settlements" in statement
            for statement in statements
        )
        == 1
    )
    assert sum(
        "GROUP BY finance_credit_application_allocations.origin_settlement_id" in statement
        for statement in statements
    ) == (1 if expect_origin_aggregates else 0)
    assert sum(
        "GROUP BY finance_credit_return_fragments.origin_settlement_id" in statement
        for statement in statements
    ) == (1 if expect_origin_aggregates else 0)
    if not expect_origin_aggregates:
        assert not any(
            "finance_credit_application_allocations" in statement for statement in statements
        )
        assert not any("finance_credit_return_fragments" in statement for statement in statements)


def _money(amount: str, currency: str = "CNY") -> dict[str, str]:
    return {"amount": amount, "currency": currency}


def _assert_problem(
    response: Response,
    *,
    status: int,
    code: str,
    detail: str,
    instance: str,
) -> None:
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "detail": detail,
        "instance": instance,
        "code": code,
    }


async def _create_ledger(client: AsyncClient, actor: User, name: str) -> tuple[str, str]:
    response = await client.post(
        "/api/finance/ledgers", json={"name": name}, headers=submission_headers(actor.id)
    )
    assert response.status_code == HTTPStatus.CREATED, response.text
    ledger_id = str(response.json()["outcome"]["resource"]["id"])
    return ledger_id, f"/api/finance/ledgers/{ledger_id}"


async def _create_account(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    name: str,
    currency: str,
    opening_balance: str,
) -> dict[str, Any]:
    response = await create_finance_resource(
        client,
        f"{base}/accounts",
        owner_id=actor.id,
        json={
            "name": name,
            "nature": "asset",
            "currency": currency,
            "openingBalance": _money(opening_balance, currency),
            "trackingStartDate": "2026-10-01",
        },
    )
    assert response.status_code == HTTPStatus.CREATED, response.text
    return cast(dict[str, Any], response.json())


async def _create_participant(client: AsyncClient, base: str, name: str) -> str:
    response = await client.post(f"{base}/participants", json={"name": name})
    assert response.status_code == HTTPStatus.CREATED, response.text
    return str(response.json()["id"])


async def _confirm_settlement(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    body: dict[str, Any],
    command_version: str,
) -> dict[str, Any]:
    preview = await client.post(f"{base}/settlements/preview", json=body)
    assert preview.status_code == HTTPStatus.OK, preview.text
    receipt = await client.post(
        f"{base}/settlements",
        json={**body, "previewToken": preview.json()["previewToken"]},
        headers={
            **submission_headers(actor.id),
            "Finance-Command-Version": command_version,
        },
    )
    assert receipt.status_code == HTTPStatus.CREATED, receipt.text
    detail = await client.get(f"{base}/settlements/{receipt.json()['outcome']['resource']['id']}")
    assert detail.status_code == HTTPStatus.OK, detail.text
    return cast(dict[str, Any], detail.json())


async def _advance(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    funding_account_id: str,
    participant_id: str,
    amount: str,
    currency: str,
    transaction_date: str,
) -> dict[str, Any]:
    body = {
        "fundingAccountId": funding_account_id,
        "participantId": participant_id,
        "transactionDate": transaction_date,
        "amount": _money(amount, currency),
        "ownerShare": _money("0.00", currency),
        "participantShare": _money(amount, currency),
        "note": "Advance",
    }
    preview = await client.post(f"{base}/advances/preview", json=body)
    assert preview.status_code == HTTPStatus.OK, preview.text
    receipt = await client.post(
        f"{base}/advances",
        json={**body, "previewToken": preview.json()["previewToken"]},
        headers=submission_headers(actor.id),
    )
    assert receipt.status_code == HTTPStatus.CREATED, receipt.text
    detail = await client.get(f"{base}/advances/{receipt.json()['outcome']['resource']['id']}")
    assert detail.status_code == HTTPStatus.OK, detail.text
    return cast(dict[str, Any], detail.json())


async def _retain_credit(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    receiving_account_id: str,
    participant_id: str,
    amount: str,
    currency: str,
    transaction_date: str,
) -> dict[str, Any]:
    return await _confirm_settlement(
        client,
        actor,
        base,
        body={
            "participantId": participant_id,
            "receivingAccountId": receiving_account_id,
            "transactionDate": transaction_date,
            "amount": _money(amount, currency),
            "note": "Retained credit",
            "excessDisposition": "retainCredit",
        },
        command_version="2",
    )


async def _apply_credit(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    participant_id: str,
    obligation_ids: list[str],
    amount: str,
    currency: str,
    transaction_date: str,
) -> dict[str, Any]:
    return await _confirm_settlement(
        client,
        actor,
        base,
        body={
            "kind": "creditApplication",
            "participantId": participant_id,
            "selectedObligationIds": obligation_ids,
            "transactionDate": transaction_date,
            "amount": _money(amount, currency),
        },
        command_version="7",
    )


async def _return_credit(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    paying_account_id: str,
    participant_id: str,
    amount: str,
    currency: str,
    transaction_date: str,
) -> dict[str, Any]:
    return await _confirm_settlement(
        client,
        actor,
        base,
        body={
            "kind": "creditReturn",
            "participantId": participant_id,
            "payingAccountId": paying_account_id,
            "transactionDate": transaction_date,
            "amount": _money(amount, currency),
        },
        command_version="8",
    )


async def _correct_receipt(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    settlement_id: str,
    amount: str,
    currency: str,
    disposition: str,
) -> dict[str, Any]:
    body = {
        "settlementId": settlement_id,
        "amount": _money(amount, currency),
        "reason": "Correct original cash receipt amount",
        "excessDisposition": disposition,
        "categoryId": None,
    }
    preview = await client.post(f"{base}/settlement-corrections/preview", json=body)
    assert preview.status_code == HTTPStatus.OK, preview.text
    receipt = await client.post(
        f"{base}/settlement-corrections",
        json={**body, "previewToken": preview.json()["previewToken"]},
        headers=submission_headers(actor.id),
    )
    assert receipt.status_code == HTTPStatus.CREATED, receipt.text
    detail = await client.get(
        f"{base}/settlement-corrections/{receipt.json()['outcome']['resource']['id']}"
    )
    assert detail.status_code == HTTPStatus.OK, detail.text
    return cast(dict[str, Any], detail.json())


async def _get_credits(
    client: AsyncClient,
    statement_log: list[str],
    *,
    base: str,
    participant_id: str,
    expect_origin_aggregates: bool = True,
) -> Response:
    statement_log.clear()
    response = await client.get(f"{base}/participants/{participant_id}/credits")
    assert response.status_code == HTTPStatus.OK, response.text
    _assert_credit_lookup_omits_obligations(
        statement_log, expect_origin_aggregates=expect_origin_aggregates
    )
    return response


async def test_empty_participant_credits_returns_empty_without_obligation_reads(
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-credits",
        identity_subject="empty-participant",
        status="active",
    )
    postgres_session.add(actor)
    await postgres_session.commit()
    statement_log: list[str] = []
    async with _finance_client(
        database_url=postgres_database_url,
        actor=actor,
        statement_log=statement_log,
    ) as client:
        _, base = await _create_ledger(client, actor, "Empty Credits")
        participant_id = await _create_participant(client, base, "Empty")

        response = await _get_credits(
            client,
            statement_log,
            base=base,
            participant_id=participant_id,
            expect_origin_aggregates=False,
        )

    assert response.json() == []


async def test_obligations_only_participant_credits_returns_empty_without_obligation_reads(
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-credits",
        identity_subject="obligations-only",
        status="active",
    )
    postgres_session.add(actor)
    await postgres_session.commit()
    statement_log: list[str] = []
    async with _finance_client(
        database_url=postgres_database_url,
        actor=actor,
        statement_log=statement_log,
    ) as client:
        _, base = await _create_ledger(client, actor, "Debt Only")
        account = await _create_account(
            client,
            actor,
            base,
            name="Cash",
            currency="CNY",
            opening_balance="200.00",
        )
        participant_id = await _create_participant(client, base, "Debtor")
        await _advance(
            client,
            actor,
            base,
            funding_account_id=account["id"],
            participant_id=participant_id,
            amount="25.50",
            currency="CNY",
            transaction_date="2026-10-20",
        )

        response = await _get_credits(
            client,
            statement_log,
            base=base,
            participant_id=participant_id,
            expect_origin_aggregates=False,
        )

    assert response.json() == []


async def test_credit_only_participant_preserves_origin_fields_without_obligation_reads(
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-credits",
        identity_subject="credits-only",
        status="active",
    )
    postgres_session.add(actor)
    await postgres_session.commit()
    statement_log: list[str] = []
    async with _finance_client(
        database_url=postgres_database_url,
        actor=actor,
        statement_log=statement_log,
    ) as client:
        ledger_id, base = await _create_ledger(client, actor, "Credit Only")
        account = await _create_account(
            client,
            actor,
            base,
            name="Cash",
            currency="CNY",
            opening_balance="200.00",
        )
        participant_id = await _create_participant(client, base, "Creditor")
        origin = await _retain_credit(
            client,
            actor,
            base,
            receiving_account_id=account["id"],
            participant_id=participant_id,
            amount="12.30",
            currency="CNY",
            transaction_date="2026-10-22",
        )

        response = await _get_credits(
            client, statement_log, base=base, participant_id=participant_id
        )

    credits = response.json()
    assert len(credits) == 1
    assert list(credits[0]) == _CREDIT_ORIGIN_KEYS
    assert credits[0] == {
        "settlementId": origin["id"],
        "ledgerId": ledger_id,
        "participantId": participant_id,
        "receivingAccountId": account["id"],
        "liabilityAccountId": origin["creditOrigin"]["liabilityAccountId"],
        "transactionId": origin["creditOrigin"]["transactionId"],
        "transactionDate": "2026-10-22",
        "confirmedAt": origin["confirmedAt"],
        "confirmationOrder": origin["confirmationOrder"],
        "amount": {"amount": "12.30", "currency": "CNY"},
        "available": {"amount": "12.30", "currency": "CNY"},
    }


async def test_multi_currency_credits_preserve_order_precision_returns_and_effective_amounts(
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-credits",
        identity_subject="mixed-credits",
        status="active",
    )
    postgres_session.add(actor)
    await postgres_session.commit()
    statement_log: list[str] = []
    async with _finance_client(
        database_url=postgres_database_url,
        actor=actor,
        statement_log=statement_log,
    ) as client:
        ledger_id, base = await _create_ledger(client, actor, "Mixed Credits")
        cny_account = await _create_account(
            client,
            actor,
            base,
            name="Cash CNY",
            currency="CNY",
            opening_balance="1000.00",
        )
        usd_account = await _create_account(
            client,
            actor,
            base,
            name="Cash USD",
            currency="USD",
            opening_balance="500.00",
        )
        participant_id = await _create_participant(client, base, "Alex")
        first = await _retain_credit(
            client,
            actor,
            base,
            receiving_account_id=cny_account["id"],
            participant_id=participant_id,
            amount="50.00",
            currency="CNY",
            transaction_date="2026-10-24",
        )
        second = await _retain_credit(
            client,
            actor,
            base,
            receiving_account_id=usd_account["id"],
            participant_id=participant_id,
            amount="20.50",
            currency="USD",
            transaction_date="2026-10-23",
        )
        cny_debt = await _advance(
            client,
            actor,
            base,
            funding_account_id=cny_account["id"],
            participant_id=participant_id,
            amount="100.00",
            currency="CNY",
            transaction_date="2026-10-20",
        )
        usd_debt = await _advance(
            client,
            actor,
            base,
            funding_account_id=usd_account["id"],
            participant_id=participant_id,
            amount="100.00",
            currency="USD",
            transaction_date="2026-10-20",
        )
        await _apply_credit(
            client,
            actor,
            base,
            participant_id=participant_id,
            obligation_ids=[cny_debt["obligation"]["id"]],
            amount="30.00",
            currency="CNY",
            transaction_date="2026-10-25",
        )
        await _return_credit(
            client,
            actor,
            base,
            paying_account_id=cny_account["id"],
            participant_id=participant_id,
            amount="5.00",
            currency="CNY",
            transaction_date="2026-10-26",
        )
        await _apply_credit(
            client,
            actor,
            base,
            participant_id=participant_id,
            obligation_ids=[usd_debt["obligation"]["id"]],
            amount="15.00",
            currency="USD",
            transaction_date="2026-10-25",
        )
        correction = await _correct_receipt(
            client,
            actor,
            base,
            settlement_id=first["id"],
            amount="40.00",
            currency="CNY",
            disposition="retainCredit",
        )
        assert correction["after"]["amount"] == {"amount": "40.00", "currency": "CNY"}

        response = await _get_credits(
            client, statement_log, base=base, participant_id=participant_id
        )

    credits = response.json()
    assert len(credits) == 2
    assert [list(row) for row in credits] == [
        _CREDIT_ORIGIN_KEYS_WITH_RETURN,
        _CREDIT_ORIGIN_KEYS,
    ]
    assert credits[0] == {
        "settlementId": first["id"],
        "ledgerId": ledger_id,
        "participantId": participant_id,
        "receivingAccountId": cny_account["id"],
        "liabilityAccountId": first["creditOrigin"]["liabilityAccountId"],
        "transactionId": first["creditOrigin"]["transactionId"],
        "transactionDate": "2026-10-24",
        "confirmedAt": first["confirmedAt"],
        "confirmationOrder": first["confirmationOrder"],
        "amount": {"amount": "40.00", "currency": "CNY"},
        "available": {"amount": "5.00", "currency": "CNY"},
        "hasReturnedCredit": True,
    }
    assert credits[1] == {
        "settlementId": second["id"],
        "ledgerId": ledger_id,
        "participantId": participant_id,
        "receivingAccountId": usd_account["id"],
        "liabilityAccountId": second["creditOrigin"]["liabilityAccountId"],
        "transactionId": second["creditOrigin"]["transactionId"],
        "transactionDate": "2026-10-23",
        "confirmedAt": second["confirmedAt"],
        "confirmationOrder": second["confirmationOrder"],
        "amount": {"amount": "20.50", "currency": "USD"},
        "available": {"amount": "5.50", "currency": "USD"},
    }


async def test_participant_credits_error_contract_is_unchanged_for_access_boundaries(
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-credits",
        identity_subject="owner-boundary",
        status="active",
    )
    stranger = User(
        identity_issuer="https://identity.example.test/participant-credits",
        identity_subject="stranger-boundary",
        status="active",
    )
    postgres_session.add_all([actor, stranger])
    await postgres_session.commit()
    statement_log: list[str] = []
    async with _finance_client(
        database_url=postgres_database_url,
        actor=actor,
        statement_log=statement_log,
    ) as client:
        ledger_id, base = await _create_ledger(client, actor, "Owned")
        other_ledger_id, other_base = await _create_ledger(client, actor, "Other")
        participant_id = await _create_participant(client, base, "Alex")
        cross_ledger_path = f"{other_base}/participants/{participant_id}/credits"
        cross_ledger = await client.get(cross_ledger_path)
        _assert_problem(
            cross_ledger,
            status=HTTPStatus.NOT_FOUND,
            code="finance_participant_not_found",
            detail="Participant was not found.",
            instance=cross_ledger_path,
        )
        missing_participant_path = f"{base}/participants/{uuid4()}/credits"
        missing_participant = await client.get(missing_participant_path)
        _assert_problem(
            missing_participant,
            status=HTTPStatus.NOT_FOUND,
            code="finance_participant_not_found",
            detail="Participant was not found.",
            instance=missing_participant_path,
        )
        missing_ledger_path = (
            f"/api/finance/ledgers/{uuid4()}/participants/{participant_id}/credits"
        )
        missing_ledger = await client.get(missing_ledger_path)
        _assert_problem(
            missing_ledger,
            status=HTTPStatus.NOT_FOUND,
            code="finance_ledger_not_found",
            detail="Finance Ledger was not found.",
            instance=missing_ledger_path,
        )

    async with _finance_client(
        database_url=postgres_database_url,
        actor=stranger,
        statement_log=statement_log,
    ) as stranger_client:
        foreign_path = f"{base}/participants/{participant_id}/credits"
        foreign_ledger = await stranger_client.get(foreign_path)
        _assert_problem(
            foreign_ledger,
            status=HTTPStatus.NOT_FOUND,
            code="finance_ledger_not_found",
            detail="Finance Ledger was not found.",
            instance=foreign_path,
        )

    async with _finance_client(
        database_url=postgres_database_url,
        actor=actor,
        statement_log=statement_log,
    ) as client:
        actor.status = "disabled"
        await postgres_session.commit()
        disabled_path = f"{base}/participants/{participant_id}/credits"
        disabled = await client.get(disabled_path)
        _assert_problem(
            disabled,
            status=HTTPStatus.FORBIDDEN,
            code="access_denied",
            detail="Access is denied.",
            instance=disabled_path,
        )

    assert ledger_id != other_ledger_id
