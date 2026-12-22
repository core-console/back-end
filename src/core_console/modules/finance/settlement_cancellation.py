"""Plan and atomically remove false Settlement effects from the effective ledger."""

import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core_console.modules.finance.advance_correction_models import (
    FinanceAdvanceCorrection,
    FinanceAdvanceCorrectionTransaction,
)
from core_console.modules.finance.advance_correction_schemas import (
    CorrectionAccountEffect,
    CorrectionParticipantPosition,
)
from core_console.modules.finance.advance_schemas import ObligationResponse
from core_console.modules.finance.advances import list_participant_obligations
from core_console.modules.finance.credit_application_models import (
    FinanceCreditApplicationAllocation,
)
from core_console.modules.finance.credit_return_models import FinanceCreditReturnFragment
from core_console.modules.finance.credits import credit_applications_by_origin, credit_origins
from core_console.modules.finance.errors import problem
from core_console.modules.finance.models import FinanceParticipant, FinanceTransaction
from core_console.modules.finance.money import subtract_money_amounts_exact as subtract
from core_console.modules.finance.projections import money_response
from core_console.modules.finance.queries import (
    get_finance_account_balance,
    get_finance_account_for_update,
    require_advance_ledger,
)
from core_console.modules.finance.schemas import MoneyResponse
from core_console.modules.finance.settlement_correction_models import FinanceSettlementCorrection
from core_console.modules.finance.settlement_correction_schemas import (
    CancellationApplication,
    CancellationOrigin,
    CancellationReturn,
    CorrectionCashAllocation,
    ReceiptCorrectionFacts,
    ReceiptFinancialEffect,
    SettlementCancellation,
    SettlementCancellationCommandV6,
    SettlementCancellationDraft,
    SettlementCorrectionPreview,
)
from core_console.modules.finance.settlement_corrections import (
    _add,
    _allocations,
    _effect_transaction_ids,
    _facts,
    _read_financial_effects,
    _revision,
    _source,
    _stale_receipt,
)
from core_console.modules.finance.settlement_models import FinanceCreditOrigin, FinanceSettlement
from core_console.modules.finance.settlement_schemas import CreditOriginResponse

ZERO = Decimal(0)
type Application = tuple[FinanceCreditApplicationAllocation, FinanceSettlement]
type Return = tuple[FinanceCreditReturnFragment, FinanceSettlement]


def _total(values: list[Decimal]) -> Decimal:
    total = ZERO
    for value in values:
        total = _add(total, value)
    return total


async def _returns(session: AsyncSession, origin_ids: set[UUID], target_id: UUID) -> list[Return]:
    fragment = FinanceCreditReturnFragment
    return [
        (row, settlement)
        for row, settlement in await session.execute(
            select(fragment, FinanceSettlement)
            .join(FinanceSettlement, FinanceSettlement.id == fragment.settlement_id)
            .where(
                fragment.origin_settlement_id.in_(origin_ids)
                | (fragment.settlement_id == target_id)
            )
            .order_by(FinanceSettlement.confirmation_order, FinanceSettlement.id, fragment.position)
            .execution_options(populate_existing=True)
        )
    ]


async def _application_restatements(
    session: AsyncSession, ledger_id: UUID, applications: list[Application]
) -> dict[UUID, set[UUID]]:
    """Follow retained fragment IDs through both preexisting Correction workflows."""
    fragment_ids = {str(a.transaction_id) for a, _ in applications}
    if not fragment_ids:
        return {}
    receipt_plans = await session.scalars(
        select(FinanceSettlementCorrection.plan["creditCorrection"]["applications"]).where(
            FinanceSettlementCorrection.ledger_id == ledger_id,
            FinanceSettlementCorrection.settlement_id.in_(
                {a.origin_settlement_id for a, _ in applications}
            ),
        )
    )
    advance_plans = await session.scalars(
        select(FinanceAdvanceCorrection.plan["creditApplications"]).where(
            FinanceAdvanceCorrection.ledger_id == ledger_id,
            FinanceAdvanceCorrection.id.in_(
                select(FinanceAdvanceCorrectionTransaction.correction_id).where(
                    FinanceAdvanceCorrectionTransaction.settlement_id.in_(
                        {a.settlement_id for a, _ in applications}
                    )
                )
            ),
        )
    )
    result: dict[UUID, set[UUID]] = defaultdict(set)
    for plan in receipt_plans:
        for row in plan or []:
            if row["applicationTransactionId"] in fragment_ids and row["restatementTransactionId"]:
                result[UUID(row["applicationTransactionId"])].add(
                    UUID(row["restatementTransactionId"])
                )
    for plan in advance_plans:
        for row in plan or []:
            if row["applicationTransactionId"] in fragment_ids and row["financialEffect"]:
                result[UUID(row["applicationTransactionId"])].add(
                    UUID(row["financialEffect"]["transactionId"])
                )
    return result


