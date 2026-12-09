from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from open_csi_publisher.core.models import FileRecord
from open_csi_publisher.state.models import (
    ConfigVersion,
    FileIndexEntry,
    PublishLog,
    StatusSnapshot,
)


def get_current_config_version(session: Session, dataset_id: str) -> ConfigVersion | None:
    stmt = (
        select(ConfigVersion)
        .where(ConfigVersion.dataset_id == dataset_id)
        .order_by(ConfigVersion.created_at.desc(), ConfigVersion.id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def record_config_version(
    session: Session, dataset_id: str, hash_: str, content: dict[str, Any]
) -> ConfigVersion:
    version = ConfigVersion(dataset_id=dataset_id, hash=hash_, content=content)
    session.add(version)
    session.flush()
    return version


def touch_config_version(session: Session, version: ConfigVersion) -> None:
    """Records that `version`'s hash was just re-verified against the source and
    found unchanged, without inserting a new row — resets the
    config_recheck_interval_seconds window (core/config_versioning.py) so the
    next access doesn't immediately re-check again."""
    version.last_checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    session.flush()


def list_file_index(session: Session, dataset_id: str) -> list[FileRecord]:
    stmt = select(FileIndexEntry).where(FileIndexEntry.dataset_id == dataset_id)
    return [_to_file_record(row) for row in session.scalars(stmt).all()]


def upsert_file_index_entry(session: Session, dataset_id: str, record: FileRecord) -> None:
    stmt = select(FileIndexEntry).where(
        FileIndexEntry.dataset_id == dataset_id,
        FileIndexEntry.file_name == record.file_name,
    )
    existing = session.scalars(stmt).first()
    if existing is None:
        session.add(
            FileIndexEntry(
                dataset_id=dataset_id,
                file_name=record.file_name,
                file_role=record.file_role,
                size=record.size,
                time_start=record.time_start,
                time_end=record.time_end,
                variables=record.variables,
                status=record.status,
            )
        )
    else:
        existing.file_role = record.file_role
        existing.size = record.size
        existing.time_start = record.time_start
        existing.time_end = record.time_end
        existing.variables = record.variables
        existing.status = record.status
    session.flush()


def get_publish_log_entry(session: Session, dataset_id: str, period: str) -> PublishLog | None:
    stmt = select(PublishLog).where(
        PublishLog.dataset_id == dataset_id, PublishLog.period == period
    )
    return session.scalars(stmt).first()


def record_publish_log_entry(
    session: Session,
    *,
    dataset_id: str,
    period: str,
    config_hash: str,
    software_version: str,
    cached_file_path: str,
) -> PublishLog:
    entry = PublishLog(
        dataset_id=dataset_id,
        period=period,
        config_hash=config_hash,
        software_version=software_version,
        cached_file_path=cached_file_path,
    )
    session.add(entry)
    session.flush()
    return entry


def _to_file_record(entry: FileIndexEntry) -> FileRecord:
    return FileRecord(
        file_name=entry.file_name,
        file_role=entry.file_role,  # type: ignore[arg-type]
        size=entry.size,
        time_start=entry.time_start,
        time_end=entry.time_end,
        variables=entry.variables,
        status=entry.status,  # type: ignore[arg-type]
    )


def get_status_snapshot(session: Session, source_id: str, dataset_id: str) -> StatusSnapshot | None:
    stmt = select(StatusSnapshot).where(
        StatusSnapshot.source_id == source_id, StatusSnapshot.dataset_id == dataset_id
    )
    return session.scalars(stmt).first()


def save_status_snapshot(
    session: Session,
    source_id: str,
    dataset_id: str,
    *,
    checked_at: datetime,
    live_file: str | None,
    live_size: int | None,
    summary: dict[str, Any] | None,
    read_issue: str | None,
) -> StatusSnapshot:
    snapshot = get_status_snapshot(session, source_id, dataset_id)
    if snapshot is None:
        snapshot = StatusSnapshot(source_id=source_id, dataset_id=dataset_id)
        session.add(snapshot)
    snapshot.checked_at = checked_at
    snapshot.live_file = live_file
    snapshot.live_size = live_size
    snapshot.summary = summary
    snapshot.read_issue = read_issue
    session.flush()
    return snapshot


def touch_status_snapshot(session: Session, snapshot: StatusSnapshot, checked_at: datetime) -> None:
    """The data file was re-checked and found unchanged: keep the stored summary."""
    snapshot.checked_at = checked_at
    session.flush()
