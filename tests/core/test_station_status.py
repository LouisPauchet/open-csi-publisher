from __future__ import annotations

import json
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from open_csi_publisher.core import station_status as ss
from open_csi_publisher.core.config_schema import VariableSpec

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

    summary = ss.battery_summary(ss.summarize_window(ds), NOW)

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
    summary = ss.battery_summary(ss.summarize_window(ds), NOW)
    assert summary.latest is None
    assert summary.minimum is None
    assert summary.level == "unknown"


@pytest.mark.parametrize(
    ("volts", "expected"),
    [(12.8, "ok"), (11.5, "ok"), (11.3, "warning"), (11.0, "warning"), (10.9, "critical")],
)
def test_classify_battery(volts, expected):
    assert ss.classify_battery(volts) == expected


# --- NAN detection ----------------------------------------------------------


def _nan_ds(n: int = 72, **overrides) -> xr.Dataset:
    """A healthy station: RECORD, a string status column and 3 numeric sensors,
    with `overrides` replacing a column's values."""
    times = _window_times(n)
    columns = {
        "RECORD": (np.arange(n), "RN", ""),
        "MetSENS_Status": (np.array(["OK"] * n, dtype=object), "", "Smp"),
        "AirT_C": (np.full(n, 3.0), "degC", "Avg"),
        "RH": (np.full(n, 80.0), "%", "Avg"),
        "WS_ms": (np.full(n, 5.0), "m/s", "Avg"),
    }
    for name, values in overrides.items():
        _, units, agg = columns[name]
        columns[name] = (values, units, agg)
    return _ds(columns, times)


def test_measurement_columns_skip_record_and_string_columns():
    ds = _nan_ds(6)
    assert ss.measurement_columns(ds) == ["AirT_C", "RH", "WS_ms"]
    assert ss.measurement_columns(ds, exclude=["RH"]) == ["AirT_C", "WS_ms"]


def test_nan_summary_healthy_station_is_ok():
    summary = ss.nan_summary(ss.summarize_window(_nan_ds()), NOW)
    assert summary.window_fraction == 0.0
    assert summary.last_hour_fraction == 0.0
    assert summary.hourly_fraction == [0.0] * ss.WINDOW_HOURS
    assert summary.empty_rows == [0] * ss.WINDOW_HOURS
    assert summary.flagged_columns == []
    assert summary.level == "ok"


def test_nan_summary_hourly_fraction_and_last_hour_share():
    rh = np.full(72, 80.0)
    rh[-6:] = np.nan  # RH dead during the last hour only: 6 of 18 cells
    summary = ss.nan_summary(ss.summarize_window(_nan_ds(RH=rh)), NOW)
    assert summary.last_hour_fraction == pytest.approx(1 / 3)
    assert summary.hourly_fraction[-1] == pytest.approx(1 / 3)
    assert summary.hourly_fraction[0] == 0.0
    assert summary.window_fraction == pytest.approx(6 / (72 * 3))
    assert summary.flagged_columns == []  # 6/72 is not >= 50% over the window
    assert summary.level == "warning"


def test_nan_summary_flags_and_ranks_columns():
    ws = np.full(72, np.nan)  # dead sensor
    rh = np.full(72, 80.0)
    rh[::2] = np.nan  # half missing
    summary = ss.nan_summary(ss.summarize_window(_nan_ds(WS_ms=ws, RH=rh)), NOW)
    assert summary.flagged_columns == [("WS_ms", 1.0), ("RH", 0.5)]
    assert summary.level == "critical"  # a 100% NAN column means a dead sensor


def test_nan_summary_half_missing_column_is_a_warning():
    rh = np.full(72, 80.0)
    rh[:36] = np.nan  # missing in the older half of the window only
    summary = ss.nan_summary(ss.summarize_window(_nan_ds(RH=rh)), NOW)
    assert summary.flagged_columns == [("RH", 0.5)]
    assert summary.last_hour_fraction == 0.0
    assert summary.level == "warning"


def test_nan_summary_counts_entirely_empty_rows_separately():
    nan = np.full(72, 0.0)
    nan[-3:] = np.nan
    airt, rh, ws = (np.where(np.isnan(nan), np.nan, v) for v in (3.0, 80.0, 5.0))
    summary = ss.nan_summary(ss.summarize_window(_nan_ds(AirT_C=airt, RH=rh, WS_ms=ws)), NOW)
    assert summary.empty_rows[-1] == 3
    assert sum(summary.empty_rows) == 3
    assert summary.last_hour_fraction == pytest.approx(0.5)
    assert summary.level == "warning"


