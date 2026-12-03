"""Persistence operations for the download job queue."""

from datetime import datetime, timedelta, timezone
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError

from app.database.engine import create_database_engine
from app.database.models import DownloadDeliveryAttempt, DownloadJob, User
from app.database.source_identity import source_hash


ACTIVE_STATUSES = (
    "pending",
    "processing",
    "converting",
    "uploading",
    "delivery_unknown",
)
CANCELLABLE_STATUSES = ("pending", "processing", "converting")
LEASE_SECONDS = 20 * 60


class DownloadRepository:
    def __init__(self, database_url: str, *, engine: Engine | None = None) -> None:
        self.engine = engine or create_database_engine(database_url)

    def close(self) -> None:
        self.engine.dispose()

    def _ensure_user(self, connection: Any, user_id: int) -> None:
        if self.engine.dialect.name == "sqlite":
            connection.execute(
                User.__table__.insert()
                .values(telegram_user_id=user_id)
                .prefix_with("OR IGNORE")
            )
        else:
            from sqlalchemy.dialects.postgresql import insert

            connection.execute(
                insert(User.__table__)
                .values(telegram_user_id=user_id)
                .on_conflict_do_nothing()
            )

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _is_active_source_conflict(error: IntegrityError) -> bool:
        original = error.orig
        diagnostic = getattr(original, "diag", None)
        if getattr(diagnostic, "constraint_name", None) == "uq_download_jobs_active_source":
            return True
        message = str(original)
        return (
            "download_jobs.user_id, download_jobs.source_hash" in message
            or "uq_download_jobs_active_source" in message
        )

    def _is_sqlite_busy(self, error: OperationalError) -> bool:
        message = str(error.orig).lower()
        return self.engine.dialect.name == "sqlite" and (
            "database is locked" in message or "database table is locked" in message
        )

    def enqueue(
        self,
        user_id: int,
        source_url: str,
        *,
        track_id: int | None = None,
        batch_id: str | None = None,
    ) -> int | None:
        source_url = source_url.strip()
        if not source_url:
            raise ValueError("source_url cannot be empty")
        key_hash = source_hash(source_url)
        now = self._utcnow()

        for retry in range(3):
            try:
                with self.engine.begin() as connection:
                    self._ensure_user(connection, user_id)
                    return int(
                        connection.execute(
                            DownloadJob.__table__.insert()
                            .values(
                                user_id=user_id,
                                track_id=track_id,
                                batch_id=batch_id,
                                source_url=source_url,
                                source_hash=key_hash,
                                status="pending",
                                progress=0,
                                attempt_count=0,
                                created_at=now,
                                updated_at=now,
                            )
                            .returning(DownloadJob.id)
                        ).scalar_one()
                    )
            except IntegrityError as error:
                if self._is_active_source_conflict(error):
                    return None
                raise
            except OperationalError as error:
                if not self._is_sqlite_busy(error) or retry == 2:
                    raise
                time.sleep(0.05 * (retry + 1))
        raise AssertionError("bounded enqueue retry loop exited unexpectedly")

    def enqueue_batch(
        self, user_id: int, source_urls: list[str], track_ids: list[int | None] | None = None
    ) -> list[int]:
        from uuid import uuid4

        batch_id = uuid4().hex
        track_ids = track_ids or [None] * len(source_urls)
        if len(track_ids) != len(source_urls):
            raise ValueError("track_ids and source_urls must have the same length")
        return [
            job_id
            for job_id in (
                self.enqueue(
                    user_id,
                    source_url,
                    track_id=track_id,
                    batch_id=batch_id,
                )
                for source_url, track_id in zip(source_urls, track_ids)
            )
            if job_id is not None
        ]

    def get(self, user_id: int, job_id: int) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(DownloadJob).where(
                    DownloadJob.id == job_id,
                    DownloadJob.user_id == user_id,
                )
            ).mappings().first()
            return dict(row) if row is not None else None

    def list_for_user(self, user_id: int) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(DownloadJob)
                .where(DownloadJob.user_id == user_id)
                .order_by(DownloadJob.created_at.desc(), DownloadJob.id.desc())
            ).mappings()
            return [dict(row) for row in rows]

    def find_active_source_conflicts(self) -> list[dict[str, Any]]:
        """Read-only preflight returning IDs and hashes, never source URLs."""
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(
                    DownloadJob.id,
                    DownloadJob.user_id,
                    DownloadJob.source_url,
                    DownloadJob.status,
                ).where(DownloadJob.status.in_(ACTIVE_STATUSES))
            ).mappings()
            groups: dict[tuple[int, str], list[int]] = {}
            for row in rows:
                groups.setdefault(
                    (int(row["user_id"]), source_hash(str(row["source_url"]))), []
                ).append(int(row["id"]))
        return [
            {"user_id": user_id, "source_hash": key_hash, "job_ids": sorted(ids)}
            for (user_id, key_hash), ids in groups.items()
            if len(ids) > 1
        ]

    def recover_stale_jobs(self) -> int:
        now = self._utcnow()
        recovered = 0
        with self.engine.begin() as connection:
            stale = connection.execute(
                select(DownloadJob.id, DownloadJob.status)
                .where(
                    DownloadJob.status.in_(("processing", "converting", "uploading")),
                    or_(
                        DownloadJob.lease_expires_at.is_(None),
                        DownloadJob.lease_expires_at <= now,
                    ),
                )
                .order_by(DownloadJob.id)
            ).all()
            for job_id, status in stale:
                if status in {"processing", "converting"}:
                    values = {
                        "status": "pending",
                        "progress": 0,
                        "started_at": None,
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "heartbeat_at": None,
                        "updated_at": now,
                    }
                else:
                    sending_attempt = connection.execute(
                        select(DownloadDeliveryAttempt.id)
                        .where(
                            DownloadDeliveryAttempt.job_id == job_id,
                            DownloadDeliveryAttempt.attempt_status == "sending",
                        )
                        .order_by(DownloadDeliveryAttempt.attempt_number.desc())
                        .limit(1)
                    ).scalar_one_or_none()
                    if sending_attempt is not None:
                        connection.execute(
                            update(DownloadDeliveryAttempt)
                            .where(DownloadDeliveryAttempt.id == sending_attempt)
                            .values(
                                attempt_status="unknown",
                                outcome="unknown",
                                error_classification="worker_lease_expired",
                                completed_at=now,
                            )
                        )
                        values = {
                            "status": "delivery_unknown",
                            "lease_owner": None,
                            "lease_expires_at": None,
                            "heartbeat_at": None,
                            "updated_at": now,
                        }
                    else:
                        receipt_exists = connection.execute(
                            select(DownloadDeliveryAttempt.id)
                            .where(
                                DownloadDeliveryAttempt.job_id == job_id,
                                DownloadDeliveryAttempt.attempt_status
                                == "receipt_persisted",
                            )
                            .limit(1)
                        ).first()
                        if receipt_exists is not None:
                            continue
                        values = {
                            "status": "delivery_unknown",
                            "lease_owner": None,
                            "lease_expires_at": None,
                            "heartbeat_at": None,
                            "updated_at": now,
                        }
                result = connection.execute(
                    update(DownloadJob)
                    .where(
                        DownloadJob.id == job_id,
                        DownloadJob.status == status,
                        or_(
                            DownloadJob.lease_expires_at.is_(None),
                            DownloadJob.lease_expires_at <= now,
                        ),
                    )
                    .values(**values)
                )
                recovered += int(result.rowcount == 1)
        return recovered

    def claim_next(self) -> dict[str, Any] | None:
        for retry in range(3):
            try:
                return self._claim_next_once()
            except OperationalError as error:
                if not self._is_sqlite_busy(error) or retry == 2:
                    raise
                time.sleep(0.05 * (retry + 1))
        raise AssertionError("bounded claim retry loop exited unexpectedly")

    def _claim_next_once(self) -> dict[str, Any] | None:
        self.recover_stale_jobs()
        now = self._utcnow()
        lease_owner = uuid4().hex
        with self.engine.begin() as connection:
            receipt_pending = exists(
                select(DownloadDeliveryAttempt.id).where(
                    DownloadDeliveryAttempt.job_id == DownloadJob.id,
                    DownloadDeliveryAttempt.attempt_status == "receipt_persisted",
                )
            )
            finalization_query = (
                select(DownloadJob)
                .where(
                    DownloadJob.status == "uploading",
                    receipt_pending,
                    or_(
                        DownloadJob.lease_expires_at.is_(None),
                        DownloadJob.lease_expires_at <= now,
                    ),
                )
                .order_by(DownloadJob.created_at, DownloadJob.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            job = connection.execute(finalization_query).mappings().first()
            finalize_only = job is not None
            if job is None:
                job = connection.execute(
                    select(DownloadJob)
                    .where(DownloadJob.status == "pending")
                    .order_by(DownloadJob.created_at, DownloadJob.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                ).mappings().first()
                if job is None:
                    return None

            job_id = int(job["id"])
            values: dict[str, Any] = {
                "lease_owner": lease_owner,
                "lease_expires_at": now + timedelta(seconds=LEASE_SECONDS),
                "heartbeat_at": now,
                "updated_at": now,
            }
            if finalize_only:
                allowed_status = "uploading"
            else:
                allowed_status = "pending"
                values.update(
                    status="processing",
                    started_at=now,
                    attempt_count=DownloadJob.attempt_count + 1,
                    error=None,
                )
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.status == allowed_status,
                )
                .values(**values)
            )
            if result.rowcount != 1:
                return None
            claimed = self._get_mapped(connection, job_id)
            claimed["finalize_only"] = finalize_only
            if finalize_only:
                claimed["delivery_attempt"] = self._latest_attempt(connection, job_id)
            return claimed

    def _latest_attempt(self, connection: Any, job_id: int) -> dict[str, Any] | None:
        row = connection.execute(
            select(DownloadDeliveryAttempt)
            .where(
                DownloadDeliveryAttempt.job_id == job_id,
                DownloadDeliveryAttempt.attempt_status == "receipt_persisted",
            )
            .order_by(DownloadDeliveryAttempt.attempt_number.desc())
            .limit(1)
        ).mappings().first()
        return dict(row) if row is not None else None

    def _get_mapped(self, connection: Any, job_id: int) -> dict[str, Any]:
        row = connection.execute(
            select(DownloadJob).where(DownloadJob.id == job_id)
        ).mappings().one()
        return dict(row)

    def set_status(
        self,
        job_id: int,
        status: str,
        *,
        progress: int | None = None,
        error: str | None = None,
        lease_owner: str | None = None,
    ) -> bool:
        allowed = {
            "pending",
            "processing",
            "converting",
            "uploading",
            "delivery_unknown",
            "completed",
            "failed",
            "cancelled",
        }
        if status not in allowed:
            raise ValueError("invalid download job status")
        if progress is not None and not 0 <= progress <= 100:
            raise ValueError("progress must be between 0 and 100")
        now = self._utcnow()
        values: dict[str, Any] = {
            "status": status,
            "updated_at": now,
            "error": error,
        }
        if progress is not None:
            values["progress"] = progress
        if status in ("completed", "failed", "cancelled"):
            values["completed_at"] = now
            values.update(lease_owner=None, lease_expires_at=None, heartbeat_at=None)
        else:
            values.update(
                lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                heartbeat_at=now,
            )
        conditions = [
            DownloadJob.id == job_id,
            DownloadJob.status.in_(ACTIVE_STATUSES),
        ]
        if lease_owner is not None:
            conditions.append(DownloadJob.lease_owner == lease_owner)
        with self.engine.begin() as connection:
            result = connection.execute(
                update(DownloadJob).where(*conditions).values(**values)
            )
            return result.rowcount == 1

    def heartbeat(self, job_id: int, lease_owner: str) -> bool:
        now = self._utcnow()
        with self.engine.begin() as connection:
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.lease_owner == lease_owner,
                    DownloadJob.status.in_(ACTIVE_STATUSES),
                    DownloadJob.lease_expires_at > now,
                )
                .values(
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                    updated_at=now,
                )
            )
            return result.rowcount == 1

    def link_track(self, job_id: int, track_id: int, lease_owner: str) -> bool:
        with self.engine.begin() as connection:
            job = connection.execute(
                select(DownloadJob.id, DownloadJob.track_id).where(
                    DownloadJob.id == job_id,
                    DownloadJob.status.in_(("processing", "converting")),
                    DownloadJob.lease_owner == lease_owner,
                )
            ).first()
            if job is None:
                return False
            if job.track_id is not None and int(job.track_id) != track_id:
                raise RuntimeError("The download job is already linked to another track.")
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.status.in_(("processing", "converting")),
                    DownloadJob.lease_owner == lease_owner,
                    or_(
                        DownloadJob.track_id.is_(None),
                        DownloadJob.track_id == track_id,
                    ),
                )
                .values(track_id=track_id, updated_at=self._utcnow())
            )
            return result.rowcount == 1

    def cancel(self, user_id: int, job_id: int) -> bool:
        now = self._utcnow()
        with self.engine.begin() as connection:
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.user_id == user_id,
                    DownloadJob.status.in_(CANCELLABLE_STATUSES),
                )
                .values(
                    status="cancelled",
                    completed_at=now,
                    updated_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                )
            )
            return result.rowcount == 1

    def retry(self, user_id: int, job_id: int) -> int | None:
        with self.engine.begin() as connection:
            previous = connection.execute(
                select(DownloadJob).where(
                    DownloadJob.id == job_id,
                    DownloadJob.user_id == user_id,
                    DownloadJob.status.in_(("failed", "cancelled")),
                )
            ).mappings().first()
            if previous is None:
                return None
            self._ensure_user(connection, user_id)
            try:
                with connection.begin_nested():
                    result = connection.execute(
                        DownloadJob.__table__.insert()
                        .values(
                            user_id=user_id,
                            track_id=previous["track_id"],
                            batch_id=previous["batch_id"],
                            source_url=previous["source_url"],
                            source_hash=previous["source_hash"],
                            status="pending",
                            progress=0,
                            attempt_count=0,
                            retry_of_job_id=job_id,
                            created_at=self._utcnow(),
                            updated_at=self._utcnow(),
                        )
                        .returning(DownloadJob.id)
                    )
                    return int(result.scalar_one())
            except IntegrityError as error:
                if self._is_active_source_conflict(error):
                    return None
                raise

    def begin_delivery(
        self, user_id: int, job_id: int, recipient_chat_id: int, lease_owner: str
    ) -> dict[str, Any]:
        now = self._utcnow()
        with self.engine.begin() as connection:
            job = connection.execute(
                select(DownloadJob).where(
                    DownloadJob.id == job_id,
                    DownloadJob.user_id == user_id,
                    DownloadJob.status.in_(("processing", "converting", "uploading")),
                    DownloadJob.lease_owner == lease_owner,
                )
            ).first()
            if job is None:
                raise RuntimeError("The download job lease is no longer valid.")
            attempt_number = int(
                connection.execute(
                    select(func.coalesce(func.max(DownloadDeliveryAttempt.attempt_number), 0))
                    .where(DownloadDeliveryAttempt.job_id == job_id)
                ).scalar_one()
            ) + 1
            attempt_id = connection.execute(
                DownloadDeliveryAttempt.__table__.insert()
                .values(
                    job_id=job_id,
                    user_id=user_id,
                    attempt_number=attempt_number,
                    recipient_chat_id=recipient_chat_id,
                    attempt_status="sending",
                    outcome="unknown",
                    started_at=now,
                )
                .returning(DownloadDeliveryAttempt.id)
            ).scalar_one()
            connection.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job_id, DownloadJob.lease_owner == lease_owner)
                .values(
                    status="uploading",
                    progress=95,
                    updated_at=now,
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
                )
            )
            row = connection.execute(
                select(DownloadDeliveryAttempt).where(
                    DownloadDeliveryAttempt.id == attempt_id
                )
            ).mappings().one()
            return dict(row)

    def persist_delivery_receipt(
        self,
        attempt_id: int,
        recipient_chat_id: int,
        message_id: int,
        file_id: str | None,
        file_unique_id: str | None,
        mime_type: str | None,
        original_filename: str | None,
    ) -> bool:
        now = self._utcnow()
        with self.engine.begin() as connection:
            result = connection.execute(
                update(DownloadDeliveryAttempt)
                .where(
                    DownloadDeliveryAttempt.id == attempt_id,
                    DownloadDeliveryAttempt.recipient_chat_id == recipient_chat_id,
                    DownloadDeliveryAttempt.attempt_status == "sending",
                )
                .values(
                    telegram_message_id=message_id,
                    telegram_file_id=file_id,
                    telegram_file_unique_id=file_unique_id,
                    mime_type=mime_type,
                    original_filename=original_filename,
                    attempt_status="receipt_persisted",
                    outcome="confirmed",
                    completed_at=now,
                )
            )
            return result.rowcount == 1

    def mark_delivery_rejected(
        self, job_id: int, attempt_id: int, error_classification: str
    ) -> bool:
        now = self._utcnow()
        with self.engine.begin() as connection:
            attempt = connection.execute(
                update(DownloadDeliveryAttempt)
                .where(
                    DownloadDeliveryAttempt.id == attempt_id,
                    DownloadDeliveryAttempt.job_id == job_id,
                    DownloadDeliveryAttempt.attempt_status == "sending",
                )
                .values(
                    attempt_status="rejected",
                    outcome="rejected",
                    error_classification=error_classification[:64],
                    completed_at=now,
                )
            )
            if attempt.rowcount != 1:
                return False
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.status == "uploading",
                )
                .values(
                    status="failed",
                    error=error_classification[:500],
                    completed_at=now,
                    updated_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                )
            )
            return result.rowcount == 1

    def mark_delivery_unknown(
        self, job_id: int, attempt_id: int, error_classification: str
    ) -> bool:
        now = self._utcnow()
        with self.engine.begin() as connection:
            connection.execute(
                update(DownloadDeliveryAttempt)
                .where(
                    DownloadDeliveryAttempt.id == attempt_id,
                    DownloadDeliveryAttempt.job_id == job_id,
                    DownloadDeliveryAttempt.attempt_status == "sending",
                )
                .values(
                    attempt_status="unknown",
                    outcome="unknown",
                    error_classification=error_classification[:64],
                    completed_at=now,
                )
            )
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.status == "uploading",
                )
                .values(
                    status="delivery_unknown",
                    error="Telegram delivery result is unknown; user resolution required.",
                    updated_at=now,
                    lease_owner=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                )
            )
            return result.rowcount == 1

    def pending_receipt(self, job_id: int) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            return self._latest_attempt(connection, job_id)

    def release_for_finalization(self, job_id: int) -> bool:
        now = self._utcnow()
        with self.engine.begin() as connection:
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.status == "uploading",
                    exists(
                        select(DownloadDeliveryAttempt.id).where(
                            DownloadDeliveryAttempt.job_id == job_id,
                            DownloadDeliveryAttempt.attempt_status
                            == "receipt_persisted",
                        )
                    ),
                )
                .values(
                    lease_owner=None,
                    lease_expires_at=None,
                    heartbeat_at=None,
                    updated_at=now,
                )
            )
            return result.rowcount == 1

    def confirm_delivery_received(self, user_id: int, job_id: int) -> bool:
        now = self._utcnow()
        with self.engine.begin() as connection:
            attempt_id = connection.execute(
                select(DownloadDeliveryAttempt.id)
                .where(
                    DownloadDeliveryAttempt.job_id == job_id,
                    DownloadDeliveryAttempt.user_id == user_id,
                    DownloadDeliveryAttempt.attempt_status == "unknown",
                )
                .order_by(DownloadDeliveryAttempt.attempt_number.desc())
                .limit(1)
            ).scalar_one_or_none()
            if attempt_id is None:
                return False
            result = connection.execute(
                update(DownloadJob)
                .where(
                    DownloadJob.id == job_id,
                    DownloadJob.user_id == user_id,
                    DownloadJob.status == "delivery_unknown",
                )
                .values(
                    status="completed",
                    resolution="user_confirmed_received",
                    resolved_at=now,
                    completed_at=now,
                    progress=100,
                    updated_at=now,
                    error="User confirmed receipt; Telegram receipt was not persisted.",
                )
            )
            if result.rowcount != 1:
                return False
            connection.execute(
                update(DownloadDeliveryAttempt)
                .where(DownloadDeliveryAttempt.id == attempt_id)
                .values(
                    attempt_status="user_confirmed",
                    error_classification="user_confirmed_without_receipt",
                    completed_at=now,
                )
            )
            return True

    def authorize_delivery_resend(self, user_id: int, job_id: int) -> int | None:
        try:
            with self.engine.begin() as connection:
                previous = connection.execute(
                    select(DownloadJob).where(
                        DownloadJob.id == job_id,
                        DownloadJob.user_id == user_id,
                        DownloadJob.status == "delivery_unknown",
                    )
                ).mappings().first()
                if previous is None:
                    return None
                attempt_id = connection.execute(
                    select(DownloadDeliveryAttempt.id)
                    .where(
                        DownloadDeliveryAttempt.job_id == job_id,
                        DownloadDeliveryAttempt.attempt_status == "unknown",
                    )
                    .order_by(DownloadDeliveryAttempt.attempt_number.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if attempt_id is None:
                    return None
                now = self._utcnow()
                connection.execute(
                    update(DownloadDeliveryAttempt)
                    .where(DownloadDeliveryAttempt.id == attempt_id)
                    .values(
                        attempt_status="resend_authorized",
                        error_classification="user_authorized_resend",
                    )
                )
                connection.execute(
                    update(DownloadJob)
                    .where(DownloadJob.id == job_id)
                    .values(
                        status="failed",
                        resolution="user_authorized_resend",
                        resolved_at=now,
                        completed_at=now,
                        updated_at=now,
                        error="User explicitly authorized a new delivery attempt.",
                    )
                )
                self._ensure_user(connection, user_id)
                result = connection.execute(
                    DownloadJob.__table__.insert()
                    .values(
                        user_id=user_id,
                        track_id=previous["track_id"],
                        batch_id=previous["batch_id"],
                        source_url=previous["source_url"],
                        source_hash=previous["source_hash"],
                        status="pending",
                        progress=0,
                        attempt_count=0,
                        retry_of_job_id=job_id,
                        created_at=now,
                        updated_at=now,
                    )
                    .returning(DownloadJob.id)
                )
                return int(result.scalar_one())
        except IntegrityError as error:
            if self._is_active_source_conflict(error):
                return None
            raise

    def clear_terminal_history(self, user_id: int) -> int:
        with self.engine.begin() as connection:
            result = connection.execute(
                DownloadJob.__table__.delete().where(
                    DownloadJob.user_id == user_id,
                    or_(
                        DownloadJob.status.in_(("completed", "failed", "cancelled")),
                        and_(
                            DownloadJob.status == "delivery_unknown",
                            DownloadJob.resolution.is_not(None),
                        ),
                    ),
                )
            )
            return int(result.rowcount or 0)