@dataclass
class CancellationGraph:
    source: FinanceSettlement
    origins: dict[UUID, tuple[FinanceCreditOrigin, FinanceSettlement]]
    applications: list[Application]
    returns: list[Return]
    obligations: dict[UUID, ObligationResponse]
    participant_ids: set[UUID]
    settlement_ids: set[UUID]
    account_ids: set[UUID]
    effects: list[ReceiptFinancialEffect]
    removed_ids: set[UUID]


def _releases(row: FinanceCreditApplicationAllocation, source: FinanceSettlement) -> bool:
    return row.settlement_id == source.id or row.origin_settlement_id == source.id


async def _read_graph(
    session: AsyncSession, owner_id: UUID, ledger_id: UUID, settlement_id: UUID
) -> CancellationGraph:
    source = await _source(session, ledger_id, settlement_id, require_correctable=False)
    if source.cancelled:
        raise problem(
            409, "finance_settlement_correction_ineligible", "This Settlement is already cancelled."
        )
    fragment = FinanceCreditApplicationAllocation
    source_allocations = await _allocations(session, source.id)
    scope = {a.obligation_id for a in source_allocations} | set(
        source.selected_obligation_ids or ()
    )
    own_origin = await session.get(FinanceCreditOrigin, source.id, populate_existing=True)
    origin_ids = {source.id} if own_origin else set()
    origin_ids.update(
        await session.scalars(
            select(fragment.origin_settlement_id).where(
                (fragment.settlement_id == source.id) | fragment.obligation_id.in_(scope)
            )
        )
    )
    origin_ids.update(
        await session.scalars(
            select(FinanceCreditReturnFragment.origin_settlement_id).where(
                FinanceCreditReturnFragment.settlement_id == source.id
            )
        )
    )
    # Follow all fragments of shared Applications and Returns so the preview
    # includes the unchanged counterpart origins and their current backing.
    return_fragment = FinanceCreditReturnFragment
    uses = (
        select(fragment.settlement_id, fragment.origin_settlement_id)
        .where(fragment.ledger_id == ledger_id)
        .union_all(
            select(return_fragment.settlement_id, return_fragment.origin_settlement_id).where(
                return_fragment.ledger_id == ledger_id
            )
        )
        .cte("credit_uses")
    )
    counterpart = uses.alias()
    related_origins = (
        select(FinanceCreditOrigin.settlement_id.label("id"))
        .where(FinanceCreditOrigin.settlement_id.in_(origin_ids))
        .cte("related_origins", recursive=True)
    )
    related_origins = related_origins.union(
        select(counterpart.c.origin_settlement_id)
        .join(uses, uses.c.settlement_id == counterpart.c.settlement_id)
        .join(related_origins, related_origins.c.id == uses.c.origin_settlement_id)
    )
    origin_ids.update(await session.scalars(select(related_origins.c.id)))
    origins = {
        origin.settlement_id: (origin, receipt)
        for origin, receipt in await session.execute(
            select(FinanceCreditOrigin, FinanceSettlement)
            .join(FinanceSettlement, FinanceSettlement.id == FinanceCreditOrigin.settlement_id)
            .where(
                FinanceCreditOrigin.ledger_id == ledger_id,
                FinanceCreditOrigin.settlement_id.in_(origin_ids),
            )
            .execution_options(populate_existing=True)
        )
    }
    applications = sorted(
        [
            entry
            for entries in (await credit_applications_by_origin(session, origin_ids)).values()
            for entry in entries
        ],
        key=lambda entry: (entry[1].confirmation_order, entry[1].id, entry[0].position),
        reverse=True,
    )
    returns = await _returns(session, origin_ids, source.id)
    restatements = await _application_restatements(session, ledger_id, applications)
    application_restatement_ids = set().union(*restatements.values())
    removed = await _effect_transaction_ids(session, source.id)
    # Receipt correction postings can include partial Application releases.
    # Their effective transaction belongs with its exact original fragment.
    removed -= application_restatement_ids
    all_ids = set(removed)
    for row, _ in applications:
        row_ids = {row.transaction_id} | restatements.get(row.transaction_id, set())
        all_ids.update(row_ids)
        if row.applied and _releases(row, source):
            removed.update(row_ids)
    for returned, _ in returns:
        all_ids.add(returned.transaction_id)
        if returned.settlement_id == source.id:
            removed.add(returned.transaction_id)
    effects = await _read_financial_effects(session, all_ids, source.currency)
    removed &= {effect.transaction_id for effect in effects}
    participant_ids = {source.participant_id}
    if source.original_participant_id:
        participant_ids.add(source.original_participant_id)
    participant_ids.update(receipt.participant_id for _, receipt in origins.values())
    obligations = {
        o.id: o
        for participant_id in sorted(participant_ids)
        for o in await list_participant_obligations(
            session, owner_id=owner_id, ledger_id=ledger_id, participant_id=participant_id
        )
        if o.principal.currency == source.currency
    }
    obligation_ids = set(scope)
    obligation_ids.update(a.obligation_id for a, _ in applications)
    obligation_ids.update(source.selected_obligation_ids or ())
    account_ids = {origin.liability_account_id for origin, _ in origins.values()}
    account_ids.update(
        obligations[id].receivable_account_id for id in obligation_ids if id in obligations
    )
    account_ids.update(m.account_id for effect in effects for m in effect.movements)
    for id in (source.receiving_account_id, source.paying_account_id):
        if id is not None:
            account_ids.add(id)
    return CancellationGraph(
        source=source,
        origins=origins,
        applications=applications,
        returns=returns,
        obligations=obligations,
        participant_ids=participant_ids,
        settlement_ids={source.id}
        | origin_ids
        | {s.id for _, s in applications}
        | {s.id for _, s in returns},
        account_ids=account_ids,
        effects=effects,
        removed_ids=removed,
    )


