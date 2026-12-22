"""Preview and atomic execution of accumulated cash repayments."""

import json
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, Row, case, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from core_console.modules.finance.advance_correction_models import (
    FinanceAdvanceCorrection,
    FinanceAdvanceCorrectionTransaction,
)
from core_console.modules.finance.advance_models import FinanceAdvance, FinanceObligation
from core_console.modules.finance.advance_protection import require_unmanaged_accounts
from core_console.modules.finance.advances import list_participant_obligations
from core_console.modules.finance.credit_application_models import (
    FinanceCreditApplicationAllocation,
)
from core_console.modules.finance.credit_applications import (
    execute_credit_application,
    inspect_credit_application,
    preview_credit_application,
)
from core_console.modules.finance.credit_returns import (
    execute_credit_return,
    inspect_credit_return,
    preview_credit_return,
)
from core_console.modules.finance.credits import credit_origins
from core_console.modules.finance.errors import problem
from core_console.modules.finance.forgiveness import (
    execute_create_forgiveness,
    preview_forgiveness,
    record_forgiveness_allocation,
)
from core_console.modules.finance.models import (
    FinanceAccount,
    FinanceAccountMovement,
    FinanceCategoryAllocation,
    FinanceParticipant,
    FinanceTransaction,
)
from core_console.modules.finance.money import allocation_amount_totals
from core_console.modules.finance.money import subtract_money_amounts_exact as subtract
from core_console.modules.finance.projections import money_response
from core_console.modules.finance.queries import (
    get_finance_account_balance,
    get_finance_account_for_update,
    get_finance_category,
    require_advance_ledger,
    require_ledger_participant,
)
from core_console.modules.finance.schemas import MoneyResponse
from core_console.modules.finance.settlement_correction_models import (
    FinanceSettlementCorrection,
    FinanceSettlementCorrectionTransaction,
)
from core_console.modules.finance.settlement_models import (
    FinanceCreditOrigin,
    FinanceSettlement,
    FinanceSettlementAllocation,
    FinanceSettlementIncome,
)
from core_console.modules.finance.settlement_schemas import (
    CashAllocationResponse,
    CombinedCashAllocationResponse,
    CombinedSettlementCommandV6,
    CombinedSettlementDraftV6,
    CombinedSettlementPreview,
    CombinedSettlementResponse,
    CreditApplicationCommandV7,
    CreditApplicationDraftV7,
    CreditApplicationPreview,
    CreditOriginResponse,
    CreditReturnCommandV8,
    CreditReturnDraftV8,
    CreditReturnPreview,
    CreditSettlementPreview,
    CreditSettlementResponse,
    ForgivenessAllocationResponse,
    ForgivenessCommandV5,
    ForgivenessDraftV5,
    ForgivenessPreview,
    ForgivenessResponse,
    IncomeSettlementPreview,
    IncomeSettlementResponse,
    ParticipantPositionResponse,
    SelectedCreditSettlementResponse,
    SelectedIncomeSettlementResponse,
    SelectedScope,
    SelectedSettlementResponse,
    SettlementCommandV1,
    SettlementCommandV2,
    SettlementCommandV3,
    SettlementCommandV4,
    SettlementDraftV1,
    SettlementDraftV2,
    SettlementDraftV3,
    SettlementDraftV4,
    SettlementHistoryKind,
    SettlementHistorySummary,
    SettlementPreview,
    SettlementResponse,
    SettlementSource,
)


