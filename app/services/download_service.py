"""Application service for enqueueing and processing download jobs."""

from pathlib import Path
from tempfile import TemporaryDirectory
from collections.abc import Callable
import logging
import re
import threading

from app.database.download_repository import DownloadRepository
from app.integrations.downloader import (
    AudioDownloader,
    AudioProcessor,
    DownloadCancelledError,
)

LOGGER = logging.getLogger("playlist_bot.download")


class DownloadService:
    def __init__(
        self,
        repository: DownloadRepository,
        downloader: AudioDownloader,
        processor: AudioProcessor,
    ) -> None:
        self.repository = repository
        self.downloader = downloader
        self.processor = processor

    def enqueue(
        self,
        user_id: int,
        source_url: str,
        *,
        track_id: int | None = None,
        batch_id: str | None = None,
    ) -> int | None:
        return self.repository.enqueue(
            user_id,
            source_url,
            track_id=track_id,
            batch_id=batch_id,
        )

    def cancel(self, user_id: int, job_id: int) -> bool:
        return self.repository.cancel(user_id, job_id)

    def retry(self, user_id: int, job_id: int) -> int | None:
        return self.repository.retry(user_id, job_id)

    def process_next(
        self,
        consume: Callable[[Path, dict], None] | None = None,
        *,
        prepare: Callable[[Path, dict], None] | None = None,
        begin_delivery: Callable[[dict], dict] | None = None,
        finalize_delivery: Callable[[dict], bool] | None = None,
    ) -> bool:
        job = self.repository.claim_next()
        if job is None:
            return False
        job_id = int(job["id"])
        lease_owner = str(job["lease_owner"])
        heartbeat_stop = threading.Event()
        lease_lost = threading.Event()

        def renew_lease() -> None:
            while not heartbeat_stop.wait(30):
                try:
                    renewed = self.repository.heartbeat(job_id, lease_owner)
                except Exception as error:
                    LOGGER.error(
                        "Download lease heartbeat failed",
                        extra={
                            "event": "download.lease_heartbeat_failed",
                            "exception_type": type(error).__name__,
                        },
                    )
                    lease_lost.set()
                    return
                if not renewed:
                    lease_lost.set()
                    return

        heartbeat = threading.Thread(
            target=renew_lease,
            name=f"download-lease-{job_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            return self._process_claimed(
                job,
                consume=consume,
                prepare=prepare,
                begin_delivery=begin_delivery,
                finalize_delivery=finalize_delivery,
                lease_lost=lease_lost,
            )
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=1)

    def _process_claimed(
        self,
        job: dict,
        *,
        consume: Callable[[Path, dict], None] | None,
        prepare: Callable[[Path, dict], None] | None,
        begin_delivery: Callable[[dict], dict] | None,
        finalize_delivery: Callable[[dict], bool] | None,
        lease_lost: threading.Event,
    ) -> bool:
        job_id = int(job["id"])
        lease_owner = str(job["lease_owner"])

        if job.get("finalize_only"):
            if finalize_delivery is None:
                self.repository.release_for_finalization(job_id)
                return False
            try:
                finalized = finalize_delivery(job)
            except Exception as error:
                self.repository.release_for_finalization(job_id)
                LOGGER.error(
                    "Persisted delivery receipt finalization failed",
                    extra={
                        "event": "download.receipt_finalization_failed",
                        "exception_type": type(error).__name__,
                    },
                )
                return False
            if not finalized:
                self.repository.release_for_finalization(job_id)
                LOGGER.warning(
                    "Persisted delivery receipt could not be finalized",
                    extra={
                        "event": "download.receipt_finalization_not_applied",
                        "job_id": job_id,
                    },
                )
            return finalized

        with TemporaryDirectory(prefix="tuneshelf-download-") as temporary:
            output_dir = Path(temporary)
            upload_started = False
            try:
                def report_progress(progress: int) -> bool:
                    return self.repository.set_status(
                        job_id,
                        "processing",
                        progress=min(progress, 90),
                        lease_owner=lease_owner,
                    )

                download_with_metadata = getattr(
                    self.downloader, "download_with_metadata", None
                )
                if callable(download_with_metadata):
                    result = download_with_metadata(
                        str(job["source_url"]),
                        output_dir,
                        report_progress,
                    )
                    downloaded = result.path
                    job["download_metadata"] = result.metadata
                else:
                    downloaded = self.downloader.download(
                        str(job["source_url"]),
                        output_dir,
                        report_progress,
                    )
                if lease_lost.is_set():
                    return False
                if not self.repository.set_status(
                    job_id,
                    "converting",
                    progress=90,
                    lease_owner=lease_owner,
                ):
                    return False
                converted = self.processor.convert(
                    downloaded,
                    output_dir / "processed" / f"{downloaded.stem}.mp3",
                    format="mp3",
                )
                if lease_lost.is_set():
                    return False
                if prepare is not None:
                    prepare(converted, job)
                if consume is not None:
                    if lease_lost.is_set():
                        return False
                    if begin_delivery is None:
                        if not self.repository.set_status(
                            job_id,
                            "uploading",
                            progress=95,
                            lease_owner=lease_owner,
                        ):
                            return False
                    else:
                        job["delivery_attempt"] = begin_delivery(job)
                    upload_started = True
                    consume(converted, job)
                current = self.repository.get(int(job["user_id"]), job_id)
                if current is not None and current["status"] == "completed":
                    return True
                return self.repository.set_status(
                    job_id,
                    "completed",
                    progress=100,
                    lease_owner=lease_owner,
                )
            except DownloadCancelledError:
                return False
            except Exception as exc:
                current = self.repository.get(int(job["user_id"]), job_id)
                if current is None or current["status"] not in {
                    "pending",
                    "processing",
                    "converting",
                    "uploading",
                }:
                    return False
                attempt = job.get("delivery_attempt")
                if upload_started and isinstance(attempt, dict):
                    receipt = self.repository.pending_receipt(job_id)
                    if receipt is not None:
                        self.repository.release_for_finalization(job_id)
                    else:
                        self.repository.mark_delivery_unknown(
                            job_id,
                            int(attempt["id"]),
                            type(exc).__name__,
                        )
                else:
                    message = str(exc).replace(str(job["source_url"]), "[source URL]")
                    message = re.sub(r"https?://\S+", "[URL]", message)
                    self.repository.set_status(
                        job_id,
                        "failed",
                        error=f"{type(exc).__name__}: {message}"[:1000],
                        lease_owner=lease_owner,
                    )
                return False
