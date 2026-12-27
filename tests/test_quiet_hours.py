"""Tests for timezone-aware Quiet Hours sleep duration calculation."""

from __future__ import annotations

from datetime import datetime, timezone

from backend.quiet_hours import compute_sleep_schedule


def test_quiet_hours_disabled_returns_base_refresh() -> None:
    now = datetime(2026, 6, 1, 21, 30, tzinfo=timezone.utc)
    res = compute_sleep_schedule(
        now_utc=now,
        refresh_minutes=60,
        quiet_hours_enabled=False,
        quiet_start="22:00",
        quiet_end="07:00",
        tz_name="UTC",
    )
    assert res.refresh_minutes == 60
    assert res.extended_for_quiet_hours is False


def test_quiet_hours_daytime_unchanged() -> None:
    now = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    res = compute_sleep_schedule(
        now_utc=now,
        refresh_minutes=60,
        quiet_hours_enabled=True,
        quiet_start="22:00",
        quiet_end="07:00",
        tz_name="UTC",
    )
    assert res.refresh_minutes == 60
    assert res.extended_for_quiet_hours is False


def test_quiet_hours_overnight_entering_window() -> None:
    # 21:30 + 60m = 22:30 -> inside 22:00..07:00 -> should sleep 570 min (9h30m) until 07:00
    now = datetime(2026, 6, 1, 21, 30, tzinfo=timezone.utc)
    res = compute_sleep_schedule(
        now_utc=now,
        refresh_minutes=60,
        quiet_hours_enabled=True,
        quiet_start="22:00",
        quiet_end="07:00",
        tz_name="UTC",
    )
    assert res.extended_for_quiet_hours is True
    assert res.refresh_minutes == 570
    assert res.next_wake_utc == datetime(2026, 6, 2, 7, 0, tzinfo=timezone.utc)


def test_quiet_hours_early_morning_wake_extends_to_quiet_end() -> None:
    # 02:15 + 30m = 02:45 -> inside 22:00..07:00 -> sleep until 07:00 same day (285 min)
    now = datetime(2026, 6, 2, 2, 15, tzinfo=timezone.utc)
    res = compute_sleep_schedule(
        now_utc=now,
        refresh_minutes=30,
        quiet_hours_enabled=True,
        quiet_start="22:00",
        quiet_end="07:00",
        tz_name="UTC",
    )
    assert res.extended_for_quiet_hours is True
    assert res.refresh_minutes == 285
    assert res.next_wake_utc == datetime(2026, 6, 2, 7, 0, tzinfo=timezone.utc)


def test_quiet_hours_timezone_conversion_europe_berlin() -> None:
    # Summer in Europe/Berlin is UTC+2.
    # 19:30 UTC == 21:30 CEST. +60m => 22:30 CEST (inside 22:00-07:00 CEST).
    # Target wake = 07:00 CEST == 05:00 UTC next day => 9h30m = 570 min.
    now = datetime(2026, 7, 1, 19, 30, tzinfo=timezone.utc)
    res = compute_sleep_schedule(
        now_utc=now,
        refresh_minutes=60,
        quiet_hours_enabled=True,
        quiet_start="22:00",
        quiet_end="07:00",
        tz_name="Europe/Berlin",
    )
    assert res.extended_for_quiet_hours is True
    assert res.refresh_minutes == 570
    assert res.next_wake_utc == datetime(2026, 7, 2, 5, 0, tzinfo=timezone.utc)


def test_quiet_hours_daytime_window() -> None:
    # Non-wrapping window: 12:00 -> 15:00
    now = datetime(2026, 6, 1, 11, 30, tzinfo=timezone.utc)
    res = compute_sleep_schedule(
        now_utc=now,
        refresh_minutes=60,
        quiet_hours_enabled=True,
        quiet_start="12:00",
        quiet_end="15:00",
        tz_name="UTC",
    )
    assert res.extended_for_quiet_hours is True
    assert res.refresh_minutes == 210
    assert res.next_wake_utc == datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
