"""Credit forecast calculated from meter readings; no additional BLE traffic."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite

CONF_CREDIT_WARNING_HOURS = "credit_warning_hours"
DEFAULT_CREDIT_WARNING_HOURS = 24
MAX_CREDIT_WARNING_HOURS = 168


@dataclass(frozen=True)
class CreditForecast:
    hours_remaining: float
    exhaustion: datetime
    daily_spend: float
    balance_read_at: datetime
    spend_read_at: datetime


def forecast_credit(
    balance: float | None,
    weekly_spend: float | None,
    balance_read_at: datetime | None,
    spend_read_at: datetime | None,
    now: datetime,
    max_balance_age: timedelta,
    max_spend_age: timedelta = timedelta(hours=24),
) -> CreditForecast | None:
    """Return no estimate when missing, invalid or stale inputs would mislead."""
    if (balance is None or weekly_spend is None or not isfinite(balance)
            or not isfinite(weekly_spend) or weekly_spend <= 0
            or balance_read_at is None or spend_read_at is None
            or any(t.tzinfo is None for t in (now, balance_read_at, spend_read_at))):
        return None
    now, balance_read_at, spend_read_at = (
        t.astimezone(UTC) for t in (now, balance_read_at, spend_read_at)
    )
    if not (timedelta(0) <= now - balance_read_at <= max_balance_age
            and timedelta(0) <= now - spend_read_at <= max_spend_age):
        return None
    try:
        exhaustion = balance_read_at + timedelta(hours=max(0.0, balance) * 168 / weekly_spend)
    except (OverflowError, ValueError):
        return None
    return CreditForecast(
        max(0.0, (exhaustion - now).total_seconds() / 3600),
        exhaustion, weekly_spend / 7, balance_read_at, spend_read_at
    )


def warning_active(forecast: CreditForecast | None, threshold: float) -> bool | None:
    """Disabled is off; an unknown estimate must never trigger a warning."""
    if threshold <= 0:
        return False
    return None if forecast is None else forecast.hours_remaining <= threshold