async def _affected_graph(
    session: AsyncSession, owner_id: UUID, ledger_id: UUID, settlement_id: UUID, *, lock: bool
) -> CancellationGraph:
    await require_advance_ledger(session, owner_id, ledger_id)
    graph = await _read_graph(session, owner_id, ledger_id, settlement_id)
    if not lock:
        return graph
    for id in sorted(graph.account_ids):
        await get_finance_account_for_update(session, ledger_id=ledger_id, account_id=id)
    await session.scalars(
        select(FinanceParticipant.id)
        .where(
            FinanceParticipant.ledger_id == ledger_id,
            FinanceParticipant.id.in_(graph.participant_ids),
        )
        .order_by(FinanceParticipant.id)
        .with_for_update()
    )
    await session.scalars(
        select(FinanceSettlement.id)
        .where(
            FinanceSettlement.ledger_id == ledger_id, FinanceSettlement.id.in_(graph.settlement_ids)
        )
        .order_by(FinanceSettlement.id)
        .with_for_update()
    )
    locked_graph = await _read_graph(session, owner_id, ledger_id, settlement_id)
    if (
        locked_graph.account_ids != graph.account_ids
        or locked_graph.settlement_ids != graph.settlement_ids
        or locked_graph.participant_ids != graph.participant_ids
    ):
        raise _stale_receipt()
    return locked_graph


def _desired_obligation(
    obligation: ObligationResponse, release: dict[str, Decimal], currency: str
) -> ObligationResponse:
    return obligation.model_copy(
        update={
            **{
                field: money_response(
                    subtract(Decimal(getattr(obligation, field).amount), amount), currency
                )
                for field, amount in release.items()
            },
            "remaining": money_response(
                _add(Decimal(obligation.remaining.amount), _total(list(release.values()))), currency
            ),
        }
    )


def _original_receipt_facts(facts: ReceiptCorrectionFacts) -> ReceiptCorrectionFacts:
    currency = facts.amount.currency
    allocations = [
        a.model_copy(update={"cash_paid": a.original_cash_paid, "forgiven": a.original_forgiven})
        for a in facts.allocations
    ]
    allocated = _total([Decimal(a.cash_paid.amount) for a in allocations])
    forgiven = _total([Decimal(a.forgiven.amount) for a in allocations if a.forgiven is not None])
    retained = subtract(
        subtract(Decimal(facts.amount.amount), allocated), Decimal(facts.accepted_surplus.amount)
    )
    return facts.model_copy(
        update={
            "allocations": allocations,
            "forgiveness_amount": money_response(forgiven, currency)
            if facts.forgiveness_amount is not None
            else None,
            "retained_credit": money_response(retained, currency),
        }
    )


@dataclass
class _CancellationHistory:
    plans: list[dict[str, object]]
    original: ReceiptCorrectionFacts
    original_receiving: UUID | None


@dataclass
class _AllocationRelease:
    releases: dict[UUID, dict[str, Decimal]]
    order: list[int]
    allocations: list[CorrectionCashAllocation]


@dataclass
class _ApplicationPlan:
    applications: list[CancellationApplication]
    applied_before: dict[UUID, Decimal]
    applied_after: dict[UUID, Decimal]


@dataclass
class _ReturnPlan:
    returns: list[CancellationReturn]
    returned_before: dict[UUID, Decimal]
    returned_after: dict[UUID, Decimal]


@dataclass
class _OriginPlan:
    origins: list[CancellationOrigin]
    available_by_origin: dict[UUID, Decimal]


