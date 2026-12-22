"""Closed public projections for Finance Money values."""

from decimal import Decimal
from typing import cast

from core_console.modules.finance.money import CurrencyCode, Money
from core_console.modules.finance.schemas import MoneyResponse


def money_response(amount: Decimal, currency: str) -> MoneyResponse:
    """Project one exact amount as canonical public Money."""
    value = Money(amount=amount, currency=cast(CurrencyCode, currency))
    return MoneyResponse(amount=value.canonical_amount, currency=value.currency)