def test_nan_summary_more_than_half_missing_in_last_hour_is_critical():
    nan = np.full(72, 0.0)
    nan[-4:] = np.nan
    airt, rh, ws = (np.where(np.isnan(nan), np.nan, v) for v in (3.0, 80.0, 5.0))
    summary = ss.nan_summary(ss.summarize_window(_nan_ds(AirT_C=airt, RH=rh, WS_ms=ws)), NOW)
    assert summary.last_hour_fraction == pytest.approx(4 / 6)
    assert summary.level == "critical"


def test_nan_summary_without_rows_in_window_is_unknown():
    ds = _nan_ds(6).assign_coords(time=_times(NOW - timedelta(days=2), 6))
    summary = ss.nan_summary(ss.summarize_window(ds), NOW)
    assert summary.window_fraction is None
    assert summary.last_hour_fraction is None
    assert summary.hourly_fraction == [None] * ss.WINDOW_HOURS
    assert summary.level == "unknown"


# --- configuration issues ---------------------------------------------------


def _entry(source, dataset, config_id="same", error=None):
    return ss.ConfigEntry(
        source_id=source,
        dataset_id=dataset,
        config_id=dataset if config_id == "same" else config_id,
        error=error,
    )


def test_clean_configs_have_no_issues():
    issues = ss.config_issues([_entry("a", "x"), _entry("a", "y"), _entry("b", "z")])
    assert issues == {}


def test_same_dataset_id_in_two_sources_flags_both():
    issues = ss.config_issues([_entry("a", "x"), _entry("b", "x"), _entry("a", "y")])
    assert issues[("a", "x")] == ['duplicate dataset id "x" (also in source "b")']
    assert issues[("b", "x")] == ['duplicate dataset id "x" (also in source "a")']
    assert ("a", "y") not in issues


def test_duplicate_config_id_under_different_file_names():
    issues = ss.config_issues([_entry("a", "x"), _entry("a", "x_copy", config_id="x")])
    assert 'duplicate config id "x" (also used by "x_copy")' in issues[("a", "x")]
    assert 'duplicate config id "x" (also used by "x")' in issues[("a", "x_copy")]
    assert 'config id "x" does not match its file name "x_copy"' in issues[("a", "x_copy")]


def test_config_id_not_matching_file_name():
    issues = ss.config_issues([_entry("a", "x", config_id="other")])
    assert issues == {("a", "x"): ['config id "other" does not match its file name "x"']}


def test_invalid_config_reported_with_its_error():
    issues = ss.config_issues([_entry("a", "x", config_id=None, error="invalid JSON")])
    assert issues == {("a", "x"): ["config invalid: invalid JSON"]}


def test_missing_columns_resolves_old_names_and_members():
    variables = [
        VariableSpec(raw_name="AirT_C"),
        VariableSpec(raw_name="RH_new", old_names=["RH"]),
        VariableSpec(raw_name="WS_ms"),
        VariableSpec(
            standard_name="soil_temperature",
            extra_dimension={"name": "depth", "units": "m"},
            members=[
                {"raw_name": "Tsoil_1", "dimension_value": 0.1},
                {"raw_name": "Tsoil_2", "dimension_value": 0.2},
            ],
        ),
    ]
    file_columns = ["RECORD", "AirT_C", "RH", "Tsoil_1"]
    assert ss.missing_columns(variables, file_columns) == ["WS_ms", "Tsoil_2"]


# --- table status & grouping by station -------------------------------------


def _station_ds(station: str, n: int = 72, end: datetime = NOW, batt: float = 12.6) -> xr.Dataset:
    times = pd.date_range(end=end, periods=n, freq="10min").to_numpy()
    ds = _ds(
        {
            "RECORD": (np.arange(n), "RN", ""),
            "BattV_Min": (np.full(n, batt), "volts", "Min"),
            "AirT_C": (np.full(n, 3.0), "degC", "Avg"),
        },
        times,
    )
    ds.attrs.update(station_name=station, logger_model="CR1000X", table_name="Table_10min")
    return ds


def test_build_table_status_healthy():
    table = ss.build_table_status(
        ss.summarize_window(_station_ds("Kapp")),
        now=NOW,
        dataset_id="kapp_10min",
        source_id="real",
        title="Kapp",
    )
    assert table.station_name == "Kapp"
    assert table.logger_model == "CR1000X"
    assert table.last_record == NOW
    assert table.age_text == "0 s"
    assert table.freshness == "ok"
    assert table.interval == timedelta(minutes=10)
    assert table.expected_per_hour == 6
    assert table.hourly_counts == [6] * ss.WINDOW_HOURS
    assert table.battery is not None and table.battery.column == "BattV_Min"
    assert table.nan is not None and table.nan.level == "ok"
    assert table.issues == []
    assert table.level == "ok"


def test_build_table_status_with_config_issue_is_a_warning():
    table = ss.build_table_status(
        ss.summarize_window(_station_ds("Kapp")),
        now=NOW,
        dataset_id="kapp_10min",
        source_id="real",
        title="Kapp",
        issues=['duplicate dataset id "kapp_10min" (also in source "b")'],
    )
    assert table.level == "warning"


