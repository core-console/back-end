"""Dedicated queries for persisted Finance Ledgers."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from core_console.modules.finance.errors import problem
from core_console.modules.finance.models import (
    FinanceAccount,
    FinanceAccountMovement,
    FinanceCategory,
    FinanceCategoryAllocation,
    FinanceLedger,
    FinanceParticipant,
    FinanceTransaction,
)


@dataclass(frozen=True, slots=True)
class FinanceAccountBalance:
    """One Account plus its derived Current Balance read projection."""

    account: FinanceAccount
    current_balance: Decimal


@dataclass(frozen=True, slots=True)
class FinanceMovementDetail:
    """One durable Movement paired with its current Account reference."""

    movement: FinanceAccountMovement
    account: FinanceAccount


@dataclass(frozen=True, slots=True)
class FinanceTransactionDetail:
    """Complete Transaction aggregate with current embedded references."""

    transaction: FinanceTransaction
    movement_details: tuple[FinanceMovementDetail, ...]
    allocations: tuple[FinanceCategoryAllocation, ...]
    categories: tuple[FinanceCategory | None, ...]

    @property
    def movement(self) -> FinanceAccountMovement:
        """Return the single ordinary-Transaction Movement."""

        return self.movement_details[0].movement

    @property
    def account(self) -> FinanceAccount:
        """Return the single ordinary-Transaction Account."""

        return self.movement_details[0].account

    @property
    def allocation(self) -> FinanceCategoryAllocation:
        """Return the single ordinary-Transaction Allocation."""

        return self.allocations[0]

    @property
    def category(self) -> FinanceCategory | None:
        """Return the single ordinary-Transaction Category reference."""

        return self.categories[0]


def current_finance_account_balance_expression() -> ColumnElement[Decimal]:
    """Return the correlated durable Account balance expression."""

    movement_total = (
        select(func.coalesce(func.sum(FinanceAccountMovement.amount), Decimal(0)))
        .join(
            FinanceTransaction,
            FinanceTransaction.id == FinanceAccountMovement.transaction_id,
        )
        .where(
            FinanceAccountMovement.account_id == FinanceAccount.id,
            FinanceTransaction.is_effective(),
        )
        .correlate(FinanceAccount)
        .scalar_subquery()
    )
    return FinanceAccount.opening_balance + movement_total


def _dated_balance_expression(
    *,
    transaction_date: date,
    excluded_transaction_id: UUID | None,
) -> ColumnElement[Decimal]:
    """Return an Account-correlated end-of-day balance expression."""

    movement_total = (
        select(func.coalesce(func.sum(FinanceAccountMovement.amount), Decimal(0)))
        .join(
            FinanceTransaction,
            FinanceTransaction.id == FinanceAccountMovement.transaction_id,
        )
        .where(
            FinanceAccountMovement.account_id == FinanceAccount.id,
            FinanceTransaction.transaction_date <= transaction_date,
            FinanceTransaction.is_effective(),
        )
        .correlate(FinanceAccount)
    )
    if excluded_transaction_id is not None:
        movement_total = movement_total.where(
            FinanceAccountMovement.transaction_id != excluded_transaction_id
        )
    return FinanceAccount.opening_balance + movement_total.scalar_subquery()


async def list_finance_ledgers(
    session: AsyncSession,
    *,
    owner_id: UUID,
) -> Sequence[FinanceLedger]:
    """Return one Local User's Ledgers in deterministic name order."""

    statement = (
        select(FinanceLedger)
        .where(FinanceLedger.owner_id == owner_id)
        .order_by(FinanceLedger.name_key, FinanceLedger.id)
    )
    result = await session.scalars(statement)
    return result.all()


async def get_finance_ledger(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
) -> FinanceLedger | None:
    """Find one Ledger only when it belongs to the addressed Local User."""

    statement = select(FinanceLedger).where(
        FinanceLedger.id == ledger_id,
        FinanceLedger.owner_id == owner_id,
    )
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def list_finance_participants(
    session: AsyncSession,
    *,
    ledger_id: UUID,
) -> Sequence[FinanceParticipant]:
    """List active then archived identities, with stable name/UUID ordering."""

    result = await session.scalars(
        select(FinanceParticipant)
        .where(FinanceParticipant.ledger_id == ledger_id)
        .order_by(
            case((FinanceParticipant.status == "active", 0), else_=1),
            FinanceParticipant.name_key,
            FinanceParticipant.id,
        )
    )
    return result.all()


async def get_finance_participant(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    participant_id: UUID,
    for_update: bool = False,
) -> FinanceParticipant | None:
    """Resolve only within the addressed Ledger, including archived identities."""

    statement = select(FinanceParticipant).where(
        FinanceParticipant.ledger_id == ledger_id,
        FinanceParticipant.id == participant_id,
    )
    if for_update:
        statement = statement.execution_options(populate_existing=True).with_for_update()
    return (await session.execute(statement)).scalar_one_or_none()