async def preview_settlement(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
    draft: SettlementDraftV1
    | SettlementDraftV2
    | SettlementDraftV3
    | SettlementDraftV4
    | ForgivenessDraftV5
    | CombinedSettlementDraftV6
    | CreditReturnDraftV8
    | CreditApplicationDraftV7,
    lock: bool = False,
) -> (
    SettlementPreview
    | CreditSettlementPreview
    | IncomeSettlementPreview
    | ForgivenessPreview
    | CombinedSettlementPreview
    | CreditReturnPreview
    | CreditApplicationPreview
):
    if isinstance(draft, CreditReturnDraftV8):
        return await preview_credit_return(
            session, owner_id=owner_id, ledger_id=ledger_id, draft=draft, lock=lock
        )
    if isinstance(draft, CreditApplicationDraftV7):
        return await preview_credit_application(
            session, owner_id=owner_id, ledger_id=ledger_id, draft=draft, lock=lock
        )
    if isinstance(draft, ForgivenessDraftV5):
        return await preview_forgiveness(
            session, owner_id=owner_id, ledger_id=ledger_id, draft=draft, lock=lock
        )
    await require_advance_ledger(session, owner_id, ledger_id)
    if lock:
        # Lock every potentially affected Account in the ordinary Finance UUID order,
        # before the Participant. Read balances only in subsequent statements.
        # A concurrently introduced eligible Obligation changes the token and is
        # rejected before any writes, so it cannot introduce an unlocked effect.
        receivables = (
            await session.scalars(
                select(FinanceObligation.receivable_account_id)
                .join(FinanceAdvance, FinanceAdvance.id == FinanceObligation.advance_id)
                .where(
                    FinanceObligation.ledger_id == ledger_id,
                    FinanceObligation.participant_id == draft.participant_id,
                    FinanceObligation.currency == draft.amount.currency,
                    FinanceAdvance.transaction_date <= draft.transaction_date,
                )
            )
        ).all()
        for account_id in sorted({draft.receiving_account_id, *receivables}):
            await get_finance_account_for_update(
                session, ledger_id=ledger_id, account_id=account_id
            )
    balance = await get_finance_account_balance(
        session, ledger_id=ledger_id, account_id=draft.receiving_account_id
    )
    if balance is None:
        raise problem(404, "finance_account_not_found", "Receiving Account was not found.")
    await require_unmanaged_accounts(session, [draft.receiving_account_id])
    query = (
        select(FinanceParticipant)
        .where(
            FinanceParticipant.id == draft.participant_id, FinanceParticipant.ledger_id == ledger_id
        )
        .execution_options(populate_existing=True)
    )
    participant = await session.scalar(query.with_for_update() if lock else query)
    if participant is None:
        raise problem(404, "finance_participant_not_found", "Participant was not found.")
    account = balance.account
    if account.status != "active":
        raise problem(409, "finance_account_archived", "Receiving Account is archived.")
    if account.currency != draft.amount.currency:
        raise problem(
            422, "validation_error", "Receipt and receiving Account must use one currency."
        )
    if draft.transaction_date < account.tracking_start_date:
        raise problem(
            422, "validation_error", "Receipt predates the receiving Account Tracking Start Date."
        )
    obligations = await list_participant_obligations(
        session, owner_id=owner_id, ledger_id=ledger_id, participant_id=draft.participant_id
    )
    eligible = [
        row
        for row in obligations
        if row.source_date <= draft.transaction_date and row.principal.currency == account.currency
    ]
    scope_invalid = False
    if isinstance(draft, SelectedScope):
        selected = set(draft.selected_obligation_ids)
        scope_invalid = not selected.issubset(
            {row.id for row in eligible if Decimal(row.remaining.amount) > 0}
        )
        eligible = [row for row in eligible if row.id in selected]
    total = Decimal(0)
    left = Decimal(draft.amount.amount)
    allocations: list[CashAllocationResponse] = []
    for row in eligible:
        remaining = Decimal(row.remaining.amount)
        total = subtract(total, subtract(Decimal(0), remaining))
        paid = min(left, remaining)
        if paid > 0:
            allocations.append(
                CashAllocationResponse(
                    position=len(allocations) + 1,
                    obligationId=row.id,
                    advanceId=row.advance_id,
                    sourceDate=row.source_date,
                    cashPaid=money_response(paid, account.currency),
                    remainingAfter=money_response(subtract(remaining, paid), account.currency),
                )
            )
            left = subtract(left, paid)
    state = {
        "ledgerId": str(ledger_id),
        "intent": {key: value for key, value in draft.canonical().items() if key != "previewToken"}
        if isinstance(draft, SelectedScope)
        else (
            SettlementDraftV3.canonical(draft)
            if isinstance(draft, SettlementDraftV3)
            else SettlementDraftV2.canonical(draft)
            if isinstance(draft, SettlementDraftV2)
            else SettlementDraftV1.canonical(draft)
        ),
        "receiving": [
            str(account.updated_at),
            account.name,
            account.nature,
            account.currency,
            account.status,
            account.tracking_start_date.isoformat(),
            money_response(balance.current_balance, account.currency).amount,
        ],
        "participant": [str(participant.updated_at), participant.name, participant.status],
        "obligations": [row.model_dump(mode="json", by_alias=True) for row in eligible],
    }
    credit = Decimal(0)
    if isinstance(draft, (SettlementDraftV2, SettlementDraftV3)):
        origins = await credit_origins(session, ledger_id, draft.participant_id)
        state["creditOrigins"] = [row.model_dump(mode="json", by_alias=True) for row in origins]
        for origin in origins:
            if origin.amount.currency == account.currency:
                credit = subtract(credit, subtract(Decimal(0), Decimal(origin.available.amount)))
    category = None
    if isinstance(draft, SettlementDraftV3):
        category_id = draft.category_allocations[0].category_id
        if category_id is not None:
            category = await get_finance_category(
                session, ledger_id=ledger_id, category_id=category_id, for_update=lock
            )
            if category is None:
                raise problem(404, "finance_category_not_found", "Income Category was not found.")
            state["incomeCategory"] = [str(category.updated_at), category.name, category.status]
    token = sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if lock and hasattr(draft, "preview_token") and token != draft.preview_token:
        raise problem(
            409,
            "finance_settlement_preview_stale",
            "Repayment state changed. Refresh the preview and confirm again.",
        )
    if scope_invalid:
        raise problem(
            422,
            "validation_error",
            "Select outstanding eligible Obligations in this Participant and currency only.",
        )
    if isinstance(draft, SettlementDraftV3):
        if category is not None and category.status != "active":
            raise problem(409, "finance_category_archived", "Income Category is archived.")
        if left != Decimal(draft.category_allocations[0].amount.amount):
            raise problem(
                422, "validation_error", "Income classification must equal the actual surplus."
            )
    if left > 0 and not isinstance(draft, (SettlementDraftV2, SettlementDraftV3)):
        raise problem(
            422,
            "validation_error",
            "Cash exceeds eligible outstanding debt; "
            "explicit excess handling is not supported by this command.",
        )
    delta = Decimal(draft.amount.amount)
    if account.nature == "liability":
        delta = subtract(Decimal(0), delta)
    preview = SettlementPreview(
        previewToken=token,
        receivingBalance=money_response(balance.current_balance, account.currency),
        receivingBalanceAfter=money_response(
            subtract(balance.current_balance, subtract(Decimal(0), delta)), account.currency
        ),
        amount=money_response(Decimal(draft.amount.amount), account.currency),
        outstandingBefore=money_response(total, account.currency),
        outstandingAfter=money_response(
            subtract(total, subtract(Decimal(draft.amount.amount), left)), account.currency
        ),
        allocations=allocations,
    )
    if isinstance(draft, CombinedSettlementDraftV6):
        combined_allocations: list[
            CombinedCashAllocationResponse | ForgivenessAllocationResponse
        ] = [
            CombinedCashAllocationResponse(**allocation.model_dump(by_alias=True))
            for allocation in allocations
        ]
        paid_by_obligation = {
            row.obligation_id: Decimal(row.cash_paid.amount) for row in allocations
        }
        forgiveness_left = Decimal(draft.forgiveness_amount.amount)
        for row in eligible:
            remaining = subtract(
                Decimal(row.remaining.amount), paid_by_obligation.get(row.id, Decimal(0))
            )
            forgiven = min(forgiveness_left, remaining)
            if forgiven > 0:
                combined_allocations.append(
                    ForgivenessAllocationResponse(
                        position=len(combined_allocations) + 1,
                        obligationId=row.id,
                        advanceId=row.advance_id,
                        sourceDate=row.source_date,
                        forgiven=money_response(forgiven, account.currency),
                        remainingAfter=money_response(
                            subtract(remaining, forgiven), account.currency
                        ),
                    )
                )
                forgiveness_left = subtract(forgiveness_left, forgiven)
        if forgiveness_left > 0:
            raise problem(
                422, "validation_error", "Forgiveness exceeds selected capacity after cash."
            )
        amount = money_response(Decimal(draft.forgiveness_amount.amount), account.currency)
        return CombinedSettlementPreview(
            selected_allocation_order=[row.id for row in eligible],
            **preview.model_dump(by_alias=True, exclude={"allocations", "outstanding_after"}),
            allocations=combined_allocations,
            forgivenessAmount=amount,
            expense=amount,
            outstandingAfter=money_response(
                subtract(Decimal(preview.outstanding_after.amount), Decimal(amount.amount)),
                account.currency,
            ),
        )
    if isinstance(draft, SettlementDraftV3):
        return IncomeSettlementPreview(
            **preview.model_dump(by_alias=True),
            acceptedSurplus=money_response(left, account.currency),
            categoryAllocations=draft.category_allocations,
            availableCreditBefore=money_response(credit, account.currency),
            availableCreditAfter=money_response(credit, account.currency),
        )
    if isinstance(draft, SettlementDraftV2):
        return CreditSettlementPreview(
            **preview.model_dump(by_alias=True),
            retainedCredit=money_response(left, account.currency),
            availableCreditBefore=money_response(credit, account.currency),
            availableCreditAfter=money_response(
                subtract(credit, subtract(Decimal(0), left)), account.currency
            ),
        )
    return preview


