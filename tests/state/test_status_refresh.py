from __future__ import annotations

import json
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from open_csi_publisher.core.config_schema import DatasetConfig
from open_csi_publisher.core.models import FileRecord
from open_csi_publisher.core.timeouts import DatasetBuildTimeoutError
from open_csi_publisher.index.status_service import get_window_summary
from open_csi_publisher.providers.base import DataProvider
from open_csi_publisher.providers.data.loggernet.fileset import AmbiguousFileSetError
from open_csi_publisher.sources import DatasetLocation
from open_csi_publisher.state import repository

from ..conftest import SAMPLE_CONFIG_DIR

NOW = datetime(2026, 7, 19, 14, 0)


class CountingProvider(DataProvider):
    """A live file whose size the test controls; counts every index refresh
    and every (expensive) data read."""

    def __init__(self) -> None:
        self.size = 1000
        self.index_calls = 0
        self.read_calls = 0
        self.index_error: Exception | None = None
        self.read_error: Exception | None = None
        times = pd.date_range(end=NOW, periods=72, freq="10min")
        self.ds = xr.Dataset(
            {
                "BattV_Min": ("time", np.full(72, 12.8)),
                "AirT_C": ("time", np.full(72, 3.0)),
            },
            coords={"time": times},
            attrs={"station_name": "Station_A", "logger_model": "CR1000X"},
        )
        self.ds["BattV_Min"].attrs.update(loggernet_units="Volts", loggernet_agg_type="Min")

    def get_file_index(self, source_config, previous=()):
        self.index_calls += 1
        if self.index_error is not None:
            raise self.index_error
        return [
            FileRecord(
                file_name="live.dat",
                file_role="live",
                size=self.size,
                time_start=datetime(2026, 7, 1),
                time_end=NOW,
                variables=["RECORD", "BattV_Min", "AirT_C"],
                status="active",
            )
        ]

    def read_range(self, source_config, files, start, end, variables=None):
        self.read_calls += 1
        if self.read_error is not None:
            raise self.read_error
        return self.ds.sel(time=slice(start, end))


@pytest.fixture
def config() -> DatasetConfig:
    raw = json.loads((SAMPLE_CONFIG_DIR / "kapp_thordsen_10minute.json").read_text())
    return DatasetConfig.model_validate(raw)


@pytest.fixture
def provider() -> CountingProvider:
    return CountingProvider()


@pytest.fixture
def location(provider) -> DatasetLocation:
    return DatasetLocation("src", "kapp_thordsen_10minute", None, provider)


def _get(db_session, location, config, now):
    return get_window_summary(db_session, location, config, now=now, refresh_seconds=120)


def test_first_view_reads_the_data_and_stores_a_snapshot(db_session, location, config, provider):
    result = _get(db_session, location, config, NOW)

    assert result.issue is None
    assert result.summary.station_name == "Station_A"
    assert result.summary.battery_column == "BattV_Min"
    assert provider.read_calls == 1
    snapshot = repository.get_status_snapshot(db_session, "src", "kapp_thordsen_10minute")
    assert snapshot.live_file == "live.dat"
    assert snapshot.live_size == 1000
    assert snapshot.checked_at == NOW


def test_views_within_the_refresh_interval_touch_no_file(db_session, location, config, provider):
    _get(db_session, location, config, NOW)
    result = _get(db_session, location, config, NOW + timedelta(seconds=119))

    assert result.summary is not None
    assert provider.index_calls == 1
    assert provider.read_calls == 1


def test_unchanged_live_file_is_not_read_again(db_session, location, config, provider):
    _get(db_session, location, config, NOW)
    result = _get(db_session, location, config, NOW + timedelta(minutes=5))

    assert result.summary is not None
    assert provider.index_calls == 2  # cheap re-check of the file list and size
    assert provider.read_calls == 1  # no new parse
    snapshot = repository.get_status_snapshot(db_session, "src", "kapp_thordsen_10minute")
    assert snapshot.checked_at == NOW + timedelta(minutes=5)


def test_changed_live_file_is_read_again(db_session, location, config, provider):
    _get(db_session, location, config, NOW)
    provider.size = 1200
    _get(db_session, location, config, NOW + timedelta(minutes=5))

    assert provider.read_calls == 2
    snapshot = repository.get_status_snapshot(db_session, "src", "kapp_thordsen_10minute")
    assert snapshot.live_size == 1200


def test_read_failure_is_stored_and_not_retried_within_the_interval(
    db_session, location, config, provider
):
    provider.index_error = AmbiguousFileSetError("two live files")

    first = _get(db_session, location, config, NOW)
    second = _get(db_session, location, config, NOW + timedelta(seconds=60))

    assert first.summary is None
    assert first.issue == "more than one live data file matches file_pattern"
    assert second.issue == first.issue
    assert provider.index_calls == 1


def test_recovers_after_a_failure_once_the_interval_has_passed(
    db_session, location, config, provider
):
    provider.index_error = AmbiguousFileSetError("two live files")
    _get(db_session, location, config, NOW)
    provider.index_error = None

    result = _get(db_session, location, config, NOW + timedelta(minutes=3))

    assert result.issue is None
    assert result.summary is not None
    assert provider.read_calls == 1


@pytest.mark.parametrize(
    ("error", "issue"),
    [
        (DatasetBuildTimeoutError("slow mount"), "listing the data files timed out"),
        (OSError("mount gone"), "data files could not be listed"),
    ],
)
def test_file_listing_failures_become_issues(db_session, location, config, provider, error, issue):
    provider.index_error = error
    result = _get(db_session, location, config, NOW)
    assert result.summary is None
    assert result.issue == issue


@pytest.mark.parametrize(
    ("error", "issue"),
    [
        (DatasetBuildTimeoutError("slow read"), "reading recent data timed out"),
        (ValueError("garbled file"), "recent data could not be read"),
    ],
)
def test_data_read_failures_become_issues(db_session, location, config, provider, error, issue):
    provider.read_error = error
    result = _get(db_session, location, config, NOW)
    assert result.summary is None
    assert result.issue == issue
    snapshot = repository.get_status_snapshot(db_session, "src", "kapp_thordsen_10minute")
    assert snapshot.read_issue == issue
