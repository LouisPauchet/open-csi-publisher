from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import xarray as xr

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


# --- battery ----------------------------------------------------------------


def _ds(columns: dict[str, tuple], times) -> xr.Dataset:
    """columns: name -> (values, loggernet_units, loggernet_agg_type)."""
    ds = xr.Dataset(
        {name: ("time", np.asarray(values)) for name, (values, _, _) in columns.items()},
        coords={"time": np.asarray(times, dtype="datetime64[ns]")},
    )
    for name, (_, units, agg) in columns.items():
        ds[name].attrs.update(loggernet_units=units, loggernet_agg_type=agg)
    return ds


def _window_times(n: int = 72) -> np.ndarray:
    """n 10-minute records ending exactly at NOW."""
    return pd.date_range(end=NOW, periods=n, freq="10min").to_numpy()


@pytest.mark.parametrize(
    ("name", "units", "agg"),
    [
        ("BattV_Min", "volts", "Min"),
        ("BattV", "Volts", "Smp"),
        ("Batt_Volt_Min", "Volts", "Min"),
        ("battery_voltage_Avg", "V", "Avg"),
    ],
)
def test_find_battery_column_detects_known_name_variants(name, units, agg):
    times = _window_times(3)
    ds = _ds({name: ([12.5] * 3, units, agg), "PTemp_C": ([5.0] * 3, "degC", "Smp")}, times)
    assert ss.find_battery_column(ds) == name


def test_find_battery_column_prefers_min_over_sample():
    times = _window_times(3)
    ds = _ds(
        {"BattV": ([12.5] * 3, "Volts", "Smp"), "BattV_Min": ([12.4] * 3, "Volts", "Min")}, times
    )
    assert ss.find_battery_column(ds) == "BattV_Min"


def test_find_battery_column_rejects_non_voltage_units():
    times = _window_times(3)
    ds = _ds({"Batt_Temp": ([5.0] * 3, "degC", "Smp")}, times)
    assert ss.find_battery_column(ds) is None


def test_find_battery_column_uses_configured_battery_voltage_first():
    times = _window_times(3)
    ds = _ds({"BattV": ([12.5] * 3, "Volts", "Smp"), "Vbus": ([12.1] * 3, "", "Smp")}, times)
    assert ss.find_battery_column(ds, configured=["Vbus"]) == "Vbus"
    # a configured name absent from the file falls back to auto-detection
    assert ss.find_battery_column(ds, configured=["Missing"]) == "BattV"


def test_battery_summary_latest_minimum_and_hourly_minimums():
    times = _window_times()
    values = np.full(72, 12.6)
    values[10] = 11.9
    values[-1] = 12.4
    ds = _ds({"BattV_Min": (values, "volts", "Min")}, times)

    summary = ss.battery_summary(ds, "BattV_Min", NOW)

    assert summary.column == "BattV_Min"
    assert summary.latest == pytest.approx(12.4)
    assert summary.minimum == pytest.approx(11.9)
    assert len(summary.hourly_min) == ss.WINDOW_HOURS
    assert summary.hourly_min[1] == pytest.approx(11.9)
    assert summary.hourly_min[-1] == pytest.approx(12.4)
    assert summary.level == "ok"


def test_battery_summary_all_nan_is_not_available():
    times = _window_times(6)
    ds = _ds({"BattV_Min": ([np.nan] * 6, "volts", "Min")}, times)
    summary = ss.battery_summary(ds, "BattV_Min", NOW)
    assert summary.latest is None
    assert summary.minimum is None
    assert summary.level == "unknown"


@pytest.mark.parametrize(
    ("volts", "expected"),
    [(12.8, "ok"), (11.5, "ok"), (11.3, "warning"), (11.0, "warning"), (10.9, "critical")],
)
def test_classify_battery(volts, expected):
    assert ss.classify_battery(volts) == expected
