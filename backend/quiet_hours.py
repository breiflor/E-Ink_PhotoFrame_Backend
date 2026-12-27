"""Timezone-aware Quiet Hours sleep duration calculator."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class SleepScheduleResult:
    refresh_minutes: int
    next_wake_utc: datetime
    extended_for_quiet_hours: bool


def parse_hhmm(value: str, fallback: time) -> time:
    try:
        parts = value.strip().split(":")
        return time(hour=int(parts[0]), minute=int(parts[1]))
    except (ValueError, IndexError, AttributeError):
        return fallback


def resolve_timezone(tz_name: str | None) -> ZoneInfo:
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            pass
    return ZoneInfo("UTC")


def _in_quiet_window(t: time, start: time, end: time) -> bool:
    if start == end:
        return False
    if start < end:
        return start <= t < end
    # Overnight wraparound (e.g. 22:00 -> 07:00)
    return t >= start or t < end


def compute_sleep_schedule(
    *,
    now_utc: datetime | None,
    refresh_minutes: int,
    quiet_hours_enabled: bool,
    quiet_start: str,
    quiet_end: str,
    tz_name: str = "UTC",
) -> SleepScheduleResult:
    """Compute how many minutes the ESP32 should sleep.

    If quiet hours are enabled and the normal next wake-up would fall inside
    [quiet_start, quiet_end) in the configured timezone, extend sleep so the
    panel wakes up right at quiet_end.
    """
    base_minutes = max(1, int(refresh_minutes))
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    normal_wake_utc = now + timedelta(minutes=base_minutes)
    if not quiet_hours_enabled:
        return SleepScheduleResult(
            refresh_minutes=base_minutes,
            next_wake_utc=normal_wake_utc,
            extended_for_quiet_hours=False,
        )

    tz = resolve_timezone(tz_name)
    start_t = parse_hhmm(quiet_start, time(22, 0))
    end_t = parse_hhmm(quiet_end, time(7, 0))
    if start_t == end_t:
        return SleepScheduleResult(
            refresh_minutes=base_minutes,
            next_wake_utc=normal_wake_utc,
            extended_for_quiet_hours=False,
        )

    local_wake = normal_wake_utc.astimezone(tz)
    if not _in_quiet_window(local_wake.time(), start_t, end_t):
        return SleepScheduleResult(
            refresh_minutes=base_minutes,
            next_wake_utc=normal_wake_utc,
            extended_for_quiet_hours=False,
        )

    # Calculate the quiet_end wall-clock datetime immediately following local_wake
    target_date = local_wake.date()
    if start_t > end_t and local_wake.time() >= start_t:
        target_date = target_date + timedelta(days=1)
    quiet_end_local = datetime.combine(target_date, end_t, tzinfo=tz)
    quiet_end_utc = quiet_end_local.astimezone(timezone.utc)

    delta_seconds = (quiet_end_utc - now).total_seconds()
    sleep_minutes = max(base_minutes, int(math.ceil(delta_seconds / 60.0)))
    final_wake_utc = now + timedelta(minutes=sleep_minutes)
    return SleepScheduleResult(
        refresh_minutes=sleep_minutes,
        next_wake_utc=final_wake_utc,
        extended_for_quiet_hours=True,
    )