@dataclass
class _ObligationPlan:
    before: dict[UUID, ObligationResponse]
    after: dict[UUID, ObligationResponse]


@dataclass
class _AccountPlan:
    accounts: list[CorrectionAccountEffect]
    eligibility: list[tuple[str, str, str, str]]


async def _plan_before(
    session: AsyncSession,
    graph: CancellationGraph,
    draft: SettlementCancellationDraft,
    blockers: list[str],
) -> ReceiptCorrectionFacts:
    source = graph.source
    currency = source.currency
    before = await _facts(session, source)
    if source.action_kind == "creditApplication":
        before.amount = money_response(
            _total([a.applied for a, _ in graph.applications if a.settlement_id == source.id]),
            currency,
        )
    cash = source.action_kind == "creditReturn" or source.receiving_account_id is not None
    if cash and Decimal(before.amount.amount) > ZERO and not draft.cash_did_not_occur:
        blockers.append(
            "The recorded Credit Return has an actual or unverified cash outflow."
            if source.action_kind == "creditReturn"
            else "The Settlement has an actual or unverified receipt. "
            "Correct its recorded facts instead."
        )
    return before


async def _cancellation_history(
    session: AsyncSession,
    graph: CancellationGraph,
    before: ReceiptCorrectionFacts,
    blockers: list[str],
) -> _CancellationHistory:
    source = graph.source
    currency = source.currency
    plans = list(
        await session.scalars(
            select(FinanceSettlementCorrection.plan)
            .where(FinanceSettlementCorrection.settlement_id == source.id)
            .order_by(FinanceSettlementCorrection.revision)
        )
    )
    original = ReceiptCorrectionFacts.model_validate(plans[0]["before"]) if plans else before
    if source.action_kind == "creditApplication":
        originally_applied = _total(
            [a.amount for a, _ in graph.applications if a.settlement_id == source.id]
        )
        if originally_applied != source.amount:
            blockers.append("The original Credit Application fragments do not match its amount.")
        original = before.model_copy(
            update={"amount": money_response(originally_applied, currency)}
        )
    elif source.action_kind == "creditReturn":
        if (
            _total([r.amount for r, _ in graph.returns if r.settlement_id == source.id])
            != source.amount
        ):
            blockers.append("The original Credit Return fragments do not match its amount.")
    elif source.action_kind == "standard":
        original = _original_receipt_facts(original)
    original_receiving = source.receiving_account_id
    for prior in plans:
        if change := prior.get("receivingAccountChange"):
            original_receiving = UUID(cast("dict[str, dict[str, str]]", change)["before"]["id"])
            break
    return _CancellationHistory(
        plans=plans,
        original=original,
        original_receiving=original_receiving,
    )


def _allocation_releases(before: ReceiptCorrectionFacts, zero: MoneyResponse) -> _AllocationRelease:
    releases: dict[UUID, dict[str, Decimal]] = defaultdict(dict)
    order: list[int] = []
    allocations: list[CorrectionCashAllocation] = []
    for allocation in reversed(before.allocations):
        fields = releases[allocation.obligation_id]
        if allocation.forgiven is not None:
            field, amount = "forgiven", Decimal(allocation.forgiven.amount)
            allocations.append(
                allocation.model_copy(update={"forgiven": zero, "expense_transaction_id": None})
            )
        else:
            field, amount = "cash_paid", Decimal(allocation.cash_paid.amount)
            allocations.append(allocation.model_copy(update={"cash_paid": zero}))
        if amount:
            fields[field] = _add(fields.get(field, ZERO), amount)
            order.append(allocation.position)
    return _AllocationRelease(releases=releases, order=order, allocations=allocations)


def _application_plan(
    graph: CancellationGraph,
    source: FinanceSettlement,
    releases: dict[UUID, dict[str, Decimal]],
    blockers: list[str],
    currency: str,
) -> _ApplicationPlan:
    applications: list[CancellationApplication] = []
    applied_before: dict[UUID, Decimal] = defaultdict(Decimal)
    applied_after: dict[UUID, Decimal] = defaultdict(Decimal)
    for a, settlement in graph.applications:
        effective = a.applied
        receipt = graph.origins[a.origin_settlement_id][1]
        if effective and receipt.participant_id != settlement.participant_id:
            blockers.append(
                f"Credit Application {settlement.id} has incompatible receipt ownership."
            )
        after_amount = ZERO if _releases(a, source) else effective
        applied_before[a.origin_settlement_id] = _add(
            applied_before[a.origin_settlement_id], effective
        )
        applied_after[a.origin_settlement_id] = _add(
            applied_after[a.origin_settlement_id], after_amount
        )
        released = subtract(effective, after_amount)
        if released:
            fields = releases[a.obligation_id]
            fields["credit_applied"] = _add(fields.get("credit_applied", ZERO), released)
        applications.append(
            CancellationApplication(
                originSettlementId=a.origin_settlement_id,
                settlementId=settlement.id,
                confirmationOrder=settlement.confirmation_order,
                transactionDate=settlement.transaction_date,
                obligationId=a.obligation_id,
                position=a.position,
                applicationTransactionId=a.transaction_id,
                originalApplied=money_response(a.amount, currency),
                appliedBefore=money_response(effective, currency),
                appliedAfter=money_response(after_amount, currency),
                released=money_response(released, currency),
                restatementTransactionId=None,
            )
        )
    return _ApplicationPlan(
        applications=applications,
        applied_before=applied_before,
        applied_after=applied_after,
    )