async def list_finance_account_balances(
    session: AsyncSession,
    *,
    ledger_id: UUID,
) -> Sequence[FinanceAccountBalance]:
    """Return Account balance projections in deterministic lifecycle/name order."""

    statement = (
        select(
            FinanceAccount,
            current_finance_account_balance_expression().label("current_balance"),
        )
        .where(FinanceAccount.ledger_id == ledger_id)
        .order_by(
            case((FinanceAccount.status == "active", 0), else_=1),
            FinanceAccount.name_key,
            FinanceAccount.id,
        )
    )
    result = await session.execute(statement)
    return [
        FinanceAccountBalance(account=account, current_balance=current_balance)
        for account, current_balance in result.all()
    ]


async def get_finance_account_balance(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    account_id: UUID,
    for_update: bool = False,
) -> FinanceAccountBalance | None:
    """Return one Account balance only within its addressed Ledger."""

    statement = select(
        FinanceAccount,
        current_finance_account_balance_expression().label("current_balance"),
    ).where(
        FinanceAccount.id == account_id,
        FinanceAccount.ledger_id == ledger_id,
    )
    if for_update:
        statement = statement.with_for_update(of=FinanceAccount)
    result = await session.execute(statement)
    row = result.one_or_none()
    if row is None:
        return None
    account, current_balance = row
    return FinanceAccountBalance(account=account, current_balance=current_balance)


async def get_finance_account_for_update(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    account_id: UUID,
) -> FinanceAccount | None:
    """Lock one Account inside its addressed Ledger without a stale balance snapshot."""

    statement = (
        select(FinanceAccount)
        .where(
            FinanceAccount.id == account_id,
            FinanceAccount.ledger_id == ledger_id,
        )
        .with_for_update(of=FinanceAccount)
    )
    return (await session.execute(statement)).scalar_one_or_none()


async def get_finance_account_balance_at_date(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    account_id: UUID,
    transaction_date: date,
    excluded_transaction_id: UUID | None = None,
) -> FinanceAccountBalance | None:
    """Return one Account's durable end-of-day balance through the requested date."""

    statement = select(
        FinanceAccount,
        _dated_balance_expression(
            transaction_date=transaction_date,
            excluded_transaction_id=excluded_transaction_id,
        ).label("current_balance"),
    ).where(
        FinanceAccount.id == account_id,
        FinanceAccount.ledger_id == ledger_id,
    )
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        return None
    account, current_balance = row
    return FinanceAccountBalance(account=account, current_balance=current_balance)


async def get_finance_account_balances_for_update(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    account_ids: frozenset[UUID],
) -> Sequence[FinanceAccountBalance]:
    """Lock and return participating Accounts in deterministic UUID order."""

    statement = (
        select(
            FinanceAccount,
            current_finance_account_balance_expression().label("current_balance"),
        )
        .where(
            FinanceAccount.ledger_id == ledger_id,
            FinanceAccount.id.in_(account_ids),
        )
        .execution_options(populate_existing=True)
        .order_by(FinanceAccount.id)
        .with_for_update(of=FinanceAccount)
    )
    result = await session.execute(statement)
    return [
        FinanceAccountBalance(account=account, current_balance=current_balance)
        for account, current_balance in result.all()
    ]


async def has_finance_account_history(
    session: AsyncSession,
    *,
    account_id: UUID,
) -> bool:
    """Return whether durable Account Movement history references an Account."""

    statement = select(FinanceAccountMovement.id).where(
        FinanceAccountMovement.account_id == account_id
    )
    return await session.scalar(statement.limit(1)) is not None


async def list_finance_categories(
    session: AsyncSession,
    *,
    ledger_id: UUID,
) -> Sequence[FinanceCategory]:
    """Return Categories in deterministic lifecycle/name order."""

    statement = (
        select(FinanceCategory)
        .where(FinanceCategory.ledger_id == ledger_id)
        .order_by(
            case((FinanceCategory.status == "active", 0), else_=1),
            FinanceCategory.name_key,
            FinanceCategory.id,
        )
    )
    result = await session.scalars(statement)
    return result.all()


async def get_finance_category(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    category_id: UUID,
    for_update: bool = False,
) -> FinanceCategory | None:
    """Find one Category only within its addressed Ledger."""

    statement = select(FinanceCategory).where(
        FinanceCategory.id == category_id,
        FinanceCategory.ledger_id == ledger_id,
    )
    if for_update:
        statement = statement.with_for_update(of=FinanceCategory)
    result = await session.execute(statement)
    return result.scalar_one_or_none()


