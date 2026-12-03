"""Closed original-fact correction intent, complete plans and retained history."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from core_console.modules.finance.advance_schemas import (
    AdvanceDraftV2,
    AdvanceResponse,
    ParticipantShareV2,
    SharedAdvanceResponse,
    _Projection,
)
from core_console.modules.finance.schemas import MoneyResponse
from core_console.modules.finance.settlement_schemas import CreditOriginResponse
from core_console.modules.finance.submission_commands import _civil_date_v1


class AdvanceCorrectionDraftV1(AdvanceDraftV2):
    participant_shares: list[ParticipantShareV2] = Field(alias="participantShares")
    advance_id: UUID = Field(alias="advanceId")
    reason: str = Field(strict=True, json_schema_extra={"maxLength": 500})

    @field_validator("reason")
    @classmethod
    def meaningful_reason(cls, value: str) -> str:
        value = value.strip()
        if not 1 <= len(value) <= 500:
            raise ValueError("Correction reason must contain 1 to 500 characters.")
        return value

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "advanceId": str(self.advance_id), "reason": self.reason}


class AdvanceCorrectionCommandV1(AdvanceCorrectionDraftV1):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class DebtorAttribution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_participant_id: UUID = Field(alias="originalParticipantId")
    corrected_participant_id: UUID = Field(alias="correctedParticipantId")


class AdvanceAttributionCorrectionDraft(AdvanceCorrectionDraftV1):
    debtor_attribution: DebtorAttribution = Field(alias="debtorAttribution")

    def canonical(self) -> dict[str, object]:
        return {
            **super().canonical(),
            "debtorAttribution": self.debtor_attribution.model_dump(mode="json", by_alias=True),
        }


class AdvanceAttributionCorrectionCommandV2(
    AdvanceAttributionCorrectionDraft, AdvanceCorrectionCommandV1
):
    pass


class AdvanceDateCorrectionDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    advance_id: UUID = Field(alias="advanceId")
    corrected_transaction_date: Annotated[date, BeforeValidator(_civil_date_v1)] = Field(
        alias="correctedTransactionDate"
    )
    reason: str = Field(strict=True, json_schema_extra={"maxLength": 500})

    @field_validator("reason")
    @classmethod
    def meaningful_reason(cls, value: str) -> str:
        return AdvanceCorrectionDraftV1.meaningful_reason(value)

    def canonical(self) -> dict[str, object]:
        return {
            "advanceId": str(self.advance_id),
            "correctedTransactionDate": self.corrected_transaction_date.isoformat(),
            "reason": self.reason,
        }


class AdvanceDateCorrectionCommandV3(AdvanceDateCorrectionDraft):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class AdvanceCancellationDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    advance_id: UUID = Field(alias="advanceId")
    kind: Literal["cancel"]
    reason: str = Field(strict=True, json_schema_extra={"maxLength": 500})

    @field_validator("reason")
    @classmethod
    def meaningful_reason(cls, value: str) -> str:
        return AdvanceCorrectionDraftV1.meaningful_reason(value)

    def canonical(self) -> dict[str, object]:
        return {"advanceId": str(self.advance_id), "kind": self.kind, "reason": self.reason}


class AdvanceCancellationCommandV4(AdvanceCancellationDraft):
    preview_token: str = Field(alias="previewToken", strict=True, pattern=r"^[0-9a-f]{64}$")

    def canonical(self) -> dict[str, object]:
        return {**super().canonical(), "previewToken": self.preview_token}


class CorrectionMovement(_Projection):
    account_id: UUID = Field(alias="accountId")
    amount: MoneyResponse
    role: Literal["source", "destination", "primary"]


class CorrectionFinancialEffect(_Projection):
    transaction_id: UUID = Field(alias="transactionId")
    kind: Literal["expense", "internalTransfer"]
    transaction_date: date = Field(alias="transactionDate")
    note: str | None
    movements: list[CorrectionMovement]
    owner_expense: MoneyResponse = Field(alias="ownerExpense")


class CorrectionAccountEffect(_Projection):
    account_id: UUID = Field(alias="accountId")
    nature: Literal["asset", "liability"]
    balance_before: MoneyResponse = Field(alias="balanceBefore")
    balance_after: MoneyResponse = Field(alias="balanceAfter")


class PreservedSurplusIncome(_Projection):
    transaction_id: UUID = Field(alias="transactionId")
    transaction_date: date = Field(alias="transactionDate")
    amount: MoneyResponse
    category_ids: list[UUID] = Field(alias="categoryIds")


class CorrectionCashRelease(_Projection):
    settlement_id: UUID = Field(alias="settlementId")
    confirmation_order: int = Field(alias="confirmationOrder")
    confirmed_at: datetime = Field(alias="confirmedAt")
    transaction_date: date = Field(alias="transactionDate")
    receipt_amount: MoneyResponse = Field(alias="receiptAmount")
    payer_participant_id: UUID | None = Field(
        default=None, alias="payerParticipantId", exclude_if=lambda value: value is None
    )
    obligation_id: UUID = Field(alias="obligationId")
    position: int
    cash_before: MoneyResponse = Field(alias="cashBefore")
    cash_after: MoneyResponse = Field(alias="cashAfter")
    released: MoneyResponse
    receiving_account_id: UUID | None = Field(
        default=None, alias="receivingAccountId", exclude_if=lambda value: value is None
    )
    preserved_surplus_income: PreservedSurplusIncome | None = Field(
        default=None, alias="preservedSurplusIncome", exclude_if=lambda value: value is None
    )
    credit_account_id: UUID = Field(alias="creditAccountId")
    credit_before: MoneyResponse = Field(alias="creditBefore")
    credit_after: MoneyResponse = Field(alias="creditAfter")
    financial_effect: CorrectionFinancialEffect = Field(alias="financialEffect")


class CorrectionForgivenessRestatement(_Projection):
    settlement_id: UUID = Field(alias="settlementId")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_date: date = Field(alias="transactionDate")
    obligation_id: UUID = Field(alias="obligationId")
    position: int
    expense_transaction_id: UUID = Field(alias="expenseTransactionId")
    original_forgiven: MoneyResponse = Field(alias="originalForgiven")
    forgiven_before: MoneyResponse = Field(alias="forgivenBefore")
    forgiven_after: MoneyResponse = Field(alias="forgivenAfter")


class CorrectionCreditApplication(_Projection):
    settlement_id: UUID = Field(alias="settlementId")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_date: date = Field(alias="transactionDate")
    obligation_id: UUID = Field(alias="obligationId")
    position: int
    application_transaction_id: UUID = Field(alias="applicationTransactionId")
    origin: CreditOriginResponse
    original_applied: MoneyResponse = Field(alias="originalApplied")
    applied_before: MoneyResponse = Field(alias="appliedBefore")
    applied_after: MoneyResponse = Field(alias="appliedAfter")
    restored: MoneyResponse
    financial_effect: CorrectionFinancialEffect | None = Field(alias="financialEffect")


class CorrectionParticipantPosition(_Projection):
    participant_id: UUID = Field(alias="participantId")
    outstanding_receivables_before: MoneyResponse = Field(alias="outstandingReceivablesBefore")
    outstanding_receivables_after: MoneyResponse = Field(alias="outstandingReceivablesAfter")
    available_credit_before: MoneyResponse = Field(alias="availableCreditBefore")
    available_credit_after: MoneyResponse = Field(alias="availableCreditAfter")


class CorrectionCreditReturn(_Projection):
    settlement_id: UUID = Field(alias="settlementId")
    confirmation_order: int = Field(alias="confirmationOrder")
    position: int
    transaction_id: UUID = Field(alias="transactionId")
    transaction_date: date = Field(alias="transactionDate")
    paying_account_id: UUID = Field(alias="payingAccountId")
    return_amount: MoneyResponse = Field(alias="returnAmount")
    origin_amount: MoneyResponse = Field(alias="originAmount")


class ReceiptCreditApplication(_Projection):
    settlement_id: UUID = Field(alias="settlementId")
    confirmation_order: int = Field(alias="confirmationOrder")
    transaction_date: date = Field(alias="transactionDate")
    obligation_id: UUID = Field(alias="obligationId")
    position: int
    application_transaction_id: UUID = Field(alias="applicationTransactionId")
    original_applied: MoneyResponse = Field(alias="originalApplied")
    applied_before: MoneyResponse = Field(alias="appliedBefore")
    applied_after: MoneyResponse = Field(alias="appliedAfter")
    released: MoneyResponse
    restatement_transaction_id: UUID | None = Field(alias="restatementTransactionId")


class CorrectionReturnedCreditOrigin(_Projection):
    origin: CreditOriginResponse
    receipt_amount: MoneyResponse = Field(alias="receiptAmount")
    retained_after: MoneyResponse = Field(alias="retainedAfter")
    available_after: MoneyResponse = Field(alias="availableAfter")
    applications: list[ReceiptCreditApplication]
    returns: list[CorrectionCreditReturn]


class AdvanceCorrectionPreview(_Projection):
    preview_token: str = Field(alias="previewToken")
    advance_id: UUID = Field(alias="advanceId")
    reason: str
    funding_changed: bool = Field(alias="fundingChanged")
    debtor_attribution: DebtorAttribution | None = Field(
        default=None, alias="debtorAttribution", exclude_if=lambda value: value is None
    )
    before: AdvanceResponse | SharedAdvanceResponse
    after: SharedAdvanceResponse
    financial_effects_before: list[CorrectionFinancialEffect] = Field(
        alias="financialEffectsBefore"
    )
    financial_effects_after: list[CorrectionFinancialEffect] = Field(alias="financialEffectsAfter")
    account_effects: list[CorrectionAccountEffect] = Field(alias="accountEffects")
    cash_releases: list[CorrectionCashRelease] = Field(default_factory=list, alias="cashReleases")
    forgiveness_restatements: list[CorrectionForgivenessRestatement] = Field(
        default_factory=list, alias="forgivenessRestatements", exclude_if=lambda value: not value
    )
    credit_applications: list[CorrectionCreditApplication] = Field(
        default_factory=list, alias="creditApplications", exclude_if=lambda value: not value
    )
    participant_positions: list[CorrectionParticipantPosition] = Field(
        default_factory=list, alias="participantPositions", exclude_if=lambda value: not value
    )
    returned_credit_origins: list[CorrectionReturnedCreditOrigin] = Field(
        default_factory=list, alias="returnedCreditOrigins", exclude_if=lambda value: not value
    )
    applied_credit_origins: list[CorrectionReturnedCreditOrigin] = Field(
        default_factory=list, alias="appliedCreditOrigins", exclude_if=lambda value: not value
    )


class AdvanceCorrectionResponse(AdvanceCorrectionPreview):
    id: UUID
    ledger_id: UUID = Field(alias="ledgerId")
    actor_id: UUID = Field(alias="actorId")
    confirmed_at: datetime = Field(alias="confirmedAt")
    revision: int