async def execute_create_settlement(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
    command: SettlementCommandV1
    | SettlementCommandV2
    | SettlementCommandV3
    | SettlementCommandV4
    | ForgivenessCommandV5
    | CombinedSettlementCommandV6
    | CreditReturnCommandV8
    | CreditApplicationCommandV7,
) -> UUID:
    if isinstance(command, CreditReturnCommandV8):
        return await execute_credit_return(
            session, owner_id=owner_id, ledger_id=ledger_id, command=command
        )
    if isinstance(command, CreditApplicationCommandV7):
        return await execute_credit_application(
            session, owner_id=owner_id, ledger_id=ledger_id, command=command
        )
    if isinstance(command, ForgivenessCommandV5):
        return await execute_create_forgiveness(
            session, owner_id=owner_id, ledger_id=ledger_id, command=command
        )
    preview = await preview_settlement(
        session, owner_id=owner_id, ledger_id=ledger_id, draft=command, lock=True
    )
    assert not isinstance(
        preview, (ForgivenessPreview, CreditApplicationPreview, CreditReturnPreview)
    )
    settlement = FinanceSettlement(
        ledger_id=ledger_id,
        participant_id=command.participant_id,
        receiving_account_id=command.receiving_account_id,
        transaction_date=command.transaction_date,
        amount=Decimal(command.amount.amount),
        currency=command.amount.currency,
        note=command.note,
        reason=command.reason if isinstance(command, CombinedSettlementCommandV6) else None,
        selected_obligation_ids=sorted(command.selected_obligation_ids)
        if isinstance(command, SelectedScope)
        else None,
        selected_allocation_order=preview.selected_allocation_order
        if isinstance(preview, CombinedSettlementPreview)
        else None,
    )
    session.add(settlement)
    await session.flush()
    receiving = await session.get(FinanceAccount, command.receiving_account_id)
    assert receiving is not None
    for allocation in preview.allocations:
        if isinstance(allocation, ForgivenessAllocationResponse):
            await record_forgiveness_allocation(session, settlement, allocation)
            continue
        obligation = await session.get(FinanceObligation, allocation.obligation_id)
        assert obligation is not None
        transaction_id = uuid4()
        session.add(
            FinanceTransaction(
                id=transaction_id,
                ledger_id=ledger_id,
                kind="internal_transfer",
                transaction_date=command.transaction_date,
                note=command.note,
            )
        )
        await session.flush()
        paid = Decimal(allocation.cash_paid.amount)
        session.add_all(
            [
                FinanceAccountMovement(
                    transaction_id=transaction_id,
                    ledger_id=ledger_id,
                    account_id=obligation.receivable_account_id,
                    amount=subtract(Decimal(0), paid),
                    currency=command.amount.currency,
                    role="source",
                ),
                FinanceAccountMovement(
                    transaction_id=transaction_id,
                    ledger_id=ledger_id,
                    account_id=receiving.id,
                    amount=paid if receiving.nature == "asset" else subtract(Decimal(0), paid),
                    currency=command.amount.currency,
                    role="destination",
                ),
                FinanceSettlementAllocation(
                    settlement_id=settlement.id,
                    ledger_id=ledger_id,
                    position=allocation.position,
                    obligation_id=obligation.id,
                    transaction_id=transaction_id,
                    cash_paid=paid,
                    remaining_after=Decimal(allocation.remaining_after.amount),
                ),
            ]
        )
    if isinstance(preview, CreditSettlementPreview) and Decimal(preview.retained_credit.amount) > 0:
        await _record_credit(
            session, settlement, Decimal(preview.retained_credit.amount), receiving
        )
    if isinstance(command, SettlementDraftV3) and isinstance(preview, IncomeSettlementPreview):
        await _record_income(session, settlement, preview, command, receiving)
    await session.flush()
    await inspect_settlement(
        session, owner_id=owner_id, ledger_id=ledger_id, settlement_id=settlement.id
    )
    return settlement.id


