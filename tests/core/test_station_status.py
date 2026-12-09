from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from open_csi_publisher.core import station_status as ss

NOW = datetime(2026, 7, 19, 14, 0, 0)


def _times(start: datetime, n: int, step_minutes: int = 10) -> np.ndarray:
    return pd.date_range(start, periods=n, freq=f"{step_minutes}min").to_numpy()


# --- interval / hourly counts / freshness ----------------------------------


def test_detect_interval_is_median_spacing():
    times = _times(datetime(2026, 7, 19, 0, 0), 10)
    # one missing record must not change the detected interval
    times = np.delete(times, 4)
    assert ss.detect_interval(times) == timedelta(minutes=10)


def test_detect_interval_needs_two_records():
    assert ss.detect_interval(_times(NOW, 1)) is None
    assert ss.detect_interval(np.array([], dtype="datetime64[ns]")) is None


@pytest.mark.parametrize(
    ("interval", "expected"),
    [
        (timedelta(minutes=10), 6),
        (timedelta(minutes=1), 60),
        (timedelta(hours=1), 1),
        (timedelta(hours=3), 1),
        (None, None),
    ],
)
def test_expected_per_hour(interval, expected):
    assert ss.expected_per_hour(interval) == expected


def test_hourly_counts_buckets_end_at_now_and_show_a_gap():
    # 10-minute data from 02:10 to 14:00, with 09:00-10:00 missing entirely
    times = pd.date_range(datetime(2026, 7, 19, 2, 10), NOW, freq="10min")
    gap = (times > datetime(2026, 7, 19, 9, 0)) & (times <= datetime(2026, 7, 19, 10, 0))
    times = times[~gap]
    counts = ss.hourly_counts(times.to_numpy(), NOW)
    assert len(counts) == ss.WINDOW_HOURS
    # bucket i covers ages [11-i, 12-i) h; with now=14:00, bucket 7 holds 09:10..10:00
    assert counts[7] == 0
    assert counts[-1] == 6
    assert sum(counts) == 12 * 6 - 6


def test_hourly_counts_ignores_records_older_than_window_and_puts_future_in_last_hour():
    times = np.array(
        [np.datetime64(NOW - timedelta(hours=13)), np.datetime64(NOW + timedelta(minutes=5))],
        dtype="datetime64[ns]",
    )
    counts = ss.hourly_counts(times, NOW)
    assert sum(counts) == 1
    assert counts[-1] == 1


@pytest.mark.parametrize(
    ("age", "interval", "expected"),
    [
        (timedelta(minutes=5), timedelta(minutes=10), "ok"),
        (timedelta(minutes=30), timedelta(minutes=10), "ok"),
        (timedelta(minutes=31), timedelta(minutes=10), "late"),
        (timedelta(hours=11), timedelta(minutes=10), "late"),
        (timedelta(hours=13), timedelta(minutes=10), "stale"),
        (timedelta(minutes=50), None, "ok"),
        (timedelta(hours=2), None, "late"),
        (None, timedelta(minutes=10), "stale"),
    ],
)
def test_classify_freshness(age, interval, expected):
    assert ss.classify_freshness(age, interval) == expected


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(seconds=40), "40 s"),
        (timedelta(minutes=5), "5 min"),
        (timedelta(hours=3, minutes=20), "3 h 20 min"),
        (timedelta(days=4, hours=2), "4 d 2 h"),
        (None, "never"),
    ],
)
def test_format_age(age, expected):
    assert ss.format_age(age) == expected
