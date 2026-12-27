"""Synthetic tests for credit forecasting."""
from datetime import UTC, datetime, timedelta
from custom_components.powerni_ble.credit import forecast_credit, warning_active


def test_forecast_anchors_to_read_and_counts_down():
    at = datetime(2026, 2, 1, 12, tzinfo=UTC)
    estimate = forecast_credit(2, 42, at, at, at + timedelta(minutes=15), timedelta(minutes=45))
    assert estimate is not None
    assert estimate.exhaustion == at + timedelta(hours=8)
    assert estimate.hours_remaining == 7.75
    assert estimate.daily_spend == 6
    assert warning_active(estimate, 24) is True
    assert warning_active(estimate, 0) is False
    assert warning_active(estimate, 6) is False


def test_missing_zero_stale_and_negative():
    at = datetime(2026, 2, 1, 12, tzinfo=UTC)
    age = timedelta(minutes=45)
    assert forecast_credit(None, 42, at, at, at, age) is None
    assert forecast_credit(2, 0, at, at, at, age) is None
    assert forecast_credit(2, 42, at, at, at + timedelta(hours=1), age) is None
    assert forecast_credit(2, 42, at, at - timedelta(days=2), at, age) is None
    assert warning_active(None, 24) is None
    assert warning_active(None, 0) is False
    estimate = forecast_credit(-1, 42, at, at, at, age)
    assert estimate is not None and estimate.hours_remaining == 0
