"""PostgreSQL regressions for PERF-01 1B empty participant query short-circuits."""

from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from http import HTTPStatus
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from core_console.modules.finance.advances import _resolution_totals
from core_console.modules.finance.credits import credit_origins
from core_console.modules.users.models import User
from integration.test_finance_participant_credits_api import (
    _advance,
    _apply_credit,
    _assert_problem,
    _confirm_settlement,
    _correct_receipt,
    _create_account,
    _create_ledger,
    _create_participant,
    _finance_client,
    _finance_statements,
    _money,
    _retain_credit,
    _return_credit,
)

pytestmark = pytest.mark.anyio

_OBLIGATION_DETAIL = "FROM finance_advances JOIN finance_obligations"
_OBLIGATION_CASH_AGG = "GROUP BY finance_settlement_allocations.obligation_id"
_OBLIGATION_CREDIT_AGG = "GROUP BY finance_credit_application_allocations.obligation_id"
_CREDIT_SOURCE = "FROM finance_credit_origins JOIN finance_settlements"
_CREDIT_APPLIED_AGG = "GROUP BY finance_credit_application_allocations.origin_settlement_id"
_CREDIT_RETURNED_AGG = "GROUP BY finance_credit_return_fragments.origin_settlement_id"
_AGGREGATES = (
    _OBLIGATION_CASH_AGG,
    _OBLIGATION_CREDIT_AGG,
    _CREDIT_APPLIED_AGG,
    _CREDIT_RETURNED_AGG,
)


@contextmanager
def _capture_statements(engine: AsyncEngine) -> Iterator[list[str]]:
    statements: list[str] = []

    def record_statement(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record_statement)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record_statement)


def _count(statements: list[str], marker: str) -> int:
    return sum(marker in statement for statement in statements)


def _assert_request_window_statements(
    statements: list[str], *, expected_count: int, markers: dict[str, int]
) -> None:
    assert len(statements) == expected_count
    assert all(statement.lstrip().startswith(("SELECT", "WITH")) for statement in statements)
    for marker, expected in markers.items():
        assert _count(statements, marker) == expected, marker


async def _read_empty(client: AsyncClient, statement_log: list[str], path: str) -> list[str]:
    statement_log.clear()
    response = await client.get(path)
    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json() == []
    return _finance_statements(statement_log)


async def _repay_selected(
    client: AsyncClient,
    actor: User,
    base: str,
    *,
    participant_id: str,
    receiving_account_id: str,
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
            "participantId": participant_id,
            "receivingAccountId": receiving_account_id,
            "selectedObligationIds": obligation_ids,
            "transactionDate": transaction_date,
            "amount": _money(amount, currency),
            "note": "Selected cash repayment",
        },
        command_version="4",
    )


async def _forgive(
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
            "kind": "forgiveness",
            "participantId": participant_id,
            "selectedObligationIds": obligation_ids,
            "transactionDate": transaction_date,
            "amount": _money(amount, currency),
            "reason": "Explicitly waive this debt",
        },
        command_version="5",
    )


