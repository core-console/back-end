"""Atomic original-fact restatements and receipt-backed Credit consequences."""

import json
from decimal import Decimal
from hashlib import sha256
from typing import Literal, cast
from uuid import UUID, uuid5

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from core_console.modules.finance.advance_correction_models import (
    FinanceAdvanceCorrection,
    FinanceAdvanceCorrectionTransaction,
)
from core_console.modules.finance.advance_correction_schemas import (
    AdvanceAttributionCorrectionDraft,
    AdvanceCancellationCommandV4,
    AdvanceCancellationDraft,
    AdvanceCorrectionCommandV1,
    AdvanceCorrectionDraftV1,
    AdvanceCorrectionPreview,
    AdvanceCorrectionResponse,
    AdvanceDateCorrectionCommandV3,
    AdvanceDateCorrectionDraft,
    CorrectionAccountEffect,
    CorrectionCashRelease,
    CorrectionCreditApplication,
    CorrectionFinancialEffect,
    CorrectionForgivenessRestatement,
    CorrectionMovement,
    CorrectionParticipantPosition,
    CorrectionReturnedCreditOrigin,
    PreservedSurplusIncome,
    ReceiptCreditApplication,
)
from core_console.modules.finance.advance_models import (
    FinanceAdvance,
    FinanceAdvanceTransaction,
    FinanceObligation,
)
from core_console.modules.finance.advance_protection import require_unmanaged_accounts
from core_console.modules.finance.advance_schemas import ObligationResponse, SharedAdvanceResponse
from core_console.modules.finance.advances import (
    inspect_advance,
    list_participant_obligations,
)
from core_console.modules.finance.credit_application_models import (
    FinanceCreditApplicationAllocation,
)
from core_console.modules.finance.credit_returns import credit_returns_by_origin
from core_console.modules.finance.credits import credit_applications_by_origin, credit_origins
from core_console.modules.finance.errors import problem
from core_console.modules.finance.models import (
    FinanceAccount,
    FinanceAccountMovement,
    FinanceCategoryAllocation,
    FinanceParticipant,
    FinanceTransaction,
)
from core_console.modules.finance.money import subtract_money_amounts_exact as subtract
from core_console.modules.finance.projections import money_response
from core_console.modules.finance.queries import (
    get_finance_account_balance,
    get_finance_account_for_update,
    require_advance_ledger,
)
from core_console.modules.finance.settlement_models import (
    FinanceCreditOrigin,
    FinanceSettlement,
    FinanceSettlementAllocation,
    FinanceSettlementIncome,
)


def _add(left: Decimal, right: Decimal) -> Decimal:
    return subtract(left, subtract(Decimal(0), right))


def _allocation_transfer(
    transaction_id: UUID,
    settlement: FinanceSettlement,
    liability: UUID,
    receivable: UUID,
    amount: Decimal,
) -> CorrectionFinancialEffect:
    money = money_response(amount, settlement.currency)
    return CorrectionFinancialEffect(
        transactionId=transaction_id,
        kind="internalTransfer",
        transactionDate=settlement.transaction_date,
        note=settlement.note,
        movements=[
            CorrectionMovement(accountId=liability, amount=money, role="source"),
            CorrectionMovement(accountId=receivable, amount=money, role="destination"),
        ],
        ownerExpense=money_response(Decimal(0), settlement.currency),
    )


async def _settlement_rows(
    session: AsyncSession, obligation_ids: list[UUID]
) -> list[tuple[FinanceSettlementAllocation, FinanceSettlement, FinanceCreditOrigin | None]]:
    rows = await session.execute(
        select(FinanceSettlementAllocation, FinanceSettlement, FinanceCreditOrigin)
        .join(FinanceSettlement, FinanceSettlement.id == FinanceSettlementAllocation.settlement_id)
        .outerjoin(FinanceCreditOrigin, FinanceCreditOrigin.settlement_id == FinanceSettlement.id)
        .where(FinanceSettlementAllocation.obligation_id.in_(obligation_ids))
        .order_by(
            FinanceSettlement.confirmation_order.desc(),
            FinanceSettlementAllocation.position.desc(),
            FinanceSettlement.id.desc(),
        )
        .execution_options(populate_existing=True)
    )
    return [(allocation, settlement, origin) for allocation, settlement, origin in rows]


async def _application_rows(
    session: AsyncSession, obligation_ids: list[UUID]
) -> list[tuple[FinanceCreditApplicationAllocation, FinanceSettlement, FinanceCreditOrigin]]:
    receipt = aliased(FinanceSettlement)
    rows = await session.execute(
        select(FinanceCreditApplicationAllocation, FinanceSettlement, FinanceCreditOrigin)
        .join(
            FinanceSettlement,
            FinanceSettlement.id == FinanceCreditApplicationAllocation.settlement_id,
        )
        .join(
            FinanceCreditOrigin,
            FinanceCreditOrigin.settlement_id
            == FinanceCreditApplicationAllocation.origin_settlement_id,
        )
        .join(receipt, receipt.id == FinanceCreditOrigin.settlement_id)
        .where(
            FinanceCreditApplicationAllocation.obligation_id.in_(obligation_ids),
            # An old, fully released Application may reference a now-corrected receipt owner.
            (FinanceCreditApplicationAllocation.applied > 0)
            | (receipt.participant_id == FinanceSettlement.participant_id),
        )
        .execution_options(populate_existing=True)
    )
    return [(allocation, settlement, origin) for allocation, settlement, origin in rows]


async def _source(session: AsyncSession, ledger_id: UUID, advance_id: UUID) -> FinanceAdvance:
    source = await session.scalar(
        select(FinanceAdvance)
        .where(FinanceAdvance.id == advance_id, FinanceAdvance.ledger_id == ledger_id)
        .execution_options(populate_existing=True)
    )
    if source is None:
        raise problem(404, "finance_advance_not_found", "Advance was not found.")
    return source


