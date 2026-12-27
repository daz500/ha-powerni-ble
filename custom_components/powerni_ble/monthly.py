"""Normalize the keypad's month-labelled GBP archive after the previous-month screen."""

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite

MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
MonthlyRecords = dict[str, dict[str, float | str | None]]


def month_before(today: date, offset: int) -> tuple[str, str]:
    """Return ISO year-month and LCD label for a calendar month offset."""
    year, month0 = divmod(today.year * 12 + today.month - 1 - offset, 12)
    return f"{year:04d}-{month0 + 1:02d}", MONTHS[month0]


def build_spend_history(
    records: MonthlyRecords, previous_month: float | None, today: date
) -> dict[str, float]:
    """Date a verified sequence; never invent a month or use a stale anchor.

    Key 2 reports PREV MNTH, followed by the next older months newest-first.
    Stop at the first sequence mismatch, missing value or unsupported unit.
    The twelfth older label lies outside the rolling 12 completed months.
    """
    if previous_month is None or not isfinite(previous_month):
        return {}
    last_period, _ = month_before(today, 1)
    history = {last_period: previous_month}
    for offset, (label, record) in enumerate(records.items(), start=2):
        if offset > 12:
            break
        period, expected = month_before(today, offset)
        value = record.get("value")
        if (
            label != expected
            or record.get("unit") not in (None, "GBP")
            or not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not isfinite(value)
        ):
            break
        history[period] = float(value)
    return dict(sorted(history.items()))


def current_history(history: dict[str, float] | None, today: date) -> bool:
    """Reject snapshots anchored to an older calendar month."""
    return bool(history) and month_before(today, 1)[0] == max(history or {})


def spend_summary(history: dict[str, float] | None) -> dict[str, float | str] | None:
    """Return statistics only for twelve distinct, contiguous completed months."""
    if history is None or len(history) != 12:
        return None
    periods = sorted(history)
    latest = date.fromisoformat(periods[-1] + "-01")
    expected = sorted(month_before(latest, offset)[0] for offset in range(12))
    if periods != expected or not all(isfinite(value) for value in history.values()):
        return None
    total = sum((Decimal(str(value)) for value in history.values()), Decimal(0))
    penny = Decimal("0.01")
    high = max(periods, key=history.__getitem__)
    low = min(periods, key=history.__getitem__)
    return {
        "total": float(total.quantize(penny, rounding=ROUND_HALF_UP)),
        "average": float((total / 12).quantize(penny, rounding=ROUND_HALF_UP)),
        "highest": history[high],
        "highest_month": high,
        "lowest": history[low],
        "lowest_month": low,
        "start_month": periods[0],
        "end_month": periods[-1],
    }
