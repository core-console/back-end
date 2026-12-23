"""Reproducible PERF-01 1A SQL and timing measurement for participant Credits reads.

Run from the back-end repository root with the protected isolated test database:

    uv run --frozen python -m tests.integration.measure_participant_credits_api

The script uses the same TEST_DATABASE_URL guard and schema reset as the
PostgreSQL integration tests, seeds one fixed synthetic participant scenario
through the public HTTP API, and records SQL statement counts plus elapsed time
for the Credits endpoint and the four participant endpoints.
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
from core_console.modules.users.models import User
from core_console.resources import get_application_resources
from integration.conftest import _validated_test_database_url
from integration.test_finance_participant_credits_api import (
    _advance,
    _apply_credit,
    _correct_receipt,
    _create_account,
    _create_ledger,
    _create_participant,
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
_EXPECTED_ENDPOINTS = ("positions", "credits", "settlements", "obligations")


def _classify(statements: Sequence[str]) -> dict[str, int]:
    counts = dict.fromkeys(_STATEMENT_CATEGORIES, 0)
    for statement in statements:
        if "FROM users" in statement:
            counts["userLookup"] += 1
        elif "FROM finance_ledgers" in statement:
            counts["ledgerOwnership"] += 1
        elif "FROM finance_participants" in statement:
            counts["participantMembership"] += 1
        elif "FROM finance_advances JOIN finance_obligations" in statement:
            counts["obligationDetail"] += 1
        elif "FROM finance_settlement_allocations" in statement:
            counts["obligationCashForgivenessTotals"] += 1
        elif (
            "finance_credit_application_allocations" in statement
            and "GROUP BY finance_credit_application_allocations.obligation_id" in statement
        ):
            counts["obligationCreditTotals"] += 1
        elif "FROM finance_credit_origins" in statement:
            counts["creditOrigins"] += 1
        elif "GROUP BY finance_credit_application_allocations.origin_settlement_id" in statement:
            counts["creditAppliedTotals"] += 1
        elif "GROUP BY finance_credit_return_fragments.origin_settlement_id" in statement:
            counts["creditReturnedTotals"] += 1
        else:
            counts["other"] += 1
    return counts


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


async def _create_actor(database_url: str) -> tuple[User, str]:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            version = str((await session.execute(text("SELECT version()"))).scalar_one())
            actor = User(
                identity_issuer="https://identity.example.test/participant-credits-measure",
                identity_subject="measure-owner",
                status="active",
            )
            session.add(actor)
            await session.commit()
            return actor, version
    finally:
        await engine.dispose()


async def _seed(client: AsyncClient, actor: User) -> dict[str, str]:
    _, base = await _create_ledger(client, actor, "PERF-01 1A Measure")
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
    first = await _retain_credit(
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
        amount="40.00",
        currency="CNY",
        transaction_date="2026-10-20",
    )
    await _advance(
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
        amount="30.00",
        currency="USD",
        transaction_date="2026-10-20",
    )
    await _apply_credit(
        client,
        actor,
        base,
        participant_id=participant_id,
        obligation_ids=[first_debt["obligation"]["id"]],
        amount="30.00",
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
        obligation_ids=[usd_debt["obligation"]["id"]],
        amount="15.00",
        currency="USD",
        transaction_date="2026-10-25",
    )
    await _correct_receipt(
        client,
        actor,
        base,
        settlement_id=first["id"],
        amount="40.00",
        currency="CNY",
        disposition="retainCredit",
    )
    return {"base": base, "participantId": participant_id}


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
                    seed = await _seed(client, actor)
                    paths = {
                        "positions": (
                            f"{seed['base']}/participants/{seed['participantId']}/positions"
                        ),
                        "credits": (f"{seed['base']}/participants/{seed['participantId']}/credits"),
                        "settlements": (
                            f"{seed['base']}/participants/{seed['participantId']}/settlements"
                        ),
                        "obligations": (
                            f"{seed['base']}/participants/{seed['participantId']}/obligations"
                        ),
                    }
                    for _ in range(warmups):
                        for path in paths.values():
                            response = await client.get(path)
                            assert response.status_code == 200, response.text

                    credits_payload: list[Any] = []
                    elapsed: dict[str, list[float]] = {name: [] for name in _EXPECTED_ENDPOINTS}
                    signatures: dict[str, list[str]] = {name: [] for name in _EXPECTED_ENDPOINTS}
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
                            else:
                                assert statements == signatures[name], (
                                    f"SQL differed between samples for {name}"
                                )
                            if name == "credits":
                                if sample_index == 0:
                                    credits_payload = response.json()
                                else:
                                    assert response.json() == credits_payload

                    credits_statements = signatures["credits"]
                    normalized = _normalize(credits_payload)
                    per_endpoint: dict[str, Any] = {}
                    for name in _EXPECTED_ENDPOINTS:
                        statements = signatures[name]
                        per_endpoint[name] = {
                            "allStatements": len(statements),
                            "financeStatements": sum(
                                "finance_" in statement for statement in statements
                            ),
                            "statementCounts": _classify(statements),
                            "elapsed": _summary(elapsed[name]),
                        }
                    total_elapsed = [
                        sum(elapsed[name][index] for name in _EXPECTED_ENDPOINTS)
                        for index in range(samples)
                    ]
                    return {
                        "environment": {
                            "platform": platform.platform(),
                            "python": platform.python_version(),
                            "postgres": postgres_version,
                            "target": "isolated TEST_DATABASE_URL (dedicated test database)",
                            "transport": "ASGI in-process client, no network hop",
                            "warmups": warmups,
                            "samples": samples,
                        },
                        "scenario": {
                            "currencies": ["CNY", "USD"],
                            "advances": 3,
                            "creditOrigins": 2,
                            "appliedCredits": ["CNY 30.00", "USD 15.00"],
                            "returnedCredits": ["CNY 5.00"],
                            "correctedEffectiveAmount": "CNY 40.00 from CNY 50.00",
                        },
                        "credits": {
                            "allStatements": len(credits_statements),
                            "financeStatements": sum(
                                "finance_" in statement for statement in credits_statements
                            ),
                            "statementCounts": _classify(credits_statements),
                            "elapsed": _summary(elapsed["credits"]),
                            "response": {
                                "originCount": len(credits_payload),
                                "fieldOrders": [list(row) for row in credits_payload],
                                "normalized": normalized,
                                "normalizedDigest": hashlib.sha256(
                                    json.dumps(
                                        normalized,
                                        separators=(",", ":"),
                                        ensure_ascii=False,
                                    ).encode()
                                ).hexdigest(),
                            },
                        },
                        "fourEndpoints": {
                            "endpoints": per_endpoint,
                            "total": {
                                "allStatementsPerRequest": sum(
                                    per_endpoint[name]["allStatements"]
                                    for name in _EXPECTED_ENDPOINTS
                                ),
                                "financeStatementsPerRequest": sum(
                                    per_endpoint[name]["financeStatements"]
                                    for name in _EXPECTED_ENDPOINTS
                                ),
                                "elapsed": _summary(total_elapsed),
                            },
                        },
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