async def _seed_mixed_participant(client: AsyncClient, actor: User, name: str) -> dict[str, Any]:
    ledger_id, base = await _create_ledger(client, actor, name)
    cny = await _create_account(
        client,
        actor,
        base,
        name="Cash CNY",
        currency="CNY",
        opening_balance="1000.00",
    )
    usd = await _create_account(
        client,
        actor,
        base,
        name="Cash USD",
        currency="USD",
        opening_balance="500.00",
    )
    participant_id = await _create_participant(client, base, "Alex")
    first_origin = await _retain_credit(
        client,
        actor,
        base,
        receiving_account_id=cny["id"],
        participant_id=participant_id,
        amount="50.00",
        currency="CNY",
        transaction_date="2026-10-24",
    )
    second_origin = await _retain_credit(
        client,
        actor,
        base,
        receiving_account_id=usd["id"],
        participant_id=participant_id,
        amount="20.50",
        currency="USD",
        transaction_date="2026-10-23",
    )
    cny_first_debt = await _advance(
        client,
        actor,
        base,
        funding_account_id=cny["id"],
        participant_id=participant_id,
        amount="100.00",
        currency="CNY",
        transaction_date="2026-10-20",
    )
    cny_second_debt = await _advance(
        client,
        actor,
        base,
        funding_account_id=cny["id"],
        participant_id=participant_id,
        amount="60.00",
        currency="CNY",
        transaction_date="2026-10-21",
    )
    usd_debt = await _advance(
        client,
        actor,
        base,
        funding_account_id=usd["id"],
        participant_id=participant_id,
        amount="100.00",
        currency="USD",
        transaction_date="2026-10-22",
    )
    cny_first_obligation = cny_first_debt["obligation"]["id"]
    usd_obligation = usd_debt["obligation"]["id"]
    await _repay_selected(
        client,
        actor,
        base,
        participant_id=participant_id,
        receiving_account_id=cny["id"],
        obligation_ids=[cny_first_obligation],
        amount="30.00",
        currency="CNY",
        transaction_date="2026-10-23",
    )
    await _forgive(
        client,
        actor,
        base,
        participant_id=participant_id,
        obligation_ids=[cny_first_obligation],
        amount="10.00",
        currency="CNY",
        transaction_date="2026-10-24",
    )
    await _apply_credit(
        client,
        actor,
        base,
        participant_id=participant_id,
        obligation_ids=[cny_first_obligation],
        amount="15.00",
        currency="CNY",
        transaction_date="2026-10-25",
    )
    await _return_credit(
        client,
        actor,
        base,
        paying_account_id=cny["id"],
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
        obligation_ids=[usd_obligation],
        amount="15.00",
        currency="USD",
        transaction_date="2026-10-25",
    )
    correction = await _correct_receipt(
        client,
        actor,
        base,
        settlement_id=first_origin["id"],
        amount="40.00",
        currency="CNY",
        disposition="retainCredit",
    )
    assert correction["after"]["amount"] == {"amount": "40.00", "currency": "CNY"}
    return {
        "ledger_id": ledger_id,
        "base": base,
        "participant_id": participant_id,
        "accounts": {"CNY": cny["id"], "USD": usd["id"]},
        "first_origin": first_origin,
        "second_origin": second_origin,
        "advances": [cny_first_debt["id"], cny_second_debt["id"], usd_debt["id"]],
        "obligations": [
            cny_first_debt["obligation"]["id"],
            cny_second_debt["obligation"]["id"],
            usd_obligation,
        ],
        "receivable_accounts": [
            cny_first_debt["obligation"]["receivableAccountId"],
            cny_second_debt["obligation"]["receivableAccountId"],
            usd_debt["obligation"]["receivableAccountId"],
        ],
    }