def _effective_remaining_after(
    allocation: FinanceSettlementAllocation, remaining: Decimal, currency: str
) -> MoneyResponse | None:
    if remaining != allocation.remaining_after or not (allocation.cash_paid or allocation.forgiven):
        return money_response(remaining, currency)
    return None


async def inspect_settlement(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, settlement_id: UUID
) -> SettlementSource:
    await require_advance_ledger(session, owner_id, ledger_id)
    settlement = await session.scalar(
        select(FinanceSettlement).where(
            FinanceSettlement.id == settlement_id, FinanceSettlement.ledger_id == ledger_id
        )
    )
    if settlement is None:
        raise problem(404, "finance_settlement_not_found", "Settlement was not found.")
    if settlement.action_kind == "creditReturn":
        return await inspect_credit_return(session, settlement)
    if settlement.action_kind == "creditApplication":
        return await inspect_credit_application(session, settlement)

    rows, transaction_ids = await _settlement_inspection_rows(session, settlement, settlement_id)
    forgiven, restated_forgiveness = allocation_amount_totals(
        (a.forgiven, a.effective_forgiven) for a, *_ in rows if a.kind == "forgiveness"
    )
    effective_forgiveness = (
        money_response(restated_forgiveness, settlement.currency)
        if restated_forgiveness is not None
        else None
    )
    if settlement.reason is not None and settlement.receiving_account_id is not None:
        return await _combined_settlement_response(
            session,
            settlement,
            ledger_id,
            rows,
            forgiven,
            effective_forgiveness,
            transaction_ids,
        )
    if settlement.reason is not None:
        return _forgiveness_settlement_response(
            settlement, ledger_id, rows, effective_forgiveness, transaction_ids
        )
    result = _cash_settlement_result(settlement, ledger_id, rows, transaction_ids)
    return await _settlement_scope_response(session, settlement, result)


def _settlement_projection(
    settlement: FinanceSettlement,
) -> tuple[ColumnElement[bool], ColumnElement[Decimal]]:
    prior = aliased(FinanceSettlementAllocation)
    resolution_through_receipt = (
        select(
            func.sum(
                func.coalesce(prior.effective_cash_paid, prior.cash_paid)
                + func.coalesce(prior.effective_forgiven, prior.forgiven)
            )
        )
        .join(FinanceSettlement, FinanceSettlement.id == prior.settlement_id)
        .where(
            prior.obligation_id == FinanceObligation.id,
            FinanceSettlement.confirmation_order <= settlement.confirmation_order,
        )
        .correlate(FinanceObligation)
    )
    # An earlier override can differ from the amount visible at this receipt's
    # confirmation even when a later correction restored the original amount.
    earlier_allocation_revised = (
        FinanceSettlement.confirmation_order < settlement.confirmation_order
    ) & (prior.effective_cash_paid.is_not(None) | prior.effective_forgiven.is_not(None))
    attribution_or_date_restated = (
        FinanceSettlement.original_participant_id.is_not(None)
        | FinanceSettlement.original_transaction_date.is_not(None)
    ) & (
        (prior.effective_cash_paid != prior.cash_paid)
        | (prior.effective_forgiven != prior.forgiven)
    )
    restated_allocation_through_receipt = (
        resolution_through_receipt.with_only_columns(prior.settlement_id)
        .where(earlier_allocation_revised | attribution_or_date_restated)
        .exists()
    )
    advance_corrections_after_receipt = select(FinanceAdvanceCorrection.id).where(
        FinanceAdvanceCorrection.advance_id == FinanceAdvance.id,
        FinanceAdvanceCorrection.confirmed_at >= settlement.confirmed_at,
    )
    restated_advance_date_after_receipt = advance_corrections_after_receipt.where(
        FinanceAdvanceCorrection.plan["before"]["transactionDate"].astext
        != FinanceAdvanceCorrection.plan["after"]["transactionDate"].astext,
    ).exists()
    preserve_original_remaining = (
        restated_allocation_through_receipt
        | restated_advance_date_after_receipt
        | FinanceAdvance.cancelled
        | resolution_through_receipt.with_only_columns(prior.settlement_id)
        .where(FinanceSettlement.cancelled.is_(True))
        .exists()
    )
    credit = FinanceCreditApplicationAllocation
    credit_through_receipt = (
        select(func.coalesce(func.sum(credit.applied), 0))
        .join(FinanceSettlement, FinanceSettlement.id == credit.settlement_id)
        .where(
            credit.obligation_id == FinanceObligation.id,
            FinanceSettlement.confirmation_order <= settlement.confirmation_order,
        )
        .correlate(FinanceObligation)
    )
    restated_credit_through_receipt = (
        credit_through_receipt.with_only_columns(credit.settlement_id)
        .where(credit.effective_amount != credit.amount)
        .exists()
    )
    # Restate the balance at this receipt's confirmed Allocation boundary.
    remaining_through_receipt = (
        FinanceObligation.principal
        - resolution_through_receipt.scalar_subquery()
        - credit_through_receipt.scalar_subquery()
    )
    remaining_projection = (
        remaining_through_receipt
        if settlement.reason is not None
        else case(
            (
                advance_corrections_after_receipt.exists()
                | restated_credit_through_receipt
                | preserve_original_remaining
                | (settlement.original_participant_id is not None),
                remaining_through_receipt,
            )
        )
    )
    return preserve_original_remaining, remaining_projection