def test_build_table_status_no_rows_in_window_uses_index_last_record():
    empty = _station_ds("Kapp").isel(time=slice(0, 0))
    last = NOW - timedelta(days=3)
    table = ss.build_table_status(
        ss.summarize_window(empty, last_record=last),
        now=NOW,
        dataset_id="kapp",
        source_id="real",
        title="Kapp",
    )
    assert table.last_record == last
    assert table.freshness == "stale"
    assert table.hourly_counts == [0] * ss.WINDOW_HOURS
    assert table.battery is not None and table.battery.latest is None
    assert table.level == "critical"


def test_build_table_status_low_battery_is_critical():
    table = ss.build_table_status(
        ss.summarize_window(_station_ds("Kapp", batt=10.5)),
        now=NOW,
        dataset_id="k",
        source_id="s",
        title="K",
    )
    assert table.level == "critical"


def test_group_by_station_merges_tables_and_orders_worst_first():
    ok_a = ss.build_table_status(
        ss.summarize_window(_station_ds("Alpha")),
        now=NOW,
        dataset_id="alpha_10min",
        source_id="s",
        title="A10",
    )
    late_a = ss.build_table_status(
        ss.summarize_window(_station_ds("Alpha", end=NOW - timedelta(hours=1), batt=12.1)),
        now=NOW,
        dataset_id="alpha_1h",
        source_id="s",
        title="A1h",
    )
    stale_b = ss.build_table_status(
        ss.summarize_window(_station_ds("Bravo", end=NOW - timedelta(days=2))),
        now=NOW,
        dataset_id="bravo",
        source_id="s",
        title="B",
    )
    ok_c = ss.build_table_status(
        ss.summarize_window(_station_ds("Charlie")),
        now=NOW,
        dataset_id="charlie",
        source_id="s",
        title="C",
    )

    stations = ss.group_by_station([ok_c, ok_a, stale_b, late_a])

    assert [s.name for s in stations] == ["Bravo", "Alpha", "Charlie"]
    alpha = stations[1]
    assert [t.dataset_id for t in alpha.tables] == ["alpha_1h", "alpha_10min"]
    assert alpha.level == "warning"
    assert alpha.logger_model == "CR1000X"
    # battery comes from the table with the most recent record
    assert alpha.battery is not None and alpha.battery.latest == pytest.approx(12.6)


def test_sparkline_points_scale_into_box_and_skip_gaps():
    points = ss.sparkline_points([12.0, None, 13.0, 12.5], width=30, height=10)
    assert points == "0.0,10.0 20.0,0.0 30.0,5.0"
    assert ss.sparkline_points([None, None], width=30, height=10) == ""
    # a flat series sits in the middle rather than dividing by zero
    assert ss.sparkline_points([12.0, 12.0], width=10, height=10) == "0.0,5.0 10.0,5.0"


# --- stored window summary ----------------------------------------------------


def test_window_summary_survives_a_json_round_trip():
    ws = np.full(72, 5.0)
    ws[-2:] = np.nan
    summary = ss.summarize_window(
        _nan_ds(WS_ms=ws), file_columns=["RECORD", "AirT_C"], string_columns=["RH"]
    )
    restored = ss.WindowSummary.from_json(json.loads(json.dumps(summary.to_json())))
    assert restored == summary
    assert restored.columns == ["AirT_C", "WS_ms"]
    assert restored.nan_masks[-1] == 0b10
    assert restored.last_record == NOW


def test_status_moves_forward_in_time_without_rereading():
    ws = np.full(72, 5.0)
    ws[:36] = np.nan  # WS dead in the older half of the window only
    summary = ss.summarize_window(_nan_ds(WS_ms=ws))

    later = NOW + timedelta(hours=7)
    table = ss.build_table_status(summary, now=later, dataset_id="d", source_id="s", title="T")

    # 5 hours of records remain in the window, shifted 7 buckets to the left
    assert table.hourly_counts == [6] * 5 + [0] * 7
    assert table.last_record == NOW
    assert table.age_text == "7 h"
    assert table.freshness == "late"
    # the records where WS was NAN have left the window
    assert table.nan.flagged_columns == []
    assert table.nan.window_fraction == 0.0


def test_configured_battery_column_holding_text_reads_as_not_available():
    times = _window_times(3)
    ds = _ds({"Batt_status": (np.array(["OK", "LOW", "OK"], dtype=object), "", "Smp")}, times)
    summary = ss.summarize_window(ds, battery_columns=["Batt_status"])
    assert summary.battery_column == "Batt_status"
    assert summary.battery == [None, None, None]
    assert ss.battery_summary(summary, NOW).latest is None