def _return_plan(
    graph: CancellationGraph,
    source: FinanceSettlement,
    blockers: list[str],
    currency: str,
) -> _ReturnPlan:
    returns: list[CancellationReturn] = []
    returned_before: dict[UUID, Decimal] = defaultdict(Decimal)
    returned_after: dict[UUID, Decimal] = defaultdict(Decimal)
    for row, settlement in graph.returns:
        assert settlement.paying_account_id is not None
        effective = ZERO if settlement.cancelled else row.amount
        receipt = graph.origins[row.origin_settlement_id][1]
        if effective and receipt.participant_id != settlement.participant_id:
            blockers.append(f"Credit Return {settlement.id} has incompatible receipt ownership.")
        after_return = ZERO if settlement.id == source.id else effective
        returned_before[row.origin_settlement_id] = _add(
            returned_before[row.origin_settlement_id], effective
        )
        returned_after[row.origin_settlement_id] = _add(
            returned_after[row.origin_settlement_id], after_return
        )
        returns.append(
            CancellationReturn(
                originSettlementId=row.origin_settlement_id,
                settlementId=settlement.id,
                confirmationOrder=settlement.confirmation_order,
                position=row.position,
                transactionId=row.transaction_id,
                transactionDate=settlement.transaction_date,
                payingAccountId=settlement.paying_account_id,
                returnAmount=money_response(settlement.amount, currency),
                originAmount=money_response(row.amount, currency),
                returnedBefore=money_response(effective, currency),
                returnedAfter=money_response(after_return, currency),
            )
        )
    return _ReturnPlan(
        returns=returns,
        returned_before=returned_before,
        returned_after=returned_after,
    )


async def _credit_views(
    session: AsyncSession, graph: CancellationGraph, currency: str
) -> dict[UUID, CreditOriginResponse]:
    source = graph.source
    return {
        origin.settlement_id: origin
        for participant_id in sorted(graph.participant_ids)
        for origin in await credit_origins(session, source.ledger_id, participant_id)
        if origin.amount.currency == currency
    }


async def _origin_plan(
    session: AsyncSession,
    graph: CancellationGraph,
    source: FinanceSettlement,
    original: ReceiptCorrectionFacts,
    credit_views: dict[UUID, CreditOriginResponse],
    applied_before: dict[UUID, Decimal],
    applied_after: dict[UUID, Decimal],
    returned_before: dict[UUID, Decimal],
    returned_after: dict[UUID, Decimal],
    expected: dict[UUID, Decimal],
    managed_balances: dict[UUID, Decimal],
    blockers: list[str],
    currency: str,
) -> _OriginPlan:
    origins: list[CancellationOrigin] = []
    available_by_origin: dict[UUID, Decimal] = {}
    for id, (origin_row, receipt) in sorted(graph.origins.items()):
        origin = credit_views.get(id)
        if origin is None:
            blockers.append(
                f"Credit Origin {id} has incompatible Participant or currency provenance."
            )
            continue
        amount_before = Decimal(origin.amount.amount)
        retained = ZERO if id == source.id else amount_before
        before_available = subtract(
            subtract(amount_before, applied_before[id]), returned_before[id]
        )
        available = subtract(subtract(retained, applied_after[id]), returned_after[id])
        if before_available != Decimal(origin.available.amount) or before_available < ZERO:
            blockers.append(f"Credit Origin {id} does not reconcile with its recorded lifecycle.")
        if available < ZERO:
            blockers.append(
                f"Credit Origin {id} cannot cover its actual Credit Returns after cancellation."
            )
        available_by_origin[id] = available
        expected[origin_row.liability_account_id] = subtract(available, before_available)
        managed_balances[origin_row.liability_account_id] = before_available
        original_credit = original.retained_credit
        if id != source.id:
            first = await session.scalar(
                select(FinanceSettlementCorrection.plan["before"])
                .where(FinanceSettlementCorrection.settlement_id == id)
                .order_by(FinanceSettlementCorrection.revision)
                .limit(1)
            )
            initial = (
                ReceiptCorrectionFacts.model_validate(first)
                if first is not None
                else await _facts(session, receipt)
            )
            original_credit = _original_receipt_facts(initial).retained_credit
        origins.append(
            CancellationOrigin(
                origin=origin,
                originalAmount=original_credit,
                retainedAfter=money_response(retained, currency),
                availableAfter=money_response(available, currency),
            )
        )
    return _OriginPlan(origins=origins, available_by_origin=available_by_origin)