async def test_empty_participant_reads_skip_empty_aggregate_queries(
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-empty-reads",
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
        _, base = await _create_ledger(client, actor, "Empty Reads")
        participant_id = await _create_participant(client, base, "Empty")
        prefix = f"{base}/participants/{participant_id}"

        credit_statements = await _read_empty(client, statement_log, f"{prefix}/credits")
        obligation_statements = await _read_empty(client, statement_log, f"{prefix}/obligations")
        position_statements = await _read_empty(client, statement_log, f"{prefix}/positions")
        settlement_statements = await _read_empty(client, statement_log, f"{prefix}/settlements")

    # Request windows contain only the request SQL; seeding was cleared before each read.
    _assert_request_window_statements(
        credit_statements,
        expected_count=3,
        markers={
            "FROM finance_ledgers": 1,
            "FROM finance_participants": 1,
            _CREDIT_SOURCE: 1,
            **dict.fromkeys(_AGGREGATES, 0),
        },
    )
    _assert_request_window_statements(
        obligation_statements,
        expected_count=3,
        markers={
            "FROM finance_ledgers": 1,
            "FROM finance_participants": 1,
            _OBLIGATION_DETAIL: 1,
            **dict.fromkeys(_AGGREGATES, 0),
        },
    )
    _assert_request_window_statements(
        position_statements,
        expected_count=4,
        markers={
            "FROM finance_ledgers": 1,
            "FROM finance_participants": 1,
            _OBLIGATION_DETAIL: 1,
            _CREDIT_SOURCE: 1,
            **dict.fromkeys(_AGGREGATES, 0),
        },
    )
    _assert_request_window_statements(
        settlement_statements,
        expected_count=3,
        markers={
            "FROM finance_ledgers": 1,
            "FROM finance_participants": 1,
            **dict.fromkeys(_AGGREGATES, 0),
        },
    )


async def test_resolution_totals_empty_ids_returns_empty_without_any_sql(
    postgres_engine: AsyncEngine,
    postgres_session: AsyncSession,
) -> None:
    with _capture_statements(postgres_engine) as statements:
        totals = await _resolution_totals(postgres_session, [])

    assert totals == {}
    assert statements == []


async def test_credit_origins_without_sources_returns_empty_without_aggregate_sql(
    postgres_database_url: str,
    postgres_engine: AsyncEngine,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-empty-reads",
        identity_subject="credit-origins-empty",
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
        ledger_id, base = await _create_ledger(client, actor, "No Credit Sources")
        participant_id = await _create_participant(client, base, "Empty")

    with _capture_statements(postgres_engine) as statements:
        origins = await credit_origins(postgres_session, UUID(ledger_id), UUID(participant_id))

    assert origins == []
    _assert_request_window_statements(
        statements,
        expected_count=1,
        markers={
            _CREDIT_SOURCE: 1,
            _CREDIT_APPLIED_AGG: 0,
            _CREDIT_RETURNED_AGG: 0,
        },
    )
    assert not any("finance_credit_application_allocations" in sql for sql in statements)
    assert not any("finance_credit_return_fragments" in sql for sql in statements)


async def test_non_empty_participant_reads_preserve_aggregates_order_and_values(
    postgres_database_url: str,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-empty-reads",
        identity_subject="mixed-participant",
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
        seed = await _seed_mixed_participant(client, actor, "Mixed Reads")
        prefix = f"{seed['base']}/participants/{seed['participant_id']}"

        statement_log.clear()
        credits_response = await client.get(f"{prefix}/credits")
        assert credits_response.status_code == HTTPStatus.OK, credits_response.text
        credit_statements = _finance_statements(statement_log)

        statement_log.clear()
        obligations_response = await client.get(f"{prefix}/obligations")
        assert obligations_response.status_code == HTTPStatus.OK, obligations_response.text
        obligation_statements = _finance_statements(statement_log)

        statement_log.clear()
        positions_response = await client.get(f"{prefix}/positions")
        assert positions_response.status_code == HTTPStatus.OK, positions_response.text
        position_statements = _finance_statements(statement_log)

    _assert_request_window_statements(
        credit_statements,
        expected_count=5,
        markers={
            _CREDIT_SOURCE: 1,
            _CREDIT_APPLIED_AGG: 1,
            _CREDIT_RETURNED_AGG: 1,
        },
    )
    _assert_request_window_statements(
        obligation_statements,
        expected_count=5,
        markers={
            _OBLIGATION_DETAIL: 1,
            _OBLIGATION_CASH_AGG: 1,
            _OBLIGATION_CREDIT_AGG: 1,
        },
    )
    _assert_request_window_statements(
        position_statements,
        expected_count=8,
        markers={
            _OBLIGATION_DETAIL: 1,
            _CREDIT_SOURCE: 1,
            _OBLIGATION_CASH_AGG: 1,
            _OBLIGATION_CREDIT_AGG: 1,
            _CREDIT_APPLIED_AGG: 1,
            _CREDIT_RETURNED_AGG: 1,
        },
    )

    credits = credits_response.json()
    assert credits == [
        {
            "settlementId": seed["first_origin"]["id"],
            "ledgerId": seed["ledger_id"],
            "participantId": seed["participant_id"],
            "receivingAccountId": seed["accounts"]["CNY"],
            "liabilityAccountId": seed["first_origin"]["creditOrigin"]["liabilityAccountId"],
            "transactionId": seed["first_origin"]["creditOrigin"]["transactionId"],
            "transactionDate": "2026-10-24",
            "confirmedAt": seed["first_origin"]["confirmedAt"],
            "confirmationOrder": seed["first_origin"]["confirmationOrder"],
            "amount": {"amount": "40.00", "currency": "CNY"},
            "available": {"amount": "20.00", "currency": "CNY"},
            "hasReturnedCredit": True,
        },
        {
            "settlementId": seed["second_origin"]["id"],
            "ledgerId": seed["ledger_id"],
            "participantId": seed["participant_id"],
            "receivingAccountId": seed["accounts"]["USD"],
            "liabilityAccountId": seed["second_origin"]["creditOrigin"]["liabilityAccountId"],
            "transactionId": seed["second_origin"]["creditOrigin"]["transactionId"],
            "transactionDate": "2026-10-23",
            "confirmedAt": seed["second_origin"]["confirmedAt"],
            "confirmationOrder": seed["second_origin"]["confirmationOrder"],
            "amount": {"amount": "20.50", "currency": "USD"},
            "available": {"amount": "5.50", "currency": "USD"},
        },
    ]
    assert obligations_response.json() == [
        {
            "id": seed["obligations"][0],
            "ledgerId": seed["ledger_id"],
            "advanceId": seed["advances"][0],
            "participantId": seed["participant_id"],
            "sourceDate": "2026-10-20",
            "receivableAccountId": seed["receivable_accounts"][0],
            "principal": {"amount": "100.00", "currency": "CNY"},
            "cashPaid": {"amount": "30.00", "currency": "CNY"},
            "forgiven": {"amount": "10.00", "currency": "CNY"},
            "creditApplied": {"amount": "15.00", "currency": "CNY"},
            "remaining": {"amount": "45.00", "currency": "CNY"},
        },
        {
            "id": seed["obligations"][1],
            "ledgerId": seed["ledger_id"],
            "advanceId": seed["advances"][1],
            "participantId": seed["participant_id"],
            "sourceDate": "2026-10-21",
            "receivableAccountId": seed["receivable_accounts"][1],
            "principal": {"amount": "60.00", "currency": "CNY"},
            "cashPaid": {"amount": "0.00", "currency": "CNY"},
            "forgiven": {"amount": "0.00", "currency": "CNY"},
            "creditApplied": {"amount": "0.00", "currency": "CNY"},
            "remaining": {"amount": "60.00", "currency": "CNY"},
        },
        {
            "id": seed["obligations"][2],
            "ledgerId": seed["ledger_id"],
            "advanceId": seed["advances"][2],
            "participantId": seed["participant_id"],
            "sourceDate": "2026-10-22",
            "receivableAccountId": seed["receivable_accounts"][2],
            "principal": {"amount": "100.00", "currency": "USD"},
            "cashPaid": {"amount": "0.00", "currency": "USD"},
            "forgiven": {"amount": "0.00", "currency": "USD"},
            "creditApplied": {"amount": "15.00", "currency": "USD"},
            "remaining": {"amount": "85.00", "currency": "USD"},
        },
    ]
    assert positions_response.json() == [
        {
            "currency": "CNY",
            "outstandingReceivables": {"amount": "105.00", "currency": "CNY"},
            "availableCredits": {"amount": "20.00", "currency": "CNY"},
            "netExposure": {"amount": "85.00", "currency": "CNY"},
        },
        {
            "currency": "USD",
            "outstandingReceivables": {"amount": "85.00", "currency": "USD"},
            "availableCredits": {"amount": "5.50", "currency": "USD"},
            "netExposure": {"amount": "79.50", "currency": "USD"},
        },
    ]


async def test_direct_helpers_preserve_non_empty_totals_and_origins(
    postgres_database_url: str,
    postgres_engine: AsyncEngine,
    postgres_session: AsyncSession,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-empty-reads",
        identity_subject="direct-helpers",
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
        seed = await _seed_mixed_participant(client, actor, "Direct Helpers")
        api_credits = (
            await client.get(f"{seed['base']}/participants/{seed['participant_id']}/credits")
        ).json()

    obligation_ids = [UUID(obligation_id) for obligation_id in seed["obligations"]]
    with _capture_statements(postgres_engine) as totals_statements:
        totals = await _resolution_totals(postgres_session, obligation_ids)

    assert totals == {
        obligation_ids[0]: (Decimal("30.00"), Decimal("10.00"), Decimal("15.00")),
        obligation_ids[2]: (Decimal("0.00"), Decimal("0.00"), Decimal("15.00")),
    }
    _assert_request_window_statements(
        totals_statements,
        expected_count=2,
        markers={
            _OBLIGATION_CASH_AGG: 1,
            _OBLIGATION_CREDIT_AGG: 1,
        },
    )

    await postgres_session.commit()
    with _capture_statements(postgres_engine) as origins_statements:
        origins = await credit_origins(
            postgres_session, UUID(seed["ledger_id"]), UUID(seed["participant_id"])
        )

    _assert_request_window_statements(
        origins_statements,
        expected_count=3,
        markers={
            _CREDIT_SOURCE: 1,
            _CREDIT_APPLIED_AGG: 1,
            _CREDIT_RETURNED_AGG: 1,
        },
    )
    assert [origin.settlement_id for origin in origins] == [
        UUID(seed["first_origin"]["id"]),
        UUID(seed["second_origin"]["id"]),
    ]
    direct_credits = [
        origin.model_dump(mode="json", by_alias=True, exclude_none=True) for origin in origins
    ]
    assert direct_credits == api_credits


@pytest.mark.parametrize("resource", ["obligations", "positions", "credits"])
async def test_participant_read_error_contracts_unchanged(
    postgres_database_url: str,
    postgres_session: AsyncSession,
    resource: str,
) -> None:
    actor = User(
        identity_issuer="https://identity.example.test/participant-empty-reads",
        identity_subject=f"owner-boundary-{resource}",
        status="active",
    )
    stranger = User(
        identity_issuer="https://identity.example.test/participant-empty-reads",
        identity_subject=f"stranger-boundary-{resource}",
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
        _, base = await _create_ledger(client, actor, f"Owned {resource}")
        _, other_base = await _create_ledger(client, actor, f"Other {resource}")
        participant_id = await _create_participant(client, base, "Alex")
        cross_ledger_path = f"{other_base}/participants/{participant_id}/{resource}"
        _assert_problem(
            await client.get(cross_ledger_path),
            status=HTTPStatus.NOT_FOUND,
            code="finance_participant_not_found",
            detail="Participant was not found.",
            instance=cross_ledger_path,
        )
        missing_participant_path = f"{base}/participants/{uuid4()}/{resource}"
        _assert_problem(
            await client.get(missing_participant_path),
            status=HTTPStatus.NOT_FOUND,
            code="finance_participant_not_found",
            detail="Participant was not found.",
            instance=missing_participant_path,
        )
        missing_ledger_path = (
            f"/api/finance/ledgers/{uuid4()}/participants/{participant_id}/{resource}"
        )
        _assert_problem(
            await client.get(missing_ledger_path),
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
        foreign_path = f"{base}/participants/{participant_id}/{resource}"
        _assert_problem(
            await stranger_client.get(foreign_path),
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
        disabled_path = f"{base}/participants/{participant_id}/{resource}"
        _assert_problem(
            await client.get(disabled_path),
            status=HTTPStatus.FORBIDDEN,
            code="access_denied",
            detail="Access is denied.",
            instance=disabled_path,
        )