type _SettlementRow = Row[Any, Any, Any, Any, Any]


async def _settlement_inspection_rows(
    session: AsyncSession, settlement: FinanceSettlement, settlement_id: UUID
) -> tuple[list[_SettlementRow], list[UUID]]:
    preserve_original_remaining, remaining_projection = _settlement_projection(settlement)
    rows = list(
        (
            await session.execute(
                select(
                    FinanceSettlementAllocation,
                    FinanceObligation,
                    FinanceAdvance,
                    remaining_projection,
                    preserve_original_remaining,
                )
                .join(
                    FinanceObligation,
                    FinanceObligation.id == FinanceSettlementAllocation.obligation_id,
                )
                .join(FinanceAdvance, FinanceAdvance.id == FinanceObligation.advance_id)
                .where(FinanceSettlementAllocation.settlement_id == settlement_id)
                .order_by(FinanceSettlementAllocation.position)
            )
        ).all()
    )
    transaction_ids = [
        allocation.transaction_id
        for allocation, *_ in rows
        if allocation.transaction_id is not None
    ]
    correction_transactions = list(
        await session.scalars(
            select(FinanceSettlementCorrectionTransaction.transaction_id)
            .join(
                FinanceSettlementCorrection,
                FinanceSettlementCorrection.id
                == FinanceSettlementCorrectionTransaction.correction_id,
            )
            .where(FinanceSettlementCorrection.settlement_id == settlement_id)
            .order_by(
                FinanceSettlementCorrection.revision,
                FinanceSettlementCorrectionTransaction.transaction_id,
            )
        )
    )
    transaction_ids.extend(correction_transactions)
    return rows, transaction_ids


