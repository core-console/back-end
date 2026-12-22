"""Finance v1 create admission and atomic execution; explicit retries own recovery."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha256
from re import fullmatch
from typing import cast
from uuid import UUID

from pydantic import JsonValue, TypeAdapter, ValidationError
from sqlalchemy import BigInteger, func, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers

from core_console.modules.finance.advance_correction_schemas import (
    AdvanceAttributionCorrectionCommandV2,
    AdvanceCancellationCommandV4,
    AdvanceCorrectionCommandV1,
    AdvanceDateCorrectionCommandV3,
)
from core_console.modules.finance.advance_corrections import execute_create_advance_correction
from core_console.modules.finance.advance_schemas import AdvanceCommandV1, AdvanceCommandV2
from core_console.modules.finance.advances import execute_create_advance
from core_console.modules.finance.models import FinanceLedger
from core_console.modules.finance.service import (
    FinanceAccountArchivedError,
    FinanceAccountBalanceChangedError,
    FinanceAccountNotFoundError,
    FinanceAccountSemanticsChangedError,
    FinanceCategoryArchivedError,
    FinanceCategoryNameConflictError,
    FinanceCategoryNotFoundError,
    FinanceLedgerNameConflictError,
    FinanceLedgerNotFoundError,
    InvalidFinanceAccountMoneyError,
    InvalidFinanceAccountNameError,
    InvalidFinanceAccountTrackingStartDateError,
    InvalidFinanceTransactionError,
    execute_create_balance_adjustment,
    execute_create_finance_account,
    execute_create_finance_category,
    execute_create_finance_ledger,
    execute_create_finance_transaction,
    execute_create_internal_transfer_transaction,
)
from core_console.modules.finance.settlement_cancellation import execute_settlement_cancellation
from core_console.modules.finance.settlement_correction_schemas import (
    SettlementAccountCorrectionCommandV4,
    SettlementAttributionCorrectionCommandV3,
    SettlementCancellationCommandV6,
    SettlementCorrectionCommandV1,
    SettlementCorrectionCommandV2,
    SettlementDateCorrectionCommandV5,
)
from core_console.modules.finance.settlement_corrections import execute_create_settlement_correction
from core_console.modules.finance.settlement_schemas import (
    CombinedSettlementCommandV6,
    CreditApplicationCommandV7,
    CreditReturnCommandV8,
    ForgivenessCommandV5,
    SelectedCreditSettlementCommandV4,
    SelectedIncomeSettlementCommandV4,
    SelectedSettlementCommandV4,
    SettlementCommandV1,
    SettlementCommandV2,
    SettlementCommandV3,
    SettlementCommandV4,
)
from core_console.modules.finance.settlements import execute_create_settlement
from core_console.modules.finance.submission_commands import (
    AccountCommandV1,
    AdjustmentCommandV1,
    CategoryCommandV1,
    CreateOperation,
    ExpenseCommandV1,
    IncomeCommandV1,
    LedgerCommandV1,
    OrdinaryTransactionCommandV1,
    TransactionCommandV1,
    TransferCommandV1,
)
from core_console.modules.finance.submission_models import FinanceSubmission
from core_console.modules.finance.submission_schemas import (
    AccountCommandValidationRejection,
    AccountValidationProblem,
    AdjustmentCommandValidationRejection,
    AdjustmentValidationProblem,
    AdvanceCommandValidationRejection,
    AdvanceCorrectionCommandValidationRejection,
    AdvanceCorrectionValidationProblem,
    AdvanceValidationProblem,
    CategoryCommandValidationRejection,
    CategoryValidationProblem,
    FinanceSubmissionResponse,
    FinanceSubmissionTerminal,
    LedgerCommandValidationRejection,
    LedgerValidationProblem,
    SettlementCommandValidationRejection,
    SettlementCorrectionCommandValidationRejection,
    SettlementCorrectionValidationProblem,
    SettlementValidationProblem,
    SubmissionReceipt,
    SubmissionUnfinished,
    SubmissionValidationProblem,
    TransactionCommandValidationRejection,
    TransactionValidationProblem,
)
from core_console.modules.finance.workflow import finance_problem_for
from core_console.modules.users.models import User
from core_console.problems import ApplicationProblem

# Measured through protected PostgreSQL contention tests. SET LOCAL scopes these
# budgets to each transaction, including uniqueness waits and Finance locks.
ADMISSION_LOCK_TIMEOUT_MS = 250
EXECUTION_LOCK_TIMEOUT_MS = 250
OPEN_ADMISSION_VERSIONS = frozenset({"1", "2", "3", "4", "5", "6", "7", "8"})


def submission_problem(status: int, code: str, detail: str) -> ApplicationProblem:
    """Stable nonterminal protocol failures carry no receipt."""
    from http import HTTPStatus

    return ApplicationProblem(
        status=status, title=HTTPStatus(status).phrase, code=code, detail=detail
    )


def _header(headers: Headers, name: str) -> str:
    values = headers.getlist(name)
    if not values:
        raise submission_problem(
            400,
            "finance_submission_protocol_required",
            "Update the client: Finance creates require submission protocol headers.",
        )
    if len(values) != 1 or not values[0] or values[0] != values[0].strip() or "," in values[0]:
        raise submission_problem(
            400, "finance_submission_protocol_invalid", "Invalid protocol header."
        )
    return values[0]


def assert_submission_owner(headers: Headers, owner_id: UUID) -> None:
    try:
        asserted_owner = UUID(_header(headers, "Finance-Submission-Owner"))
    except ValueError:
        raise submission_problem(
            400, "finance_submission_protocol_invalid", "Invalid owner UUID."
        ) from None
    if asserted_owner != owner_id:
        raise submission_problem(
            403,
            "finance_submission_owner_mismatch",
            "Submission owner does not match Current User.",
        )


def create_protocol_headers(headers: Headers, owner_id: UUID) -> tuple[UUID, str]:
    """Reject ambiguity and assert the prepared owner before binding access."""
    raw_key = _header(headers, "Idempotency-Key")
    version = _header(headers, "Finance-Command-Version")
    try:
        key = UUID(raw_key)
    except ValueError:
        raise submission_problem(
            400, "finance_submission_protocol_invalid", "Invalid submission UUID."
        ) from None
    if key.version != 4 or fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", version) is None:
        raise submission_problem(
            400, "finance_submission_protocol_invalid", "Invalid submission key or command version."
        )
    assert_submission_owner(headers, owner_id)
    return key, version


async def _binding(
    session: AsyncSession, owner_id: UUID, key: UUID, *, lock: bool = False
) -> FinanceSubmission | None:
    query = (
        select(FinanceSubmission)
        .where(FinanceSubmission.local_user_id == owner_id, FinanceSubmission.submission_id == key)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    return await session.scalar(query)


async def _authorize_binding(session: AsyncSession, row: FinanceSubmission) -> None:
    if row.retention_ledger_id is not None:
        accessible = await session.scalar(
            select(FinanceLedger.id).where(
                FinanceLedger.id == row.retention_ledger_id,
                FinanceLedger.owner_id == row.local_user_id,
            )
        )
        if accessible is None:
            raise submission_problem(
                404, "finance_submission_not_found", "Submission is unavailable."
            )


def _compare(
    row: FinanceSubmission, version: str, command: dict[str, object] | None = None
) -> None:
    if row.command_version != version:
        raise submission_problem(
            409,
            "finance_submission_version_mismatch",
            "Submission command version differs from its binding.",
        )
    if command is not None and row.canonical_command != command:
        raise submission_problem(
            409,
            "finance_submission_content_conflict",
            "Submission is bound to a different command.",
        )


def _receipt(row: FinanceSubmission) -> SubmissionReceipt:
    assert row.resolved_at is not None and row.terminal_outcome is not None
    return TypeAdapter(SubmissionReceipt).validate_python(
        {
            "submissionId": row.submission_id,
            "commandVersion": row.command_version,
            "operation": row.canonical_command["operation"],
            "targetLedgerId": row.canonical_command["targetLedgerId"],
            "admittedAt": row.admitted_at.astimezone(UTC),
            "resolvedAt": row.resolved_at.astimezone(UTC),
            "outcome": row.terminal_outcome,
        }
    )


async def _lock_budget(session: AsyncSession, milliseconds: int) -> None:
    await session.execute(select(func.set_config("lock_timeout", f"{milliseconds}ms", True)))


async def _lock_submission_key(session: AsyncSession, owner_id: UUID, key: UUID) -> None:
    """Serialize admission and Q29 proof for one owner/key pair."""
    await _lock_budget(session, ADMISSION_LOCK_TIMEOUT_MS)
    digest = sha256(b"finance-submission-v1\0" + owner_id.bytes + key.bytes).digest()
    lock_id = int.from_bytes(digest[:8], byteorder="big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(sql_cast(lock_id, BigInteger))))


async def _authorize_target(session: AsyncSession, owner_id: UUID, target: UUID | None) -> None:
    if target is not None:
        ledger = await session.scalar(
            select(FinanceLedger.id).where(
                FinanceLedger.id == target,
                FinanceLedger.owner_id == owner_id,
            )
        )
        if ledger is None:
            raise FinanceLedgerNotFoundError


async def submit_create(
    session: AsyncSession,
    *,
    owner_id: UUID,
    key: UUID,
    version: str,
    operation: CreateOperation,
    target_ledger_id: UUID | None,
    read_body: Callable[[], Awaitable[object]],
) -> SubmissionReceipt | SubmissionValidationProblem:
    """Commit binding before executing; never use the committing create wrapper."""
    try:
        return await _submit_create(
            session,
            owner_id=owner_id,
            key=key,
            version=version,
            operation=operation,
            target_ledger_id=target_ledger_id,
            read_body=read_body,
        )
    except Exception as exc:
        await session.rollback()
        if isinstance(exc, OperationalError) and getattr(exc.orig, "sqlstate", None) == "55P03":
            raise submission_problem(
                409,
                "finance_submission_busy",
                "Submission serialization wait exceeded its bounded budget.",
            ) from None
        raise


@dataclass(frozen=True, slots=True)
class _CommandResult:
    resource_id: UUID | None
    resource_type: str
    no_change: bool = False


type _ParsedCommandBody = (
    LedgerCommandV1
    | CategoryCommandV1
    | AccountCommandV1
    | AdjustmentCommandV1
    | AdvanceCorrectionCommandV1
    | AdvanceDateCorrectionCommandV3
    | AdvanceCancellationCommandV4
    | SettlementCorrectionCommandV1
    | SettlementAccountCorrectionCommandV4
    | SettlementDateCorrectionCommandV5
    | SettlementCancellationCommandV6
    | AdvanceCommandV1
    | AdvanceCommandV2
    | SettlementCommandV1
    | SettlementCommandV2
    | SettlementCommandV3
    | SelectedSettlementCommandV4
    | SelectedCreditSettlementCommandV4
    | SelectedIncomeSettlementCommandV4
    | ForgivenessCommandV5
    | CombinedSettlementCommandV6
    | CreditApplicationCommandV7
    | CreditReturnCommandV8
    | IncomeCommandV1
    | ExpenseCommandV1
    | TransferCommandV1
)

_ADVANCE_REJECTION_CODES = frozenset(
    {
        "validation_error",
        "finance_account_not_found",
        "finance_participant_not_found",
        "finance_account_archived",
        "finance_participant_archived",
        "finance_advance_preview_stale",
        "finance_linked_record_protected",
    }
)
_ADVANCE_CORRECTION_REJECTION_CODES = (
    _ADVANCE_REJECTION_CODES - {"finance_advance_preview_stale"}
) | {
    "finance_advance_not_found",
    "finance_advance_correction_preview_stale",
    "finance_advance_correction_ineligible",
}
_SETTLEMENT_CORRECTION_REJECTION_CODES = frozenset(
    {
        "validation_error",
        "finance_account_not_found",
        "finance_account_archived",
        "finance_settlement_not_found",
        "finance_settlement_correction_preview_stale",
        "finance_settlement_correction_ineligible",
        "finance_linked_record_protected",
        "finance_category_not_found",
        "finance_category_archived",
        "finance_participant_not_found",
        "finance_participant_archived",
    }
)
_SETTLEMENT_REJECTION_CODES = frozenset(
    {
        "validation_error",
        "finance_account_not_found",
        "finance_participant_not_found",
        "finance_account_archived",
        "finance_settlement_preview_stale",
        "finance_category_archived",
        "finance_category_not_found",
        "finance_linked_record_protected",
    }
)


def _assert_supported_version(version: str, operation: CreateOperation) -> None:
    if version != "1" and not (
        (
            version == "2"
            and operation
            in (
                "createFinanceAdvance",
                "createFinanceAdvanceCorrection",
                "createFinanceSettlement",
                "createFinanceSettlementCorrection",
            )
        )
        or (version in ("3", "4", "5", "6", "7", "8") and operation == "createFinanceSettlement")
        or (version in ("3", "4", "5", "6") and operation == "createFinanceSettlementCorrection")
        or (version in ("3", "4") and operation == "createFinanceAdvanceCorrection")
    ):
        raise submission_problem(
            422, "finance_command_version_unsupported", "Command version is not supported."
        )


def _assert_admission_open(row: FinanceSubmission | None, version: str) -> None:
    if row is None and version not in OPEN_ADMISSION_VERSIONS:
        raise submission_problem(
            409, "finance_command_version_closed", "Command version is closed to new admissions."
        )


def _parse_command_body(
    attempted_body: object, *, version: str, operation: CreateOperation
) -> _ParsedCommandBody:
    parsers: dict[
        CreateOperation,
        type[LedgerCommandV1]
        | type[CategoryCommandV1]
        | type[AccountCommandV1]
        | type[AdjustmentCommandV1]
        | type[AdvanceCorrectionCommandV1]
        | type[AdvanceDateCorrectionCommandV3]
        | type[AdvanceCancellationCommandV4]
        | type[SettlementCorrectionCommandV1]
        | type[SettlementAccountCorrectionCommandV4]
        | type[SettlementDateCorrectionCommandV5]
        | type[SettlementCancellationCommandV6]
        | type[AdvanceCommandV1]
        | type[AdvanceCommandV2]
        | type[SettlementCommandV1]
        | type[SettlementCommandV2]
        | type[SettlementCommandV3],
    ] = {
        "createFinanceAdvanceCorrection": AdvanceCorrectionCommandV1
        if version == "1"
        else AdvanceAttributionCorrectionCommandV2
        if version == "2"
        else AdvanceDateCorrectionCommandV3
        if version == "3"
        else AdvanceCancellationCommandV4,
        "createFinanceSettlementCorrection": SettlementCorrectionCommandV1
        if version == "1"
        else SettlementCorrectionCommandV2
        if version == "2"
        else SettlementAttributionCorrectionCommandV3
        if version == "3"
        else SettlementAccountCorrectionCommandV4
        if version == "4"
        else SettlementDateCorrectionCommandV5
        if version == "5"
        else SettlementCancellationCommandV6,
        "createFinanceLedger": LedgerCommandV1,
        "createFinanceAccount": AccountCommandV1,
        "createFinanceCategory": CategoryCommandV1,
        "createBalanceAdjustment": AdjustmentCommandV1,
        "createFinanceAdvance": AdvanceCommandV1 if version == "1" else AdvanceCommandV2,
        "createFinanceSettlement": SettlementCommandV1
        if version == "1"
        else SettlementCommandV2
        if version == "2"
        else SettlementCommandV3,
    }
    return (
        CreditReturnCommandV8.model_validate(attempted_body)
        if operation == "createFinanceSettlement" and version == "8"
        else CreditApplicationCommandV7.model_validate(attempted_body)
        if operation == "createFinanceSettlement" and version == "7"
        else CombinedSettlementCommandV6.model_validate(attempted_body)
        if operation == "createFinanceSettlement" and version == "6"
        else ForgivenessCommandV5.model_validate(attempted_body)
        if operation == "createFinanceSettlement" and version == "5"
        else TypeAdapter(SettlementCommandV4).validate_python(attempted_body)
        if operation == "createFinanceSettlement" and version == "4"
        else TypeAdapter(TransactionCommandV1).validate_python(attempted_body)
        if operation == "createFinanceTransaction"
        else parsers[operation].model_validate(attempted_body)
    )


async def _invalid_command_problem(
    session: AsyncSession,
    *,
    owner_id: UUID,
    key: UUID,
    version: str,
    operation: CreateOperation,
    target_ledger_id: UUID | None,
    attempted_body: object,
    row: FinanceSubmission | None,
    exc: ValidationError,
) -> SubmissionValidationProblem:
    # A known binding blocks Q29, even for an invalid different attempt.
    if row is not None:
        raise submission_problem(
            409,
            "finance_submission_content_conflict",
            "Submission is bound to a different command.",
        ) from None
    problem_data: dict[str, object] = {
        "type": "about:blank",
        "title": "Unprocessable Entity",
        "status": 422,
        "code": "validation_error",
        "detail": "The request did not satisfy the API contract.",
        "errors": [
            {**error, "loc": ["body", *error["loc"]]}
            for error in exc.errors(include_context=False, include_url=False)
        ],
    }
    if not isinstance(attempted_body, dict):
        # No exact parsed-object correlation: ordinary unresolved validation.
        raise submission_problem(
            422, "validation_error", "The request must be a JSON object."
        ) from None
    await _lock_submission_key(session, owner_id, key)
    await _authorize_target(session, owner_id, target_ledger_id)
    row = await _binding(session, owner_id, key)
    if row is not None:
        await _authorize_binding(session, row)
        _compare(row, version)
        raise submission_problem(
            409,
            "finance_submission_content_conflict",
            "Submission is bound to a different command.",
        ) from None
    proof_models: dict[
        CreateOperation,
        (
            type[LedgerCommandValidationRejection]
            | type[AccountCommandValidationRejection]
            | type[CategoryCommandValidationRejection]
            | type[TransactionCommandValidationRejection]
            | type[AdjustmentCommandValidationRejection]
            | type[AdvanceCorrectionCommandValidationRejection]
            | type[SettlementCorrectionCommandValidationRejection]
            | type[AdvanceCommandValidationRejection]
            | type[SettlementCommandValidationRejection]
        ),
    ] = {
        "createFinanceLedger": LedgerCommandValidationRejection,
        "createFinanceAccount": AccountCommandValidationRejection,
        "createFinanceCategory": CategoryCommandValidationRejection,
        "createFinanceTransaction": TransactionCommandValidationRejection,
        "createBalanceAdjustment": AdjustmentCommandValidationRejection,
        "createFinanceAdvanceCorrection": AdvanceCorrectionCommandValidationRejection,
        "createFinanceSettlementCorrection": SettlementCorrectionCommandValidationRejection,
        "createFinanceAdvance": AdvanceCommandValidationRejection,
        "createFinanceSettlement": SettlementCommandValidationRejection,
    }
    proof_model = proof_models[operation]
    problem_data["commandValidationRejection"] = proof_model.model_validate(
        {
            "kind": "definitivelyNotAdmitted",
            "submissionId": key,
            "commandVersion": version,
            "ownerId": owner_id,
            "operation": operation,
            "targetLedgerId": target_ledger_id,
            "attemptedBody": cast(dict[str, JsonValue], attempted_body),
        }
    )
    await session.rollback()
    problem_models: dict[
        CreateOperation,
        (
            type[LedgerValidationProblem]
            | type[AccountValidationProblem]
            | type[CategoryValidationProblem]
            | type[TransactionValidationProblem]
            | type[AdjustmentValidationProblem]
            | type[AdvanceCorrectionValidationProblem]
            | type[SettlementCorrectionValidationProblem]
            | type[AdvanceValidationProblem]
            | type[SettlementValidationProblem]
        ),
    ] = {
        "createFinanceLedger": LedgerValidationProblem,
        "createFinanceAccount": AccountValidationProblem,
        "createFinanceCategory": CategoryValidationProblem,
        "createFinanceTransaction": TransactionValidationProblem,
        "createBalanceAdjustment": AdjustmentValidationProblem,
        "createFinanceAdvanceCorrection": AdvanceCorrectionValidationProblem,
        "createFinanceSettlementCorrection": SettlementCorrectionValidationProblem,
        "createFinanceAdvance": AdvanceValidationProblem,
        "createFinanceSettlement": SettlementValidationProblem,
    }
    problem_model = problem_models[operation]
    return problem_model.model_validate(problem_data)


def _canonical_command(
    *,
    version: str,
    operation: CreateOperation,
    target_ledger_id: UUID | None,
    body: _ParsedCommandBody,
) -> dict[str, object]:
    return {
        "commandVersion": version,
        "operation": operation,
        "targetLedgerId": str(target_ledger_id) if target_ledger_id is not None else None,
        "body": body.canonical()
        if isinstance(
            body,
            (
                AccountCommandV1,
                OrdinaryTransactionCommandV1,
                TransferCommandV1,
                AdjustmentCommandV1,
                AdvanceCorrectionCommandV1,
                AdvanceDateCorrectionCommandV3,
                AdvanceCancellationCommandV4,
                SettlementCorrectionCommandV1,
                SettlementAccountCorrectionCommandV4,
                SettlementDateCorrectionCommandV5,
                SettlementCancellationCommandV6,
                AdvanceCommandV1,
                AdvanceCommandV2,
                SettlementCommandV1,
                SettlementCommandV2,
                SettlementCommandV3,
                SelectedSettlementCommandV4,
                SelectedCreditSettlementCommandV4,
                SelectedIncomeSettlementCommandV4,
                ForgivenessCommandV5,
                CombinedSettlementCommandV6,
                CreditApplicationCommandV7,
                CreditReturnCommandV8,
            ),
        )
        else {"name": body.name},
    }


async def _admit_submission(
    session: AsyncSession,
    *,
    owner_id: UUID,
    key: UUID,
    version: str,
    command: dict[str, object],
    target_ledger_id: UUID | None,
) -> FinanceSubmission:
    await _lock_submission_key(session, owner_id, key)
    await _authorize_target(session, owner_id, target_ledger_id)
    row = await _binding(session, owner_id, key)
    if row is None:
        await session.execute(
            insert(FinanceSubmission)
            .values(
                local_user_id=owner_id,
                submission_id=key,
                command_version=version,
                canonical_command=command,
                retention_ledger_id=target_ledger_id,
            )
            .on_conflict_do_nothing(index_elements=["local_user_id", "submission_id"])
        )
        row = await _binding(session, owner_id, key)
    assert row is not None
    await _authorize_binding(session, row)
    _compare(row, version, command)
    return row


async def _lock_submission_for_execution(
    session: AsyncSession,
    *,
    owner_id: UUID,
    key: UUID,
    version: str,
    command: dict[str, object],
) -> FinanceSubmission:
    await _lock_budget(session, EXECUTION_LOCK_TIMEOUT_MS)
    row = await _binding(session, owner_id, key, lock=True)
    assert row is not None
    await _authorize_binding(session, row)
    _compare(row, version, command)
    return row


async def _require_active_owner(session: AsyncSession, owner_id: UUID) -> None:
    active = await session.scalar(select(User.status).where(User.id == owner_id))
    if active != "active":
        raise submission_problem(403, "access_denied", "Access is denied.")


def _is_terminal_business_problem(operation: CreateOperation, code: str) -> bool:
    # Only the bounded Advance business failures and the new manual-path
    # protection are terminal. Access/infrastructure errors remain unresolved.
    return (
        (operation == "createFinanceAdvance" and code in _ADVANCE_REJECTION_CODES)
        or (
            operation == "createFinanceAdvanceCorrection"
            and code in _ADVANCE_CORRECTION_REJECTION_CODES
        )
        or (
            operation == "createFinanceSettlementCorrection"
            and code in _SETTLEMENT_CORRECTION_REJECTION_CODES
        )
        or (operation == "createFinanceSettlement" and code in _SETTLEMENT_REJECTION_CODES)
        or (
            operation in ("createFinanceTransaction", "createBalanceAdjustment")
            and code == "finance_linked_record_protected"
        )
    )


def _rejected_terminal(title: str, status: int, code: str, detail: str) -> dict[str, object]:
    return {
        "kind": "rejected",
        "problem": {
            "type": "about:blank",
            "title": title,
            "status": status,
            "code": code,
            "detail": detail,
        },
    }


async def _execute_adjustment_create(
    session: AsyncSession,
    *,
    owner_id: UUID,
    target_ledger_id: UUID | None,
    body: AdjustmentCommandV1,
) -> _CommandResult:
    from core_console.modules.finance.api import _to_balance_adjustment_result_response

    assert target_ledger_id is not None
    adjustment = await execute_create_balance_adjustment(
        session,
        owner_id=owner_id,
        ledger_id=target_ledger_id,
        account_id=body.account_id,
        transaction_date=body.transaction_date,
        expected_derived_balance=body.expected_derived_balance.to_money(),
        expected_account_nature=body.expected_account_nature,
        target_balance=body.target_balance.to_money(),
        note=body.note,
        project=_to_balance_adjustment_result_response,
    )
    no_change = adjustment.root.outcome == "noChange"
    resource_id = (
        adjustment.root.transaction.id if adjustment.root.transaction is not None else None
    )
    return _CommandResult(
        resource_id=resource_id,
        resource_type="transaction",
        no_change=no_change,
    )


async def _execute_transaction_create(
    session: AsyncSession,
    *,
    owner_id: UUID,
    target_ledger_id: UUID | None,
    body: OrdinaryTransactionCommandV1 | TransferCommandV1,
) -> _CommandResult:
    # Project the existing public Transaction inside the savepoint.
    # Projection failures must roll back all Finance work, never terminalize.
    from core_console.modules.finance.api import _to_transaction_response

    assert target_ledger_id is not None
    if isinstance(body, TransferCommandV1):
        transaction = await execute_create_internal_transfer_transaction(
            session,
            owner_id=owner_id,
            ledger_id=target_ledger_id,
            source_account_id=body.source_account_id,
            destination_account_id=body.destination_account_id,
            transaction_date=body.transaction_date,
            amount=body.amount.to_money(),
            note=body.note,
            project=_to_transaction_response,
        )
    else:
        allocation = body.category_allocations[0]
        transaction = await execute_create_finance_transaction(
            session,
            owner_id=owner_id,
            ledger_id=target_ledger_id,
            kind=body.kind,
            account_id=body.account_id,
            transaction_date=body.transaction_date,
            economic_amount=body.economic_amount.to_money(),
            allocation_amount=allocation.amount.to_money(),
            category_id=allocation.category_id,
            note=body.note,
            project=_to_transaction_response,
        )
    return _CommandResult(resource_id=transaction.id, resource_type="transaction")


async def _execute_create_command(
    session: AsyncSession,
    *,
    owner_id: UUID,
    operation: CreateOperation,
    target_ledger_id: UUID | None,
    body: _ParsedCommandBody,
) -> _CommandResult:
    if isinstance(
        body,
        (
            SettlementCommandV1,
            SettlementCommandV2,
            SettlementCommandV3,
            SelectedSettlementCommandV4,
            SelectedCreditSettlementCommandV4,
            SelectedIncomeSettlementCommandV4,
            ForgivenessCommandV5,
            CombinedSettlementCommandV6,
            CreditApplicationCommandV7,
            CreditReturnCommandV8,
        ),
    ):
        assert target_ledger_id is not None
        return _CommandResult(
            resource_id=await execute_create_settlement(
                session, owner_id=owner_id, ledger_id=target_ledger_id, command=body
            ),
            resource_type="settlement",
        )
    if isinstance(body, SettlementCancellationCommandV6):
        assert target_ledger_id is not None
        return _CommandResult(
            resource_id=await execute_settlement_cancellation(
                session, owner_id=owner_id, ledger_id=target_ledger_id, command=body
            ),
            resource_type="settlementCorrection",
        )
    if isinstance(
        body,
        (
            SettlementCorrectionCommandV1,
            SettlementAccountCorrectionCommandV4,
            SettlementDateCorrectionCommandV5,
        ),
    ):
        assert target_ledger_id is not None
        return _CommandResult(
            resource_id=await execute_create_settlement_correction(
                session, owner_id=owner_id, ledger_id=target_ledger_id, command=body
            ),
            resource_type="settlementCorrection",
        )
    if isinstance(
        body,
        (
            AdvanceCorrectionCommandV1,
            AdvanceDateCorrectionCommandV3,
            AdvanceCancellationCommandV4,
        ),
    ):
        assert target_ledger_id is not None
        return _CommandResult(
            resource_id=await execute_create_advance_correction(
                session, owner_id=owner_id, ledger_id=target_ledger_id, command=body
            ),
            resource_type="advanceCorrection",
        )
    if isinstance(body, (AdvanceCommandV1, AdvanceCommandV2)):
        assert target_ledger_id is not None
        return _CommandResult(
            resource_id=await execute_create_advance(
                session, owner_id=owner_id, ledger_id=target_ledger_id, command=body
            ),
            resource_type="advance",
        )
    if isinstance(body, AdjustmentCommandV1):
        return await _execute_adjustment_create(
            session, owner_id=owner_id, target_ledger_id=target_ledger_id, body=body
        )
    if isinstance(body, (OrdinaryTransactionCommandV1, TransferCommandV1)):
        return await _execute_transaction_create(
            session, owner_id=owner_id, target_ledger_id=target_ledger_id, body=body
        )
    if isinstance(body, AccountCommandV1):
        assert target_ledger_id is not None
        balance = await execute_create_finance_account(
            session,
            owner_id=owner_id,
            ledger_id=target_ledger_id,
            name=body.name,
            nature=body.nature,
            currency=body.currency,
            opening_balance=body.opening_balance.to_money(),
            tracking_start_date=body.tracking_start_date,
        )
        return _CommandResult(resource_id=balance.account.id, resource_type="account")
    if operation == "createFinanceCategory":
        assert target_ledger_id is not None
        category = await execute_create_finance_category(
            session, owner_id=owner_id, ledger_id=target_ledger_id, name=body.name
        )
        return _CommandResult(resource_id=category.id, resource_type="category")
    ledger = await execute_create_finance_ledger(session, owner_id=owner_id, name=body.name)
    return _CommandResult(resource_id=ledger.id, resource_type="ledger")


async def _execute_submission(
    session: AsyncSession,
    *,
    owner_id: UUID,
    operation: CreateOperation,
    target_ledger_id: UUID | None,
    body: _ParsedCommandBody,
    row: FinanceSubmission,
) -> None:
    try:
        async with session.begin_nested():
            result = await _execute_create_command(
                session,
                owner_id=owner_id,
                operation=operation,
                target_ledger_id=target_ledger_id,
                body=body,
            )
    except ApplicationProblem as business_problem:
        if not _is_terminal_business_problem(operation, business_problem.code):
            raise
        row.terminal_outcome = _rejected_terminal(
            business_problem.title,
            business_problem.status,
            business_problem.code,
            business_problem.detail,
        )
    except (FinanceLedgerNameConflictError, FinanceCategoryNameConflictError) as exc:
        # Only recognized business failures become terminal, after savepoint rollback.
        resource_type = "ledger" if isinstance(exc, FinanceLedgerNameConflictError) else "category"
        row.terminal_outcome = _rejected_terminal(
            "Conflict",
            409,
            f"finance_{resource_type}_name_conflict",
            f"A Finance {resource_type.title()} with this name already exists.",
        )
    except (
        InvalidFinanceAccountMoneyError,
        InvalidFinanceAccountNameError,
        InvalidFinanceAccountTrackingStartDateError,
    ) as exc:
        # Access and unknown failures remain unfinished. These recognized
        # Account business failures keep their existing stable 422 semantics.
        if operation != "createFinanceAccount":
            raise
        row.terminal_outcome = _rejected_terminal(
            "Unprocessable Entity", 422, "validation_error", str(exc)
        )
    except (
        InvalidFinanceTransactionError,
        FinanceAccountArchivedError,
        FinanceCategoryArchivedError,
        FinanceAccountNotFoundError,
        FinanceCategoryNotFoundError,
        FinanceAccountBalanceChangedError,
        FinanceAccountSemanticsChangedError,
    ) as exc:
        if operation not in ("createFinanceTransaction", "createBalanceAdjustment"):
            raise
        problem = finance_problem_for(exc)
        # begin_nested has rolled back tentative movements/allocations first.
        row.terminal_outcome = _rejected_terminal(
            problem.title, problem.status, problem.code, problem.detail
        )
    else:
        row.retention_ledger_id = target_ledger_id or result.resource_id
        if result.no_change:
            row.terminal_outcome = {"kind": "noChange"}
        else:
            assert result.resource_id is not None
            row.terminal_outcome = {
                "kind": "created",
                "resource": {"type": result.resource_type, "id": str(result.resource_id)},
            }


async def _submit_create(
    session: AsyncSession,
    *,
    owner_id: UUID,
    key: UUID,
    version: str,
    operation: CreateOperation,
    target_ledger_id: UUID | None,
    read_body: Callable[[], Awaitable[object]],
) -> SubmissionReceipt | SubmissionValidationProblem:
    await _authorize_target(session, owner_id, target_ledger_id)
    row = await _binding(session, owner_id, key)
    if row is not None:
        await _authorize_binding(session, row)
        _compare(row, version)
    _assert_supported_version(version, operation)
    _assert_admission_open(row, version)
    attempted_body = await read_body()
    try:
        body = _parse_command_body(attempted_body, version=version, operation=operation)
    except ValidationError as exc:
        return await _invalid_command_problem(
            session,
            owner_id=owner_id,
            key=key,
            version=version,
            operation=operation,
            target_ledger_id=target_ledger_id,
            attempted_body=attempted_body,
            row=row,
            exc=exc,
        )
    command = _canonical_command(
        version=version,
        operation=operation,
        target_ledger_id=target_ledger_id,
        body=body,
    )
    if row is not None:
        _compare(row, version, command)
        if row.terminal_outcome is not None:
            return _receipt(row)
    else:
        row = await _admit_submission(
            session,
            owner_id=owner_id,
            key=key,
            version=version,
            command=command,
            target_ledger_id=target_ledger_id,
        )
    # Also closes the Current User resolution transaction before execution.
    await session.commit()
    row = await _lock_submission_for_execution(
        session,
        owner_id=owner_id,
        key=key,
        version=version,
        command=command,
    )
    if row.terminal_outcome is not None:
        receipt = _receipt(row)
        await session.rollback()
        return receipt
    await _authorize_target(session, owner_id, target_ledger_id)
    await _require_active_owner(session, owner_id)
    await _execute_submission(
        session,
        owner_id=owner_id,
        operation=operation,
        target_ledger_id=target_ledger_id,
        body=body,
        row=row,
    )
    with session.no_autoflush:
        row.resolved_at = await session.scalar(select(func.clock_timestamp()))
    await session.flush()
    receipt = _receipt(row)  # Projection errors precede commit and remain nonterminal.
    await session.commit()
    return receipt


async def lookup_submission(
    session: AsyncSession, *, owner_id: UUID, key: UUID
) -> FinanceSubmissionResponse:
    """Read evidence only, with the same safe result for absent/inaccessible IDs."""
    row = await _binding(session, owner_id, key)
    if row is None:
        raise submission_problem(404, "finance_submission_not_found", "Submission is unavailable.")
    await _authorize_binding(session, row)
    if row.terminal_outcome is not None:
        return FinanceSubmissionResponse(
            FinanceSubmissionTerminal(state="terminal", receipt=_receipt(row))
        )
    return FinanceSubmissionResponse(
        TypeAdapter(SubmissionUnfinished).validate_python(
            {
                "state": "unfinished",
                "submissionId": row.submission_id,
                "commandVersion": row.command_version,
                "operation": row.canonical_command["operation"],
                "targetLedgerId": row.canonical_command["targetLedgerId"],
                "admittedAt": row.admitted_at.astimezone(UTC),
            }
        )
    )
