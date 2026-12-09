"""The /status page: is every logger station still reporting, and is what it
reports usable? Built from data the app already has (configs, file index,
raw TOA5 columns), so it needs no configuration of its own. The computations
live in core/station_status.py and each dataset's recent records are stored
and lazily refreshed by index/status_service.py; this module only gathers
the inputs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request
from loguru import logger
from pydantic import ValidationError
from sqlalchemy.orm import Session

from open_csi_publisher.api.access import is_visible
from open_csi_publisher.api.auth import User, get_current_user
from open_csi_publisher.api.deps import get_branding, get_dataset_locations, get_db_session
from open_csi_publisher.api.routers.pages import templates
from open_csi_publisher.branding import BrandingConfig
from open_csi_publisher.core import station_status as ss
from open_csi_publisher.core.config_schema import DatasetConfig
from open_csi_publisher.core.config_versioning import get_versioned_config
from open_csi_publisher.index.status_service import get_window_summary
from open_csi_publisher.settings import settings
from open_csi_publisher.sources import DatasetLocation

router = APIRouter()

_SPARK_WIDTH = 96
_SPARK_HEIGHT = 24


@dataclass(frozen=True)
class StatusReport:
    stations: list[ss.StationStatus]
    problems: list[ss.ProblemEntry]


@router.get("/status")
def status_page(
    request: Request,
    session: Session = Depends(get_db_session),
    locations: list[DatasetLocation] = Depends(get_dataset_locations),
    user: User | None = Depends(get_current_user),
    branding: BrandingConfig = Depends(get_branding),
):
    now = _now()
    report = collect_status(session, locations, user, now=now)
    hours = ss.WINDOW_HOURS
    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "stations": report.stations,
            "problems": report.problems,
            "now": now,
            "window_hours": hours,
            "hour_ends": [now - timedelta(hours=hours - 1 - i) for i in range(hours)],
            "hour": timedelta(hours=1),
            "sparkline": _sparkline,
            "refresh_minutes": max(1, round(settings.status_refresh_seconds / 60)),
            "branding": branding,
            "user": user,
            "oidc_enabled": settings.oidc_configured,
        },
    )


def collect_status(
    session: Session, locations: list[DatasetLocation], user: User | None, *, now: datetime
) -> StatusReport:
    """Every location is loaded, not only the visible, valid ones
    list_visible_datasets() returns: a broken config or a duplicated id is
    exactly what this page must report. Nothing here raises; a dataset that
    fails is reported as a problem and the page still renders."""
    loaded: list[tuple[DatasetLocation, DatasetConfig | None]] = []
    entries: list[ss.ConfigEntry] = []
    for location in locations:
        config, error = _load_config(session, location)
        loaded.append((location, config))
        entries.append(
            ss.ConfigEntry(
                source_id=location.source_id,
                dataset_id=location.dataset_id,
                config_id=config.id if config is not None else None,
                error=error,
            )
        )
    issues_by_key = ss.config_issues(entries)

    # A broken config has no readable `access`, so it can't be checked against
    # is_visible(): show it only where nothing is restricted from this caller.
    show_unscoped = user is not None or not settings.oidc_configured

    tables: list[ss.TableStatus] = []
    problems: list[ss.ProblemEntry] = []
    read_ids: set[str] = set()
    for location, config in loaded:
        key = (location.source_id, location.dataset_id)
        issues = list(issues_by_key.get(key, []))
        if config is None:
            if show_unscoped:
                problems.append(ss.ProblemEntry(*key, issues))
            continue
        if not is_visible(config, user):
            continue

        # A shadowed duplicate id (every route resolves the id to its first
        # location) is not read: its file index would overwrite the first's.
        shadowed = location.dataset_id in read_ids
        read_ids.add(location.dataset_id)
        if config.source_type != "loggernet" or shadowed:
            if issues:
                problems.append(ss.ProblemEntry(*key, issues))
            continue

        table, read_issue = _read_table(session, location, config, issues, now=now)
        if table is None:
            problems.append(ss.ProblemEntry(*key, [*issues, read_issue]))
        else:
            tables.append(table)

    return StatusReport(stations=ss.group_by_station(tables), problems=problems)


def _load_config(
    session: Session, location: DatasetLocation
) -> tuple[DatasetConfig | None, str | None]:
    try:
        config = get_versioned_config(
            location.dataset_id, session=session, config_provider=location.config_provider
        )
    except json.JSONDecodeError:
        return None, "invalid JSON"
    except ValidationError:
        return None, "does not match the config schema"
    except Exception:
        logger.exception(
            "status page: config for dataset {} could not be loaded", location.dataset_id
        )
        return None, "could not be loaded"
    return config, None


def _read_table(
    session: Session,
    location: DatasetLocation,
    config: DatasetConfig,
    issues: list[str],
    *,
    now: datetime,
) -> tuple[ss.TableStatus | None, str]:
    """From the stored summary (index/status_service.py), which is refreshed
    at most every settings.status_refresh_seconds and only re-reads a data
    file that changed."""
    read = get_window_summary(session, location, config, now=now)
    if read.summary is None:
        return None, read.issue or "data could not be read"

    missing = ss.missing_columns(config.variables, read.summary.file_columns)
    if missing:
        issues = [*issues, "configured columns not in data file: " + ", ".join(missing)]

    table = ss.build_table_status(
        read.summary,
        now=now,
        dataset_id=location.dataset_id,
        source_id=location.source_id,
        title=config.metadata.title,
        issues=issues,
    )
    return table, ""


def _sparkline(values: list[float | None]) -> str:
    return ss.sparkline_points(values, width=_SPARK_WIDTH, height=_SPARK_HEIGHT)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)