async def _combined_settlement_response(
    session: AsyncSession,
    settlement: FinanceSettlement,
    ledger_id: UUID,
    rows: Sequence[_SettlementRow],
    forgiven: Decimal,
    effective_forgiveness: MoneyResponse | None,
    transaction_ids: list[UUID],
) -> CombinedSettlementResponse:
    assert settlement.selected_obligation_ids is not None
    assert settlement.receiving_account_id is not None
    assert settlement.reason is not None
    combined_allocations: list[CombinedCashAllocationResponse | ForgivenessAllocationResponse] = []
    forgiven_by_obligation = {
        a.obligation_id: a.effective_forgiven if a.effective_forgiven is not None else a.forgiven
        for a, *_ in rows
        if a.kind == "forgiveness"
    }
    for allocation, obligation, advance, remaining, _ in rows:
        assert remaining is not None
        if allocation.kind == "forgiveness":
            combined_allocations.append(
                ForgivenessAllocationResponse(
                    position=allocation.position,
                    obligationId=obligation.id,
                    advanceId=advance.id,
                    sourceDate=advance.transaction_date,
                    remainingAfter=money_response(allocation.remaining_after, settlement.currency),
                    effectiveRemainingAfter=_effective_remaining_after(
                        allocation, remaining, settlement.currency
                    ),
                    forgiven=money_response(allocation.forgiven, settlement.currency),
                    effectiveForgiven=money_response(
                        allocation.effective_forgiven, settlement.currency
                    )
                    if allocation.effective_forgiven is not None
                    else None,
                )
            )
        else:
            # The cash stage precedes this Settlement's forgiveness on the same debt.
            forgiven_here = forgiven_by_obligation.get(obligation.id, Decimal(0))
            combined_allocations.append(
                CombinedCashAllocationResponse(
                    position=allocation.position,
                    obligationId=obligation.id,
                    advanceId=advance.id,
                    sourceDate=advance.transaction_date,
                    remainingAfter=money_response(allocation.remaining_after, settlement.currency),
                    effectiveRemainingAfter=_effective_remaining_after(
                        allocation,
                        subtract(remaining, forgiven_here.copy_negate()),
                        settlement.currency,
                    ),
                    cashPaid=money_response(allocation.cash_paid, settlement.currency),
                    effectiveCashPaid=money_response(
                        allocation.effective_cash_paid, settlement.currency
                    )
                    if allocation.effective_cash_paid is not None
                    else None,
                )
            )
    origin = await session.get(FinanceCreditOrigin, settlement.id)
    income = await session.get(FinanceSettlementIncome, settlement.id)
    if income is not None:
        transaction_ids.append(income.transaction_id)
    credit_origin = (
        await _link_receipt_credit(session, settlement, origin, transaction_ids)
        if origin is not None
        else None
    )
    return CombinedSettlementResponse(
        id=settlement.id,
        cancelled=True if settlement.cancelled else None,
        effectiveAmount=money_response(Decimal(0), settlement.currency)
        if settlement.cancelled
        else None,
        ledgerId=ledger_id,
        participantId=settlement.participant_id,
        originalParticipantId=settlement.original_participant_id,
        receivingAccountId=settlement.receiving_account_id,
        transactionDate=settlement.transaction_date,
        originalTransactionDate=settlement.original_transaction_date,
        amount=money_response(settlement.amount, settlement.currency),
        forgivenessAmount=money_response(forgiven, settlement.currency),
        effectiveCashAmount=money_response(
            Decimal(0) if settlement.cancelled else settlement.effective_cash_amount or Decimal(0),
            settlement.currency,
        )
        if settlement.cancelled or settlement.effective_cash_amount is not None
        else None,
        effectiveForgivenessAmount=effective_forgiveness,
        acceptedSurplus=money_response(income.amount, settlement.currency) if income else None,
        incomeTransactionId=income.transaction_id if income else None,
        reason=settlement.reason,
        note=settlement.note,
        confirmedAt=settlement.confirmed_at,
        confirmationOrder=settlement.confirmation_order,
        selectedObligationIds=settlement.selected_obligation_ids,
        transactionIds=transaction_ids,
        allocations=combined_allocations,
        creditOrigin=credit_origin,
    )


def _forgiveness_settlement_response(
    settlement: FinanceSettlement,
    ledger_id: UUID,
    rows: Sequence[_SettlementRow],
    effective_forgiveness: MoneyResponse | None,
    transaction_ids: list[UUID],
) -> ForgivenessResponse:
    assert settlement.selected_obligation_ids is not None
    assert settlement.reason is not None
    return ForgivenessResponse(
        id=settlement.id,
        cancelled=True if settlement.cancelled else None,
        effectiveAmount=money_response(Decimal(0), settlement.currency)
        if settlement.cancelled
        else None,
        ledgerId=ledger_id,
        participantId=settlement.participant_id,
        originalParticipantId=settlement.original_participant_id,
        transactionDate=settlement.transaction_date,
        originalTransactionDate=settlement.original_transaction_date,
        amount=money_response(settlement.amount, settlement.currency),
        effectiveForgivenessAmount=effective_forgiveness,
        reason=settlement.reason,
        note=settlement.note,
        confirmedAt=settlement.confirmed_at,
        confirmationOrder=settlement.confirmation_order,
        selectedObligationIds=settlement.selected_obligation_ids,
        transactionIds=transaction_ids,
        allocations=[
            ForgivenessAllocationResponse(
                position=allocation.position,
                obligationId=obligation.id,
                advanceId=advance.id,
                sourceDate=advance.transaction_date,
                forgiven=money_response(allocation.forgiven, settlement.currency),
                effectiveForgiven=money_response(allocation.effective_forgiven, settlement.currency)
                if allocation.effective_forgiven is not None
                else None,
                remainingAfter=money_response(allocation.remaining_after, settlement.currency),
                effectiveRemainingAfter=_effective_remaining_after(
                    allocation, remaining, settlement.currency
                )
                if remaining is not None
                else None,
            )
            for allocation, obligation, advance, remaining, _ in rows
        ],
    )


def _cash_settlement_result(
    settlement: FinanceSettlement,
    ledger_id: UUID,
    rows: Sequence[_SettlementRow],
    transaction_ids: list[UUID],
) -> SettlementResponse:
    assert settlement.receiving_account_id is not None
    return SettlementResponse(
        id=settlement.id,
        cancelled=True if settlement.cancelled else None,
        effectiveAmount=money_response(Decimal(0), settlement.currency)
        if settlement.cancelled
        else None,
        ledgerId=ledger_id,
        participantId=settlement.participant_id,
        originalParticipantId=settlement.original_participant_id,
        receivingAccountId=settlement.receiving_account_id,
        transactionDate=settlement.transaction_date,
        originalTransactionDate=settlement.original_transaction_date,
        amount=money_response(settlement.amount, settlement.currency),
        note=settlement.note,
        confirmedAt=settlement.confirmed_at,
        confirmationOrder=settlement.confirmation_order,
        transactionIds=transaction_ids,
        allocations=[
            CashAllocationResponse(
                position=allocation.position,
                obligationId=obligation.id,
                advanceId=advance.id,
                sourceDate=advance.transaction_date,
                cashPaid=money_response(
                    allocation.effective_cash_paid
                    if allocation.effective_cash_paid is not None
                    else allocation.cash_paid,
                    settlement.currency,
                ),
                originalCashPaid=money_response(allocation.cash_paid, settlement.currency)
                if allocation.effective_cash_paid is not None
                and allocation.effective_cash_paid != allocation.cash_paid
                else None,
                originalRemainingAfter=money_response(
                    allocation.remaining_after, settlement.currency
                )
                if retain_original and remaining != allocation.remaining_after
                else None,
                remainingAfter=money_response(
                    remaining
                    if remaining is not None
                    else subtract(
                        allocation.remaining_after,
                        subtract(allocation.effective_cash_paid, allocation.cash_paid),
                    )
                    if allocation.effective_cash_paid is not None
                    else allocation.remaining_after,
                    settlement.currency,
                ),
            )
            for allocation, obligation, advance, remaining, retain_original in rows
        ],
    )


