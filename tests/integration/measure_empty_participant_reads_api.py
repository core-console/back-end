"""Reproducible PERF-01 1B SQL and timing measurement for empty participant reads.

Run from the back-end repository root with the protected isolated test database:

    uv run --frozen python -m tests.integration.measure_empty_participant_reads_api

The script uses the same TEST_DATABASE_URL guard and schema reset as the
PostgreSQL integration tests. It seeds two fixed synthetic participants through
the public HTTP API: an empty participant and a populated mixed-currency
participant with cash, forgiveness, credit application/return and a corrected
effective credit amount. For each scenario it records request-window SQL counts,
statement categories, elapsed time (indicative only), and normalized response
digests for positions, credits, settlements and obligations, plus direct helper
statement counts for _resolution_totals and credit_origins.

Before-fix snapshot from base cc533cd666a7d1894c89e851dd32b3b677724ca4:

    git worktree add <before-worktree> cc533cd666a7d1894c89e851dd32b3b677724ca4
    Copy-Item tests/integration/measure_empty_participant_reads_api.py `
        <before-worktree>/tests/integration/
    Push-Location <before-worktree>
    uv run --frozen python -m tests.integration.measure_empty_participant_reads_api `
        --output <before.json>
    Pop-Location
    uv run --frozen python -m tests.integration.measure_empty_participant_reads_api `
        --output <after.json>
"""

# ruff: noqa: E402

import argparse
import asyncio
import hashlib
import json
import platform
import statistics
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

