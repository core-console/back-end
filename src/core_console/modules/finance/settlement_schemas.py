"""Frozen cash repayment intent and retained Allocation projections."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from core_console.modules.finance.advance_schemas import _Projection
from core_console.modules.finance.schemas import MoneyResponse
from core_console.modules.finance.submission_commands import (
    AllocationV1,
    OpeningBalanceV1,
    _TransactionCommandV1,
)


class SettlementDraftV1(_TransactionCommandV1):
    participant_id: UUID = Field(alias="participantId")
    receiving_account_id: UUID = Field(alias="receivingAccountId")
    amount: OpeningBalanceV1

    @model_validator(mode="after")
    def positive_receipt(self) -> Self:
        if Decimal(self.amount.amount) <= 0:
            raise ValueError("Cash repayment must be positive.")
        return self

    def canonical(self) -> dict[str, object]:
        return {
            "participantId": str(self.participant_id),
            "receivingAccountId": str(self.receiving_account_id),
            "transactionDate": self.transaction_date.isoformat(),
            "amount": self.amount.canonical(),
            "note": self.note,
        }


class SettlementCommandV1(SettlementDraftV1):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class SettlementDraftV2(SettlementDraftV1):
    excess_disposition: Literal["retainCredit"] = Field(alias="excessDisposition")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "excessDisposition": self.excess_disposition}


class SettlementCommandV2(SettlementDraftV2):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class SettlementDraftV3(SettlementDraftV1):
    excess_disposition: Literal["acceptIncome"] = Field(alias="excessDisposition")
    category_allocations: list[AllocationV1] = Field(
        alias="categoryAllocations", min_length=1, max_length=1
    )

    @model_validator(mode="after")
    def positive_income_classification(self) -> Self:
        amount = self.category_allocations[0].amount
        if amount.currency != self.amount.currency or not (
            0 < Decimal(amount.amount) <= Decimal(self.amount.amount)
        ):
            raise ValueError("Income classification must be positive and use the receipt currency.")
        return self

    def canonical(self) -> dict[str, object]:
        allocation = self.category_allocations[0]
        return {
            **super().canonical(),
            "excessDisposition": self.excess_disposition,
            "categoryAllocations": [
                {
                    "amount": allocation.amount.canonical(),
                    "categoryId": str(allocation.category_id) if allocation.category_id else None,
                }
            ],
        }


class SettlementCommandV3(SettlementDraftV3):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class SelectedScope(BaseModel):
    selected_obligation_ids: list[UUID] = Field(alias="selectedObligationIds", min_length=1)

    @model_validator(mode="after")
    def unique_selection(self) -> Self:
        if len(set(self.selected_obligation_ids)) != len(self.selected_obligation_ids):
            raise ValueError("Select each Obligation only once.")
        return self


class ForgivenessReason(BaseModel):
    reason: str = Field(strict=True, min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def explicit_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("A forgiveness reason is required.")
        return value


class ForgivenessDraftV5(_TransactionCommandV1, SelectedScope, ForgivenessReason):
    kind: Literal["forgiveness"]
    participant_id: UUID = Field(alias="participantId")
    amount: OpeningBalanceV1

    @model_validator(mode="after")
    def positive_forgiveness(self) -> Self:
        if Decimal(self.amount.amount) <= 0:
            raise ValueError("Forgiveness must be positive.")
        return self

    def canonical(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "participantId": str(self.participant_id),
            "selectedObligationIds": sorted(str(id) for id in self.selected_obligation_ids),
            "transactionDate": self.transaction_date.isoformat(),
            "amount": self.amount.canonical(),
            "reason": self.reason,
            "note": self.note,
        }


class ForgivenessCommandV5(ForgivenessDraftV5):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class ForgivenessAllocationResponse(_Projection):
    kind: Literal["forgiveness"] = "forgiveness"
    position: int
    obligation_id: UUID = Field(alias="obligationId")
    advance_id: UUID = Field(alias="advanceId")
    source_date: date = Field(alias="sourceDate")
    forgiven: MoneyResponse
    effective_forgiven: MoneyResponse | None = Field(
        default=None, alias="effectiveForgiven", exclude_if=lambda value: value is None
    )
    remaining_after: MoneyResponse = Field(alias="remainingAfter")
    effective_remaining_after: MoneyResponse | None = Field(
        default=None,
        alias="effectiveRemainingAfter",
        exclude_if=lambda value: value is None,
        description="Restated debt after this Allocation at the original Settlement boundary.",
    )


class ForgivenessPreview(_Projection):
    selected_allocation_order: list[UUID] = Field(exclude=True)
    preview_token: str = Field(alias="previewToken")
    amount: MoneyResponse
    expense: MoneyResponse
    outstanding_before: MoneyResponse = Field(alias="outstandingBefore")
    outstanding_after: MoneyResponse = Field(alias="outstandingAfter")
    allocations: list[ForgivenessAllocationResponse]


class _SettlementStatus(_Projection):
    cancelled: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    effective_amount: MoneyResponse | None = Field(
        default=None, alias="effectiveAmount", exclude_if=lambda value: value is None
    )


class ForgivenessResponse(_SettlementStatus, SelectedScope):
    kind: Literal["forgiveness"] = "forgiveness"
    id: UUID
    ledger_id: UUID = Field(alias="ledgerId")
    participant_id: UUID = Field(alias="participantId")
    original_participant_id: UUID | None = Field(
        default=None, alias="originalParticipantId", exclude_if=lambda value: value is None
    )
    transaction_date: date = Field(alias="transactionDate")
    original_transaction_date: date | None = Field(
        default=None, alias="originalTransactionDate", exclude_if=lambda value: value is None
    )
    amount: MoneyResponse
    effective_forgiveness_amount: MoneyResponse | None = Field(
        default=None, alias="effectiveForgivenessAmount", exclude_if=lambda value: value is None
    )
    reason: str
    note: str | None
    confirmed_at: datetime = Field(alias="confirmedAt")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_ids: list[UUID] = Field(alias="transactionIds")
    allocations: list[ForgivenessAllocationResponse]


class SelectedSettlementDraftV4(SettlementDraftV1, SelectedScope):
    def canonical(self) -> dict[str, object]:
        return {
            **super().canonical(),
            "selectedObligationIds": sorted(str(id) for id in self.selected_obligation_ids),
        }


class SelectedCreditSettlementDraftV4(SettlementDraftV2, SelectedScope):
    def canonical(self) -> dict[str, object]:
        return {
            **super().canonical(),
            "selectedObligationIds": sorted(str(id) for id in self.selected_obligation_ids),
        }


class SelectedIncomeSettlementDraftV4(SettlementDraftV3, SelectedScope):
    def canonical(self) -> dict[str, object]:
        return {
            **super().canonical(),
            "selectedObligationIds": sorted(str(id) for id in self.selected_obligation_ids),
        }


class SelectedSettlementCommandV4(SelectedSettlementDraftV4):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class SelectedCreditSettlementCommandV4(SelectedCreditSettlementDraftV4):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class SelectedIncomeSettlementCommandV4(SelectedIncomeSettlementDraftV4):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


type SettlementDraftV4 = (
    SelectedSettlementDraftV4 | SelectedCreditSettlementDraftV4 | SelectedIncomeSettlementDraftV4
)
type SettlementCommandV4 = (
    SelectedSettlementCommandV4
    | SelectedCreditSettlementCommandV4
    | SelectedIncomeSettlementCommandV4
)


class CashAllocationResponse(_Projection):
    position: int
    obligation_id: UUID = Field(alias="obligationId")
    advance_id: UUID = Field(alias="advanceId")
    source_date: date = Field(alias="sourceDate")
    cash_paid: MoneyResponse = Field(alias="cashPaid")
    original_cash_paid: MoneyResponse | None = Field(
        default=None, alias="originalCashPaid", exclude_if=lambda value: value is None
    )
    remaining_after: MoneyResponse = Field(alias="remainingAfter")
    original_remaining_after: MoneyResponse | None = Field(
        default=None, alias="originalRemainingAfter", exclude_if=lambda value: value is None
    )


class CombinedSettlementDraftV6(SettlementDraftV1, SelectedScope, ForgivenessReason):
    kind: Literal["combined"]
    forgiveness_amount: OpeningBalanceV1 = Field(alias="forgivenessAmount")

    @model_validator(mode="after")
    def positive_same_currency_forgiveness(self) -> Self:
        if Decimal(self.forgiveness_amount.amount) <= 0:
            raise ValueError("Combined forgiveness must be positive.")
        if self.forgiveness_amount.currency != self.amount.currency:
            raise ValueError("Cash and forgiveness must use one currency.")
        return self

    def canonical(self) -> dict[str, object]:
        return {
            **super().canonical(),
            "kind": self.kind,
            "selectedObligationIds": sorted(str(id) for id in self.selected_obligation_ids),
            "forgivenessAmount": self.forgiveness_amount.canonical(),
            "reason": self.reason,
        }


class CombinedSettlementCommandV6(CombinedSettlementDraftV6):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class CombinedCashAllocationResponse(CashAllocationResponse):
    kind: Literal["cash"] = "cash"
    effective_cash_paid: MoneyResponse | None = Field(
        default=None, alias="effectiveCashPaid", exclude_if=lambda value: value is None
    )
    effective_remaining_after: MoneyResponse | None = Field(
        default=None,
        alias="effectiveRemainingAfter",
        exclude_if=lambda value: value is None,
        description="Restated debt after this Allocation at the original Settlement boundary.",
    )


class CombinedSettlementPreview(_Projection):
    selected_allocation_order: list[UUID] = Field(exclude=True)
    kind: Literal["combined"] = "combined"
    preview_token: str = Field(alias="previewToken")
    receiving_balance: MoneyResponse = Field(alias="receivingBalance")
    receiving_balance_after: MoneyResponse = Field(alias="receivingBalanceAfter")
    amount: MoneyResponse
    forgiveness_amount: MoneyResponse = Field(alias="forgivenessAmount")
    expense: MoneyResponse
    outstanding_before: MoneyResponse = Field(alias="outstandingBefore")
    outstanding_after: MoneyResponse = Field(alias="outstandingAfter")
    allocations: list[CombinedCashAllocationResponse | ForgivenessAllocationResponse]


class CombinedSettlementResponse(_SettlementStatus, SelectedScope):
    kind: Literal["combined"] = "combined"
    id: UUID
    ledger_id: UUID = Field(alias="ledgerId")
    participant_id: UUID = Field(alias="participantId")
    original_participant_id: UUID | None = Field(
        default=None, alias="originalParticipantId", exclude_if=lambda value: value is None
    )
    receiving_account_id: UUID = Field(alias="receivingAccountId")
    transaction_date: date = Field(alias="transactionDate")
    original_transaction_date: date | None = Field(
        default=None, alias="originalTransactionDate", exclude_if=lambda value: value is None
    )
    amount: MoneyResponse
    forgiveness_amount: MoneyResponse = Field(alias="forgivenessAmount")
    effective_cash_amount: MoneyResponse | None = Field(
        default=None, alias="effectiveCashAmount", exclude_if=lambda value: value is None
    )
    effective_forgiveness_amount: MoneyResponse | None = Field(
        default=None, alias="effectiveForgivenessAmount", exclude_if=lambda value: value is None
    )
    accepted_surplus: MoneyResponse | None = Field(
        default=None, alias="acceptedSurplus", exclude_if=lambda value: value is None
    )
    income_transaction_id: UUID | None = Field(
        default=None, alias="incomeTransactionId", exclude_if=lambda value: value is None
    )
    reason: str
    note: str | None
    confirmed_at: datetime = Field(alias="confirmedAt")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_ids: list[UUID] = Field(alias="transactionIds")
    allocations: list[CombinedCashAllocationResponse | ForgivenessAllocationResponse]
    credit_origin: CreditOriginResponse | None = Field(
        default=None, alias="creditOrigin", exclude_if=lambda value: value is None
    )


class SettlementPreview(_Projection):
    preview_token: str = Field(alias="previewToken")
    receiving_balance: MoneyResponse = Field(alias="receivingBalance")
    receiving_balance_after: MoneyResponse = Field(alias="receivingBalanceAfter")
    amount: MoneyResponse
    outstanding_before: MoneyResponse = Field(alias="outstandingBefore")
    outstanding_after: MoneyResponse = Field(alias="outstandingAfter")
    allocations: list[CashAllocationResponse]


class CreditSettlementPreview(SettlementPreview):
    retained_credit: MoneyResponse = Field(alias="retainedCredit")
    available_credit_before: MoneyResponse = Field(alias="availableCreditBefore")
    available_credit_after: MoneyResponse = Field(alias="availableCreditAfter")


class IncomeSettlementPreview(SettlementPreview):
    accepted_surplus: MoneyResponse = Field(alias="acceptedSurplus")
    category_allocations: list[AllocationV1] = Field(alias="categoryAllocations")
    available_credit_before: MoneyResponse = Field(alias="availableCreditBefore")
    available_credit_after: MoneyResponse = Field(alias="availableCreditAfter")


class CreditOriginResponse(_Projection):
    settlement_id: UUID = Field(alias="settlementId")
    ledger_id: UUID = Field(alias="ledgerId")
    participant_id: UUID = Field(alias="participantId")
    receiving_account_id: UUID = Field(alias="receivingAccountId")
    liability_account_id: UUID = Field(alias="liabilityAccountId")
    transaction_id: UUID = Field(alias="transactionId")
    transaction_date: date = Field(alias="transactionDate")
    confirmed_at: datetime = Field(alias="confirmedAt")
    confirmation_order: int = Field(alias="confirmationOrder")
    amount: MoneyResponse
    available: MoneyResponse
    has_returned_credit: Literal[True] | None = Field(
        default=None, alias="hasReturnedCredit", exclude_if=lambda value: value is None
    )


class SettlementResponse(_SettlementStatus):
    id: UUID
    ledger_id: UUID = Field(alias="ledgerId")
    participant_id: UUID = Field(alias="participantId")
    original_participant_id: UUID | None = Field(
        default=None, alias="originalParticipantId", exclude_if=lambda value: value is None
    )
    receiving_account_id: UUID = Field(alias="receivingAccountId")
    transaction_date: date = Field(alias="transactionDate")
    original_transaction_date: date | None = Field(
        default=None, alias="originalTransactionDate", exclude_if=lambda value: value is None
    )
    amount: MoneyResponse
    note: str | None
    confirmed_at: datetime = Field(alias="confirmedAt")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_ids: list[UUID] = Field(alias="transactionIds")
    allocations: list[CashAllocationResponse]


class CreditSettlementResponse(SettlementResponse):
    credit_origin: CreditOriginResponse = Field(alias="creditOrigin")


class IncomeSettlementResponse(SettlementResponse):
    accepted_surplus: MoneyResponse = Field(alias="acceptedSurplus")
    income_transaction_id: UUID = Field(alias="incomeTransactionId")
    credit_origin: CreditOriginResponse | None = Field(
        default=None, alias="creditOrigin", exclude_if=lambda origin: origin is None
    )


class ParticipantPositionResponse(_Projection):
    currency: str
    outstanding_receivables: MoneyResponse = Field(alias="outstandingReceivables")
    available_credits: MoneyResponse = Field(alias="availableCredits")
    net_exposure: MoneyResponse = Field(alias="netExposure")


type SettlementHistoryKind = Literal[
    "cashReceipt", "combined", "forgiveness", "creditApplication", "creditReturn"
]


class SettlementHistorySummary(_Projection):
    id: UUID
    ledger_id: UUID = Field(alias="ledgerId")
    participant_id: UUID = Field(alias="participantId")
    kind: SettlementHistoryKind
    transaction_date: date = Field(alias="transactionDate")
    confirmation_order: int = Field(alias="confirmationOrder")
    cancelled: bool
    amount: MoneyResponse = Field(
        description="The effective amount shown in history, or the recorded amount if unchanged."
    )
    original_credit_applied: MoneyResponse | None = Field(
        default=None, alias="originalCreditApplied", exclude_if=lambda value: value is None
    )
    forgiveness_amount: MoneyResponse | None = Field(
        default=None,
        alias="forgivenessAmount",
        description="The effective forgiven amount shown for a combined Settlement.",
        exclude_if=lambda value: value is None,
    )


class SelectedSettlementResponse(SettlementResponse, SelectedScope):
    pass


class SelectedCreditSettlementResponse(CreditSettlementResponse, SelectedScope):
    pass


class SelectedIncomeSettlementResponse(IncomeSettlementResponse, SelectedScope):
    pass


class CreditApplicationDraftV7(_TransactionCommandV1, SelectedScope):
    kind: Literal["creditApplication"]
    participant_id: UUID = Field(alias="participantId")
    amount: OpeningBalanceV1

    @model_validator(mode="after")
    def positive_application(self) -> Self:
        if Decimal(self.amount.amount) <= 0:
            raise ValueError("Credit application must be positive.")
        return self

    def canonical(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "participantId": str(self.participant_id),
            "selectedObligationIds": sorted(str(id) for id in self.selected_obligation_ids),
            "transactionDate": self.transaction_date.isoformat(),
            "amount": self.amount.canonical(),
            "note": self.note,
        }


class CreditApplicationCommandV7(CreditApplicationDraftV7):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class CreditApplicationAllocationResponse(_Projection):
    kind: Literal["creditApplication"] = "creditApplication"
    position: int
    obligation_id: UUID = Field(alias="obligationId")
    advance_id: UUID = Field(alias="advanceId")
    source_date: date = Field(alias="sourceDate")
    origin_settlement_id: UUID = Field(alias="originSettlementId")
    credit_applied: MoneyResponse = Field(alias="creditApplied")
    effective_credit_applied: MoneyResponse | None = Field(
        default=None, alias="effectiveCreditApplied", exclude_if=lambda amount: amount is None
    )
    remaining_after: MoneyResponse = Field(alias="remainingAfter")


class CreditConsumptionResponse(_Projection):
    origin_settlement_id: UUID = Field(alias="originSettlementId")
    origin_transaction_id: UUID = Field(alias="originTransactionId")
    liability_account_id: UUID = Field(alias="liabilityAccountId")
    origin_date: date = Field(alias="originDate")
    origin_confirmation_order: int = Field(alias="originConfirmationOrder")
    amount: MoneyResponse
    effective_amount: MoneyResponse | None = Field(
        default=None, alias="effectiveAmount", exclude_if=lambda value: value is None
    )
    available_before: MoneyResponse = Field(alias="availableBefore")
    available_after: MoneyResponse = Field(alias="availableAfter")


class CreditApplicationPreview(_Projection):
    kind: Literal["creditApplication"] = "creditApplication"
    preview_token: str = Field(alias="previewToken")
    amount: MoneyResponse
    available_credit_before: MoneyResponse = Field(alias="availableCreditBefore")
    available_credit_after: MoneyResponse = Field(alias="availableCreditAfter")
    outstanding_before: MoneyResponse = Field(alias="outstandingBefore")
    outstanding_after: MoneyResponse = Field(alias="outstandingAfter")
    allocations: list[CreditApplicationAllocationResponse]
    origins: list[CreditConsumptionResponse]


class CreditApplicationResponse(_SettlementStatus, SelectedScope):
    kind: Literal["creditApplication"] = "creditApplication"
    id: UUID
    ledger_id: UUID = Field(alias="ledgerId")
    participant_id: UUID = Field(alias="participantId")
    transaction_date: date = Field(alias="transactionDate")
    amount: MoneyResponse
    note: str | None
    confirmed_at: datetime = Field(alias="confirmedAt")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_ids: list[UUID] = Field(alias="transactionIds")
    allocations: list[CreditApplicationAllocationResponse]
    origins: list[CreditConsumptionResponse]


class CreditReturnDraftV8(_TransactionCommandV1):
    kind: Literal["creditReturn"]
    participant_id: UUID = Field(alias="participantId")
    paying_account_id: UUID = Field(alias="payingAccountId")
    amount: OpeningBalanceV1

    @model_validator(mode="after")
    def positive_return(self) -> Self:
        if Decimal(self.amount.amount) <= 0:
            raise ValueError("Credit return must be positive.")
        return self

    def canonical(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "participantId": str(self.participant_id),
            "payingAccountId": str(self.paying_account_id),
            "transactionDate": self.transaction_date.isoformat(),
            "amount": self.amount.canonical(),
            "note": self.note,
        }


class CreditReturnCommandV8(CreditReturnDraftV8):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class CreditReturnPreview(_Projection):
    kind: Literal["creditReturn"] = "creditReturn"
    preview_token: str = Field(alias="previewToken")
    amount: MoneyResponse
    paying_balance: MoneyResponse = Field(alias="payingBalance")
    paying_balance_after: MoneyResponse = Field(alias="payingBalanceAfter")
    available_credit_before: MoneyResponse = Field(alias="availableCreditBefore")
    available_credit_after: MoneyResponse = Field(alias="availableCreditAfter")
    origins: list[CreditConsumptionResponse]


class CreditReturnResponse(_SettlementStatus):
    kind: Literal["creditReturn"] = "creditReturn"
    id: UUID
    ledger_id: UUID = Field(alias="ledgerId")
    participant_id: UUID = Field(alias="participantId")
    paying_account_id: UUID = Field(alias="payingAccountId")
    transaction_date: date = Field(alias="transactionDate")
    amount: MoneyResponse
    note: str | None
    confirmed_at: datetime = Field(alias="confirmedAt")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_ids: list[UUID] = Field(alias="transactionIds")
    origins: list[CreditConsumptionResponse]


type SettlementSource = (
    CreditReturnResponse
    | CreditApplicationResponse
    | CombinedSettlementResponse
    | ForgivenessResponse
    | SelectedIncomeSettlementResponse
    | SelectedCreditSettlementResponse
    | SelectedSettlementResponse
    | IncomeSettlementResponse
    | CreditSettlementResponse
    | SettlementResponse
)