def _obligation_plan(
    graph: CancellationGraph,
    releases: dict[UUID, dict[str, Decimal]],
    expected: dict[UUID, Decimal],
    managed_balances: dict[UUID, Decimal],
    blockers: list[str],
    currency: str,
) -> _ObligationPlan:
    obligations_before: dict[UUID, ObligationResponse] = {}
    obligations_after: dict[UUID, ObligationResponse] = {}
    for id, release in sorted(releases.items()):
        obligation = graph.obligations.get(id)
        if obligation is None:
            blockers.append(f"Obligation {id} has incompatible Participant or currency provenance.")
            continue
        after = _desired_obligation(obligation, release, currency)
        if any(Decimal(getattr(after, field).amount) < ZERO for field in release) or Decimal(
            after.remaining.amount
        ) > Decimal(after.principal.amount):
            blockers.append(f"Reopening Obligation {id} would exceed its effective principal.")
        obligations_before[id] = obligation
        obligations_after[id] = after
        expected[obligation.receivable_account_id] = subtract(
            Decimal(after.remaining.amount), Decimal(obligation.remaining.amount)
        )
        managed_balances[obligation.receivable_account_id] = Decimal(obligation.remaining.amount)
    return _ObligationPlan(before=obligations_before, after=obligations_after)


def _removed_effect_deltas(
    graph: CancellationGraph,
    before: ReceiptCorrectionFacts,
    blockers: list[str],
) -> dict[UUID, Decimal]:
    removed = [e for e in graph.effects if e.transaction_id in graph.removed_ids]
    if _total([Decimal(e.income.amount) for e in removed]) != Decimal(
        before.accepted_surplus.amount
    ):
        blockers.append("The Settlement's accepted surplus does not match its effective Income.")
    if _total([Decimal(e.expense.amount) for e in removed if e.expense]) != (
        Decimal(before.forgiveness_amount.amount) if before.forgiveness_amount else ZERO
    ):
        blockers.append("The Settlement's Forgiveness does not match its effective Expense.")
    deltas: dict[UUID, Decimal] = defaultdict(Decimal)
    for effect in removed:
        for movement in effect.movements:
            deltas[movement.account_id] = subtract(
                deltas[movement.account_id], Decimal(movement.amount.amount)
            )
    return deltas


async def _account_plan(
    session: AsyncSession,
    graph: CancellationGraph,
    source: FinanceSettlement,
    before: ReceiptCorrectionFacts,
    deltas: dict[UUID, Decimal],
    expected: dict[UUID, Decimal],
    managed_balances: dict[UUID, Decimal],
    blockers: list[str],
    currency: str,
) -> _AccountPlan:
    accounts: list[CorrectionAccountEffect] = []
    eligibility: list[tuple[str, str, str, str]] = []
    for id in sorted(graph.account_ids):
        balance = await get_finance_account_balance(
            session, ledger_id=source.ledger_id, account_id=id
        )
        if balance is None:
            blockers.append(f"Account {id} is missing from the Settlement Ledger.")
            continue
        account = balance.account
        await session.refresh(account)
        current = balance.current_balance
        eligibility.append((str(id), account.name, account.status, str(account.updated_at)))
        if id == source.receiving_account_id:
            amount = Decimal(before.amount.amount)
            expected[id] = amount.copy_negate() if account.nature == "asset" else amount
        elif id == source.paying_account_id:
            amount = Decimal(before.amount.amount)
            expected[id] = amount if account.nature == "asset" else amount.copy_negate()
        if (
            account.currency != currency
            or deltas[id] != expected.get(id, ZERO)
            or current != managed_balances.get(id, current)
        ):
            blockers.append(
                f"Account {account.name} movements cannot be reconciled with the cancellation."
            )
        accounts.append(
            CorrectionAccountEffect(
                accountId=id,
                nature=cast(Literal["asset", "liability"], account.nature),
                balanceBefore=money_response(current, currency),
                balanceAfter=money_response(_add(current, deltas[id]), currency),
            )
        )
    return _AccountPlan(accounts=accounts, eligibility=eligibility)