async def _settlement_scope_response(
    session: AsyncSession, settlement: FinanceSettlement, result: SettlementResponse
) -> SettlementSource:
    scope = (
        {"selectedObligationIds": settlement.selected_obligation_ids}
        if settlement.selected_obligation_ids
        else {}
    )
    income = await session.get(FinanceSettlementIncome, settlement.id)
    origin = await session.get(FinanceCreditOrigin, settlement.id)
    credit_origin = None
    # A zero origin superseded by Income belongs in Correction history.
    if origin is not None and (income is None or origin.effective_amount != 0):
        credit_origin = await _link_receipt_credit(
            session, settlement, origin, result.transaction_ids
        )
    if income is not None:
        return (SelectedIncomeSettlementResponse if scope else IncomeSettlementResponse)(
            **{
                **scope,
                **result.model_dump(by_alias=True),
                "transactionIds": [*result.transaction_ids, income.transaction_id],
            },
            acceptedSurplus=money_response(income.amount, settlement.currency),
            incomeTransactionId=income.transaction_id,
            creditOrigin=credit_origin,
        )
    if credit_origin is not None:
        return (SelectedCreditSettlementResponse if scope else CreditSettlementResponse)(
            **{**scope, **result.model_dump(by_alias=True)}, creditOrigin=credit_origin
        )
    return (
        SelectedSettlementResponse.model_validate({**result.model_dump(by_alias=True), **scope})
        if scope
        else result
    )


async def _link_receipt_credit(
    session: AsyncSession,
    settlement: FinanceSettlement,
    origin: FinanceCreditOrigin,
    transaction_ids: list[UUID],
) -> CreditOriginResponse:
    release_transactions = await session.scalars(
        select(FinanceAdvanceCorrectionTransaction.transaction_id)
        .join(
            FinanceAdvanceCorrection,
            FinanceAdvanceCorrection.id == FinanceAdvanceCorrectionTransaction.correction_id,
        )
        .where(FinanceAdvanceCorrectionTransaction.settlement_id == settlement.id)
        .order_by(
            FinanceAdvanceCorrection.confirmed_at,
            FinanceAdvanceCorrectionTransaction.transaction_id,
        )
    )
    transaction_ids[:] = dict.fromkeys(
        [*transaction_ids, origin.transaction_id, *release_transactions]
    )
    return next(
        row
        for row in await credit_origins(session, settlement.ledger_id, settlement.participant_id)
        if row.settlement_id == settlement.id
    )


async def list_participant_settlements(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, participant_id: UUID
) -> list[SettlementHistorySummary]:
    await require_ledger_participant(
        session, owner_id=owner_id, ledger_id=ledger_id, participant_id=participant_id
    )
    scoped = (
        select(FinanceSettlement)
        .where(
            FinanceSettlement.ledger_id == ledger_id,
            FinanceSettlement.participant_id == participant_id,
        )
        .cte("participant_settlements")
    )
    settlement = aliased(FinanceSettlement, scoped)
    ids = select(scoped.c.id)
    forgiveness = FinanceSettlementAllocation
    application = FinanceCreditApplicationAllocation
    amounts = union_all(
        select(
            forgiveness.settlement_id,
            forgiveness.forgiven.label("recorded"),
            forgiveness.effective_forgiven.label("effective"),
        ).where(forgiveness.kind == "forgiveness", forgiveness.settlement_id.in_(ids)),
        select(application.settlement_id, application.amount, application.effective_amount).where(
            application.settlement_id.in_(ids)
        ),
    ).subquery()
    rows = await session.execute(
        select(settlement, amounts.c.recorded, amounts.c.effective)
        .outerjoin(amounts, amounts.c.settlement_id == settlement.id)
        .order_by(settlement.transaction_date, settlement.confirmation_order)
    )
    sources: dict[UUID, FinanceSettlement] = {}
    allocations: defaultdict[UUID, list[tuple[Decimal, Decimal | None]]] = defaultdict(list)
    for source, recorded, effective in rows:
        sources[source.id] = source
        if recorded is not None:
            allocations[source.id].append((recorded, effective))
    return [
        _settlement_history_summary(source, *allocation_amount_totals(allocations[source.id]))
        for source in sources.values()
    ]