async def _obligations(session: AsyncSession, advance_id: UUID) -> list[FinanceObligation]:
    return list(
        (
            await session.scalars(
                select(FinanceObligation)
                .where(FinanceObligation.advance_id == advance_id)
                .order_by(FinanceObligation.participant_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )


async def _effects(
    session: AsyncSession, source: FinanceAdvance
) -> list[CorrectionFinancialEffect]:
    ids = set(
        (
            await session.scalars(
                select(FinanceAdvanceTransaction.transaction_id).where(
                    FinanceAdvanceTransaction.advance_id == source.id
                )
            )
        ).all()
    ) | {source.transaction_id}
    effects = []
    for id in sorted(ids):
        tx = await session.get(FinanceTransaction, id, populate_existing=True)
        assert tx is not None
        movements = (
            await session.scalars(
                select(FinanceAccountMovement)
                .where(FinanceAccountMovement.transaction_id == id)
                .order_by(FinanceAccountMovement.role)
            )
        ).all()
        expense = Decimal(0)
        if tx.kind == "expense":
            expense = (
                await session.scalar(
                    select(func.sum(FinanceCategoryAllocation.amount)).where(
                        FinanceCategoryAllocation.transaction_id == id
                    )
                )
            ) or Decimal(0)
        effects.append(
            CorrectionFinancialEffect.model_validate(
                {
                    "transactionId": id,
                    "kind": "internalTransfer" if tx.kind == "internal_transfer" else tx.kind,
                    "transactionDate": tx.transaction_date.isoformat(),
                    "note": tx.note,
                    "movements": [
                        {
                            "accountId": m.account_id,
                            "amount": money_response(m.amount, m.currency),
                            "role": m.role,
                        }
                        for m in movements
                    ],
                    "ownerExpense": money_response(expense, movements[0].currency),
                }
            )
        )
    return effects


async def preview_advance_correction(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
    draft: AdvanceCorrectionDraftV1 | AdvanceDateCorrectionDraft | AdvanceCancellationDraft,
    lock: bool = False,
) -> AdvanceCorrectionPreview:
    await require_advance_ledger(session, owner_id, ledger_id)
    date_intent = draft if isinstance(draft, AdvanceDateCorrectionDraft) else None
    cancel_intent = draft if isinstance(draft, AdvanceCancellationDraft) else None
    source = await _source(session, ledger_id, draft.advance_id)
    obligations = await _obligations(session, source.id)
    obligation_ids = [o.id for o in obligations]
    settlement_rows = await _settlement_rows(session, obligation_ids)
    application_rows = await _application_rows(session, obligation_ids)
    allocation_rows: list[
        tuple[
            FinanceSettlementAllocation | FinanceCreditApplicationAllocation,
            FinanceSettlement,
            FinanceCreditOrigin | None,
        ]
    ] = [*settlement_rows, *application_rows]
    account_ids = {
        source.funding_account_id,
        *(o.receivable_account_id for o in obligations),
        *(origin.liability_account_id for _, _, origin in allocation_rows if origin is not None),
    }
    participant_ids = {
        *(o.participant_id for o in obligations),
    }
    if isinstance(draft, AdvanceCorrectionDraftV1):
        account_ids.add(draft.funding_account_id)
        participant_ids.update(share.participant_id for share in draft.participant_shares)
    if lock:
        # Same order as settlements and manual Finance: Accounts, then Participants.
        # The source lock serializes corrections after all shared financial locks.
        for id in sorted(account_ids):
            await get_finance_account_for_update(session, ledger_id=ledger_id, account_id=id)
        for id in sorted(participant_ids):
            await session.scalar(
                select(FinanceParticipant)
                .where(FinanceParticipant.id == id, FinanceParticipant.ledger_id == ledger_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        await session.scalar(
            select(FinanceAdvance.id).where(FinanceAdvance.id == source.id).with_for_update()
        )
        settlement_ids = {settlement.id for _, settlement, _ in allocation_rows}
        if cancel_intent:
            settlement_ids.update(
                origin.settlement_id for _, _, origin in allocation_rows if origin is not None
            )
        for settlement_id in sorted(settlement_ids):
            await session.scalar(
                select(FinanceSettlement.id)
                .where(FinanceSettlement.id == settlement_id)
                .with_for_update()
            )
        source = await _source(session, ledger_id, draft.advance_id)
        obligations = await _obligations(session, source.id)
        obligation_ids = [o.id for o in obligations]
        settlement_rows = await _settlement_rows(session, obligation_ids)
        application_rows = await _application_rows(session, obligation_ids)
        allocation_rows = [*settlement_rows, *application_rows]
        if (
            source.funding_account_id not in account_ids
            or any(
                o.receivable_account_id not in account_ids
                or o.participant_id not in participant_ids
                for o in obligations
            )
            or any(
                origin is not None and origin.liability_account_id not in account_ids
                for _, _, origin in allocation_rows
            )
            or not {s.id for _, s, _ in allocation_rows}.issubset(settlement_ids)
        ):
            raise problem(
                409,
                "finance_advance_correction_preview_stale",
                "Advance changed. Refresh the complete preview.",
            )
    if source.cancelled:
        raise problem(
            409,
            "finance_advance_correction_ineligible",
            "This Advance is already cancelled.",
        )
    attribution = (
        draft.debtor_attribution if isinstance(draft, AdvanceAttributionCorrectionDraft) else None
    )
    before = await inspect_advance(
        session, owner_id=owner_id, ledger_id=ledger_id, advance_id=source.id
    )
    if isinstance(draft, AdvanceDateCorrectionDraft):
        if draft.corrected_transaction_date == source.transaction_date:
            if lock:
                raise problem(
                    409,
                    "finance_advance_correction_preview_stale",
                    "Advance changed. Refresh the complete preview.",
                )
            raise problem(422, "validation_error", "Enter a different Advance date.")
        draft = AdvanceCorrectionDraftV1.model_validate(
            {
                "advanceId": source.id,
                "reason": draft.reason,
                "transactionDate": draft.corrected_transaction_date.isoformat(),
                "fundingAccountId": source.funding_account_id,
                "amount": before.amount.model_dump(),
                "ownerShare": before.owner_share.model_dump(),
                "participantShares": [
                    {
                        "participantId": o.participant_id,
                        "amount": money_response(o.principal, o.currency).model_dump(),
                    }
                    for o in obligations
                    if o.principal > 0
                ],
                "note": source.note,
            }
        )
    if isinstance(draft, AdvanceCancellationDraft):
        funding_account_id = source.funding_account_id
        transaction_date = source.transaction_date
        amount = owner_share = Decimal(0)
        currency = before.amount.currency
        shares: dict[UUID, Decimal] = {}
        note = source.note
    else:
        funding_account_id = draft.funding_account_id
        transaction_date = draft.transaction_date
        amount = Decimal(draft.amount.amount)
        owner_share = Decimal(draft.owner_share.amount)
        currency = draft.amount.currency
        shares = {s.participant_id: Decimal(s.amount.amount) for s in draft.participant_shares}
        note = draft.note
    date_changed = transaction_date != source.transaction_date
    before_obligations = (
        before.obligations if isinstance(before, SharedAdvanceResponse) else [before.obligation]
    )
    unchanged_facts = (
        funding_account_id == source.funding_account_id
        and amount == Decimal(before.amount.amount)
        and owner_share == source.owner_share
        and note == source.note
        and shares == {o.participant_id: o.principal for o in obligations if o.principal > 0}
    )
    if (
        before.has_confirmed_allocations
        and not attribution
        and (
            (date_changed and not unchanged_facts)
            or any(id not in {o.participant_id for o in obligations} for id in shares)
        )
    ):
        raise problem(
            409,
            "finance_advance_correction_ineligible",
            "Correct the date separately after settlement. "
            "New debtors require an attribution Correction.",
        )
    if currency != before.amount.currency:
        raise problem(422, "validation_error", "A Correction cannot change the Advance currency.")
    balances = {}
    for id in sorted(account_ids):
        balance = await get_finance_account_balance(session, ledger_id=ledger_id, account_id=id)
        if balance is None:
            raise problem(404, "finance_account_not_found", "Correction Account was not found.")
        balances[id] = balance
    await require_unmanaged_accounts(session, [funding_account_id])
    funding = balances[funding_account_id].account
    if funding.currency != currency or transaction_date < funding.tracking_start_date:
        raise problem(
            422, "validation_error", "Funding currency/date is invalid for the corrected Account."
        )
    if funding.status != "active" and not (attribution or cancel_intent):
        raise problem(409, "finance_account_archived", "Corrected funding Account is archived.")
    participants = (
        await session.scalars(
            select(FinanceParticipant)
            .where(
                FinanceParticipant.id.in_(participant_ids),
                FinanceParticipant.ledger_id == ledger_id,
            )
            .order_by(FinanceParticipant.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(participants) != len(participant_ids):
        raise problem(404, "finance_participant_not_found", "Correction Participant was not found.")
    old_participants = {o.participant_id for o in obligations}
    if any(
        p.status != "active"
        and p.id in shares
        and p.id not in {o.participant_id for o in obligations if o.principal > 0}
        for p in participants
    ):
        raise problem(
            409, "finance_participant_archived", "New attribution requires an active Participant."
        )
    existing = {o.participant_id: o for o in obligations}
    if attribution:
        original = attribution.original_participant_id
        corrected = attribution.corrected_participant_id
        if any(p.id == corrected and p.status != "active" for p in participants):
            raise problem(
                409,
                "finance_participant_archived",
                "New attribution requires an active Participant.",
            )
        original_shares = {o.participant_id: o.principal for o in obligations}
        changes = {
            id: subtract(shares.get(id, Decimal(0)), original_shares.get(id, Decimal(0)))
            for id in original_shares.keys() | shares.keys()
        }
        changes = {id: delta for id, delta in changes.items() if delta}
        if (
            not before.has_confirmed_allocations
            or original == corrected
            or changes.keys() != {original, corrected}
            or changes[original] >= 0
            or changes[corrected] != subtract(Decimal(0), changes[original])
            or funding_account_id != source.funding_account_id
            or amount != Decimal(before.amount.amount)
            or owner_share != source.owner_share
            or transaction_date != source.transaction_date
            or note != source.note
        ):
            raise problem(
                409,
                "finance_advance_correction_ineligible",
                "Move an attributed share between two Participants on an allocated Advance "
                "without changing other original facts.",
            )
    previous = {o.id: o for o in before_obligations}
    returns_by_origin = await credit_returns_by_origin(
        session,
        ledger_id,
        {
            origin.settlement_id
            for _, settlement, origin in allocation_rows
            # A released cash Allocation can point to a receipt whose owner was corrected.
            if origin is not None and settlement.participant_id in participant_ids
        },
    )
    if (
        returns_by_origin
        and funding_account_id != source.funding_account_id
        and (
            amount != Decimal(before.amount.amount)
            or owner_share != source.owner_share
            or shares != {o.participant_id: o.principal for o in obligations if o.principal > 0}
            or note != source.note
        )
    ):
        raise problem(
            409,
            "finance_advance_correction_ineligible",
            "Correct the funding Account separately from other Advance facts "
            "when associated Credit has been returned.",
        )
    origins = {
        origin.settlement_id: origin
        for participant_id in sorted(
            participant_ids
            if cancel_intent or date_changed or attribution or application_rows or returns_by_origin
            else ()
        )
        for origin in await credit_origins(session, ledger_id, participant_id)
        if origin.amount.currency == currency
    }
    revision = (
        await session.scalar(
            select(func.coalesce(func.max(FinanceAdvanceCorrection.revision), 0)).where(
                FinanceAdvanceCorrection.advance_id == source.id
            )
        )
    ) or 0
    paid_after = {o.id: Decimal(previous[o.id].cash_paid.amount) for o in obligations}
    forgiven_after = {o.id: Decimal(previous[o.id].forgiven.amount) for o in obligations}
    applied_after = {o.id: Decimal(previous[o.id].credit_applied.amount) for o in obligations}
    # Unpaid debt absorbs the reduction until corrected principal falls below resolved debt.
    excess_resolution = {
        o.id: max(
            Decimal(0),
            subtract(
                _add(_add(paid_after[o.id], applied_after[o.id]), forgiven_after[o.id]),
                shares.get(o.participant_id, Decimal(0)),
            ),
        )
        for o in obligations
    }
    restatements: list[CorrectionForgivenessRestatement] = []
    for forgiveness, settlement, _ in settlement_rows:
        if forgiveness.kind != "forgiveness":
            continue
        id = forgiveness.obligation_id
        forgiven = (
            forgiveness.effective_forgiven
            if forgiveness.effective_forgiven is not None
            else forgiveness.forgiven
        )
        invalid = date_changed and transaction_date > settlement.transaction_date
        reduction = forgiven if invalid else min(excess_resolution[id], forgiven)
        if reduction <= 0:
            continue
        assert forgiveness.transaction_id is not None
        if not invalid:
            excess_resolution[id] = subtract(excess_resolution[id], reduction)
        forgiven_after[id] = subtract(forgiven_after[id], reduction)
        restatements.append(
            CorrectionForgivenessRestatement(
                settlementId=settlement.id,
                confirmationOrder=settlement.confirmation_order,
                transactionDate=settlement.transaction_date,
                obligationId=id,
                position=forgiveness.position,
                expenseTransactionId=forgiveness.transaction_id,
                originalForgiven=money_response(forgiveness.forgiven, currency),
                forgivenBefore=money_response(forgiven, currency),
                forgivenAfter=money_response(subtract(forgiven, reduction), currency),
            )
        )
    surplus_by_receipt: dict[UUID, PreservedSurplusIncome] = {}
    if cancel_intent:
        income_rows = (
            await session.execute(
                select(FinanceSettlementIncome, FinanceTransaction)
                .join(
                    FinanceTransaction,
                    FinanceTransaction.id == FinanceSettlementIncome.transaction_id,
                )
                .where(
                    FinanceSettlementIncome.settlement_id.in_(
                        {settlement.id for _, settlement, _ in settlement_rows}
                    )
                )
            )
        ).all()
        for income, transaction in income_rows:
            category_ids = await session.scalars(
                select(FinanceCategoryAllocation.category_id)
                .where(
                    FinanceCategoryAllocation.transaction_id == transaction.id,
                    FinanceCategoryAllocation.category_id.is_not(None),
                )
                .order_by(FinanceCategoryAllocation.category_id)
            )
            surplus_by_receipt[income.settlement_id] = PreservedSurplusIncome(
                transactionId=transaction.id,
                transactionDate=transaction.transaction_date,
                amount=money_response(income.amount, currency),
                categoryIds=[category for category in category_ids if category is not None],
            )
    credit_after: dict[UUID, Decimal] = {}
    releases: list[CorrectionCashRelease] = []
    applications: list[CorrectionCreditApplication] = []
    for allocation, settlement, origin in sorted(
        allocation_rows,
        key=lambda row: (row[1].confirmation_order, row[0].position, row[1].id),
        reverse=True,
    ):
        id = allocation.obligation_id
        receivable = previous[id].receivable_account_id
        invalid = date_changed and transaction_date > settlement.transaction_date
        if isinstance(allocation, FinanceCreditApplicationAllocation):
            assert origin is not None
            receipt = origins[origin.settlement_id]
            applied = allocation.applied
            restored = applied if invalid else min(excess_resolution[id], applied)
            if not invalid:
                excess_resolution[id] = subtract(excess_resolution[id], restored)
            applied_after[id] = subtract(applied_after[id], restored)
            effect = None
            if restored > 0:
                effect = _allocation_transfer(
                    uuid5(
                        source.id,
                        f"credit-restoration:{revision + 1}:{settlement.id}:{allocation.position}",
                    ),
                    settlement,
                    receipt.liability_account_id,
                    receivable,
                    restored,
                )
            applications.append(
                CorrectionCreditApplication(
                    settlementId=settlement.id,
                    confirmationOrder=settlement.confirmation_order,
                    transactionDate=settlement.transaction_date,
                    obligationId=id,
                    position=allocation.position,
                    applicationTransactionId=allocation.transaction_id,
                    origin=receipt,
                    originalApplied=money_response(allocation.amount, currency),
                    appliedBefore=money_response(applied, currency),
                    appliedAfter=money_response(subtract(applied, restored), currency),
                    restored=money_response(restored, currency),
                    financialEffect=effect,
                )
            )
            continue
        if allocation.kind != "cash":
            continue
        cash = (
            allocation.effective_cash_paid
            if allocation.effective_cash_paid is not None
            else allocation.cash_paid
        )
        released = cash if invalid else min(excess_resolution[id], cash)
        if released <= 0:
            continue
        if (
            origin is not None
            and not date_changed
            and not attribution
            and not cancel_intent
            and settlement.id not in credit_after
            and settlement.id not in returns_by_origin
            and await session.scalar(
                select(FinanceCreditApplicationAllocation.settlement_id)
                .where(FinanceCreditApplicationAllocation.origin_settlement_id == settlement.id)
                .limit(1)
            )
            is not None
        ):
            raise problem(
                409,
                "finance_advance_correction_ineligible",
                "Applied receipt Credit requires a coordinated Correction.",
            )
        if not invalid:
            excess_resolution[id] = subtract(excess_resolution[id], released)
        paid_after[id] = subtract(paid_after[id], released)
        prior_credit = credit_after.get(
            settlement.id,
            (origin.effective_amount if origin.effective_amount is not None else origin.amount)
            if origin
            else Decimal(0),
        )
        new_credit = _add(prior_credit, released)
        credit_after[settlement.id] = new_credit
        credit_account_id = (
            origin.liability_account_id
            if origin
            else uuid5(settlement.id, "correction-credit-account")
        )
        transaction_id = uuid5(
            source.id, f"cash-release:{revision + 1}:{settlement.id}:{allocation.position}"
        )
        effect = _allocation_transfer(
            transaction_id, settlement, credit_account_id, receivable, released
        )
        releases.append(
            CorrectionCashRelease(
                settlementId=settlement.id,
                confirmationOrder=settlement.confirmation_order,
                confirmedAt=settlement.confirmed_at,
                transactionDate=settlement.transaction_date,
                receiptAmount=money_response(
                    settlement.effective_cash_amount
                    if settlement.effective_cash_amount is not None
                    else settlement.amount,
                    currency,
                ),
                payerParticipantId=settlement.participant_id
                if attribution or cancel_intent
                else None,
                receivingAccountId=settlement.receiving_account_id if cancel_intent else None,
                preservedSurplusIncome=surplus_by_receipt.get(settlement.id),
                obligationId=allocation.obligation_id,
                position=allocation.position,
                cashBefore=money_response(cash, currency),
                cashAfter=money_response(subtract(cash, released), currency),
                released=money_response(released, currency),
                creditAccountId=credit_account_id,
                creditBefore=money_response(prior_credit, currency),
                creditAfter=money_response(new_credit, currency),
                financialEffect=effect,
            )
        )
    if any(excess_resolution.values()):
        raise RuntimeError("Settlement Allocations do not reconcile with the Advance")
    projected = []
    for id in sorted(old_participants | shares.keys()):
        old = existing.get(id)
        principal = shares.get(id, Decimal(0))
        cash_paid = paid_after.get(old.id, Decimal(0)) if old else Decimal(0)
        forgiven = forgiven_after.get(old.id, Decimal(0)) if old else Decimal(0)
        applied = applied_after.get(old.id, Decimal(0)) if old else Decimal(0)
        projected.append(
            ObligationResponse(
                id=old.id if old else uuid5(source.id, f"obligation:{id}"),
                ledgerId=ledger_id,
                advanceId=source.id,
                participantId=id,
                sourceDate=transaction_date,
                receivableAccountId=old.receivable_account_id
                if old
                else uuid5(source.id, f"receivable:{id}"),
                principal=money_response(principal, currency),
                remaining=money_response(
                    subtract(subtract(subtract(principal, cash_paid), forgiven), applied), currency
                ),
                cashPaid=money_response(cash_paid, currency),
                forgiven=money_response(forgiven, currency),
                creditApplied=money_response(applied, currency),
            )
        )
    effects_before = await _effects(session, source)
    effects_after: list[CorrectionFinancialEffect] = []
    for o in projected:
        if Decimal(o.principal.amount) == 0:
            continue
        id = source.transaction_id if not effects_after else uuid5(source.id, f"transfer:{o.id}")
        delta = Decimal(o.principal.amount)
        effects_after.append(
            CorrectionFinancialEffect(
                transactionId=id,
                kind="internalTransfer",
                transactionDate=transaction_date,
                note=note,
                movements=[
                    CorrectionMovement(
                        accountId=funding_account_id,
                        amount=money_response(
                            subtract(Decimal(0), delta) if funding.nature == "asset" else delta,
                            currency,
                        ),
                        role="source",
                    ),
                    CorrectionMovement(
                        accountId=o.receivable_account_id, amount=o.principal, role="destination"
                    ),
                ],
                ownerExpense=money_response(Decimal(0), currency),
            )
        )
    if owner_share > 0:
        id = source.transaction_id if not effects_after else uuid5(source.id, "owner-expense")
        effects_after.append(
            CorrectionFinancialEffect(
                transactionId=id,
                kind="expense",
                transactionDate=transaction_date,
                note=note,
                movements=[
                    CorrectionMovement(
                        accountId=funding_account_id,
                        amount=money_response(
                            subtract(Decimal(0), owner_share)
                            if funding.nature == "asset"
                            else owner_share,
                            currency,
                        ),
                        role="primary",
                    )
                ],
                ownerExpense=money_response(owner_share, currency),
            )
        )
    after = SharedAdvanceResponse(
        id=source.id,
        ledgerId=ledger_id,
        fundingAccountId=funding_account_id,
        transactionDate=transaction_date,
        originalTransactionDate=source.original_transaction_date
        or (source.transaction_date if date_changed else None),
        note=note,
        confirmedAt=source.confirmed_at,
        amount=money_response(amount, currency),
        ownerShare=money_response(owner_share, currency),
        hasConfirmedAllocations=before.has_confirmed_allocations,
        cancelled=True if cancel_intent is not None else None,
        obligations=projected,
        transactionIds=sorted(e.transaction_id for e in effects_after),
    )
    deltas: dict[UUID, Decimal] = {id: Decimal(0) for id in account_ids}
    for sign, effects in ((-1, effects_before), (1, effects_after)):
        for effect in effects:
            for m in effect.movements:
                value = Decimal(m.amount.amount)
                deltas[m.account_id] = subtract(
                    deltas.get(m.account_id, Decimal(0)),
                    value if sign == -1 else subtract(Decimal(0), value),
                )
    for restatement in restatements:
        id = previous[restatement.obligation_id].receivable_account_id
        deltas[id] = _add(
            deltas[id],
            subtract(
                Decimal(restatement.forgiven_before.amount),
                Decimal(restatement.forgiven_after.amount),
            ),
        )
    allocation_effects = [release.financial_effect for release in releases] + [
        application.financial_effect
        for application in applications
        if application.financial_effect is not None
    ]
    for allocation_effect in allocation_effects:
        for movement in allocation_effect.movements:
            deltas[movement.account_id] = _add(
                deltas.get(movement.account_id, Decimal(0)), Decimal(movement.amount.amount)
            )
    credit_account_ids = {release.credit_account_id for release in releases}
    account_effects = []
    for id in sorted(deltas, key=lambda id: (id != source.funding_account_id, id)):
        balance = balances.get(id)
        value = balance.current_balance if balance else Decimal(0)
        account_effects.append(
            CorrectionAccountEffect(
                accountId=id,
                nature=cast(Literal["asset", "liability"], balance.account.nature)
                if balance
                else "liability"
                if id in credit_account_ids
                else "asset",
                balanceBefore=money_response(value, currency),
                balanceAfter=money_response(
                    subtract(value, subtract(Decimal(0), deltas[id])), currency
                ),
            )
        )
    positions = []
    if cancel_intent or date_changed or attribution or applications or returns_by_origin:
        for obligation in projected:
            participant_id = obligation.participant_id
            debt = Decimal(0)
            credit = Decimal(0)
            for current in await list_participant_obligations(
                session, owner_id=owner_id, ledger_id=ledger_id, participant_id=participant_id
            ):
                if current.remaining.currency == currency:
                    debt = _add(debt, Decimal(current.remaining.amount))
            for receipt in origins.values():
                if receipt.participant_id == participant_id:
                    credit = _add(credit, Decimal(receipt.available.amount))
            debt_after = _add(
                subtract(debt, Decimal(previous[obligation.id].remaining.amount))
                if obligation.id in previous
                else debt,
                Decimal(obligation.remaining.amount),
            )
            available_after = credit
            for release in releases:
                if release.obligation_id == obligation.id:
                    available_after = _add(available_after, Decimal(release.released.amount))
            for application in applications:
                if application.obligation_id == obligation.id:
                    available_after = _add(available_after, Decimal(application.restored.amount))
            positions.append(
                CorrectionParticipantPosition(
                    participantId=participant_id,
                    outstandingReceivablesBefore=money_response(debt, currency),
                    outstandingReceivablesAfter=money_response(debt_after, currency),
                    availableCreditBefore=money_response(credit, currency),
                    availableCreditAfter=money_response(available_after, currency),
                )
            )
    returned_origins: list[CorrectionReturnedCreditOrigin] = []
    applied_origins: list[CorrectionReturnedCreditOrigin] = []
    origin_ids = set(returns_by_origin)
    if cancel_intent or date_changed or attribution:
        origin_ids.update(
            a.origin.settlement_id for a in applications if Decimal(a.restored.amount)
        )
        origin_ids.update(credit_after.keys() & origins.keys())
    if origin_ids:
        application_changes = {(a.settlement_id, a.position): a for a in applications}
        origin_applications = await credit_applications_by_origin(session, origin_ids)
        receipts = await session.scalars(
            select(FinanceSettlement)
            .where(FinanceSettlement.id.in_(origin_ids))
            .order_by(FinanceSettlement.confirmation_order, FinanceSettlement.id)
            .execution_options(populate_existing=True)
        )
        for receipt_row in receipts:
            origin_view = origins[receipt_row.id]
            prior_retained = Decimal(origin_view.amount.amount)
            retained = credit_after.get(receipt_row.id, prior_retained)
            available = _add(
                Decimal(origin_view.available.amount), subtract(retained, prior_retained)
            )
            impacts = []
            for allocation, settlement in origin_applications.get(receipt_row.id, []):
                change = application_changes.get((settlement.id, allocation.position))
                restored_money = change.restored if change else money_response(Decimal(0), currency)
                available = _add(available, Decimal(restored_money.amount))
                impacts.append(
                    ReceiptCreditApplication(
                        settlementId=settlement.id,
                        confirmationOrder=settlement.confirmation_order,
                        transactionDate=settlement.transaction_date,
                        obligationId=allocation.obligation_id,
                        position=allocation.position,
                        applicationTransactionId=allocation.transaction_id,
                        originalApplied=money_response(allocation.amount, currency),
                        appliedBefore=money_response(allocation.applied, currency),
                        appliedAfter=change.applied_after
                        if change
                        else money_response(allocation.applied, currency),
                        released=restored_money,
                        restatementTransactionId=change.financial_effect.transaction_id
                        if change and change.financial_effect
                        else None,
                    )
                )
            returns = returns_by_origin.get(receipt_row.id, [])
            if available < 0:
                raise problem(
                    409,
                    "finance_advance_correction_ineligible",
                    "The Correction cannot preserve the original receipt backing its Credit use.",
                )
            if not returns and not impacts:
                continue
            (returned_origins if returns else applied_origins).append(
                CorrectionReturnedCreditOrigin(
                    origin=origin_view,
                    receiptAmount=money_response(
                        receipt_row.effective_cash_amount
                        if receipt_row.effective_cash_amount is not None
                        else receipt_row.amount,
                        currency,
                    ),
                    retainedAfter=money_response(retained, currency),
                    availableAfter=money_response(available, currency),
                    applications=impacts,
                    returns=returns,
                )
            )
    if cancel_intent:
        effects_by_account = {effect.account_id: effect for effect in account_effects}
        if any(
            Decimal(effects_by_account[o.receivable_account_id].balance_after.amount) != 0
            for o in projected
        ) or any(
            id in balances and balances[id].current_balance != Decimal(origin.available.amount)
            for origin in origins.values()
            if (id := origin.liability_account_id) in deltas
        ):
            raise problem(
                409,
                "finance_advance_correction_ineligible",
                "The cancellation cannot reconcile the affected receivable or Credit Account.",
            )
    data = {
        "advanceId": source.id,
        "reason": draft.reason,
        "fundingChanged": source.funding_account_id != funding_account_id
        or before.amount != after.amount,
        "before": before,
        "after": after,
        "financialEffectsBefore": effects_before,
        "financialEffectsAfter": effects_after,
        "accountEffects": account_effects,
        "cashReleases": releases,
        "forgivenessRestatements": restatements,
        "creditApplications": applications,
        "participantPositions": positions,
        "returnedCreditOrigins": returned_origins,
        "appliedCreditOrigins": applied_origins,
    }
    if attribution:
        data["debtorAttribution"] = attribution
    if distinct_intent := cancel_intent or date_intent:
        intent = {
            key: value
            for key, value in distinct_intent.canonical().items()
            if key != "previewToken"
        }
    else:
        assert isinstance(draft, AdvanceCorrectionDraftV1)
        intent = AdvanceCorrectionDraftV1.canonical(draft)
    if attribution:
        intent["debtorAttribution"] = attribution.model_dump(mode="json", by_alias=True)
    plan = AdvanceCorrectionPreview.model_validate({"previewToken": "", **data})
    state = {
        "plan": plan.model_dump(mode="json", by_alias=True),
        "intent": intent,
        "revision": revision,
        "accounts": [
            [
                str(id),
                str(b.account.updated_at),
                b.account.status,
                b.account.nature,
                b.account.currency,
                b.account.tracking_start_date.isoformat(),
            ]
            for id, b in sorted(balances.items())
        ],
        "participants": [[str(p.id), str(p.updated_at), p.name, p.status] for p in participants],
        "settlementAllocations": [
            [
                str(settlement.id),
                settlement.confirmation_order,
                str(settlement.confirmed_at),
                str(settlement.transaction_date),
                str(settlement.amount),
                str(allocation.obligation_id),
                allocation.position,
                str(allocation.cash_paid),
                str(allocation.effective_cash_paid),
                str(allocation.transaction_id),
                str(allocation.forgiven),
                str(allocation.effective_forgiven),
                str(origin.liability_account_id) if origin else None,
                str(
                    origin.effective_amount
                    if origin.effective_amount is not None
                    else origin.amount
                )
                if origin
                else None,
            ]
            for allocation, settlement, origin in settlement_rows
        ],
    }
    plan.preview_token = sha256(
        json.dumps(state, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    return plan


async def execute_create_advance_correction(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
    command: AdvanceCorrectionCommandV1
    | AdvanceDateCorrectionCommandV3
    | AdvanceCancellationCommandV4,
) -> UUID:
    plan = await preview_advance_correction(
        session, owner_id=owner_id, ledger_id=ledger_id, draft=command, lock=True
    )
    if plan.preview_token != command.preview_token:
        raise problem(
            409,
            "finance_advance_correction_preview_stale",
            "Correction facts or effects changed. Refresh the complete preview and confirm again.",
        )
    source = await _source(session, ledger_id, command.advance_id)
    old = {o.id: o for o in await _obligations(session, source.id)}
    for o in plan.after.obligations:
        if o.id not in old:
            name = f"Advance receivable {o.id}"
            session.add(
                FinanceAccount(
                    id=o.receivable_account_id,
                    ledger_id=ledger_id,
                    name=name,
                    name_key=name.casefold(),
                    nature="asset",
                    currency=o.principal.currency,
                    opening_balance=Decimal(0),
                    tracking_start_date=o.source_date,
                    status="active",
                )
            )
            await session.flush()
            session.add(
                FinanceObligation(
                    id=o.id,
                    ledger_id=ledger_id,
                    advance_id=source.id,
                    participant_id=o.participant_id,
                    receivable_account_id=o.receivable_account_id,
                    principal=Decimal(o.principal.amount),
                    currency=o.principal.currency,
                )
            )
        else:
            old[o.id].principal = Decimal(o.principal.amount)
            account = await session.get(FinanceAccount, o.receivable_account_id)
            assert account is not None
            account.tracking_start_date = (
                min(account.tracking_start_date, o.source_date)
                if plan.before.has_confirmed_allocations
                else o.source_date
            )
    revision = await session.scalar(
        select(func.coalesce(func.max(FinanceAdvanceCorrection.revision), 0)).where(
            FinanceAdvanceCorrection.advance_id == source.id
        )
    )
    record = FinanceAdvanceCorrection(
        ledger_id=ledger_id,
        advance_id=source.id,
        actor_id=owner_id,
        revision=(revision or 0) + 1,
        plan=plan.model_dump(mode="json", by_alias=True),
    )
    session.add(record)
    await session.flush()
    ids = [e.transaction_id for e in plan.financial_effects_before]
    if plan.after.cancelled:
        source.cancelled = True
        source.owner_share = Decimal(0)
        await session.execute(
            update(FinanceTransaction)
            .where(FinanceTransaction.id.in_(ids))
            .values(cancelled_by_advance_correction_id=record.id)
        )
    else:
        await session.execute(
            delete(FinanceAdvanceTransaction).where(
                FinanceAdvanceTransaction.advance_id == source.id
            )
        )
        await session.execute(
            delete(FinanceCategoryAllocation).where(
                FinanceCategoryAllocation.transaction_id.in_(ids)
            )
        )
        await session.execute(
            delete(FinanceAccountMovement).where(FinanceAccountMovement.transaction_id.in_(ids))
        )
        await session.execute(
            delete(FinanceTransaction).where(
                FinanceTransaction.id.in_(ids), FinanceTransaction.id != source.transaction_id
            )
        )
        source.funding_account_id = plan.after.funding_account_id
        if (
            source.original_transaction_date is None
            and source.transaction_date != plan.after.transaction_date
        ):
            source.original_transaction_date = source.transaction_date
        source.transaction_date = plan.after.transaction_date
        source.note = plan.after.note
        source.owner_share = Decimal(plan.after.owner_share.amount)
        source.command_version = "2"
        for e in plan.financial_effects_after:
            tx = await session.get(FinanceTransaction, e.transaction_id)
            if tx is None:
                tx = FinanceTransaction(id=e.transaction_id, ledger_id=ledger_id)
                session.add(tx)
            tx.kind = "internal_transfer" if e.kind == "internalTransfer" else e.kind
            tx.transaction_date = plan.after.transaction_date
            tx.note = e.note
            await session.flush()
            session.add(
                FinanceAdvanceTransaction(
                    transaction_id=e.transaction_id, ledger_id=ledger_id, advance_id=source.id
                )
            )
            for m in e.movements:
                session.add(
                    FinanceAccountMovement(
                        transaction_id=e.transaction_id,
                        ledger_id=ledger_id,
                        account_id=m.account_id,
                        amount=Decimal(m.amount.amount),
                        currency=m.amount.currency,
                        role=m.role,
                    )
                )
            if e.kind == "expense":
                session.add(
                    FinanceCategoryAllocation(
                        transaction_id=e.transaction_id,
                        ledger_id=ledger_id,
                        category_id=None,
                        amount=Decimal(e.owner_expense.amount),
                        currency=e.owner_expense.currency,
                    )
                )
    for restatement in plan.forgiveness_restatements:
        allocation = await session.get(
            FinanceSettlementAllocation, (restatement.settlement_id, restatement.position)
        )
        assert (
            allocation is not None
            and allocation.transaction_id == restatement.expense_transaction_id
        )
        amount = Decimal(restatement.forgiven_after.amount)
        allocation.effective_forgiven = amount
        if amount == 0:
            # The correction plan retains the original Expense ID.
            allocation.transaction_id = None
            await session.flush()
            if plan.after.cancelled:
                await session.execute(
                    update(FinanceTransaction)
                    .where(FinanceTransaction.id == restatement.expense_transaction_id)
                    .values(cancelled_by_advance_correction_id=record.id)
                )
            else:
                await session.execute(
                    delete(FinanceTransaction).where(
                        FinanceTransaction.id == restatement.expense_transaction_id
                    )
                )
            continue
        movement = await session.scalar(
            select(FinanceAccountMovement).where(
                FinanceAccountMovement.transaction_id == allocation.transaction_id
            )
        )
        category = await session.scalar(
            select(FinanceCategoryAllocation).where(
                FinanceCategoryAllocation.transaction_id == allocation.transaction_id
            )
        )
        assert movement is not None and category is not None
        movement.amount = subtract(Decimal(0), amount)
        category.amount = amount
    for application in plan.credit_applications:
        effect = application.financial_effect
        if effect is None:
            continue
        applied_allocation = await session.get(
            FinanceCreditApplicationAllocation, (application.settlement_id, application.position)
        )
        assert applied_allocation is not None
        applied_allocation.effective_amount = Decimal(application.applied_after.amount)
        await _record_allocation_transfer(session, record, application.settlement_id, effect)
    for release in plan.cash_releases:
        allocation = await session.get(
            FinanceSettlementAllocation, (release.settlement_id, release.position)
        )
        assert allocation is not None and allocation.obligation_id == release.obligation_id
        allocation.effective_cash_paid = Decimal(release.cash_after.amount)
        origin = await session.get(FinanceCreditOrigin, release.settlement_id)
        if origin is None:
            name = f"Participant credit {release.settlement_id}"
            session.add(
                FinanceAccount(
                    id=release.credit_account_id,
                    ledger_id=ledger_id,
                    name=name,
                    name_key=name.casefold(),
                    nature="liability",
                    currency=release.released.currency,
                    opening_balance=Decimal(0),
                    tracking_start_date=release.transaction_date,
                    status="active",
                )
            )
        effect = release.financial_effect
        await _record_allocation_transfer(session, record, release.settlement_id, effect)
        if origin is None:
            session.add(
                FinanceCreditOrigin(
                    settlement_id=release.settlement_id,
                    ledger_id=ledger_id,
                    liability_account_id=release.credit_account_id,
                    transaction_id=effect.transaction_id,
                    amount=Decimal(release.credit_after.amount),
                )
            )
        else:
            origin.effective_amount = Decimal(release.credit_after.amount)
        await session.flush()
    await session.flush()
    effective = await inspect_advance(
        session, owner_id=owner_id, ledger_id=ledger_id, advance_id=source.id
    )
    if effective != plan.after:
        raise RuntimeError("Correction effects did not match the confirmed plan")
    if (
        plan.after.cancelled
        or plan.before.transaction_date != plan.after.transaction_date
        or plan.debtor_attribution
        or plan.credit_applications
        or plan.returned_credit_origins
    ):
        for account_effect in plan.account_effects:
            balance = await get_finance_account_balance(
                session, ledger_id=ledger_id, account_id=account_effect.account_id
            )
            if balance is None or balance.current_balance != Decimal(
                account_effect.balance_after.amount
            ):
                raise RuntimeError("Correction Account effects did not match the confirmed plan")
    await inspect_advance_correction(
        session, owner_id=owner_id, ledger_id=ledger_id, correction_id=record.id
    )
    return record.id


async def _record_allocation_transfer(
    session: AsyncSession,
    correction: FinanceAdvanceCorrection,
    settlement_id: UUID,
    effect: CorrectionFinancialEffect,
) -> None:
    ledger_id = correction.ledger_id
    session.add(
        FinanceTransaction(
            id=effect.transaction_id,
            ledger_id=ledger_id,
            kind="internal_transfer",
            transaction_date=effect.transaction_date,
            note=effect.note,
        )
    )
    await session.flush()
    session.add_all(
        FinanceAccountMovement(
            transaction_id=effect.transaction_id,
            ledger_id=ledger_id,
            account_id=movement.account_id,
            amount=Decimal(movement.amount.amount),
            currency=movement.amount.currency,
            role=movement.role,
        )
        for movement in effect.movements
    )
    session.add(
        FinanceAdvanceCorrectionTransaction(
            transaction_id=effect.transaction_id,
            ledger_id=ledger_id,
            correction_id=correction.id,
            settlement_id=settlement_id,
        )
    )
    await session.flush()


def _response(row: FinanceAdvanceCorrection) -> AdvanceCorrectionResponse:
    return AdvanceCorrectionResponse.model_validate(
        {
            **row.plan,
            "id": row.id,
            "ledgerId": row.ledger_id,
            "actorId": row.actor_id,
            "revision": row.revision,
            "confirmedAt": row.confirmed_at,
        }
    )


async def inspect_advance_correction(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, correction_id: UUID
) -> AdvanceCorrectionResponse:
    await require_advance_ledger(session, owner_id, ledger_id)
    row = await session.scalar(
        select(FinanceAdvanceCorrection).where(
            FinanceAdvanceCorrection.id == correction_id,
            FinanceAdvanceCorrection.ledger_id == ledger_id,
        )
    )
    if row is None:
        raise problem(
            404, "finance_advance_correction_not_found", "Advance Correction was not found."
        )
    return _response(row)


async def list_advance_corrections(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, advance_id: UUID
) -> list[AdvanceCorrectionResponse]:
    await require_advance_ledger(session, owner_id, ledger_id)
    await _source(session, ledger_id, advance_id)
    rows = (
        await session.scalars(
            select(FinanceAdvanceCorrection)
            .where(FinanceAdvanceCorrection.advance_id == advance_id)
            .order_by(FinanceAdvanceCorrection.revision)
        )
    ).all()
    return [_response(row) for row in rows]
