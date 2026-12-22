"""Atomically restate receipt facts and their linked Settlement effects."""

import json
from decimal import Decimal
from hashlib import sha256
from typing import Literal, cast
from uuid import UUID, uuid5

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core_console.modules.finance.advance_correction_models import (
    FinanceAdvanceCorrection,
    FinanceAdvanceCorrectionTransaction,
)
from core_console.modules.finance.advance_correction_schemas import (
    CorrectionAccountEffect,
    CorrectionMovement,
    CorrectionParticipantPosition,
    ReceiptCreditApplication,
)
from core_console.modules.finance.advance_protection import require_unmanaged_accounts
from core_console.modules.finance.advance_schemas import ObligationResponse
from core_console.modules.finance.advances import list_participant_obligations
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
    get_finance_category,
    require_advance_ledger,
)
from core_console.modules.finance.settlement_correction_models import (
    FinanceSettlementCorrection,
    FinanceSettlementCorrectionTransaction,
)
from core_console.modules.finance.settlement_correction_schemas import (
    CorrectionAccountReference,
    CorrectionCashAllocation,
    ReceiptCorrectionFacts,
    ReceiptCreditCorrection,
    ReceiptFinancialEffect,
    ReceivingAccountChange,
    SettlementAccountCorrectionCommandV4,
    SettlementAccountCorrectionDraft,
    SettlementAttributionCorrectionDraft,
    SettlementCorrectionCommandV1,
    SettlementCorrectionDraftV1,
    SettlementCorrectionDraftV2,
    SettlementCorrectionPreview,
    SettlementCorrectionResponse,
    SettlementDateCorrectionCommandV5,
    SettlementDateCorrectionDraft,
)
from core_console.modules.finance.settlement_models import (
    FinanceCreditOrigin,
    FinanceSettlement,
    FinanceSettlementAllocation,
    FinanceSettlementIncome,
)
from core_console.problems import ApplicationProblem


def _add(left: Decimal, right: Decimal) -> Decimal:
    return subtract(left, subtract(Decimal(0), right))


