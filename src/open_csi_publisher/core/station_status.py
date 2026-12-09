"""Station status computations for the /status page (api/routers/status.py).

Pure functions only: no file, network or database access, and "now" is always
passed in explicitly, so every threshold here is testable against fixed
synthetic data. All timestamps are naive UTC, matching how the TOA5 parser
treats logger timestamps.

Thresholds are module constants on purpose: the status page must work without
any configuration change (no new Settings, no new dataset-config fields).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Literal

import numpy as np
import xarray as xr

WINDOW_HOURS = 12

# A record is "on time" while its age is within LATE_AFTER_INTERVALS logging
# intervals plus a grace period covering LoggerNet's collection latency.
LATE_AFTER_INTERVALS = 2
COLLECTION_GRACE = timedelta(minutes=10)
# Used when the logging interval can't be detected (fewer than two records).
FALLBACK_ON_TIME = timedelta(hours=1)

# 12 V lead-acid systems, the common case for CSI stations.
BATTERY_WARNING_BELOW = 11.5
BATTERY_CRITICAL_BELOW = 11.0

Freshness = Literal["ok", "late", "stale"]
Level = Literal["ok", "unknown", "warning", "critical"]

_HOUR = np.timedelta64(3600, "s")


def _as_datetime64(times) -> np.ndarray:
    return np.asarray(times, dtype="datetime64[ns]")


def detect_interval(times) -> timedelta | None:
    """The logging interval, as the median spacing between records — robust to
    a few missing records. None with fewer than two distinct timestamps."""
    values = np.unique(_as_datetime64(times))
    if values.size < 2:
        return None
    median_ns = np.median(np.diff(values).astype("timedelta64[ns]").astype(np.int64))
    return timedelta(microseconds=float(median_ns) / 1000)


def expected_per_hour(interval: timedelta | None) -> int | None:
    if interval is None or interval.total_seconds() <= 0:
        return None
    return max(1, round(3600 / interval.total_seconds()))


def bucket_indices(times, now: datetime, hours: int = WINDOW_HOURS) -> np.ndarray:
    """For each timestamp, its hourly bucket index in [0, hours), or -1 when
    older than the window. Bucket i covers the ages [hours-1-i, hours-i) hours,
    so the last bucket is the past hour. A timestamp after `now` (logger clock
    slightly ahead) counts in the last bucket rather than being dropped."""
    values = _as_datetime64(times)
    age_hours = (np.datetime64(now, "ns") - values) / _HOUR
    age_hours = np.maximum(age_hours, 0.0)
    # An age in [k, k+1) hours lands k buckets back from the last one, so with
    # now=14:00 the past-hour bucket (13:00, 14:00] holds 14:00 but not 13:00.
    steps_back = np.floor(age_hours).astype(np.int64)
    indices = hours - 1 - steps_back
    return np.where(indices >= 0, indices, -1)


def hourly_counts(times, now: datetime, hours: int = WINDOW_HOURS) -> list[int]:
    indices = bucket_indices(times, now, hours)
    counts = np.bincount(indices[indices >= 0], minlength=hours)
    return [int(c) for c in counts[:hours]]


def classify_freshness(age: timedelta | None, interval: timedelta | None) -> Freshness:
    if age is None or age > timedelta(hours=WINDOW_HOURS):
        return "stale"
    on_time = (
        LATE_AFTER_INTERVALS * interval + COLLECTION_GRACE
        if interval is not None
        else FALLBACK_ON_TIME
    )
    return "ok" if age <= on_time else "late"


def format_age(age: timedelta | None) -> str:
    if age is None:
        return "never"
    seconds = max(int(age.total_seconds()), 0)
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


# --- battery ----------------------------------------------------------------

_BATTERY_NAME = re.compile(r"^batt|batt.*volt|battery", re.IGNORECASE)
_VOLT_UNITS = {"v", "volt", "volts", "vdc"}
_AGG_PREFERENCE = {"min": 0, "smp": 1, "avg": 2}


@dataclass(frozen=True)
class BatterySummary:
    column: str
    latest: float | None
    minimum: float | None
    hourly_min: list[float | None]
    level: Level


def find_battery_column(ds: xr.Dataset, configured: Iterable[str] = ()) -> str | None:
    """The raw column holding battery voltage. A column the dataset config maps
    to standard_name `battery_voltage` wins; otherwise one is detected from the
    TOA5 header: a battery-like name (BattV, Batt_Volt, battery_voltage...) with
    volt units, preferring the minimum over a sample over an average, since a
    minimum is what reveals a battery sagging under load."""
    for name in configured:
        if name in ds.data_vars:
            return name

    candidates = []
    for name, var in ds.data_vars.items():
        units = str(var.attrs.get("loggernet_units", "")).strip().lower()
        if not _BATTERY_NAME.search(str(name)) or units not in _VOLT_UNITS:
            continue
        agg = str(var.attrs.get("loggernet_agg_type", "")).strip().lower()
        candidates.append((_AGG_PREFERENCE.get(agg, len(_AGG_PREFERENCE)), str(name)))
    return min(candidates)[1] if candidates else None


def classify_battery(volts: float | None) -> Level:
    if volts is None:
        return "unknown"
    if volts < BATTERY_CRITICAL_BELOW:
        return "critical"
    if volts < BATTERY_WARNING_BELOW:
        return "warning"
    return "ok"


def battery_summary(
    ds: xr.Dataset, column: str, now: datetime, hours: int = WINDOW_HOURS
) -> BatterySummary:
    """Latest and minimum voltage over the window, plus the minimum of each
    hourly bucket (the sparkline). NaN readings are ignored, so a battery
    column that is entirely NaN reports None ("n/a"), never a stale value."""
    values = _float_values(ds[column])
    indices = bucket_indices(ds["time"].values, now, hours)
    in_window = (indices >= 0) & ~np.isnan(values)

    hourly_min: list[float | None] = []
    for i in range(hours):
        bucket = values[in_window & (indices == i)]
        hourly_min.append(float(bucket.min()) if bucket.size else None)

    valid = values[in_window]
    latest = float(valid[-1]) if valid.size else None
    minimum = float(valid.min()) if valid.size else None
    return BatterySummary(column, latest, minimum, hourly_min, classify_battery(latest))


def _float_values(var: xr.DataArray) -> np.ndarray:
    try:
        return np.asarray(var.values, dtype=float)
    except (TypeError, ValueError):
        return np.full(var.shape, np.nan)