def _participant_positions(
    graph: CancellationGraph,
    obligations_after: dict[UUID, ObligationResponse],
    available_by_origin: dict[UUID, Decimal],
    credit_views: dict[UUID, CreditOriginResponse],
    currency: str,
) -> list[CorrectionParticipantPosition]:
    positions: list[CorrectionParticipantPosition] = []
    for participant_id in sorted(graph.participant_ids):
        participant_obligations = [
            o for o in graph.obligations.values() if o.participant_id == participant_id
        ]
        participant_origins = [
            o for o in credit_views.values() if o.participant_id == participant_id
        ]
        positions.append(
            CorrectionParticipantPosition(
                participantId=participant_id,
                outstandingReceivablesBefore=money_response(
                    _total([Decimal(o.remaining.amount) for o in participant_obligations]), currency
                ),
                outstandingReceivablesAfter=money_response(
                    _total(
                        [
                            Decimal(obligations_after.get(o.id, o).remaining.amount)
                            for o in participant_obligations
                        ]
                    ),
                    currency,
                ),
                availableCreditBefore=money_response(
                    _total([Decimal(o.available.amount) for o in participant_origins]), currency
                ),
                availableCreditAfter=money_response(
                    _total(
                        [
                            available_by_origin.get(o.settlement_id, Decimal(o.available.amount))
                            for o in participant_origins
                        ]
                    ),
                    currency,
                ),
            )
        )
    return positions


