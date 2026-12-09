from __future__ import annotations

import html
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from open_csi_publisher import settings as settings_module
from open_csi_publisher.api.auth import User, get_current_user
from open_csi_publisher.api.deps import get_dataset_locations, get_db_session
from open_csi_publisher.api.routers import status as status_module
from open_csi_publisher.providers.config.folder import FolderConfigProvider
from open_csi_publisher.providers.data.generic_csv.provider import GenericCsvDataProvider
from open_csi_publisher.providers.data.loggernet.provider import LoggerNetDataProvider
from open_csi_publisher.sources import DatasetLocation
from ..conftest import FIXTURE_CONFIG_DIR, SAMPLE_CONFIG_DIR, requires_mount

GENERIC_CSV_ROOT = FIXTURE_CONFIG_DIR.parent / "generic_csv"

# The sample data under mount/ ends on 2026-07-19 (Kapp Thordsen's last record
# is 13:20), so "now" is pinned just after it rather than read from the clock.
FIXED_NOW = datetime(2026, 7, 19, 14, 0)


def _override_db_session(session_factory):
    def _dep():
        session = session_factory()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    return _dep


@pytest.fixture(autouse=True)
def _fixed_now(monkeypatch):
    monkeypatch.setattr(status_module, "_now", lambda: FIXED_NOW)


@pytest.fixture
def app(locations, session_factory):
    app = FastAPI()
    app.include_router(status_module.router)
    app.dependency_overrides[get_db_session] = _override_db_session(session_factory)
    app.dependency_overrides[get_dataset_locations] = lambda: locations
    app.dependency_overrides[get_current_user] = lambda: None
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


def _set_full_oidc_config(monkeypatch) -> None:
    monkeypatch.setattr(settings_module.settings, "oidc_issuer", "https://example.com/issuer")
    monkeypatch.setattr(settings_module.settings, "oidc_client_id", "client-id")
    monkeypatch.setattr(settings_module.settings, "oidc_client_secret", "client-secret")
    monkeypatch.setattr(settings_module.settings, "session_secret_key", "session-secret")


def test_get_status_page_returns_200_html(client):
    response = client.get("/status")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Station status" in response.text


@requires_mount
def test_status_page_groups_tables_under_toa5_station_names(client):
    body = client.get("/status").text
    assert "UNIS_AGF_Kapp_Thordsen_AWS" in body
    assert "UNIS_AT_Isfjord_Radio_Solar_Park_AWS" in body
    assert "UNIS AGF Example Fixed Station AWS" in body  # dataset title inside the card


@requires_mount
def test_status_page_shows_last_record_and_detected_battery(client):
    body = client.get("/status").text
    assert "2026-07-19 13:20" in body
    assert "40 min" in body
    assert "BattV_Min" in body
    assert 'class="status-bars"' in body
    assert 'class="status-spark"' in body


@requires_mount
def test_restricted_dataset_absent_for_anonymous(client):
    body = client.get("/status").text
    assert "restricted_station" not in body
    assert "Restricted Test Station" not in body


@requires_mount
def test_restricted_dataset_present_for_authenticated_user(app):
    app.dependency_overrides[get_current_user] = lambda: User(subject="test-user")
    body = TestClient(app).get("/status").text
    assert "Restricted Test Station" in body


def test_duplicate_dataset_id_is_flagged_without_failing(app, locations, sample_config_dir):
    duplicate = DatasetLocation(
        "second_source",
        "kapp_thordsen_10minute",
        FolderConfigProvider(sample_config_dir),
        locations[0].data_provider,
    )
    app.dependency_overrides[get_dataset_locations] = lambda: [*locations, duplicate]

    response = TestClient(app).get("/status")

    assert response.status_code == 200
    assert 'duplicate dataset id "kapp_thordsen_10minute"' in html.unescape(response.text)
    assert "status-warn" in response.text


def test_invalid_config_listed_in_problems_card(app, locations, tmp_path):
    (tmp_path / "broken_station.json").write_text("{not json", encoding="utf-8")
    broken = DatasetLocation(
        "broken_source",
        "broken_station",
        FolderConfigProvider(tmp_path),
        locations[0].data_provider,
    )
    app.dependency_overrides[get_dataset_locations] = lambda: [*locations, broken]

    response = TestClient(app).get("/status")

    assert response.status_code == 200
    assert "Datasets with configuration problems" in response.text
    assert "broken_station" in response.text
    assert "config invalid: invalid JSON" in response.text


def test_invalid_config_hidden_from_anonymous_when_login_enabled(
    app, locations, tmp_path, monkeypatch
):
    _set_full_oidc_config(monkeypatch)
    (tmp_path / "broken_station.json").write_text("{not json", encoding="utf-8")
    broken = DatasetLocation(
        "broken_source",
        "broken_station",
        FolderConfigProvider(tmp_path),
        locations[0].data_provider,
    )
    app.dependency_overrides[get_dataset_locations] = lambda: [*locations, broken]

    body = TestClient(app).get("/status").text

    assert "broken_station" not in body


