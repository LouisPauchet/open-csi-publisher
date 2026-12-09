from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, String, UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class ConfigVersion(Base):
    """A snapshot of a dataset config's content at the moment its hash changed
    (implementation_plan.md §4.4). "Current" is simply the most recent row per
    dataset_id — no separate flag/column, so there's nothing to un-set on write."""

    __tablename__ = "config_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    hash: Mapped[str] = mapped_column(String)
    content: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    # When this row's hash was last verified against the source (not just when
    # it was created) — lets get_versioned_config() skip re-checking the source
    # entirely within settings.config_recheck_interval_seconds, rather than
    # hitting it on every single dataset access.
    last_checked_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class FileIndexEntry(Base):
    """One raw source file's tracked state (implementation_plan.md §6), keyed by
    (dataset_id, file_name)."""

    __tablename__ = "file_index"
    __table_args__ = (UniqueConstraint("dataset_id", "file_name", name="uq_file_index_dataset_file"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    file_name: Mapped[str] = mapped_column(String)
    file_role: Mapped[str] = mapped_column(String)
    size: Mapped[int] = mapped_column(BigInteger)
    time_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    time_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    variables: Mapped[list[str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String)
    last_checked_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class PublishLog(Base):
    """Schema created now per implementation_plan.md §12; unused until the
    publish-endpoint phase (§14 step 11)."""

    __tablename__ = "publish_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    period: Mapped[str] = mapped_column(String)
    config_hash: Mapped[str] = mapped_column(String)
    software_version: Mapped[str] = mapped_column(String)
    generated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    cached_file_path: Mapped[str] = mapped_column(String)


class StatusSnapshot(Base):
    """The station status page's last look at one dataset (api/routers/status.py),
    keyed by (source_id, dataset_id) because the page also reports two sources
    sharing a dataset id. `summary` is a core.station_status.WindowSummary as
    JSON, read from `live_file` at `live_size`; while the live file is unchanged
    it is re-evaluated at each later time instead of reading the file again.
    `read_issue` records why the last attempt could not read the dataset, so a
    failing one isn't retried until checked_at is old enough either."""

    __tablename__ = "status_snapshot"
    __table_args__ = (
        UniqueConstraint("source_id", "dataset_id", name="uq_status_snapshot_source_dataset"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(String)
    dataset_id: Mapped[str] = mapped_column(String, index=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime)
    live_file: Mapped[str | None] = mapped_column(String, nullable=True)
    live_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    read_issue: Mapped[str | None] = mapped_column(String, nullable=True)
