"""Keep ordinary Finance mutations outside the managed receivable boundary."""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core_console.modules.finance.advance_correction_models import (
    FinanceAdvanceCorrectionTransaction,
)
from core_console.modules.finance.advance_models import (
    FinanceAdvance,
    FinanceAdvanceTransaction,
    FinanceObligation,
)
from core_console.modules.finance.credit_application_models import (
    FinanceCreditApplicationAllocation,
)
from core_console.modules.finance.credit_return_models import FinanceCreditReturnFragment
from core_console.modules.finance.models import FinanceTransaction
from core_console.modules.finance.settlement_correction_models import (
    FinanceSettlementCorrectionTransaction,
)
from core_console.modules.finance.settlement_models import (
    FinanceCreditOrigin,
    FinanceSettlementAllocation,
    FinanceSettlementIncome,
)
from core_console.problems import ApplicationProblem


def linked_record_problem() -> ApplicationProblem:
    return ApplicationProblem(
        status=409,
        title="Conflict",
        code="finance_linked_record_protected",
        detail=(
            "This record belongs to a confirmed Advance or Settlement "
            "and requires a coordinated Correction."
        ),
    )


async def require_unmanaged_accounts(session: AsyncSession, account_ids: Collection[UUID]) -> None:
    if (
        await session.scalar(
            select(FinanceCreditOrigin.settlement_id)
            .where(FinanceCreditOrigin.liability_account_id.in_(account_ids))
            .limit(1)
        )
        is not None
    ):
        raise linked_record_problem()
    if (
        await session.scalar(
            select(FinanceObligation.id)
            .where(FinanceObligation.receivable_account_id.in_(account_ids))
            .limit(1)
        )
        is not None
    ):
        raise linked_record_problem()


async def require_unlinked_transaction(session: AsyncSession, transaction_id: UUID) -> None:
    if await session.scalar(
        select(FinanceTransaction.id).where(
            FinanceTransaction.id == transaction_id,
            FinanceTransaction.cancelled_by_settlement_correction_id.is_not(None),
        )
    ):
        raise linked_record_problem()
    if await session.get(FinanceAdvanceCorrectionTransaction, transaction_id) is not None:
        raise linked_record_problem()
    if await session.get(FinanceSettlementCorrectionTransaction, transaction_id) is not None:
        raise linked_record_problem()
    if (
        await session.scalar(
            select(FinanceCreditReturnFragment.settlement_id).where(
                FinanceCreditReturnFragment.transaction_id == transaction_id
            )
        )
        is not None
    ):
        raise linked_record_problem()
    if (
        await session.scalar(
            select(FinanceCreditApplicationAllocation.settlement_id).where(
                FinanceCreditApplicationAllocation.transaction_id == transaction_id
            )
        )
        is not None
    ):
        raise linked_record_problem()
    if (
        await session.scalar(
            select(FinanceSettlementIncome.settlement_id).where(
                FinanceSettlementIncome.transaction_id == transaction_id
            )
        )
    ) is not None:
        raise linked_record_problem()
    if (
        await session.scalar(
            select(FinanceCreditOrigin.settlement_id).where(
                FinanceCreditOrigin.transaction_id == transaction_id
            )
        )
        is not None
    ):
        raise linked_record_problem()
    if (
        await session.scalar(
            select(FinanceSettlementAllocation.settlement_id).where(
                FinanceSettlementAllocation.transaction_id == transaction_id
            )
        )
        is not None
    ):
        raise linked_record_problem()
    if (
        await session.scalar(
            select(FinanceAdvance.id).where(FinanceAdvance.transaction_id == transaction_id)
        )
        is not None
    ):
        raise linked_record_problem()
    if await session.get(FinanceAdvanceTransaction, transaction_id) is not None:
        raise linked_record_problem()
