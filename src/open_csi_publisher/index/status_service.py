"""Stored, lazily refreshed station status data (the /status page).

Each dataset's recent records are kept in the database as a WindowSummary
(state.models.StatusSnapshot), so showing the page reads no data file and needs
no Redis. Refresh is triggered by traffic, not polled: a page view refreshes a
snapshot only once it is older than settings.status_refresh_seconds, and even
then the data file is parsed again only if the live file changed (new name or
size). Between reads the summary is simply evaluated at the new time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from loguru import logger
from sqlalchemy.orm import Session

from open_csi_publisher.core import station_status as ss
from open_csi_publisher.core.config_schema import DatasetConfig
from open_csi_publisher.core.timeouts import DatasetBuildTimeoutError, run_with_timeout
from open_csi_publisher.index.service import refresh_and_get_index
from open_csi_publisher.providers.data.loggernet.fileset import AmbiguousFileSetError
from open_csi_publisher.settings import settings
from open_csi_publisher.sources import DatasetLocation
from open_csi_publisher.state import repository
from open_csi_publisher.state.models import StatusSnapshot


@dataclass(frozen=True)
class StatusRead:
    """A dataset's stored summary, or why it could not be read."""

    summary: ss.WindowSummary | None
    issue: str | None = None


def get_window_summary(
    session: Session,
    location: DatasetLocation,
    config: DatasetConfig,
    *,
    now: datetime,
    refresh_seconds: float | None = None,
) -> StatusRead:
    if refresh_seconds is None:
        refresh_seconds = settings.status_refresh_seconds
    source_id, dataset_id = location.source_id, location.dataset_id

    snapshot = repository.get_status_snapshot(session, source_id, dataset_id)
    if snapshot is not None and (now - snapshot.checked_at).total_seconds() < refresh_seconds:
        return _from_snapshot(snapshot)

    try:
        index = refresh_and_get_index(
            session, dataset_id, config.source_config, location.data_provider
        )
    except AmbiguousFileSetError:
        return _save_issue(
            session, location, now, "more than one live data file matches file_pattern"
        )
    except DatasetBuildTimeoutError:
        return _save_issue(session, location, now, "listing the data files timed out")
    except Exception:
        logger.exception("status: file index for dataset {} failed", dataset_id)
        return _save_issue(session, location, now, "data files could not be listed")

    live = next((f for f in index if f.file_role == "live"), None)
    if live is None:
        return _save_issue(session, location, now, "no data file matches file_pattern")

    if (
        snapshot is not None
        and snapshot.summary is not None
        and snapshot.live_file == live.file_name
        and snapshot.live_size == live.size
    ):
        # Nothing new was written: the stored summary is still complete. (A
        # config change that affects it, e.g. a column newly declared as a
        # string, is picked up at the next change of the data file.)
        repository.touch_status_snapshot(session, snapshot, now)
        return _from_snapshot(snapshot)

    # Archived files' time_end is an upper bound (core/builder.py's file
    # selection relies on the same), so this never drops a recent record.
    start = now - timedelta(hours=ss.WINDOW_HOURS)
    files = [f for f in index if f is live or (f.time_end is not None and f.time_end >= start)]
    try:
        ds = run_with_timeout(
            location.data_provider.read_range,
            config.source_config,
            files,
            start,
            None,
            timeout=settings.dataset_build_timeout_seconds,
            description=f"status read for dataset {dataset_id!r}",
        )
    except DatasetBuildTimeoutError:
        return _save_issue(session, location, now, "reading recent data timed out")
    except Exception:
        logger.exception("status: reading recent data for dataset {} failed", dataset_id)
        return _save_issue(session, location, now, "recent data could not be read")

    summary = ss.summarize_window(
        ds,
        last_record=live.time_end,
        file_columns=live.variables,
        battery_columns=_raw_names(config, lambda v: v.standard_name == "battery_voltage"),
        string_columns=_raw_names(config, lambda v: v.dtype == "string"),
    )
    repository.save_status_snapshot(
        session,
        source_id,
        dataset_id,
        checked_at=now,
        live_file=live.file_name,
        live_size=live.size,
        summary=summary.to_json(),
        read_issue=None,
    )
    return StatusRead(summary)


def _from_snapshot(snapshot: StatusSnapshot) -> StatusRead:
    if snapshot.summary is None:
        return StatusRead(None, snapshot.read_issue or "data could not be read")
    return StatusRead(ss.WindowSummary.from_json(snapshot.summary))


def _save_issue(
    session: Session, location: DatasetLocation, now: datetime, issue: str
) -> StatusRead:
    repository.save_status_snapshot(
        session,
        location.source_id,
        location.dataset_id,
        checked_at=now,
        live_file=None,
        live_size=None,
        summary=None,
        read_issue=issue,
    )
    return StatusRead(None, issue)


def _raw_names(config: DatasetConfig, predicate) -> list[str]:
    return [raw for spec in config.variables if predicate(spec) for raw in spec.all_raw_names()]
