"""Translate recognized Finance workflow failures at the HTTP boundary."""

from collections.abc import Awaitable
from http import HTTPStatus

from sqlalchemy.exc import InterfaceError, OperationalError

from core_console.modules.finance.service import (
    FinanceAccountArchivedError,
    FinanceAccountBalanceChangedError,
    FinanceAccountNotFoundError,
    FinanceAccountSemanticsChangedError,
    FinanceAccountSemanticsLockedError,
    FinanceCategoryArchivedError,
    FinanceCategoryNameConflictError,
    FinanceCategoryNotFoundError,
    FinanceLedgerNameConflictError,
    FinanceLedgerNotFoundError,
    FinanceParticipantNotFoundError,
    FinanceTransactionKindImmutableError,
    FinanceTransactionNotFoundError,
    InvalidFinanceAccountMoneyError,
    InvalidFinanceAccountNameError,
    InvalidFinanceAccountTrackingStartDateError,
    InvalidFinanceCategoryNameError,
    InvalidFinanceLedgerNameError,
    InvalidFinanceParticipantNameError,
    InvalidFinanceTransactionError,
)
from core_console.modules.users.dependencies import is_database_unavailable
from core_console.problems import ApplicationProblem

type FinanceApplicationError = (
    FinanceAccountArchivedError
    | FinanceAccountBalanceChangedError
    | FinanceAccountNotFoundError
    | FinanceAccountSemanticsLockedError
    | FinanceAccountSemanticsChangedError
    | FinanceCategoryArchivedError
    | FinanceCategoryNameConflictError
    | FinanceCategoryNotFoundError
    | FinanceLedgerNameConflictError
    | FinanceLedgerNotFoundError
    | FinanceParticipantNotFoundError
    | FinanceTransactionNotFoundError
    | FinanceTransactionKindImmutableError
    | InvalidFinanceAccountMoneyError
    | InvalidFinanceAccountNameError
    | InvalidFinanceAccountTrackingStartDateError
    | InvalidFinanceCategoryNameError
    | InvalidFinanceLedgerNameError
    | InvalidFinanceParticipantNameError
    | InvalidFinanceTransactionError
)


async def run_finance_workflow[Result](workflow: Awaitable[Result]) -> Result:
    """Translate known Finance failures at the HTTP boundary."""
    try:
        return await workflow
    except (InterfaceError, OperationalError) as exc:
        if not is_database_unavailable(exc):
            raise
        raise ApplicationProblem(
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            title="Service Unavailable",
            detail="PostgreSQL is not available.",
            code="database_unavailable",
        ) from None
    except (
        FinanceAccountArchivedError,
        FinanceAccountBalanceChangedError,
        FinanceAccountNotFoundError,
        FinanceAccountSemanticsLockedError,
        FinanceAccountSemanticsChangedError,
        FinanceCategoryArchivedError,
        FinanceCategoryNameConflictError,
        FinanceCategoryNotFoundError,
        FinanceLedgerNameConflictError,
        FinanceLedgerNotFoundError,
        FinanceParticipantNotFoundError,
        FinanceTransactionNotFoundError,
        FinanceTransactionKindImmutableError,
        InvalidFinanceAccountMoneyError,
        InvalidFinanceAccountNameError,
        InvalidFinanceAccountTrackingStartDateError,
        InvalidFinanceCategoryNameError,
        InvalidFinanceLedgerNameError,
        InvalidFinanceParticipantNameError,
        InvalidFinanceTransactionError,
    ) as exc:
        raise finance_problem_for(exc) from None


def finance_problem_for(error: FinanceApplicationError) -> ApplicationProblem:
    """Build the stable Problem Details result for one known Finance failure."""
    if isinstance(
        error,
        (
            InvalidFinanceAccountMoneyError,
            InvalidFinanceAccountNameError,
            InvalidFinanceAccountTrackingStartDateError,
            InvalidFinanceCategoryNameError,
            InvalidFinanceLedgerNameError,
            InvalidFinanceParticipantNameError,
            InvalidFinanceTransactionError,
        ),
    ):
        return ApplicationProblem(
            status=HTTPStatus.UNPROCESSABLE_ENTITY,
            title="Unprocessable Entity",
            detail=str(error),
            code="validation_error",
        )
    if isinstance(error, FinanceLedgerNotFoundError):
        return ApplicationProblem(
            status=HTTPStatus.NOT_FOUND,
            title="Not Found",
            detail="The requested Finance Ledger does not exist.",
            code="finance_ledger_not_found",
        )
    if isinstance(error, FinanceAccountNotFoundError):
        return ApplicationProblem(
            status=HTTPStatus.NOT_FOUND,
            title="Not Found",
            detail="The requested Finance Account does not exist.",
            code="finance_account_not_found",
        )
    if isinstance(error, FinanceAccountSemanticsLockedError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail=(
                "Account Nature or Currency cannot change because Opening Balance is "
                "non-zero or Transaction history exists."
            ),
            code="finance_account_semantics_locked",
        )
    if isinstance(error, FinanceAccountBalanceChangedError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail="The Finance Account balance changed; refresh the adjustment context.",
            code="account_balance_changed",
        )
    if isinstance(error, FinanceAccountSemanticsChangedError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail="The Finance Account Nature changed; refresh the adjustment context.",
            code="finance_account_semantics_changed",
        )
    if isinstance(error, FinanceParticipantNotFoundError):
        return ApplicationProblem(
            status=HTTPStatus.NOT_FOUND,
            title="Not Found",
            detail="The requested Finance Participant does not exist.",
            code="finance_participant_not_found",
        )
    if isinstance(error, FinanceCategoryNotFoundError):
        return ApplicationProblem(
            status=HTTPStatus.NOT_FOUND,
            title="Not Found",
            detail="The requested Finance Category does not exist.",
            code="finance_category_not_found",
        )
    if isinstance(error, FinanceTransactionNotFoundError):
        return ApplicationProblem(
            status=HTTPStatus.NOT_FOUND,
            title="Not Found",
            detail="The requested Finance Transaction does not exist.",
            code="finance_transaction_not_found",
        )
    if isinstance(error, FinanceTransactionKindImmutableError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail="The Finance Transaction kind cannot be changed by this operation.",
            code="finance_transaction_kind_immutable",
        )
    if isinstance(error, FinanceLedgerNameConflictError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail="A Finance Ledger with this name already exists.",
            code="finance_ledger_name_conflict",
        )
    if isinstance(error, FinanceCategoryNameConflictError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail="A Finance Category with this name already exists.",
            code="finance_category_name_conflict",
        )
    if isinstance(error, FinanceAccountArchivedError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail="An archived Finance Account cannot receive a new Transaction.",
            code="finance_account_archived",
        )
    if isinstance(error, FinanceCategoryArchivedError):
        return ApplicationProblem(
            status=HTTPStatus.CONFLICT,
            title="Conflict",
            detail="An archived Finance Category cannot classify a new Transaction.",
            code="finance_category_archived",
        )
    raise AssertionError(f"Unhandled Finance application error: {type(error).__name__}")