def test_dataset_without_data_file_listed_as_problem(app, sample_config_dir, tmp_path):
    empty_data = LoggerNetDataProvider(tmp_path)
    location = DatasetLocation(
        "real", "kapp_thordsen_10minute", FolderConfigProvider(sample_config_dir), empty_data
    )
    app.dependency_overrides[get_dataset_locations] = lambda: [location]

    body = TestClient(app).get("/status").text

    assert "Datasets with configuration problems" in body
    assert "no data file matches file_pattern" in body


# --- mount-free: a small TOA5 station written into tmp_path ------------------


def _write_station(tmp_path: Path, *, extra_column: bool = True) -> DatasetLocation:
    """A logger table with 6 h of 10-minute records ending at 13:50, a battery
    column, RH dead in the last hour, and a config that also maps a column the
    file doesn't have."""
    data_dir = tmp_path / "data" / "Tmp"
    data_dir.mkdir(parents=True)
    rows = [
        '"TOA5","TMP_LOGGER","CR1000X","1","OS","prog","1","Table_10min"',
        '"TIMESTAMP","RECORD","BattV_Min","AirT_C","RH"',
        '"TS","RN","Volts","degC","%"',
        '"","","Min","Avg","Avg"',
    ]
    times = [FIXED_NOW - timedelta(minutes=10 * k) for k in range(36, 0, -1)]
    for record, t in enumerate(times):
        rh = '"NAN"' if FIXED_NOW - t <= timedelta(hours=1) else "81.5"
        rows.append(f'"{t:%Y-%m-%d %H:%M:%S}",{record},12.7,3.5,{rh}')
    (data_dir / "Tmp_Table.dat").write_text("\n".join(rows) + "\n", encoding="utf-8")

    config = json.loads((SAMPLE_CONFIG_DIR / "kapp_thordsen_10minute.json").read_text())
    config["id"] = "tmp_station"
    config["metadata"]["title"] = "Temporary test station"
    config["source_config"]["file_pattern"] = "Tmp/Tmp_Table.dat"
    config["variables"] = [{"raw_name": "AirT_C"}]
    if extra_column:
        config["variables"].append({"raw_name": "Snow_depth"})
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    (config_dir / "tmp_station.json").write_text(json.dumps(config), encoding="utf-8")

    return DatasetLocation(
        "tmp",
        "tmp_station",
        FolderConfigProvider(config_dir),
        LoggerNetDataProvider(tmp_path / "data"),
    )


def _client_for(app, locations) -> TestClient:
    app.dependency_overrides[get_dataset_locations] = lambda: locations
    return TestClient(app)


def test_station_card_from_a_data_file(app, tmp_path):
    body = html.unescape(_client_for(app, [_write_station(tmp_path)]).get("/status").text)

    assert "TMP_LOGGER" in body
    assert "Temporary test station" in body
    assert "10 min ago" in body
    assert "12.70 V" in body
    assert 'class="status-spark"' in body
    assert "High NAN" in body
    assert "RH · 100 % · no data" not in body  # RH is NAN only in the last hour
    assert "configured columns not in data file: Snow_depth" in body


def test_clean_non_loggernet_dataset_is_not_shown(app):
    generic = DatasetLocation(
        "generic",
        "generic_csv_demo",
        FolderConfigProvider(GENERIC_CSV_ROOT / "configs"),
        GenericCsvDataProvider(GENERIC_CSV_ROOT / "data"),
    )
    response = _client_for(app, [generic]).get("/status")

    assert response.status_code == 200
    assert "generic_csv_demo" not in response.text
    assert "There are no LoggerNet stations to show." in response.text


def test_config_failing_schema_validation_is_a_problem(app, tmp_path):
    (tmp_path / "half_done.json").write_text('{"id": "half_done"}', encoding="utf-8")
    location = DatasetLocation(
        "src", "half_done", FolderConfigProvider(tmp_path), LoggerNetDataProvider(tmp_path)
    )
    body = _client_for(app, [location]).get("/status").text

    assert "config invalid: does not match the config schema" in body


def test_config_that_cannot_be_loaded_is_a_problem(app, tmp_path):
    location = DatasetLocation(
        "src", "vanished", FolderConfigProvider(tmp_path), LoggerNetDataProvider(tmp_path)
    )
    body = _client_for(app, [location]).get("/status").text

    assert "vanished" in body
    assert "config invalid: could not be loaded" in body


def test_station_with_matching_config_has_no_config_warning(app, tmp_path):
    location = _write_station(tmp_path, extra_column=False)
    body = html.unescape(_client_for(app, [location]).get("/status").text)

    assert "TMP_LOGGER" in body
    assert 'class="st-issues"' not in body
    assert "configured columns not in data file" not in body