async def _preview_token(
    session: AsyncSession,
    graph: CancellationGraph,
    plan: SettlementCorrectionPreview,
    plans: list[dict[str, object]],
    eligibility: list[tuple[str, str, str, str]],
) -> str:
    source = graph.source
    participants = (
        await session.execute(
            select(FinanceParticipant.id, FinanceParticipant.updated_at).where(
                FinanceParticipant.id.in_(graph.participant_ids)
            )
        )
    ).all()
    return sha256(
        json.dumps(
            {
                "ledger": str(source.ledger_id),
                "revision": len(plans),
                "plan": plan.model_dump(mode="json", by_alias=True),
                "accounts": eligibility,
                "participants": sorted((str(id), str(updated)) for id, updated in participants),
                "settlements": sorted(str(id) for id in graph.settlement_ids),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


async def _build_plan(
    session: AsyncSession, graph: CancellationGraph, draft: SettlementCancellationDraft
) -> SettlementCorrectionPreview:
    source = graph.source
    currency = source.currency
    zero = money_response(ZERO, currency)
    blockers: list[str] = []
    before = await _plan_before(session, graph, draft, blockers)
    history = await _cancellation_history(session, graph, before, blockers)
    release_plan = _allocation_releases(before, zero)
    application_plan = _application_plan(graph, source, release_plan.releases, blockers, currency)
    return_plan = _return_plan(graph, source, blockers, currency)
    credit_views = await _credit_views(session, graph, currency)
    expected: dict[UUID, Decimal] = {}
    managed_balances: dict[UUID, Decimal] = {}
    origin_plan = await _origin_plan(
        session,
        graph,
        source,
        history.original,
        credit_views,
        application_plan.applied_before,
        application_plan.applied_after,
        return_plan.returned_before,
        return_plan.returned_after,
        expected,
        managed_balances,
        blockers,
        currency,
    )
    obligation_plan = _obligation_plan(
        graph, release_plan.releases, expected, managed_balances, blockers, currency
    )
    deltas = _removed_effect_deltas(graph, before, blockers)
    account_plan = await _account_plan(
        session,
        graph,
        source,
        before,
        deltas,
        expected,
        managed_balances,
        blockers,
        currency,
    )
    positions = _participant_positions(
        graph, obligation_plan.after, origin_plan.available_by_origin, credit_views, currency
    )
    plan = SettlementCorrectionPreview(
        previewToken="",
        settlementId=source.id,
        participantId=source.participant_id,
        originalScopeParticipantId=source.original_participant_id,
        participantPositions=positions,
        receivingAccountId=source.receiving_account_id,
        transactionDate=source.transaction_date,
        originalTransactionDate=source.original_transaction_date,
        originalConfirmedAt=source.confirmed_at,
        confirmationOrder=source.confirmation_order,
        selectedObligationIds=source.selected_obligation_ids,
        reason=draft.reason,
        excessDisposition="none",
        before=before,
        after=ReceiptCorrectionFacts(
            amount=zero,
            forgivenessAmount=zero if before.forgiveness_amount is not None else None,
            allocations=list(reversed(release_plan.allocations)),
            retainedCredit=zero,
            acceptedSurplus=zero,
            categoryId=None,
        ),
        obligationsBefore=list(obligation_plan.before.values()),
        obligationsAfter=list(obligation_plan.after.values()),
        financialEffectsBefore=graph.effects,
        financialEffectsAfter=[
            e for e in graph.effects if e.transaction_id not in graph.removed_ids
        ],
        accountEffects=account_plan.accounts,
        cancellation=SettlementCancellation(
            targetKind=cast(
                Literal["standard", "creditApplication", "creditReturn"], source.action_kind
            ),
            cashDidNotOccur=draft.cash_did_not_occur,
            blockedReasons=blockers,
            original=history.original,
            originalReceivingAccountId=history.original_receiving,
            payingAccountId=source.paying_account_id,
            allocationReleaseOrder=release_plan.order,
            applications=application_plan.applications,
            returns=return_plan.returns,
            origins=origin_plan.origins,
        ),
    )
    plan.preview_token = await _preview_token(
        session, graph, plan, history.plans, account_plan.eligibility
    )
    return plan


async def preview_settlement_cancellation(
    session: AsyncSession, *, owner_id: UUID, ledger_id: UUID, draft: SettlementCancellationDraft
) -> SettlementCorrectionPreview:
    graph = await _affected_graph(session, owner_id, ledger_id, draft.settlement_id, lock=False)
    return await _build_plan(session, graph, draft)


async def execute_settlement_cancellation(
    session: AsyncSession,
    *,
    owner_id: UUID,
    ledger_id: UUID,
    command: SettlementCancellationCommandV6,
) -> UUID:
    graph = await _affected_graph(session, owner_id, ledger_id, command.settlement_id, lock=True)
    plan = await _build_plan(session, graph, command)
    if plan.preview_token != command.preview_token:
        raise _stale_receipt()
    assert plan.cancellation is not None
    if plan.cancellation.blocked_reasons:
        raise problem(
            409, "finance_settlement_correction_ineligible", plan.cancellation.blocked_reasons[0]
        )
    source = graph.source
    record = FinanceSettlementCorrection(
        ledger_id=ledger_id,
        settlement_id=source.id,
        actor_id=owner_id,
        revision=await _revision(session, source.id) + 1,
        plan=plan.model_dump(mode="json", by_alias=True),
    )
    session.add(record)
    await session.flush()
    await session.execute(
        update(FinanceTransaction)
        .where(
            FinanceTransaction.ledger_id == ledger_id, FinanceTransaction.id.in_(graph.removed_ids)
        )
        .values(cancelled_by_settlement_correction_id=record.id)
    )
    # Release effective Allocations in the order used in the confirmed plan.
    allocations = {row.position: row for row in await _allocations(session, source.id)}
    for position in plan.cancellation.allocation_release_order:
        row = allocations[position]
        if row.kind == "cash":
            row.effective_cash_paid = ZERO
        else:
            row.effective_forgiven = ZERO
            row.transaction_id = None
    applications = {(a.settlement_id, a.position): a for a, _ in graph.applications}
    for a in plan.cancellation.applications:
        if Decimal(a.released.amount):
            applications[a.settlement_id, a.position].effective_amount = ZERO
    if source.id in graph.origins:
        origin, _ = graph.origins[source.id]
        origin.effective_amount = ZERO
    source.cancelled = True
    await session.flush()
    await _verify_effects(session, owner_id, graph, plan)
    return record.id


async def _verify_effects(
    session: AsyncSession,
    owner_id: UUID,
    graph: CancellationGraph,
    plan: SettlementCorrectionPreview,
) -> None:
    ledger_id = graph.source.ledger_id
    obligations = {
        o.id: o
        for participant_id in sorted(graph.participant_ids)
        for o in await list_participant_obligations(
            session, owner_id=owner_id, ledger_id=ledger_id, participant_id=participant_id
        )
    }
    if any(obligations[o.id] != o for o in plan.obligations_after):
        raise RuntimeError("Settlement cancellation Obligations diverged from the confirmed plan")
    credits = {
        o.settlement_id: o
        for participant_id in sorted(graph.participant_ids)
        for o in await credit_origins(session, ledger_id, participant_id)
    }
    assert plan.cancellation is not None
    for item in plan.cancellation.origins:
        actual = credits[item.origin.settlement_id]
        if actual.amount != item.retained_after or actual.available != item.available_after:
            raise RuntimeError("Settlement cancellation Credit diverged from the confirmed plan")
    for account_effect in plan.account_effects:
        balance = await get_finance_account_balance(
            session, ledger_id=ledger_id, account_id=account_effect.account_id
        )
        if balance is None or balance.current_balance != Decimal(
            account_effect.balance_after.amount
        ):
            raise RuntimeError("Settlement cancellation Account diverged from the confirmed plan")
    effects = await _read_financial_effects(
        session, {e.transaction_id for e in plan.financial_effects_before}, graph.source.currency
    )
    if effects != plan.financial_effects_after:
        raise RuntimeError(
            "Settlement cancellation financial effects diverged from the confirmed plan"
        )
