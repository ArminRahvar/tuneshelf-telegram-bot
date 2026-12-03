import sys
import multiprocessing
import tempfile
import threading
import unittest
from pathlib import Path
from datetime import timedelta
from typing import Any
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from app.database.download_repository import DownloadRepository
from app.database.migrations import backfill_legacy_library, upgrade_schema
from app.database.engine import create_database_engine
from app.database.models import Base, DownloadDeliveryAttempt, DownloadJob
from app.database.library_repository import LibraryRepository
from app.database.source_identity import canonical_source
from app.integrations.downloader import (
    DownloadCancelledError,
    YtDlpDownloader,
)
from app.services.download_service import DownloadService


def _enqueue_from_process(
    database_url: str,
    source_url: str,
    gate: Any,
    results: Any,
) -> None:
    repository = DownloadRepository(database_url)
    try:
        gate.wait(timeout=10)
        results.put(repository.enqueue(42, source_url))
    except Exception as error:
        results.put(f"error:{type(error).__name__}")
    finally:
        repository.close()


class DownloadJobRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.database_url = (
            "sqlite:///"
            + str(Path(self.directory.name) / "downloads.sqlite3")
        )
        upgrade_schema(self.database_url)
        backfill_legacy_library(self.database_url)
        self.repository = DownloadRepository(self.database_url)

    def tearDown(self) -> None:
        self.repository.close()
        self.directory.cleanup()

    def test_enqueue_claim_cancel_and_retry(self) -> None:
        job_id = self.repository.enqueue(42, "https://example.com/audio")
        self.assertIsNotNone(job_id)
        self.assertIsNone(
            self.repository.enqueue(42, "https://example.com/audio")
        )

        claimed = self.repository.claim_next()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], job_id)
        self.assertEqual(claimed["status"], "processing")
        self.assertEqual(claimed["attempt_count"], 1)

        self.assertTrue(self.repository.cancel(42, int(job_id)))
        cancelled = self.repository.get(42, int(job_id))
        self.assertEqual(cancelled["status"], "cancelled")
        retry_id = self.repository.retry(42, int(job_id))
        self.assertIsNotNone(retry_id)
        retried = self.repository.get(42, int(retry_id))
        self.assertEqual(retried["status"], "pending")
        self.assertEqual(retried["retry_of_job_id"], job_id)
        self.assertEqual(self.repository.get(42, int(job_id))["status"], "cancelled")
        self.assertIsNone(retried["started_at"])

    def test_batch_and_owned_status_queries(self) -> None:
        ids = self.repository.enqueue_batch(
            42,
            [
                "https://example.com/one",
                "https://example.com/two",
            ],
        )
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(self.repository.list_for_user(42)), 2)
        self.assertEqual(self.repository.list_for_user(99), [])

        self.assertTrue(self.repository.set_status(ids[0], "converting", progress=75))
        job = self.repository.get(42, ids[0])
        self.assertEqual(job["status"], "converting")
        self.assertEqual(job["progress"], 75)

    def test_failed_job_can_be_retried(self) -> None:
        job_id = self.repository.enqueue(42, "https://example.com/failure")
        self.repository.claim_next()
        self.assertTrue(
            self.repository.set_status(
                int(job_id),
                "failed",
                error="network unavailable",
            )
        )
        failed = self.repository.get(42, int(job_id))
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "network unavailable")
        retry_id = self.repository.retry(42, int(job_id))
        self.assertIsNotNone(retry_id)
        self.assertEqual(
            self.repository.get(42, int(retry_id))["retry_of_job_id"],
            job_id,
        )

    def test_same_user_youtube_variants_are_race_safe_across_processes(self) -> None:
        context = multiprocessing.get_context("fork")
        gate = context.Event()
        results = context.Queue()
        urls = (
            "https://youtube.com/watch?v=abc123DEF_-",
            "https://music.youtube.com/watch?v=abc123DEF_-&feature=share",
        )
        workers = [
            context.Process(
                target=_enqueue_from_process,
                args=(self.database_url, url, gate, results),
            )
            for url in urls
        ]
        for worker in workers:
            worker.start()
        gate.set()
        values = [results.get(timeout=15) for _ in workers]
        for worker in workers:
            worker.join(timeout=15)
            self.assertEqual(worker.exitcode, 0)
        self.assertNotIn("error:OperationalError", values)
        self.assertEqual(sum(value is not None for value in values), 1)
        self.assertEqual(canonical_source(urls[0]), canonical_source(urls[1]))
        self.assertEqual(len(self.repository.list_for_user(42)), 1)

    def test_sqlite_busy_timeout_is_explicitly_configured(self) -> None:
        with self.repository.engine.connect() as connection:
            timeout_ms = connection.execute(text("PRAGMA busy_timeout")).scalar_one()
        self.assertEqual(timeout_ms, 5000)

    def test_active_source_index_compiles_for_postgresql(self) -> None:
        index = next(
            item
            for item in Base.metadata.tables["download_jobs"].indexes
            if item.name == "uq_download_jobs_active_source"
        )
        statement = str(CreateIndex(index).compile(dialect=postgresql.dialect()))

        self.assertIn("CREATE UNIQUE INDEX uq_download_jobs_active_source", statement)
        self.assertIn("WHERE status IN", statement)
        self.assertIn("'delivery_unknown'", statement)

    def test_same_source_is_independent_for_different_users(self) -> None:
        source_url = "https://youtube.com/watch?v=abc123DEF_-"
        self.assertIsNotNone(self.repository.enqueue(42, source_url))
        self.assertIsNotNone(self.repository.enqueue(43, source_url))

    def test_delivery_unknown_blocks_until_user_resolution(self) -> None:
        source_url = "https://youtube.com/watch?v=abc123DEF_-"
        job_id = self.repository.enqueue(42, source_url)
        job = self.repository.claim_next()
        attempt = self.repository.begin_delivery(
            42,
            int(job_id),
            42,
            str(job["lease_owner"]),
        )
        self.assertTrue(
            self.repository.mark_delivery_unknown(
                int(job_id),
                int(attempt["id"]),
                "telegram_transport_unknown",
            )
        )
        self.assertIsNone(self.repository.enqueue(42, source_url))
        self.assertIsNone(self.repository.retry(42, int(job_id)))
        self.assertTrue(self.repository.confirm_delivery_received(42, int(job_id)))
        resolved = self.repository.get(42, int(job_id))
        self.assertEqual(resolved["status"], "completed")
        self.assertEqual(resolved["resolution"], "user_confirmed_received")
        self.assertIsNotNone(self.repository.enqueue(42, source_url))

    def test_unknown_resend_creates_linked_job_and_preserves_attempt(self) -> None:
        job_id = self.repository.enqueue(
            42, "https://youtube.com/watch?v=abc123DEF_-"
        )
        job = self.repository.claim_next()
        attempt = self.repository.begin_delivery(
            42, int(job_id), 42, str(job["lease_owner"])
        )
        self.repository.mark_delivery_unknown(
            int(job_id), int(attempt["id"]), "telegram_transport_unknown"
        )

        retry_id = self.repository.authorize_delivery_resend(42, int(job_id))

        self.assertIsNotNone(retry_id)
        previous = self.repository.get(42, int(job_id))
        current = self.repository.get(42, int(retry_id))
        self.assertEqual(previous["resolution"], "user_authorized_resend")
        self.assertEqual(current["retry_of_job_id"], job_id)
        self.assertEqual(current["source_hash"], previous["source_hash"])
        with self.repository.engine.connect() as connection:
            status = connection.execute(
                select(DownloadDeliveryAttempt.attempt_status).where(
                    DownloadDeliveryAttempt.id == attempt["id"]
                )
            ).scalar_one()
        self.assertEqual(status, "resend_authorized")

    def test_expired_processing_lease_requeues_same_job(self) -> None:
        job_id = self.repository.enqueue(42, "https://example.com/audio")
        claimed = self.repository.claim_next()
        with self.repository.engine.begin() as connection:
            connection.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job_id)
                .values(lease_expires_at=self.repository._utcnow() - timedelta(seconds=1))
            )

        self.assertEqual(self.repository.recover_stale_jobs(), 1)
        recovered = self.repository.get(42, int(job_id))
        self.assertEqual(recovered["status"], "pending")
        self.assertEqual(recovered["id"], claimed["id"])
        self.assertEqual(len(self.repository.list_for_user(42)), 1)

    def test_receipt_finalization_is_idempotent_and_links_job_to_library(self) -> None:
        library = LibraryRepository("", engine=self.repository.engine)
        source_url = "https://music.youtube.com/watch?v=abc123DEF_-"
        track_id = library.create_metadata_only_track(
            42,
            "Catalog title",
            "Catalog artist",
            provider_url=source_url,
            source_provider="youtube_music",
        )
        job_id = self.repository.enqueue(42, source_url, track_id=track_id)
        job = self.repository.claim_next()
        self.assertTrue(
            self.repository.link_track(
                int(job_id), track_id, str(job["lease_owner"])
            )
        )
        attempt = self.repository.begin_delivery(
            42, int(job_id), 42, str(job["lease_owner"])
        )
        self.assertTrue(
            self.repository.persist_delivery_receipt(
                int(attempt["id"]),
                42,
                701,
                "telegram-file-id",
                "telegram-unique-id",
                "audio/mpeg",
                "download.mp3",
            )
        )

        self.assertTrue(
            library.finalize_download_delivery(
                user_id=42,
                job_id=int(job_id),
                attempt_id=int(attempt["id"]),
                track_id=track_id,
            )
        )
        self.assertTrue(
            library.finalize_download_delivery(
                user_id=42,
                job_id=int(job_id),
                attempt_id=int(attempt["id"]),
                track_id=track_id,
            )
        )
        self.assertEqual(self.repository.get(42, int(job_id))["status"], "completed")
        track = library.get_track(42, track_id)
        self.assertEqual(track["title"], "Catalog title")
        self.assertEqual(track["source_message_id"], 701)
        self.assertEqual(track["telegram_file_id"], "telegram-file-id")

    def test_direct_download_job_can_be_linked_after_track_creation(self) -> None:
        library = LibraryRepository("", engine=self.repository.engine)
        job_id = self.repository.enqueue(
            42,
            "https://music.youtube.com/watch?v=abc123DEF_-",
        )
        claimed = self.repository.claim_next()
        track_id = library.resolve_download_track(
            "https://music.youtube.com/watch?v=abc123DEF_-",
            title="Downloaded title",
        )

        self.assertTrue(
            self.repository.link_track(
                int(job_id),
                track_id,
                str(claimed["lease_owner"]),
            )
        )
        self.assertEqual(
            self.repository.get(42, int(job_id))["track_id"],
            track_id,
        )

    def test_history_cleanup_preserves_library_and_collection_membership(self) -> None:
        library = LibraryRepository("", engine=self.repository.engine)
        track_id = library.create_metadata_only_track(42, "Saved track")
        self.assertTrue(library.create_playlist(42, "Collection"))
        collection_id = int(library.list_playlists(42)[0]["id"])
        self.assertTrue(library.add_track_to_collection(42, track_id, collection_id))
        job_id = self.repository.enqueue(
            42, "https://example.com/audio", track_id=track_id
        )
        self.assertTrue(
            self.repository.set_status(int(job_id), "completed", progress=100)
        )
        failed_id = self.repository.enqueue(
            42, "https://example.com/failed-audio"
        )
        self.assertTrue(
            self.repository.set_status(int(failed_id), "failed", error="failed")
        )
        child_id = self.repository.retry(42, int(failed_id))
        self.assertIsNotNone(child_id)

        self.assertEqual(self.repository.clear_terminal_history(42), 2)

        self.assertIsNone(self.repository.get(42, int(job_id)))
        self.assertIsNone(self.repository.get(42, int(failed_id)))
        self.assertIsNotNone(library.get_track(42, track_id))
        self.assertIsNone(
            self.repository.get(42, int(child_id))["retry_of_job_id"]
        )
        self.assertEqual(
            [track["id"] for track in library.list_tracks_by_id(42, collection_id)],
            [track_id],
        )

    def test_persisted_receipt_recovery_finalizes_without_redownloading(self) -> None:
        library = LibraryRepository("", engine=self.repository.engine)
        track_id = library.create_metadata_only_track(42, "Saved track")
        job_id = self.repository.enqueue(
            42, "https://example.com/audio", track_id=track_id
        )
        claimed = self.repository.claim_next()
        self.repository.link_track(int(job_id), track_id, str(claimed["lease_owner"]))
        attempt = self.repository.begin_delivery(
            42, int(job_id), 42, str(claimed["lease_owner"])
        )
        self.repository.persist_delivery_receipt(
            int(attempt["id"]),
            42,
            702,
            "telegram-file-id",
            "telegram-unique-id",
            "audio/mpeg",
            "download.mp3",
        )
        self.repository.release_for_finalization(int(job_id))

        class NoRedownload:
            def download(self, *_args):
                raise AssertionError("A persisted Telegram receipt must not redownload.")

        class NoConvert:
            def convert(self, *_args, **_kwargs):
                raise AssertionError("A persisted Telegram receipt must not reconvert.")

        service = DownloadService(self.repository, NoRedownload(), NoConvert())
        self.assertTrue(
            service.process_next(
                finalize_delivery=lambda job: library.finalize_download_delivery(
                    user_id=int(job["user_id"]),
                    job_id=int(job["id"]),
                    attempt_id=int(job["delivery_attempt"]["id"]),
                    track_id=int(job["track_id"]),
                )
            )
        )
        self.assertEqual(self.repository.get(42, int(job_id))["status"], "completed")

    def test_service_processes_and_consumes_downloaded_audio(self) -> None:
        class FakeDownloader:
            def download(self, url, output_dir, progress):
                path = output_dir / "Original title.webm"
                path.write_bytes(b"source")
                if progress(40) is False:
                    raise DownloadCancelledError("Download was cancelled.")
                return path

        class FakeProcessor:
            def convert(self, input_path, output_path, *, format="mp3"):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"processed")
                return output_path

        job_id = self.repository.enqueue(42, "https://example.com/audio")
        consumed = []
        service = DownloadService(
            self.repository,
            FakeDownloader(),
            FakeProcessor(),
        )

        self.assertTrue(
            service.process_next(lambda path, job: consumed.append((path.name, job["id"])))
        )
        self.assertEqual(consumed, [("Original title.mp3", job_id)])
        self.assertEqual(self.repository.get(42, int(job_id))["status"], "completed")

    def test_service_marks_download_errors_as_failed(self) -> None:
        class FailingDownloader:
            def download(self, url, output_dir, progress):
                raise RuntimeError("download failed")

        class UnusedProcessor:
            def convert(self, input_path, output_path, *, format="mp3"):
                raise AssertionError("The processor should not run.")

        job_id = self.repository.enqueue(42, "https://example.com/failure")
        service = DownloadService(
            self.repository,
            FailingDownloader(),
            UnusedProcessor(),
        )

        self.assertFalse(service.process_next())
        failed = self.repository.get(42, int(job_id))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("download failed", failed["error"])

    def test_cancelling_during_download_prevents_conversion_and_upload(self) -> None:
        started = threading.Event()
        continue_download = threading.Event()
        processed = []
        consumed = []

        class BlockingDownloader:
            def download(self, url, output_dir, progress):
                started.set()
                if not continue_download.wait(timeout=5):
                    raise AssertionError("The test did not release the downloader.")
                if progress(50) is False:
                    raise DownloadCancelledError("Download was cancelled.")
                return output_dir / "audio.webm"

        class FakeProcessor:
            def convert(self, input_path, output_path, *, format="mp3"):
                processed.append(input_path)
                return output_path

        job_id = self.repository.enqueue(42, "https://example.com/audio")
        service = DownloadService(self.repository, BlockingDownloader(), FakeProcessor())
        worker = threading.Thread(
            target=lambda: service.process_next(
                lambda path, job: consumed.append(job["id"])
            )
        )
        worker.start()
        self.assertTrue(started.wait(timeout=5))
        self.assertTrue(self.repository.cancel(42, int(job_id)))
        continue_download.set()
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(processed, [])
        self.assertEqual(consumed, [])
        self.assertEqual(self.repository.get(42, int(job_id))["status"], "cancelled")
        self.assertFalse(
            self.repository.set_status(int(job_id), "failed", error="late update")
        )

    def test_uploading_download_cannot_be_cancelled_mid_delivery(self) -> None:
        uploading = threading.Event()
        finish_upload = threading.Event()

        class FakeDownloader:
            def download(self, url, output_dir, progress):
                return output_dir / "audio.webm"

        class FakeProcessor:
            def convert(self, input_path, output_path, *, format="mp3"):
                return output_path

        job_id = self.repository.enqueue(42, "https://example.com/audio")
        service = DownloadService(self.repository, FakeDownloader(), FakeProcessor())

        def consume(path, job):
            uploading.set()
            if not finish_upload.wait(timeout=5):
                raise AssertionError("The test did not release the upload.")

        worker = threading.Thread(target=lambda: service.process_next(consume))
        worker.start()
        self.assertTrue(uploading.wait(timeout=5))
        self.assertFalse(self.repository.cancel(42, int(job_id)))
        finish_upload.set()
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(self.repository.get(42, int(job_id))["status"], "completed")

    def test_ytdlp_adapter_stops_when_progress_callback_reports_cancellation(self) -> None:
        class FakeYoutubeDL:
            def __init__(self, options) -> None:
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *_args) -> None:
                return None

            def extract_info(self, url, *, download):
                self.options["progress_hooks"][0](
                    {"downloaded_bytes": 1, "total_bytes": 2}
                )

        fake_module = SimpleNamespace(YoutubeDL=FakeYoutubeDL)
        with patch.dict(sys.modules, {"yt_dlp": fake_module}):
            with self.assertRaises(DownloadCancelledError):
                YtDlpDownloader().download(
                    "https://example.com/audio",
                    Path(self.directory.name),
                    lambda _progress: False,
                )


if __name__ == "__main__":
    unittest.main()