def _settlement_history_summary(
    source: FinanceSettlement, recorded_total: Decimal, effective_total: Decimal | None
) -> SettlementHistorySummary:
    kind: SettlementHistoryKind
    amount = source.amount
    original_credit_applied = None
    forgiveness_amount = None
    if source.action_kind == "creditApplication":
        kind = "creditApplication"
        if effective_total is not None:
            amount = effective_total
            original_credit_applied = money_response(source.amount, source.currency)
    elif source.action_kind == "creditReturn":
        kind = "creditReturn"
    elif source.reason is None:
        kind = "cashReceipt"
    elif source.receiving_account_id is None:
        kind = "forgiveness"
        if effective_total is not None:
            amount = effective_total
    else:
        kind = "combined"
        if source.effective_cash_amount is not None:
            amount = source.effective_cash_amount
        forgiveness_amount = money_response(
            recorded_total if effective_total is None else effective_total, source.currency
        )
    return SettlementHistorySummary(
        id=source.id,
        ledgerId=source.ledger_id,
        participantId=source.participant_id,
        kind=kind,
        transactionDate=source.transaction_date,
        confirmationOrder=source.confirmation_order,
        cancelled=source.cancelled,
        amount=money_response(Decimal(0) if source.cancelled else amount, source.currency),
        originalCreditApplied=original_credit_applied,
        forgivenessAmount=forgiveness_amount,
    )


async def _record_credit(
    session: AsyncSession, settlement: FinanceSettlement, amount: Decimal, receiving: FinanceAccount
) -> None:
    account_id, transaction_id = uuid4(), uuid4()
    name = f"Participant credit {settlement.id}"
    session.add_all(
        [
            FinanceAccount(
                id=account_id,
                ledger_id=settlement.ledger_id,
                name=name,
                name_key=name.casefold(),
                nature="liability",
                currency=settlement.currency,
                opening_balance=Decimal(0),
                tracking_start_date=settlement.transaction_date,
                status="active",
            ),
            FinanceTransaction(
                id=transaction_id,
                ledger_id=settlement.ledger_id,
                kind="internal_transfer",
                transaction_date=settlement.transaction_date,
                note=settlement.note,
            ),
        ]
    )
    await session.flush()
    session.add_all(
        [
            FinanceAccountMovement(
                transaction_id=transaction_id,
                ledger_id=settlement.ledger_id,
                account_id=account_id,
                amount=amount,
                currency=settlement.currency,
                role="source",
            ),
            FinanceAccountMovement(
                transaction_id=transaction_id,
                ledger_id=settlement.ledger_id,
                account_id=receiving.id,
                amount=amount if receiving.nature == "asset" else subtract(Decimal(0), amount),
                currency=settlement.currency,
                role="destination",
            ),
            FinanceCreditOrigin(
                settlement_id=settlement.id,
                ledger_id=settlement.ledger_id,
                liability_account_id=account_id,
                transaction_id=transaction_id,
                amount=amount,
            ),
        ]
    )


async def list_participant_credits(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, participant_id: UUID
) -> list[CreditOriginResponse]:
    await list_participant_obligations(
        session, owner_id=owner_id, ledger_id=ledger_id, participant_id=participant_id
    )
    return await credit_origins(session, ledger_id, participant_id)


async def participant_positions(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, participant_id: UUID
) -> list[ParticipantPositionResponse]:
    obligations = await list_participant_obligations(
        session, owner_id=owner_id, ledger_id=ledger_id, participant_id=participant_id
    )
    origins = await credit_origins(session, ledger_id, participant_id)
    debt: dict[str, Decimal] = {}
    credits: dict[str, Decimal] = {}
    for obligation in obligations:
        currency = obligation.remaining.currency
        debt[currency] = subtract(
            debt.get(currency, Decimal(0)),
            subtract(Decimal(0), Decimal(obligation.remaining.amount)),
        )
    for origin in origins:
        currency = origin.available.currency
        credits[currency] = subtract(
            credits.get(currency, Decimal(0)),
            subtract(Decimal(0), Decimal(origin.available.amount)),
        )
    return [
        ParticipantPositionResponse(
            currency=currency,
            outstandingReceivables=money_response(debt.get(currency, Decimal(0)), currency),
            availableCredits=money_response(credits.get(currency, Decimal(0)), currency),
            netExposure=money_response(
                subtract(debt.get(currency, Decimal(0)), credits.get(currency, Decimal(0))),
                currency,
            ),
        )
        for currency in sorted(debt.keys() | credits.keys())
    ]


async def _record_income(
    session: AsyncSession,
    settlement: FinanceSettlement,
    preview: IncomeSettlementPreview,
    command: SettlementDraftV3,
    receiving: FinanceAccount,
) -> None:
    amount = Decimal(preview.accepted_surplus.amount)
    transaction_id = uuid4()
    session.add(
        FinanceTransaction(
            id=transaction_id,
            ledger_id=settlement.ledger_id,
            kind="income",
            transaction_date=settlement.transaction_date,
            note=settlement.note,
        )
    )
    await session.flush()
    session.add_all(
        [
            FinanceAccountMovement(
                transaction_id=transaction_id,
                ledger_id=settlement.ledger_id,
                account_id=receiving.id,
                amount=amount if receiving.nature == "asset" else subtract(Decimal(0), amount),
                currency=settlement.currency,
                role="primary",
            ),
            FinanceCategoryAllocation(
                transaction_id=transaction_id,
                ledger_id=settlement.ledger_id,
                category_id=command.category_allocations[0].category_id,
                amount=amount,
                currency=settlement.currency,
            ),
            FinanceSettlementIncome(
                settlement_id=settlement.id,
                ledger_id=settlement.ledger_id,
                transaction_id=transaction_id,
                amount=amount,
            ),
        ]
    )