async def _source(
    session: AsyncSession, ledger_id: UUID, id: UUID, *, require_correctable: bool = True
) -> FinanceSettlement:
    row = await session.scalar(
        select(FinanceSettlement)
        .where(FinanceSettlement.id == id, FinanceSettlement.ledger_id == ledger_id)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise problem(404, "finance_settlement_not_found", "Settlement was not found.")
    if require_correctable and (row.action_kind != "standard" or row.cancelled):
        raise problem(
            409,
            "finance_settlement_correction_ineligible",
            "This Settlement no longer supports original-fact Corrections.",
        )
    return row


async def _allocations(session: AsyncSession, id: UUID) -> list[FinanceSettlementAllocation]:
    return list(
        await session.scalars(
            select(FinanceSettlementAllocation)
            .where(FinanceSettlementAllocation.settlement_id == id)
            .order_by(FinanceSettlementAllocation.position)
            .execution_options(populate_existing=True)
        )
    )


async def _facts(session: AsyncSession, source: FinanceSettlement) -> ReceiptCorrectionFacts:
    origin = await session.get(FinanceCreditOrigin, source.id, populate_existing=True)
    income = await session.get(FinanceSettlementIncome, source.id, populate_existing=True)
    category_id = None
    if income is not None:
        category_id = await session.scalar(
            select(FinanceCategoryAllocation.category_id).where(
                FinanceCategoryAllocation.transaction_id == income.transaction_id
            )
        )
    allocations = [
        CorrectionCashAllocation(
            position=a.position,
            obligationId=a.obligation_id,
            originalCashPaid=money_response(a.cash_paid, source.currency),
            cashPaid=money_response(
                a.effective_cash_paid if a.effective_cash_paid is not None else a.cash_paid,
                source.currency,
            ),
            originalForgiven=money_response(a.forgiven, source.currency)
            if a.kind == "forgiveness"
            else None,
            forgiven=money_response(
                a.effective_forgiven if a.effective_forgiven is not None else a.forgiven,
                source.currency,
            )
            if a.kind == "forgiveness"
            else None,
            expenseTransactionId=a.transaction_id if a.kind == "forgiveness" else None,
        )
        for a in await _allocations(session, source.id)
    ]
    retained = (
        (origin.effective_amount if origin.effective_amount is not None else origin.amount)
        if origin
        else Decimal(0)
    )
    surplus = income.amount if income else Decimal(0)
    cash = _add(retained, surplus)
    forgiven = Decimal(0)
    for allocation in allocations:
        cash = _add(cash, Decimal(allocation.cash_paid.amount))
        if allocation.forgiven:
            forgiven = _add(forgiven, Decimal(allocation.forgiven.amount))
    return ReceiptCorrectionFacts(
        amount=money_response(
            cash if source.reason is not None else source.amount, source.currency
        ),
        forgivenessAmount=money_response(forgiven, source.currency)
        if source.reason is not None
        else None,
        allocations=allocations,
        retainedCredit=money_response(retained, source.currency),
        acceptedSurplus=money_response(surplus, source.currency),
        categoryId=category_id,
    )


async def _effect_transaction_ids(session: AsyncSession, settlement_id: UUID) -> set[UUID]:
    ids = {
        a.transaction_id
        for a in await _allocations(session, settlement_id)
        if a.transaction_id is not None
    }
    for row in (
        await session.get(FinanceCreditOrigin, settlement_id, populate_existing=True),
        await session.get(FinanceSettlementIncome, settlement_id, populate_existing=True),
    ):
        if row is not None:
            ids.add(row.transaction_id)
    ids.update(
        await session.scalars(
            select(FinanceSettlementCorrectionTransaction.transaction_id)
            .join(
                FinanceSettlementCorrection,
                FinanceSettlementCorrection.id
                == FinanceSettlementCorrectionTransaction.correction_id,
            )
            .where(FinanceSettlementCorrection.settlement_id == settlement_id)
        )
    )
    ids.update(
        await session.scalars(
            select(FinanceAdvanceCorrectionTransaction.transaction_id).where(
                FinanceAdvanceCorrectionTransaction.settlement_id == settlement_id
            )
        )
    )
    return ids


async def _receipt_movement_accounts(
    session: AsyncSession, settlement_id: UUID, receiving_account_id: UUID
) -> set[UUID]:
    ids = await _effect_transaction_ids(session, settlement_id)
    rows = (
        await session.execute(
            select(FinanceAccountMovement.transaction_id, FinanceAccountMovement.account_id).where(
                FinanceAccountMovement.transaction_id.in_(ids)
            )
        )
    ).all()
    receipt_ids = {tx_id for tx_id, account_id in rows if account_id == receiving_account_id}
    return {account_id for tx_id, account_id in rows if tx_id in receipt_ids}


async def _effects(
    session: AsyncSession, source: FinanceSettlement
) -> list[ReceiptFinancialEffect]:
    return await _read_financial_effects(
        session, await _effect_transaction_ids(session, source.id), source.currency
    )


async def _read_financial_effects(
    session: AsyncSession, ids: set[UUID], currency: str
) -> list[ReceiptFinancialEffect]:
    result = []
    for id in sorted(ids):
        tx = await session.get(FinanceTransaction, id, populate_existing=True)
        assert tx is not None
        if tx.cancelled_by_advance_correction_id or tx.cancelled_by_settlement_correction_id:
            continue
        movements = (
            await session.scalars(
                select(FinanceAccountMovement)
                .where(FinanceAccountMovement.transaction_id == id)
                .order_by(FinanceAccountMovement.account_id)
                .execution_options(populate_existing=True)
            )
        ).all()
        allocation = await session.scalar(
            select(FinanceCategoryAllocation).where(FinanceCategoryAllocation.transaction_id == id)
        )
        result.append(
            ReceiptFinancialEffect(
                transactionId=id,
                kind=cast(
                    Literal["internalTransfer", "income", "expense"],
                    "internalTransfer" if tx.kind == "internal_transfer" else tx.kind,
                ),
                transactionDate=tx.transaction_date,
                note=tx.note,
                movements=[
                    CorrectionMovement(
                        accountId=m.account_id,
                        amount=money_response(m.amount, m.currency),
                        role=cast(Literal["source", "destination", "primary"], m.role),
                    )
                    for m in movements
                ],
                income=money_response(
                    allocation.amount if allocation and tx.kind == "income" else Decimal(0),
                    currency,
                ),
                expense=money_response(allocation.amount, currency)
                if allocation and tx.kind == "expense"
                else None,
                categoryId=allocation.category_id if allocation else None,
            )
        )
    return result


def _transfer(
    source: FinanceSettlement,
    id: UUID,
    account_id: UUID,
    delta: Decimal,
    receiving: FinanceAccount,
    *,
    credit: bool = False,
) -> ReceiptFinancialEffect:
    # These are corrections to the original-date receipt, never new cash returns.
    # Positive cash resolves a receivable; positive retained cash creates a Liability.
    assert source.receiving_account_id is not None
    cash = delta if receiving.nature == "asset" else subtract(Decimal(0), delta)
    managed = delta if credit else subtract(Decimal(0), delta)
    return ReceiptFinancialEffect(
        transactionId=id,
        kind="internalTransfer",
        transactionDate=source.transaction_date,
        note=source.note,
        income=money_response(Decimal(0), source.currency),
        categoryId=None,
        movements=sorted(
            [
                CorrectionMovement(
                    accountId=account_id,
                    amount=money_response(managed, source.currency),
                    role="source" if delta > 0 else "destination",
                ),
                CorrectionMovement(
                    accountId=receiving.id,
                    amount=money_response(cash, source.currency),
                    role="destination" if delta > 0 else "source",
                ),
            ],
            key=lambda m: m.account_id,
        ),
    )


def _release_application(
    id: UUID,
    application: FinanceSettlement,
    liability_id: UUID,
    receivable_id: UUID,
    amount: Decimal,
    *,
    note: str = "Credit application restated by receipt correction",
) -> ReceiptFinancialEffect:
    money = money_response(amount, application.currency)
    return ReceiptFinancialEffect(
        transactionId=id,
        kind="internalTransfer",
        transactionDate=application.transaction_date,
        note=note,
        income=money_response(Decimal(0), application.currency),
        categoryId=None,
        movements=sorted(
            [
                CorrectionMovement(accountId=liability_id, amount=money, role="source"),
                CorrectionMovement(accountId=receivable_id, amount=money, role="destination"),
            ],
            key=lambda m: m.account_id,
        ),
    )


def _correct_allocations(
    source: FinanceSettlement,
    before: ReceiptCorrectionFacts,
    scoped: list[ObligationResponse],
    cash: Decimal,
    forgiveness: Decimal,
) -> list[CorrectionCashAllocation]:
    zero = Decimal(0)
    currency = source.currency
    paid = {o.id: zero for o in scoped}
    forgiven = dict(paid)
    for a in before.allocations:
        if a.obligation_id not in paid:
            continue
        if a.forgiven is None:
            paid[a.obligation_id] = Decimal(a.cash_paid.amount)
        else:
            forgiven[a.obligation_id] = Decimal(a.forgiven.amount)
    capacity = {
        o.id: _add(Decimal(o.remaining.amount), _add(paid[o.id], forgiven[o.id])) for o in scoped
    }
    total_paid = zero
    for value in paid.values():
        total_paid = _add(total_paid, value)
    if cash < total_paid:
        release = subtract(total_paid, cash)
        for a in reversed(before.allocations):
            if a.forgiven is None and a.obligation_id in paid:
                removed = min(release, paid[a.obligation_id])
                paid[a.obligation_id] = subtract(paid[a.obligation_id], removed)
                release = subtract(release, removed)
    elif cash > Decimal(before.amount.amount):
        left = subtract(cash, Decimal(before.amount.amount))
        for o in scoped:
            extra = min(left, subtract(capacity[o.id], paid[o.id]))
            paid[o.id] = _add(paid[o.id], extra)
            left = subtract(left, extra)

    remaining = {id: subtract(value, paid[id]) for id, value in capacity.items()}
    total_forgiven = zero
    for id, value in forgiven.items():
        forgiven[id] = min(value, remaining[id])
        total_forgiven = _add(total_forgiven, forgiven[id])
    if forgiveness < total_forgiven:
        release = subtract(total_forgiven, forgiveness)
        for a in reversed(before.allocations):
            if a.forgiven is not None and a.obligation_id in forgiven:
                removed = min(release, forgiven[a.obligation_id])
                forgiven[a.obligation_id] = subtract(forgiven[a.obligation_id], removed)
                release = subtract(release, removed)
    else:
        left = subtract(forgiveness, total_forgiven)
        for o in scoped:
            extra = min(left, subtract(remaining[o.id], forgiven[o.id]))
            forgiven[o.id] = _add(forgiven[o.id], extra)
            left = subtract(left, extra)
        if left:
            raise problem(
                422,
                "validation_error",
                "Corrected forgiveness exceeds debt in the original selected scope after cash.",
            )

    result = []
    seen = set()
    for a in before.allocations:
        is_forgiveness = a.forgiven is not None
        seen.add((a.obligation_id, is_forgiveness))
        if a.obligation_id not in paid:
            result.append(a)
            continue
        result.append(
            a.model_copy(
                update={
                    "forgiven" if is_forgiveness else "cash_paid": money_response(
                        (forgiven if is_forgiveness else paid)[a.obligation_id], currency
                    )
                }
            )
        )
    # Existing positions remain immutable. New slots are confirmed by this Correction.
    for values, is_forgiveness in ((paid, False), (forgiven, True)):
        for id, value in values.items():
            if value and (id, is_forgiveness) not in seen:
                result.append(
                    CorrectionCashAllocation(
                        position=len(result) + 1,
                        obligationId=id,
                        originalCashPaid=money_response(zero, currency),
                        cashPaid=money_response(zero if is_forgiveness else value, currency),
                        originalForgiven=money_response(zero, currency) if is_forgiveness else None,
                        forgiven=money_response(value, currency) if is_forgiveness else None,
                    )
                )
    return result


async def preview_settlement_correction(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
    draft: SettlementCorrectionDraftV1
    | SettlementAccountCorrectionDraft
    | SettlementDateCorrectionDraft,
    lock: bool = False,
) -> SettlementCorrectionPreview:
    await require_advance_ledger(session, owner_id, ledger_id)
    source = await _source(session, ledger_id, draft.settlement_id)
    if isinstance(draft, SettlementAccountCorrectionDraft):
        return await _preview_receiving_account(session, source, owner_id, draft, lock=lock)
    date_intent = draft if isinstance(draft, SettlementDateCorrectionDraft) else None
    transaction_date = (
        date_intent.corrected_transaction_date if date_intent else source.transaction_date
    )
    receiving_account_id = source.receiving_account_id
    attributed_to = (
        draft.corrected_participant_id
        if isinstance(draft, SettlementAttributionCorrectionDraft)
        else None
    )
    original_scope_owner = source.original_participant_id or source.participant_id
    source_participant_id = source.participant_id
    has_forgiveness = (
        source.reason is not None
        if attributed_to or date_intent
        else isinstance(draft, SettlementCorrectionDraftV2)
    )
    if has_forgiveness != (source.reason is not None):
        raise problem(
            409,
            "finance_settlement_correction_ineligible",
            "Use the Correction command for the original Settlement kind.",
        )
    rows = await _allocations(session, source.id)
    origin = await session.get(FinanceCreditOrigin, source.id, populate_existing=True)
    # The Obligation read must include any debt discovered through a Credit application.
    applications = (
        (await credit_applications_by_origin(session, {source.id})).get(source.id, [])
        if origin
        else []
    )
    if attributed_to or source.original_participant_id:
        applications = [(a, settlement) for a, settlement in applications if a.applied > 0]

    async def read_obligations() -> dict[UUID, ObligationResponse]:
        return {
            o.id: o
            for id in sorted({original_scope_owner, source_participant_id})
            for o in await list_participant_obligations(
                session, owner_id=owner_id, ledger_id=ledger_id, participant_id=id
            )
        }

    obligations = await read_obligations()
    scope = (
        set(source.selected_obligation_ids or ())
        if has_forgiveness
        else {a.obligation_id for a in rows}
    )
    if has_forgiveness and (
        not scope
        or not {a.obligation_id for a in rows} <= scope
        or any(
            id not in obligations or obligations[id].principal.currency != source.currency
            for id in scope
        )
    ):
        raise problem(
            409,
            "finance_settlement_correction_ineligible",
            "The original selected scope cannot be established from the confirmed Settlement.",
        )
    account_ids = {obligations[id].receivable_account_id for id in scope}
    account_ids.update(obligations[a.obligation_id].receivable_account_id for a, _ in applications)
    if source.receiving_account_id is not None:
        account_ids.add(source.receiving_account_id)
    if origin:
        account_ids.add(origin.liability_account_id)
    if date_intent:
        account_ids.update(
            m.account_id for effect in await _effects(session, source) for m in effect.movements
        )
    if lock:
        for id in sorted(account_ids):
            await get_finance_account_for_update(session, ledger_id=ledger_id, account_id=id)
    participant_query = (
        select(FinanceParticipant)
        .where(
            FinanceParticipant.ledger_id == ledger_id,
            FinanceParticipant.id.in_({source_participant_id, attributed_to} - {None}),
        )
        .order_by(FinanceParticipant.id)
        .execution_options(populate_existing=True)
    )
    participants = {
        p.id: p
        for p in await session.scalars(
            participant_query.with_for_update() if lock else participant_query
        )
    }
    participant = participants[source_participant_id]
    if lock:
        await session.scalar(
            select(FinanceSettlement.id).where(FinanceSettlement.id == source.id).with_for_update()
        )
        source = await _source(session, ledger_id, draft.settlement_id)
        origin = await session.get(FinanceCreditOrigin, source.id, populate_existing=True)
        if (
            source.participant_id != source_participant_id
            or source.receiving_account_id != receiving_account_id
            or (origin and origin.liability_account_id not in account_ids)
        ):
            raise problem(
                409,
                "finance_settlement_correction_preview_stale",
                "Receipt credit changed. Refresh the complete preview.",
            )
        obligations = await read_obligations()
        applications = (
            (await credit_applications_by_origin(session, {source.id})).get(source.id, [])
            if origin
            else []
        )
        if attributed_to or source.original_participant_id:
            applications = [(a, settlement) for a, settlement in applications if a.applied > 0]
        rows = await _allocations(session, source.id)
        if any(
            obligations[row.obligation_id].receivable_account_id not in account_ids for row in rows
        ):
            raise problem(
                409,
                "finance_settlement_correction_preview_stale",
                "Receipt Allocations changed. Refresh the complete preview.",
            )
        if any(
            obligations[a.obligation_id].receivable_account_id not in account_ids
            for a, _ in applications
        ):
            raise problem(
                409,
                "finance_settlement_correction_preview_stale",
                "Receipt Credit applications changed. Refresh the complete preview.",
            )
    if date_intent is None:
        transaction_date = source.transaction_date
    credits = (
        await credit_origins(session, ledger_id, source.participant_id)
        if origin or date_intent or attributed_to
        else []
    )
    credit_source = next((credit for credit in credits if credit.settlement_id == source.id), None)
    returns = (
        (await credit_returns_by_origin(session, ledger_id, {source.id})).get(source.id, [])
        if credit_source and credit_source.has_returned_credit
        else []
    )
    if not returns:
        applications = [(a, settlement) for a, settlement in applications if a.applied > 0]
    currency = source.currency
    if isinstance(draft, SettlementCorrectionDraftV1) and draft.amount.currency != currency:
        raise problem(422, "validation_error", "A Correction cannot change the receipt currency.")
    before = await _facts(session, source)
    if attributed_to and attributed_to not in participants:
        raise problem(404, "finance_participant_not_found", "Corrected Participant was not found.")
    consumed = Decimal(0)
    for allocation, _ in applications:
        consumed = _add(consumed, allocation.applied)
    returned = Decimal(0)
    for fragment in returns:
        returned = _add(returned, Decimal(fragment.origin_amount.amount))
    if credit_source and (
        credit_source.amount != before.retained_credit
        or Decimal(credit_source.available.amount)
        != subtract(subtract(Decimal(before.retained_credit.amount), consumed), returned)
    ):
        raise problem(
            409,
            "finance_settlement_correction_preview_stale",
            "Receipt Credit changed. Refresh the complete preview.",
        )
    untouched: dict[UUID, ObligationResponse] = {}
    if date_intent or attributed_to or source.original_participant_id:
        scoped = [
            obligations[id] for id in dict.fromkeys(a.obligation_id for a in before.allocations)
        ]
    elif source.selected_allocation_order is not None:
        scoped = [obligations[id] for id in source.selected_allocation_order]
    elif has_forgiveness:
        # The original positive Allocations prove the FIFO prefix. Any untouched
        # suffix can use its original Advance keys only when those keys stayed fixed.
        original = dict.fromkeys(
            a.obligation_id
            for a in before.allocations
            if Decimal(a.original_cash_paid.amount)
            or (a.original_forgiven and Decimal(a.original_forgiven.amount))
        )
        untouched = {id: o for id, o in obligations.items() if id in scope and id not in original}
        scoped = [*[obligations[id] for id in original], *untouched.values()]
    else:
        scoped = [obligations[a.obligation_id] for a in before.allocations]
    eligible = [o for o in scoped if o.source_date <= transaction_date]
    category_id = draft.category_id if isinstance(draft, SettlementCorrectionDraftV1) else None
    category = (
        await get_finance_category(
            session, ledger_id=ledger_id, category_id=category_id, for_update=lock
        )
        if category_id is not None
        else None
    )
    revision = (
        await session.scalar(
            select(func.coalesce(func.max(FinanceSettlementCorrection.revision), 0)).where(
                FinanceSettlementCorrection.settlement_id == source.id
            )
        )
    ) or 0
    effects_before = await _effects(session, source)
    # Retained release effects can still reference receivables with no effective application.
    effect_account_ids = {m.account_id for effect in effects_before for m in effect.movements}
    if date_intent and lock and not effect_account_ids <= account_ids:
        raise _stale_receipt()
    account_ids.update(effect_account_ids)
    balances = {}
    for id in sorted(account_ids):
        balance = await get_finance_account_balance(session, ledger_id=ledger_id, account_id=id)
        assert balance is not None
        balances[id] = balance
    receiving = (
        balances[source.receiving_account_id].account if source.receiving_account_id else None
    )
    affected = {o.id: o for o in scoped}
    affected.update((a.obligation_id, obligations[a.obligation_id]) for a, _ in applications)
    state = {
        "ledgerId": str(ledger_id),
        "intent": {k: v for k, v in draft.canonical().items() if k != "previewToken"}
        if isinstance(draft, SettlementDateCorrectionDraft)
        else SettlementCorrectionDraftV2.canonical(draft)
        if isinstance(draft, SettlementCorrectionDraftV2)
        else SettlementCorrectionDraftV1.canonical(draft),
        "revision": revision,
        "receipt": before.model_dump(mode="json", by_alias=True),
        "source": [
            str(source.id),
            str(source.participant_id),
            str(source.receiving_account_id),
            str(source.transaction_date),
            source.note,
            source.confirmation_order,
            [str(id) for id in source.selected_obligation_ids]
            if source.selected_obligation_ids
            else None,
        ],
        "obligations": [o.model_dump(mode="json", by_alias=True) for o in affected.values()],
        "financialEffects": [e.model_dump(mode="json", by_alias=True) for e in effects_before],
        "participant": [str(participant.updated_at), participant.name, participant.status],
        "accounts": [
            [
                str(id),
                str(b.account.updated_at),
                b.account.status,
                b.account.currency,
                b.account.nature,
                str(b.account.tracking_start_date),
                str(b.current_balance),
            ]
            for id, b in sorted(balances.items())
        ],
        "category": [str(category.updated_at), category.name, category.status]
        if category
        else None,
    }
    if isinstance(draft, SettlementAttributionCorrectionDraft):
        state["correctedParticipantId"] = str(draft.corrected_participant_id)
    outstanding_before = available_before = Decimal(0)
    if date_intent or attributed_to or applications or returns:
        for o in obligations.values():
            if o.participant_id == source_participant_id and o.remaining.currency == currency:
                outstanding_before = _add(outstanding_before, Decimal(o.remaining.amount))
        for credit in credits:
            if credit.available.currency == currency:
                available_before = _add(available_before, Decimal(credit.available.amount))
        state["creditApplications"] = [
            [str(s.id), s.confirmation_order, str(s.transaction_date), a.position, str(a.applied)]
            for a, s in applications
        ]
        state["participantPosition"] = [str(outstanding_before), str(available_before)]
    if returns:
        state["creditReturns"] = [r.model_dump(mode="json", by_alias=True) for r in returns]
    target_outstanding = target_available = Decimal(0)
    if attributed_to:
        target = participants[attributed_to]
        for obligation in await list_participant_obligations(
            session, owner_id=owner_id, ledger_id=ledger_id, participant_id=attributed_to
        ):
            if obligation.remaining.currency == currency:
                target_outstanding = _add(target_outstanding, Decimal(obligation.remaining.amount))
        for receipt in await credit_origins(session, ledger_id, attributed_to):
            if receipt.available.currency == currency:
                target_available = _add(target_available, Decimal(receipt.available.amount))
        state["correctedParticipant"] = [
            str(target.updated_at),
            target.name,
            target.status,
            str(target_outstanding),
            str(target_available),
        ]
    token = sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if (
        lock
        and isinstance(draft, (SettlementCorrectionCommandV1, SettlementDateCorrectionCommandV5))
        and token != draft.preview_token
    ):
        raise problem(
            409,
            "finance_settlement_correction_preview_stale",
            "Receipt facts or effects changed. Refresh the complete preview and confirm again.",
        )
    if attributed_to:
        assert isinstance(draft, SettlementAttributionCorrectionDraft)
        if not rows or attributed_to == source.participant_id:
            raise problem(
                409,
                "finance_settlement_correction_ineligible",
                "Choose a different Participant for a Settlement with confirmed Allocations.",
            )
        if participants[attributed_to].status != "active":
            raise problem(
                409,
                "finance_participant_archived",
                "New attribution requires an active Participant.",
            )
        if draft.amount.canonical() != before.amount.model_dump(mode="json"):
            raise problem(
                422,
                "validation_error",
                "An attribution Correction preserves the actual receipt amount.",
            )
        if returns:
            raise problem(
                409,
                "finance_settlement_correction_ineligible",
                "The corrected Participant conflicts with an actual Credit return on this receipt.",
            )
    eligible_ids = {o.id for o in eligible}
    if not (date_intent or attributed_to or source.original_participant_id) and any(
        a.obligation_id not in eligible_ids
        and (Decimal(a.cash_paid.amount) or (a.forgiven and Decimal(a.forgiven.amount)))
        for a in before.allocations
    ):
        raise problem(
            409,
            "finance_settlement_correction_ineligible",
            "An original Allocation is outside the Settlement date eligibility.",
        )
    amount = (
        Decimal(before.amount.amount)
        if not isinstance(draft, SettlementCorrectionDraftV1)
        else Decimal(draft.amount.amount)
    )
    forgiveness = (
        Decimal(draft.forgiveness_amount.amount)
        if isinstance(draft, SettlementCorrectionDraftV2)
        else Decimal(0)
    )
    if receiving is None and amount:
        raise problem(422, "validation_error", "Standalone forgiveness has no cash receipt.")
    if (
        not (date_intent or attributed_to)
        and amount == Decimal(before.amount.amount)
        and forgiveness
        == Decimal(before.forgiveness_amount.amount if before.forgiveness_amount else "0")
    ):
        raise problem(422, "validation_error", "Enter a corrected amount for the original facts.")
    if amount < returned:
        raise problem(
            409,
            "finance_settlement_correction_ineligible",
            "The corrected receipt cannot cover the actual Credit returned from this receipt.",
        )
    cash_budget = amount
    direct_release = Decimal(0)
    if returned and amount < Decimal(before.amount.amount):
        cash_budget = subtract(amount, returned)
        previous_paid = Decimal(0)
        for cash_allocation in before.allocations:
            previous_paid = _add(previous_paid, Decimal(cash_allocation.cash_paid.amount))
        # Only the additional release beyond the ordinary cash reduction backs the return.
        direct_release = max(Decimal(0), subtract(min(previous_paid, amount), cash_budget))
    if date_intent:
        if transaction_date == source.transaction_date:
            raise problem(422, "validation_error", "Enter a different Settlement date.")
        if receiving and transaction_date < receiving.tracking_start_date:
            raise problem(
                422, "validation_error", "Date precedes the receiving Account Tracking Start Date."
            )
        if any(r.transaction_date < transaction_date for r in returns):
            raise problem(
                409,
                "finance_settlement_correction_ineligible",
                "The corrected receipt date would leave an actual Credit Return without backing.",
            )
        if any(s.transaction_date < transaction_date and a.applied for a, s in applications):
            raise problem(
                409,
                "finance_settlement_correction_ineligible",
                "The corrected receipt date would follow an effective Credit Application it backs.",
            )
        zero = money_response(Decimal(0), currency)
        allocations_after = [
            a.model_copy(update={"cash_paid": zero} if a.forgiven is None else {"forgiven": zero})
            if a.obligation_id not in eligible_ids
            else a
            for a in before.allocations
        ]
    elif attributed_to:
        # Only original slots are considered. Attribution cannot substitute another Obligation.
        allocations_after = _correct_allocations(source, before, scoped, Decimal(0), Decimal(0))
    elif source.original_participant_id:
        if forgiveness:
            raise problem(
                409,
                "finance_settlement_correction_ineligible",
                "The confirmed scope does not contain an Obligation for this Participant.",
            )
        allocations_after = before.allocations
    else:
        allocations_after = _correct_allocations(source, before, eligible, cash_budget, forgiveness)
    eligible_untouched = {o.id: o for o in eligible if o.id in untouched}
    if len(eligible_untouched) > 1 and any(
        a.obligation_id in eligible_untouched for a in allocations_after[len(before.allocations) :]
    ):
        corrections = FinanceAdvanceCorrection
        revised_dates = await session.scalar(
            select(corrections.id)
            .where(
                corrections.advance_id.in_(o.advance_id for o in eligible_untouched.values()),
                corrections.plan["before"]["transactionDate"].astext
                != corrections.plan["after"]["transactionDate"].astext,
            )
            .limit(1)
        )
        if revised_dates:
            raise problem(
                409,
                "finance_settlement_correction_ineligible",
                "The original order of selected debt without an Allocation cannot be established "
                "after an Advance date Correction.",
            )
    applied = Decimal(0)
    for a in allocations_after:
        applied = _add(applied, Decimal(a.cash_paid.amount))
    excess = subtract(
        subtract(amount, applied),
        Decimal(before.accepted_surplus.amount) if date_intent or attributed_to else Decimal(0),
    )
    if excess < returned:
        raise problem(
            409,
            "finance_settlement_correction_ineligible",
            "The corrected Allocations cannot preserve the backing for the actual Credit return.",
        )
    # Preserve all supported applications before classifying additional excess.
    committed_credit = min(excess, _add(returned, consumed)) if returns else Decimal(0)
    uncommitted_excess = subtract(excess, committed_credit)
    disposition = (
        draft.excess_disposition
        if isinstance(draft, SettlementCorrectionDraftV1)
        else "retainCredit"
        if excess > 0
        else "none"
    )
    if not date_intent and (
        (uncommitted_excess > 0 and disposition == "none")
        or (
            uncommitted_excess == 0
            and disposition != "none"
            and not (returned and disposition == "retainCredit")
        )
    ):
        raise problem(
            422,
            "validation_error",
            "Choose an explicit disposition for excess cash only; "
            "no disposition is needed when all cash resolves confirmed debt.",
        )
    if category_id is not None:
        if category is None:
            raise problem(404, "finance_category_not_found", "Income Category was not found.")
        if category.status != "active":
            raise problem(409, "finance_category_archived", "Income Category is archived.")
    if date_intent:
        forgiveness = Decimal(0)
        for a in allocations_after:
            if a.forgiven is not None:
                forgiveness = _add(forgiveness, Decimal(a.forgiven.amount))
    after = ReceiptCorrectionFacts(
        amount=money_response(amount, currency),
        forgivenessAmount=money_response(forgiveness, currency) if has_forgiveness else None,
        allocations=allocations_after,
        retainedCredit=money_response(
            excess if disposition == "retainCredit" else committed_credit, currency
        ),
        acceptedSurplus=before.accepted_surplus
        if date_intent or attributed_to
        else money_response(
            uncommitted_excess if disposition == "acceptIncome" else Decimal(0),
            currency,
        ),
        categoryId=before.category_id if date_intent or attributed_to else category_id,
    )
    positions = {a.position: a for a in before.allocations}
    obligations_after = dict(affected)
    effects_after = list(effects_before)
    credit_account_id = (
        origin.liability_account_id if origin else uuid5(source.id, "correction-credit-account")
    )
    new_credit_effect = (date_intent is not None or attributed_to is not None) and origin is None
    for a in reversed(allocations_after) if date_intent or attributed_to else allocations_after:
        prior = positions.get(a.position)
        o = obligations_after[a.obligation_id]
        if a.forgiven is not None:
            value = Decimal(a.forgiven.amount)
            delta = subtract(
                value, Decimal(prior.forgiven.amount) if prior and prior.forgiven else Decimal(0)
            )
            if not delta:
                continue
            effect_id = a.expense_transaction_id
            effects_after = [e for e in effects_after if e.transaction_id != effect_id]
            if value:
                a.expense_transaction_id = effect_id or uuid5(
                    source.id, f"correction:{revision + 1}:expense:{a.position}"
                )
                effects_after.append(
                    ReceiptFinancialEffect(
                        transactionId=a.expense_transaction_id,
                        kind="expense",
                        transactionDate=source.transaction_date,
                        note=source.reason,
                        movements=[
                            CorrectionMovement(
                                accountId=o.receivable_account_id,
                                amount=money_response(subtract(Decimal(0), value), currency),
                                role="primary",
                            )
                        ],
                        income=money_response(Decimal(0), currency),
                        expense=a.forgiven,
                        categoryId=None,
                    )
                )
            else:
                a.expense_transaction_id = None
            field = "forgiven"
        else:
            delta = subtract(
                Decimal(a.cash_paid.amount),
                Decimal(prior.cash_paid.amount) if prior else Decimal(0),
            )
            if not delta:
                continue
            if date_intent or attributed_to:
                effects_after.append(
                    _release_application(
                        uuid5(source.id, "correction-credit-transaction")
                        if new_credit_effect
                        else uuid5(source.id, f"correction:{revision + 1}:cash:{a.position}"),
                        source,
                        credit_account_id,
                        o.receivable_account_id,
                        delta.copy_negate(),
                        note="Cash Allocation released by date Correction"
                        if date_intent
                        else "Cash Allocation released by attribution Correction",
                    )
                )
                new_credit_effect = False
            else:
                assert receiving is not None
                effects_after.append(
                    _transfer(
                        source,
                        uuid5(source.id, f"correction:{revision + 1}:cash:{a.position}"),
                        obligations[a.obligation_id].receivable_account_id,
                        delta,
                        receiving,
                    )
                )
            field = "cash_paid"
        obligations_after[o.id] = o.model_copy(
            update={
                field: money_response(_add(Decimal(getattr(o, field).amount), delta), currency),
                "remaining": money_response(subtract(Decimal(o.remaining.amount), delta), currency),
            }
        )
    credit_delta = subtract(
        Decimal(after.retained_credit.amount), Decimal(before.retained_credit.amount)
    )
    if credit_delta and not (date_intent or attributed_to):
        assert receiving is not None
        effects_after.append(
            _transfer(
                source,
                uuid5(source.id, f"correction:{revision + 1}:credit")
                if origin
                else uuid5(source.id, "correction-credit-transaction"),
                origin.liability_account_id
                if origin
                else uuid5(source.id, "correction-credit-account"),
                credit_delta,
                receiving,
                credit=True,
            )
        )
    credit_correction = None
    if applications or returns or (date_intent and credit_source):
        assert credit_source is not None
        after_returns = subtract(Decimal(after.retained_credit.amount), returned)
        shortfall = (
            consumed if attributed_to else max(Decimal(0), subtract(consumed, after_returns))
        )
        available_after = (
            after_returns if attributed_to else max(Decimal(0), subtract(after_returns, consumed))
        )
        impacts = []
        for allocation, application in applications:
            applied = allocation.applied
            released = min(applied, shortfall)
            shortfall = subtract(shortfall, released)
            effect_id = None
            if released:
                obligation = obligations_after[allocation.obligation_id]
                effect_id = uuid5(
                    source.id,
                    f"correction:{revision + 1}:credit-release:{application.id}"
                    f":{allocation.position}",
                )
                effects_after.append(
                    _release_application(
                        effect_id,
                        application,
                        credit_source.liability_account_id,
                        obligation.receivable_account_id,
                        released,
                    )
                )
                obligations_after[obligation.id] = obligation.model_copy(
                    update={
                        "credit_applied": money_response(
                            subtract(Decimal(obligation.credit_applied.amount), released), currency
                        ),
                        "remaining": money_response(
                            _add(Decimal(obligation.remaining.amount), released), currency
                        ),
                    }
                )
            impacts.append(
                ReceiptCreditApplication(
                    settlementId=application.id,
                    confirmationOrder=application.confirmation_order,
                    transactionDate=application.transaction_date,
                    obligationId=allocation.obligation_id,
                    position=allocation.position,
                    applicationTransactionId=allocation.transaction_id,
                    originalApplied=money_response(allocation.amount, currency),
                    appliedBefore=money_response(applied, currency),
                    appliedAfter=money_response(subtract(applied, released), currency),
                    released=money_response(released, currency),
                    restatementTransactionId=effect_id,
                )
            )
        outstanding_after = outstanding_before
        for id, obligation in obligations_after.items():
            outstanding_after = _add(
                outstanding_after,
                subtract(
                    Decimal(obligation.remaining.amount), Decimal(affected[id].remaining.amount)
                ),
            )
        credit_correction = ReceiptCreditCorrection(
            origin=credit_source,
            availableAfter=money_response(available_after, currency),
            applications=impacts,
            returns=returns,
            directCashReleasedForReturns=money_response(direct_release, currency)
            if returns
            else None,
            participantPosition=CorrectionParticipantPosition(
                participantId=source.participant_id,
                outstandingReceivablesBefore=money_response(outstanding_before, currency),
                outstandingReceivablesAfter=money_response(outstanding_after, currency),
                availableCreditBefore=money_response(available_before, currency),
                availableCreditAfter=money_response(
                    _add(
                        available_before,
                        subtract(
                            Decimal(0) if attributed_to else available_after,
                            Decimal(credit_source.available.amount),
                        ),
                    ),
                    currency,
                ),
            ),
        )
    income_row = await session.get(FinanceSettlementIncome, source.id)
    if income_row and not (date_intent or attributed_to):
        effects_after = [e for e in effects_after if e.transaction_id != income_row.transaction_id]
    if Decimal(after.accepted_surplus.amount) > 0 and not (date_intent or attributed_to):
        assert receiving is not None
        effects_after.append(
            ReceiptFinancialEffect(
                transactionId=income_row.transaction_id
                if income_row
                else uuid5(source.id, f"correction:{revision + 1}:income"),
                kind="income",
                transactionDate=source.transaction_date,
                note=source.note,
                income=after.accepted_surplus,
                categoryId=category_id,
                movements=[
                    CorrectionMovement(
                        accountId=receiving.id,
                        amount=money_response(
                            Decimal(after.accepted_surplus.amount)
                            if receiving.nature == "asset"
                            else subtract(Decimal(0), Decimal(after.accepted_surplus.amount)),
                            currency,
                        ),
                        role="primary",
                    )
                ],
            )
        )
    if date_intent:
        # Previous receipt Corrections can include restatements of a linked
        # Application. Those movements stay on the actual Application date.
        histories = await session.scalars(
            select(FinanceSettlementCorrection.plan["creditCorrection"]["applications"]).where(
                FinanceSettlementCorrection.settlement_id == source.id
            )
        )
        application_effect_ids = {
            impact["restatementTransactionId"]
            for history in histories
            for impact in (history or [])
            if impact["restatementTransactionId"]
        }
        effects_after = [
            effect
            if str(effect.transaction_id) in application_effect_ids
            else effect.model_copy(update={"transaction_date": transaction_date})
            for effect in effects_after
        ]
    effects_after.sort(key=lambda e: e.transaction_id)
    if (
        receiving
        and not (date_intent or attributed_to)
        and receiving.status != "active"
        and (
            amount != Decimal(before.amount.amount)
            or [e for e in effects_before if e.kind != "expense"]
            != [e for e in effects_after if e.kind != "expense"]
        )
    ):
        raise problem(409, "finance_account_archived", "Receiving Account is archived.")
    deltas: dict[UUID, Decimal] = {}
    for effects, negative in ((effects_before, True), (effects_after, False)):
        for e in effects:
            for m in e.movements:
                value = Decimal(m.amount.amount)
                deltas[m.account_id] = _add(
                    deltas.get(m.account_id, Decimal(0)),
                    subtract(Decimal(0), value) if negative else value,
                )
    accounts = []
    for id in sorted(deltas):
        balance = balances.get(id)
        current = balance.current_balance if balance else Decimal(0)
        accounts.append(
            CorrectionAccountEffect(
                accountId=id,
                nature=cast(Literal["asset", "liability"], balance.account.nature)
                if balance
                else "liability",
                balanceBefore=money_response(current, currency),
                balanceAfter=money_response(_add(current, deltas[id]), currency),
            )
        )
    participant_positions = []
    if date_intent and credit_correction is None:
        reopened = Decimal(0)
        for id, obligation in obligations_after.items():
            reopened = _add(
                reopened,
                subtract(
                    Decimal(obligation.remaining.amount), Decimal(affected[id].remaining.amount)
                ),
            )
        participant_positions = [
            CorrectionParticipantPosition(
                participantId=source.participant_id,
                outstandingReceivablesBefore=money_response(outstanding_before, currency),
                outstandingReceivablesAfter=money_response(
                    _add(outstanding_before, reopened), currency
                ),
                availableCreditBefore=money_response(available_before, currency),
                availableCreditAfter=money_response(_add(available_before, credit_delta), currency),
            )
        ]
    if attributed_to:
        source_receivables_after = outstanding_before
        for id, obligation in obligations_after.items():
            if obligation.participant_id == source_participant_id:
                source_receivables_after = _add(
                    source_receivables_after,
                    subtract(
                        Decimal(obligation.remaining.amount), Decimal(affected[id].remaining.amount)
                    ),
                )
        participant_positions = [
            CorrectionParticipantPosition(
                participantId=source_participant_id,
                outstandingReceivablesBefore=money_response(outstanding_before, currency),
                outstandingReceivablesAfter=money_response(source_receivables_after, currency),
                availableCreditBefore=money_response(available_before, currency),
                availableCreditAfter=money_response(
                    subtract(
                        available_before,
                        Decimal(credit_source.available.amount) if credit_source else Decimal(0),
                    ),
                    currency,
                ),
            ),
            CorrectionParticipantPosition(
                participantId=attributed_to,
                outstandingReceivablesBefore=money_response(target_outstanding, currency),
                outstandingReceivablesAfter=money_response(target_outstanding, currency),
                availableCreditBefore=money_response(target_available, currency),
                availableCreditAfter=money_response(
                    _add(target_available, Decimal(after.retained_credit.amount)), currency
                ),
            ),
        ]
    plan = SettlementCorrectionPreview(
        previewToken="",
        settlementId=source.id,
        participantId=source.participant_id,
        correctedParticipantId=attributed_to,
        originalScopeParticipantId=source.original_participant_id,
        participantPositions=participant_positions,
        receivingAccountId=source.receiving_account_id,
        transactionDate=source.transaction_date,
        originalTransactionDate=source.original_transaction_date
        or (source.transaction_date if date_intent else None),
        correctedTransactionDate=transaction_date if date_intent else None,
        originalConfirmedAt=source.confirmed_at,
        confirmationOrder=source.confirmation_order,
        selectedObligationIds=source.selected_obligation_ids,
        reason=draft.reason,
        excessDisposition=disposition,
        before=before,
        after=after,
        obligationsBefore=list(affected.values()),
        obligationsAfter=list(obligations_after.values()),
        financialEffectsBefore=effects_before,
        financialEffectsAfter=effects_after,
        accountEffects=accounts,
        creditCorrection=credit_correction,
    )
    plan.preview_token = token
    return plan


async def _preview_receiving_account(
    session: AsyncSession,
    source: FinanceSettlement,
    owner_id: UUID,
    draft: SettlementAccountCorrectionDraft,
    *,
    lock: bool,
) -> SettlementCorrectionPreview:
    ledger_id = source.ledger_id
    old_id = source.receiving_account_id
    new_id = draft.corrected_receiving_account_id
    if old_id is None:
        raise problem(409, "finance_settlement_correction_ineligible", "There is no cash receipt.")
    if old_id == new_id:
        if lock:
            raise _stale_receipt()
        raise problem(422, "validation_error", "Select a different receiving Account.")
    participant_id = source.participant_id
    participant_ids = {participant_id}
    if source.original_participant_id:
        participant_ids.add(source.original_participant_id)
    if lock:
        movement_accounts = await _receipt_movement_accounts(session, source.id, old_id)
        # Repayment takes Account locks before the Participant and can share a receipt counterpart.
        for id in sorted({old_id, new_id} | movement_accounts):
            await get_finance_account_for_update(session, ledger_id=ledger_id, account_id=id)
        await session.scalars(
            select(FinanceParticipant.id)
            .where(
                FinanceParticipant.ledger_id == ledger_id,
                FinanceParticipant.id.in_(participant_ids),
            )
            .order_by(FinanceParticipant.id)
            .with_for_update()
        )
        await session.scalar(
            select(FinanceSettlement.id).where(FinanceSettlement.id == source.id).with_for_update()
        )
        source = await _source(session, ledger_id, draft.settlement_id)
        if (source.receiving_account_id, source.participant_id) != (old_id, participant_id):
            raise _stale_receipt()
        if await _receipt_movement_accounts(session, source.id, old_id) != movement_accounts:
            raise _stale_receipt()
    old = await get_finance_account_balance(session, ledger_id=ledger_id, account_id=old_id)
    new = await get_finance_account_balance(session, ledger_id=ledger_id, account_id=new_id)
    assert old is not None
    if new is None:
        raise problem(404, "finance_account_not_found", "Receiving Account was not found.")
    await require_unmanaged_accounts(session, [new_id])
    if new.account.status != "active":
        if lock:
            raise _stale_receipt()
        raise problem(409, "finance_account_archived", "Receiving Account is archived.")
    currency = source.currency
    if (
        new.account.currency != currency
        or new.account.tracking_start_date > source.transaction_date
    ):
        if lock:
            raise _stale_receipt()
        raise problem(
            422, "validation_error", "Receiving Account must match receipt currency and date."
        )
    facts = await _facts(session, source)
    amount = Decimal(facts.amount.amount)
    if amount <= 0:
        raise problem(409, "finance_settlement_correction_ineligible", "There is no cash receipt.")

    # The receipt can be represented by several signed movements after earlier Corrections.
    # Keep each existing Transaction and change only its receipt-side movement.
    effects = await _effects(session, source)
    restated = []
    receipt_delta = Decimal(0)
    for effect in effects:
        movements = []
        for movement in effect.movements:
            if movement.account_id == old_id:
                delta = Decimal(movement.amount.amount)
                receipt_delta = _add(receipt_delta, delta)
                movement = movement.model_copy(
                    update={
                        "account_id": new_id,
                        "amount": money_response(
                            delta
                            if old.account.nature == new.account.nature
                            else delta.copy_negate(),
                            currency,
                        ),
                    }
                )
            movements.append(movement)
        restated.append(
            effect.model_copy(
                update={
                    "movements": sorted(movements, key=lambda movement: movement.account_id),
                }
            )
        )
    old_delta = amount if old.account.nature == "asset" else amount.copy_negate()
    new_delta = amount if new.account.nature == "asset" else amount.copy_negate()
    if receipt_delta != old_delta:
        raise problem(
            409,
            "finance_settlement_correction_ineligible",
            "The linked cash receipt does not reconcile.",
        )

    credits = await credit_origins(session, ledger_id, participant_id)
    origin = next((item for item in credits if item.settlement_id == source.id), None)
    applications = (
        (await credit_applications_by_origin(session, {source.id})).get(source.id, [])
        if origin
        else []
    )
    applications = [
        (allocation, settlement)
        for allocation, settlement in applications
        if allocation.applied > 0
    ]
    affected = {item.obligation_id for item in facts.allocations}
    affected.update(allocation.obligation_id for allocation, _ in applications)
    obligations = []
    outstanding = Decimal(0)
    for id in sorted(participant_ids):
        for obligation in await list_participant_obligations(
            session, owner_id=owner_id, ledger_id=ledger_id, participant_id=id
        ):
            if obligation.id in affected:
                obligations.append(obligation)
            if id == participant_id and obligation.remaining.currency == currency:
                outstanding = _add(outstanding, Decimal(obligation.remaining.amount))
    available = Decimal(0)
    for credit in credits:
        if credit.available.currency == currency:
            available = _add(available, Decimal(credit.available.amount))
    position = CorrectionParticipantPosition(
        participantId=participant_id,
        outstandingReceivablesBefore=money_response(outstanding, currency),
        outstandingReceivablesAfter=money_response(outstanding, currency),
        availableCreditBefore=money_response(available, currency),
        availableCreditAfter=money_response(available, currency),
    )
    credit_correction = None
    if origin:
        credit_correction = ReceiptCreditCorrection(
            origin=origin,
            availableAfter=origin.available,
            applications=[
                ReceiptCreditApplication(
                    settlementId=application.id,
                    confirmationOrder=application.confirmation_order,
                    transactionDate=application.transaction_date,
                    obligationId=allocation.obligation_id,
                    position=allocation.position,
                    applicationTransactionId=allocation.transaction_id,
                    originalApplied=money_response(allocation.amount, currency),
                    appliedBefore=money_response(allocation.applied, currency),
                    appliedAfter=money_response(allocation.applied, currency),
                    released=money_response(Decimal(0), currency),
                    restatementTransactionId=None,
                )
                for allocation, application in applications
            ],
            returns=(await credit_returns_by_origin(session, ledger_id, {source.id})).get(
                source.id, []
            ),
            participantPosition=position,
        )
    plan = SettlementCorrectionPreview(
        previewToken="",
        settlementId=source.id,
        participantId=participant_id,
        originalScopeParticipantId=source.original_participant_id,
        participantPositions=[position],
        receivingAccountId=old_id,
        receivingAccountChange=ReceivingAccountChange(
            before=CorrectionAccountReference(id=old_id, name=old.account.name),
            after=CorrectionAccountReference(id=new_id, name=new.account.name),
        ),
        transactionDate=source.transaction_date,
        originalTransactionDate=source.original_transaction_date,
        originalConfirmedAt=source.confirmed_at,
        confirmationOrder=source.confirmation_order,
        selectedObligationIds=source.selected_obligation_ids,
        reason=draft.reason,
        excessDisposition="none",
        before=facts,
        after=facts,
        obligationsBefore=obligations,
        obligationsAfter=obligations,
        financialEffectsBefore=effects,
        financialEffectsAfter=restated,
        accountEffects=[
            CorrectionAccountEffect(
                accountId=balance.account.id,
                nature=cast(Literal["asset", "liability"], balance.account.nature),
                balanceBefore=money_response(balance.current_balance, currency),
                balanceAfter=money_response(_add(balance.current_balance, delta), currency),
            )
            for balance, delta in ((old, old_delta.copy_negate()), (new, new_delta))
        ],
        creditCorrection=credit_correction,
    )
    state = (
        plan.model_dump(mode="json", by_alias=True),
        await _revision(session, source.id),
        [
            (
                item.account.status,
                str(item.account.tracking_start_date),
                str(item.account.updated_at),
            )
            for item in (old, new)
        ],
    )
    plan.preview_token = sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    return plan


async def _revision(session: AsyncSession, settlement_id: UUID) -> int:
    return (
        await session.scalar(
            select(func.coalesce(func.max(FinanceSettlementCorrection.revision), 0)).where(
                FinanceSettlementCorrection.settlement_id == settlement_id
            )
        )
    ) or 0


def _stale_receipt() -> ApplicationProblem:
    return problem(
        409,
        "finance_settlement_correction_preview_stale",
        "Receipt facts or effects changed. Refresh the complete preview and confirm again.",
    )


async def execute_create_settlement_correction(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
    command: SettlementCorrectionCommandV1
    | SettlementAccountCorrectionCommandV4
    | SettlementDateCorrectionCommandV5,
) -> UUID:
    plan = await preview_settlement_correction(
        session, owner_id=owner_id, ledger_id=ledger_id, draft=command, lock=True
    )
    if plan.preview_token != command.preview_token:
        raise _stale_receipt()
    source = await _source(session, ledger_id, command.settlement_id)
    record = FinanceSettlementCorrection(
        ledger_id=ledger_id,
        settlement_id=source.id,
        actor_id=owner_id,
        revision=await _revision(session, source.id) + 1,
        plan=plan.model_dump(mode="json", by_alias=True),
    )
    session.add(record)
    await session.flush()
    if isinstance(command, SettlementAccountCorrectionCommandV4):
        assert plan.receiving_account_change is not None
        for effect in plan.financial_effects_after:
            for movement in effect.movements:
                if movement.account_id == command.corrected_receiving_account_id:
                    await session.execute(
                        update(FinanceAccountMovement)
                        .where(
                            FinanceAccountMovement.transaction_id == effect.transaction_id,
                            FinanceAccountMovement.account_id == source.receiving_account_id,
                        )
                        .values(
                            account_id=movement.account_id, amount=Decimal(movement.amount.amount)
                        )
                    )
        source.receiving_account_id = command.corrected_receiving_account_id
        await session.flush()
        if await _effects(session, source) != plan.financial_effects_after:
            raise RuntimeError("Receiving Account restatement did not match the confirmed plan")
        for account_effect in plan.account_effects:
            balance = await get_finance_account_balance(
                session, ledger_id=ledger_id, account_id=account_effect.account_id
            )
            if balance is None or balance.current_balance != Decimal(
                account_effect.balance_after.amount
            ):
                raise RuntimeError("Receipt Correction Account effects did not match the plan")
        return record.id
    if plan.corrected_transaction_date is not None:
        source.original_transaction_date = plan.original_transaction_date
        source.transaction_date = plan.corrected_transaction_date
        managed_ids = {
            m.account_id
            for effect in plan.financial_effects_after
            if effect.transaction_date == source.transaction_date
            for m in effect.movements
            if m.account_id != source.receiving_account_id
        }
        for account_id in sorted(managed_ids):
            account = await session.get(FinanceAccount, account_id)
            if account is not None:
                account.tracking_start_date = min(
                    account.tracking_start_date, source.transaction_date
                )
    if plan.corrected_participant_id:
        source.original_participant_id = source.original_participant_id or source.participant_id
        source.participant_id = plan.corrected_participant_id
    rows = {a.position: a for a in await _allocations(session, source.id)}
    removed_expenses = []
    new_allocations = []
    remaining = {o.id: o.remaining.amount for o in plan.obligations_after}
    for a in plan.after.allocations:
        row = rows.get(a.position)
        if row is None:
            row = FinanceSettlementAllocation(
                settlement_id=source.id,
                ledger_id=ledger_id,
                position=a.position,
                obligation_id=a.obligation_id,
                kind="cash" if a.forgiven is None else "forgiveness",
                cash_paid=Decimal(0),
                forgiven=Decimal(0),
                remaining_after=Decimal(remaining[a.obligation_id]),
                transaction_id=uuid5(source.id, f"correction:{record.revision}:cash:{a.position}")
                if a.forgiven is None
                else None,
            )
            new_allocations.append(row)
        if a.forgiven is None:
            effective_cash = Decimal(a.cash_paid.amount)
            if (
                source.reason is None
                or effective_cash != row.cash_paid
                or row.effective_cash_paid is not None
            ):
                row.effective_cash_paid = effective_cash
        else:
            if row.transaction_id and a.expense_transaction_id is None:
                removed_expenses.append(row.transaction_id)
            effective = Decimal(a.forgiven.amount)
            if row.transaction_id == a.expense_transaction_id:
                if effective != row.forgiven or row.effective_forgiven is not None:
                    row.effective_forgiven = effective
            else:
                # Defer a new Expense link until its Transaction has been written.
                if a.expense_transaction_id is None:
                    row.transaction_id = None
                    row.effective_forgiven = effective
    if isinstance(command, SettlementCorrectionCommandV1) and not plan.corrected_participant_id:
        if source.reason is None:
            source.amount = Decimal(command.amount.amount)
        elif source.receiving_account_id is not None and (
            source.effective_cash_amount is not None
            or Decimal(command.amount.amount) != source.amount
        ):
            source.effective_cash_amount = Decimal(command.amount.amount)
    origin = await session.get(FinanceCreditOrigin, source.id)
    new_credit_id = None
    if origin:
        origin.effective_amount = Decimal(plan.after.retained_credit.amount)
    elif Decimal(plan.after.retained_credit.amount) > 0:
        account_id = uuid5(source.id, "correction-credit-account")
        new_credit_id = uuid5(source.id, "correction-credit-transaction")
        name = f"Participant credit {source.id}"
        session.add(
            FinanceAccount(
                id=account_id,
                ledger_id=ledger_id,
                name=name,
                name_key=name.casefold(),
                nature="liability",
                currency=source.currency,
                opening_balance=Decimal(0),
                tracking_start_date=source.transaction_date,
                status="active",
            )
        )
        await session.flush()
    if plan.credit_correction:
        for application in plan.credit_correction.applications:
            if application.restatement_transaction_id is not None:
                allocation = await session.get(
                    FinanceCreditApplicationAllocation,
                    (application.settlement_id, application.position),
                )
                assert allocation is not None
                allocation.effective_amount = Decimal(application.applied_after.amount)
    old_income = await session.get(FinanceSettlementIncome, source.id)
    after_ids = {e.transaction_id for e in plan.financial_effects_after}
    if old_income and old_income.transaction_id not in after_ids:
        id = old_income.transaction_id
        await session.delete(old_income)
        await session.flush()
        await session.execute(
            delete(FinanceCategoryAllocation).where(FinanceCategoryAllocation.transaction_id == id)
        )
        await session.execute(
            delete(FinanceAccountMovement).where(FinanceAccountMovement.transaction_id == id)
        )
        await session.execute(delete(FinanceTransaction).where(FinanceTransaction.id == id))
        old_income = None
    if removed_expenses:
        await session.flush()
        await session.execute(
            delete(FinanceTransaction).where(FinanceTransaction.id.in_(removed_expenses))
        )
    before = {e.transaction_id: e for e in plan.financial_effects_before}
    for effect in plan.financial_effects_after:
        original = before.get(effect.transaction_id)
        if original == effect:
            continue
        tx = await session.get(FinanceTransaction, effect.transaction_id)
        if (
            original
            and original.model_copy(update={"transaction_date": effect.transaction_date}) == effect
        ):
            assert tx is not None
            tx.transaction_date = effect.transaction_date
            continue
        if tx is None:
            session.add(
                FinanceTransaction(
                    id=effect.transaction_id,
                    ledger_id=ledger_id,
                    kind="internal_transfer" if effect.kind == "internalTransfer" else effect.kind,
                    transaction_date=effect.transaction_date,
                    note=effect.note,
                )
            )
        else:
            await session.execute(
                delete(FinanceAccountMovement).where(
                    FinanceAccountMovement.transaction_id == effect.transaction_id
                )
            )
            await session.execute(
                delete(FinanceCategoryAllocation).where(
                    FinanceCategoryAllocation.transaction_id == effect.transaction_id
                )
            )
        await session.flush()
        for m in effect.movements:
            session.add(
                FinanceAccountMovement(
                    transaction_id=effect.transaction_id,
                    ledger_id=ledger_id,
                    account_id=m.account_id,
                    amount=Decimal(m.amount.amount),
                    currency=m.amount.currency,
                    role=m.role,
                )
            )
        if effect.kind in ("income", "expense"):
            categorized = effect.expense if effect.kind == "expense" else effect.income
            assert categorized is not None
            session.add(
                FinanceCategoryAllocation(
                    transaction_id=effect.transaction_id,
                    ledger_id=ledger_id,
                    category_id=effect.category_id,
                    amount=Decimal(categorized.amount),
                    currency=source.currency,
                )
            )
        if effect.kind == "expense":
            continue
        if effect.kind == "income":
            if old_income:
                old_income.amount = Decimal(effect.income.amount)
            else:
                session.add(
                    FinanceSettlementIncome(
                        settlement_id=source.id,
                        ledger_id=ledger_id,
                        transaction_id=effect.transaction_id,
                        amount=Decimal(effect.income.amount),
                    )
                )
        elif effect.transaction_id == new_credit_id:
            session.add(
                FinanceCreditOrigin(
                    settlement_id=source.id,
                    ledger_id=ledger_id,
                    liability_account_id=uuid5(source.id, "correction-credit-account"),
                    transaction_id=effect.transaction_id,
                    amount=Decimal(plan.after.retained_credit.amount),
                )
            )
        elif original is None and all(
            row.transaction_id != effect.transaction_id for row in new_allocations
        ):
            session.add(
                FinanceSettlementCorrectionTransaction(
                    transaction_id=effect.transaction_id,
                    ledger_id=ledger_id,
                    correction_id=record.id,
                )
            )
    rows.update({row.position: row for row in new_allocations})
    for a in plan.after.allocations:
        if a.forgiven is not None and a.expense_transaction_id is not None:
            row = rows[a.position]
            if row.transaction_id != a.expense_transaction_id:
                row.transaction_id = a.expense_transaction_id
                row.effective_forgiven = Decimal(a.forgiven.amount)
    session.add_all(new_allocations)
    await session.flush()
    if (
        await _facts(session, source) != plan.after
        or await _effects(session, source) != plan.financial_effects_after
    ):
        raise RuntimeError("Receipt Correction effects did not match the confirmed plan")
    if (
        plan.corrected_transaction_date
        or plan.corrected_participant_id
        or (plan.credit_correction and plan.credit_correction.returns)
    ):
        for account_effect in plan.account_effects:
            balance = await get_finance_account_balance(
                session, ledger_id=ledger_id, account_id=account_effect.account_id
            )
            if balance is None or balance.current_balance != Decimal(
                account_effect.balance_after.amount
            ):
                raise RuntimeError("Receipt Correction Account effects did not match the plan")
    await inspect_settlement_correction(
        session, owner_id=owner_id, ledger_id=ledger_id, correction_id=record.id
    )
    return record.id


def _response(row: FinanceSettlementCorrection) -> SettlementCorrectionResponse:
    return SettlementCorrectionResponse.model_validate(
        {
            **row.plan,
            "id": row.id,
            "ledgerId": row.ledger_id,
            "actorId": row.actor_id,
            "revision": row.revision,
            "confirmedAt": row.confirmed_at,
        }
    )


async def inspect_settlement_correction(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, correction_id: UUID
) -> SettlementCorrectionResponse:
    await require_advance_ledger(session, owner_id, ledger_id)
    row = await session.scalar(
        select(FinanceSettlementCorrection).where(
            FinanceSettlementCorrection.id == correction_id,
            FinanceSettlementCorrection.ledger_id == ledger_id,
        )
    )
    if row is None:
        raise problem(
            404, "finance_settlement_correction_not_found", "Settlement Correction was not found."
        )
    return _response(row)


async def list_settlement_corrections(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, settlement_id: UUID
) -> list[SettlementCorrectionResponse]:
    await require_advance_ledger(session, owner_id, ledger_id)
    await _source(session, ledger_id, settlement_id, require_correctable=False)
    rows = await session.scalars(
        select(FinanceSettlementCorrection)
        .where(FinanceSettlementCorrection.settlement_id == settlement_id)
        .order_by(FinanceSettlementCorrection.revision)
    )
    return [_response(row) for row in rows]
