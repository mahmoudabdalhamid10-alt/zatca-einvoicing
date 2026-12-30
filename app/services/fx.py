"""Exchange rates captured at the moment an invoice is issued.

The rate used for an invoice is written onto the invoice row together with its
source and capture time. Nothing downstream ever recomputes it, so a later rate
change cannot move the SAR equivalent of a document that was already issued.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import FxRate, Tenant
from ..money import D, round4

# Indicative rates used by the demo and the tests. A real deployment plugs a
# bank or SAMA feed in behind get_rate(); the snapshot logic does not change.
DEFAULT_RATES: dict[str, Decimal] = {
    "SAR": D("1"),
    "USD": D("3.75"),
    "EUR": D("4.06"),
    "GBP": D("4.74"),
    "AED": D("1.0208"),
}


class FxError(ValueError):
    pass


def get_rate(session: Session, tenant: Tenant, currency: str, *, source: str = "fixed") -> FxRate:
    currency = currency.upper()
    if currency == tenant.default_currency:
        return FxRate(
            tenant_id=tenant.id, base=currency, quote="SAR", rate=D("1"),
            source="identity", captured_at=dt.datetime.utcnow(),
        )
    stored = session.execute(
        select(FxRate)
        .where(FxRate.base == currency, FxRate.quote == "SAR")
        .order_by(FxRate.captured_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if stored:
        return stored
    if currency not in DEFAULT_RATES:
        raise FxError(f"No exchange rate configured for {currency}")
    return FxRate(
        tenant_id=tenant.id, base=currency, quote="SAR",
        rate=round4(DEFAULT_RATES[currency]), source=source,
        captured_at=dt.datetime.utcnow(),
    )