async def get_finance_transaction_detail(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    transaction_id: UUID,
) -> FinanceTransactionDetail | None:
    """Return one complete Transaction only within its addressed Ledger."""

    statement = (
        select(
            FinanceTransaction,
            FinanceAccountMovement,
            FinanceAccount,
            FinanceCategoryAllocation,
            FinanceCategory,
        )
        .join(
            FinanceAccountMovement,
            and_(
                FinanceAccountMovement.transaction_id == FinanceTransaction.id,
                FinanceAccountMovement.ledger_id == FinanceTransaction.ledger_id,
            ),
        )
        .join(
            FinanceAccount,
            and_(
                FinanceAccount.id == FinanceAccountMovement.account_id,
                FinanceAccount.ledger_id == FinanceAccountMovement.ledger_id,
            ),
        )
        .outerjoin(
            FinanceCategoryAllocation,
            and_(
                FinanceCategoryAllocation.transaction_id == FinanceTransaction.id,
                FinanceCategoryAllocation.ledger_id == FinanceTransaction.ledger_id,
            ),
        )
        .outerjoin(
            FinanceCategory,
            and_(
                FinanceCategory.id == FinanceCategoryAllocation.category_id,
                FinanceCategory.ledger_id == FinanceCategoryAllocation.ledger_id,
            ),
        )
        .where(
            FinanceTransaction.id == transaction_id,
            FinanceTransaction.ledger_id == ledger_id,
            FinanceTransaction.is_effective(),
        )
        .order_by(FinanceAccountMovement.role)
    )
    result = await session.execute(statement)
    rows = result.all()
    if not rows:
        return None
    transaction = rows[0][0]
    movement_details: list[FinanceMovementDetail] = []
    allocations: list[FinanceCategoryAllocation] = []
    categories: list[FinanceCategory | None] = []
    seen_allocations: set[UUID] = set()
    for _, movement, account, allocation, category in rows:
        movement_details.append(FinanceMovementDetail(movement=movement, account=account))
        if allocation is not None and allocation.id not in seen_allocations:
            allocations.append(allocation)
            categories.append(category)
            seen_allocations.add(allocation.id)
    return FinanceTransactionDetail(
        transaction=transaction,
        movement_details=tuple(movement_details),
        allocations=tuple(allocations),
        categories=tuple(categories),
    )


async def get_finance_transaction_for_update(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    transaction_id: UUID,
) -> FinanceTransaction | None:
    """Lock one Transaction only within its addressed Ledger."""

    statement = (
        select(FinanceTransaction)
        .where(
            FinanceTransaction.id == transaction_id,
            FinanceTransaction.ledger_id == ledger_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update(of=FinanceTransaction)
    )
    return (await session.execute(statement)).scalar_one_or_none()


async def finance_transaction_exists(
    session: AsyncSession,
    *,
    ledger_id: UUID,
    transaction_id: UUID,
) -> bool:
    """Check scoped Transaction existence using the current statement snapshot."""

    statement = select(FinanceTransaction.id).where(
        FinanceTransaction.id == transaction_id,
        FinanceTransaction.ledger_id == ledger_id,
    )
    return (await session.scalar(statement)) is not None


async def lock_finance_transaction_mutation(
    session: AsyncSession,
    *,
    transaction_id: UUID,
) -> None:
    """Serialize same-ID mutations before their row-locking statement begins."""

    lock_key = int.from_bytes(transaction_id.bytes[:8], byteorder="big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(lock_key)))


async def get_earliest_finance_account_transaction_date(
    session: AsyncSession,
    *,
    account_id: UUID,
) -> date | None:
    """Return the earliest Transaction Date affecting one Account."""

    statement = (
        select(func.min(FinanceTransaction.transaction_date))
        .join(
            FinanceAccountMovement,
            FinanceAccountMovement.transaction_id == FinanceTransaction.id,
        )
        .where(
            FinanceAccountMovement.account_id == account_id,
            FinanceTransaction.is_effective(),
        )
    )
    return await session.scalar(statement)


async def require_advance_ledger(session: AsyncSession, owner_id: UUID, ledger_id: UUID) -> None:
    """Require one Ledger owned by the acting user for Advance and Settlement routes."""
    if (
        await session.scalar(
            select(FinanceLedger.id).where(
                FinanceLedger.id == ledger_id, FinanceLedger.owner_id == owner_id
            )
        )
        is None
    ):
        raise problem(404, "finance_ledger_not_found", "Finance Ledger was not found.")


async def require_ledger_participant(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, participant_id: UUID
) -> None:
    """Require one Participant scoped to an owned Ledger."""
    await require_advance_ledger(session, owner_id, ledger_id)
    if (
        await session.scalar(
            select(FinanceParticipant.id).where(
                FinanceParticipant.id == participant_id, FinanceParticipant.ledger_id == ledger_id
            )
        )
        is None
    ):
        raise problem(404, "finance_participant_not_found", "Participant was not found.")