_ROOT = Path(__file__).resolve().parents[2]
for _entry in (_ROOT, _ROOT / "tests"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from scripts.test_postgres import prepare_postgres
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core_console.app import create_app
from core_console.config import AuthMode, Environment, Settings
from core_console.database.resources import DatabaseResources
from core_console.modules.finance.advances import _resolution_totals
from core_console.modules.finance.credits import credit_origins
from core_console.modules.users.models import User
from core_console.resources import get_application_resources
from integration.conftest import _validated_test_database_url
from integration.test_finance_participant_credits_api import (
    _advance,
    _apply_credit,
    _confirm_settlement,
    _correct_receipt,
    _create_account,
    _create_ledger,
    _create_participant,
    _money,
    _retain_credit,
    _return_credit,
)

_STATEMENT_CATEGORIES = (
    "userLookup",
    "ledgerOwnership",
    "participantMembership",
    "obligationDetail",
    "obligationCashForgivenessTotals",
    "obligationCreditTotals",
    "creditOrigins",
    "creditAppliedTotals",
    "creditReturnedTotals",
    "other",
)
_ENDPOINTS = ("positions", "credits", "settlements", "obligations")


def _statement_category(statement: str) -> str:
    if "FROM users" in statement:
        return "userLookup"
    if "FROM finance_ledgers" in statement:
        return "ledgerOwnership"
    if "FROM finance_participants" in statement:
        return "participantMembership"
    if "FROM finance_advances JOIN finance_obligations" in statement:
        return "obligationDetail"
    if "GROUP BY finance_settlement_allocations.obligation_id" in statement:
        return "obligationCashForgivenessTotals"
    if (
        "finance_credit_application_allocations" in statement
        and "GROUP BY finance_credit_application_allocations.obligation_id" in statement
    ):
        return "obligationCreditTotals"
    if "FROM finance_credit_origins" in statement:
        return "creditOrigins"
    if "GROUP BY finance_credit_application_allocations.origin_settlement_id" in statement:
        return "creditAppliedTotals"
    if "GROUP BY finance_credit_return_fragments.origin_settlement_id" in statement:
        return "creditReturnedTotals"
    return "other"


def _classify(statements: Sequence[str]) -> dict[str, int]:
    counts = dict.fromkeys(_STATEMENT_CATEGORIES, 0)
    for statement in statements:
        counts[_statement_category(statement)] += 1
    return counts


def _statement_summary(statements: Sequence[str]) -> dict[str, Any]:
    return {
        "allStatements": len(statements),
        "financeStatements": sum("finance_" in statement for statement in statements),
        "statementCounts": _classify(statements),
        "statementSequence": [_statement_category(statement) for statement in statements],
    }


def _normalize(value: Any) -> Any:
    if isinstance(value, str):
        try:
            UUID(value)
        except ValueError:
            pass
        else:
            return "<uuid>"
        if "T" in value and (value.endswith("Z") or "+" in value[10:] or "-" in value[10:]):
            return "<timestamp>"
        return value
    if isinstance(value, dict):
        return {key: _normalize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    return value


def _normalized_digest(value: Any) -> tuple[Any, str]:
    normalized = _normalize(value)
    digest = hashlib.sha256(
        json.dumps(normalized, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    return normalized, digest


def _summary(samples: Sequence[float]) -> dict[str, float]:
    ordered = sorted(samples)
    p95_index = min(len(ordered) - 1, max(0, round(0.95 * (len(ordered) - 1))))
    return {
        "medianMs": round(statistics.median(ordered), 3),
        "p95Ms": round(ordered[p95_index], 3),
        "minMs": round(ordered[0], 3),
        "maxMs": round(ordered[-1], 3),
        "samples": len(ordered),
    }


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


async def _create_actor(database_url: str) -> tuple[User, str]:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            version = str((await session.execute(text("SELECT version()"))).scalar_one())
            actor = User(
                identity_issuer="https://identity.example.test/participant-empty-measure",
                identity_subject="measure-1b-owner",
                status="active",
            )
            session.add(actor)
            await session.commit()
            return actor, version
    finally:
        await engine.dispose()


async def _seed_empty(client: AsyncClient, actor: User) -> dict[str, Any]:
    ledger_id, base = await _create_ledger(client, actor, "PERF-01 1B Empty")
    participant_id = await _create_participant(client, base, "Empty")
    return {
        "description": "empty participant with no obligations, credits or settlements",
        "ledger_id": ledger_id,
        "base": base,
        "participant_id": participant_id,
        "obligation_ids": [],
    }


async def _seed_populated(client: AsyncClient, actor: User) -> dict[str, Any]:
    ledger_id, base = await _create_ledger(client, actor, "PERF-01 1B Populated")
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
    await _retain_credit(
        client,
        actor,
        base,
        receiving_account_id=usd["id"],
        participant_id=participant_id,
        amount="20.50",
        currency="USD",
        transaction_date="2026-10-23",
    )
    first_debt = await _advance(
        client,
        actor,
        base,
        funding_account_id=cny["id"],
        participant_id=participant_id,
        amount="100.00",
        currency="CNY",
        transaction_date="2026-10-20",
    )
    second_debt = await _advance(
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
    first_obligation = first_debt["obligation"]["id"]
    usd_obligation = usd_debt["obligation"]["id"]
    await _repay_selected(
        client,
        actor,
        base,
        participant_id=participant_id,
        receiving_account_id=cny["id"],
        obligation_ids=[first_obligation],
        amount="30.00",
        currency="CNY",
        transaction_date="2026-10-23",
    )
    await _forgive(
        client,
        actor,
        base,
        participant_id=participant_id,
        obligation_ids=[first_obligation],
        amount="10.00",
        currency="CNY",
        transaction_date="2026-10-24",
    )
    await _apply_credit(
        client,
        actor,
        base,
        participant_id=participant_id,
        obligation_ids=[first_obligation],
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
    await _correct_receipt(
        client,
        actor,
        base,
        settlement_id=first_origin["id"],
        amount="40.00",
        currency="CNY",
        disposition="retainCredit",
    )
    return {
        "description": (
            "mixed CNY/USD participant with 3 Advances, 2 Credit origins, cash repayment, "
            "forgiveness, applied/returned Credit and corrected effective Credit amount"
        ),
        "ledger_id": ledger_id,
        "base": base,
        "participant_id": participant_id,
        "obligation_ids": [
            first_obligation,
            second_debt["obligation"]["id"],
            usd_obligation,
        ],
    }


async def _measure_scenario(
    client: AsyncClient,
    statement_log: list[str],
    seed: dict[str, Any],
    *,
    samples: int,
    warmups: int,
) -> dict[str, Any]:
    prefix = f"{seed['base']}/participants/{seed['participant_id']}"
    paths = {
        "positions": f"{prefix}/positions",
        "credits": f"{prefix}/credits",
        "settlements": f"{prefix}/settlements",
        "obligations": f"{prefix}/obligations",
    }
    for _ in range(warmups):
        for path in paths.values():
            response = await client.get(path)
            assert response.status_code == 200, response.text

    payloads: dict[str, Any] = {}
    signatures: dict[str, list[str]] = {}
    elapsed: dict[str, list[float]] = {name: [] for name in _ENDPOINTS}
    for sample_index in range(samples):
        for name, path in paths.items():
            statement_log.clear()
            started = time.perf_counter()
            response = await client.get(path)
            elapsed[name].append((time.perf_counter() - started) * 1000)
            assert response.status_code == 200, response.text
            statements = list(statement_log)
            if sample_index == 0:
                signatures[name] = statements
                payloads[name] = response.json()
            else:
                assert statements == signatures[name], f"SQL differed between samples for {name}"
                assert response.json() == payloads[name], (
                    f"response differed between samples for {name}"
                )

    per_endpoint: dict[str, Any] = {}
    for name in _ENDPOINTS:
        statements = signatures[name]
        normalized, digest = _normalized_digest(payloads[name])
        payload = payloads[name]
        per_endpoint[name] = {
            **_statement_summary(statements),
            "elapsed": _summary(elapsed[name]),
            "response": {
                "itemCount": len(payload) if isinstance(payload, list) else None,
                "normalizedDigest": digest,
                "normalized": normalized,
            },
        }
    total_elapsed = [sum(elapsed[name][index] for name in _ENDPOINTS) for index in range(samples)]
    return {
        "endpoints": per_endpoint,
        "total": {
            "allStatementsPerRequest": sum(
                per_endpoint[name]["allStatements"] for name in _ENDPOINTS
            ),
            "financeStatementsPerRequest": sum(
                per_endpoint[name]["financeStatements"] for name in _ENDPOINTS
            ),
            "elapsed": _summary(total_elapsed),
        },
    }


async def _measure_direct_helpers(
    database: DatabaseResources, statement_log: list[str], seed: dict[str, Any]
) -> dict[str, Any]:
    obligation_ids = [UUID(value) for value in seed["obligation_ids"]]
    statement_log.clear()
    async with database.sessions() as session:
        totals = await _resolution_totals(session, obligation_ids)
    totals_summary = _statement_summary(list(statement_log))
    totals_by_seed = [
        [str(value) for value in totals[obligation_id]] if obligation_id in totals else None
        for obligation_id in obligation_ids
    ]
    totals_normalized, totals_digest = _normalized_digest(
        {"entryCount": len(totals), "bySeedObligation": totals_by_seed}
    )

    statement_log.clear()
    async with database.sessions() as session:
        origins = await credit_origins(
            session, UUID(seed["ledger_id"]), UUID(seed["participant_id"])
        )
    origins_summary = _statement_summary(list(statement_log))
    origins_payload = [
        origin.model_dump(mode="json", by_alias=True, exclude_none=True) for origin in origins
    ]
    origins_normalized, origins_digest = _normalized_digest(origins_payload)
    return {
        "resolutionTotals": {
            **totals_summary,
            "result": totals_normalized,
            "resultDigest": totals_digest,
        },
        "creditOrigins": {
            **origins_summary,
            "result": origins_normalized,
            "resultDigest": origins_digest,
        },
    }


async def _run(samples: int, warmups: int) -> dict[str, Any]:
    database_url = _validated_test_database_url()
    alembic_ini = _ROOT / "alembic.ini"
    with prepare_postgres(
        database_url,
        alembic_ini,
        record=lambda _event: None,
        observe_sql=lambda: None,
    ):
        actor, postgres_version = await _create_actor(database_url)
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
        statement_log: list[str] = []
        async with app.router.lifespan_context(app):
            database = get_application_resources(app).database
            assert database is not None

            def record_statement(
                _connection: Any,
                _cursor: Any,
                statement: str,
                _parameters: Any,
                _context: Any,
                _executemany: bool,
            ) -> None:
                statement_log.append(statement)

            event.listen(database.engine.sync_engine, "before_cursor_execute", record_statement)
            try:
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client:
                    scenarios: dict[str, Any] = {}
                    for name in ("empty", "populated"):
                        seed = (
                            await _seed_empty(client, actor)
                            if name == "empty"
                            else await _seed_populated(client, actor)
                        )
                        measured = await _measure_scenario(
                            client,
                            statement_log,
                            seed,
                            samples=samples,
                            warmups=warmups,
                        )
                        direct = await _measure_direct_helpers(database, statement_log, seed)
                        scenarios[name] = {
                            "scenario": seed["description"],
                            "endpoints": measured["endpoints"],
                            "total": measured["total"],
                            "directHelpers": direct,
                        }
                    return {
                        "environment": {
                            "platform": platform.platform(),
                            "python": platform.python_version(),
                            "postgres": postgres_version,
                            "target": "isolated TEST_DATABASE_URL (dedicated test database)",
                            "transport": "ASGI in-process client, no network hop",
                            "warmups": warmups,
                            "samples": samples,
                            "timingNote": "indicative only; local single-process samples",
                        },
                        "scenarios": scenarios,
                    }
            finally:
                event.remove(database.engine.sync_engine, "before_cursor_execute", record_statement)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=25)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.samples < 1 or args.warmups < 0:
        parser.error("--samples must be positive and --warmups must be non-negative")
    try:
        if sys.platform == "win32":
            result = asyncio.run(
                _run(args.samples, args.warmups),
                loop_factory=asyncio.SelectorEventLoop,
            )
        else:
            result = asyncio.run(_run(args.samples, args.warmups))
    except BaseException as exc:
        print(f"measurement failed: {exc}", file=sys.stderr)
        return 2
    serialized = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output is not None:
        args.output.write_text(serialized + "\n", encoding="utf-8")
    print(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
