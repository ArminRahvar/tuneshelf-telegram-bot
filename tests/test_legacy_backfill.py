import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.database.engine import create_database_engine
from app.database.download_repository import DownloadRepository
from app.database.legacy_backfill import run_legacy_backfill
from app.database.legacy_backfill import (
    LegacySnapshot,
    _backfill_catalog_identifiers,
    _snapshot_catalog_identifier_claims,
    _validate_normalized_snapshot,
    _verify_normalized_snapshot,
    _verify_snapshot_catalog_identifiers,
    read_legacy_snapshot,
)
from app.database.migrations import backfill_legacy_library
from app.database.models import (
    ArchiveAsset,
    CatalogTrack,
    CatalogTrackIdentifier,
    DownloadJob,
    LegacyImportMap,
    LegacyImportSource,
    LibraryEntry,
    PlaylistItem,
    TelegramSourceReference,
    TrackSource,
    UserPreference,
    UserTag,
    UserTrackNote,
    UserTrackRating,
    UserTrackTag,
)
from app.database.migrations import RUNTIME_BACKFILL_SOURCE_KEY, backfill_legacy_library
from database import Database


ROOT = Path(__file__).resolve().parents[1]


class LegacyBackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.source_path = Path(self.directory.name) / "legacy.sqlite3"
        self.target_path = Path(self.directory.name) / "target.sqlite3"
        self.source_url = f"sqlite:///{self.source_path.as_posix()}"
        self.target_url = f"sqlite:///{self.target_path.as_posix()}"
        self.legacy = Database(self.source_path)
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(os.environ, {"DATABASE_URL": self.target_url}):
            command.upgrade(config, "head")

    def tearDown(self) -> None:
        self.directory.cleanup()

    def _seed(self) -> tuple[int, int, int]:
        self.legacy.create_playlist(42, "Favorites")
        self.legacy.create_playlist(42, "Road trip")
        track_id = self.legacy.add_track(
            42,
            "Favorites",
            100,
            200,
            "First track",
            "Artist",
            "audio",
            "unique-file",
            "Album",
            "00000000-0000-0000-0000-000000000001",
            "telegram-file",
            210,
            "audio/mpeg",
            "track.mp3",
            2024,
        )
        second_track_id = self.legacy.add_track(
            42,
            "Road trip",
            100,
            200,
            "Second library entry",
            "Artist",
            "audio",
            "unique-file",
        )
        self.legacy.set_track_rating(42, track_id, 5)
        self.legacy.set_track_note(42, track_id, "Keep this note")
        self.legacy.add_track_tag(42, track_id, "favorites")
        self.legacy.add_track_tag(42, track_id, "unused")
        self.legacy.remove_track_tag(42, track_id, "unused")
        self.legacy.set_delivery_mode(42, "forward")
        metadata_track_id = self.legacy.create_metadata_only_track(
            42,
            "Provider-only result",
            "Other artist",
            "Provider album",
            "00000000-0000-0000-0000-000000000002",
            "https://music.example/track/1",
            2023,
        )
        return track_id, second_track_id, metadata_track_id

    def _target_engine(self):
        return create_database_engine(self.target_url)

    def _identity_snapshot(self) -> tuple[LegacySnapshot, int]:
        track_id = self.legacy.library_repository.resolve_download_track(
            "https://music.youtube.com/watch?v=abc123DEF_-",
            title="Recording identity fixture",
            isrc="USAAA2300001",
            musicbrainz_recording_id="11111111-1111-4111-8111-111111111111",
        )
        return read_legacy_snapshot(self.source_url), track_id

    def _snapshot_with_catalog_track_fk(
        self,
        snapshot: LegacySnapshot,
        table_name: str,
        track_id: Any,
        mapping_status: str | None = None,
    ) -> LegacySnapshot:
        tables = {
            name: [dict(row) for row in rows]
            for name, rows in snapshot.tables.items()
        }
        if table_name == "download_jobs":
            users = tables.setdefault("users", [])
            user_id = next(
                (row["telegram_user_id"] for row in users),
                42,
            )
            if not any(row["telegram_user_id"] == user_id for row in users):
                users.append({"telegram_user_id": user_id})
            job_id = max(
                (row["id"] for row in tables.get("download_jobs", [])),
                default=0,
            ) + 1
            tables.setdefault("download_jobs", []).append(
                {
                    "id": job_id,
                    "user_id": user_id,
                    "track_id": track_id,
                    "source_url": "https://music.youtube.com/watch?v=abc123DEF_-",
                    "status": "failed",
                    "progress": 0,
                    "attempt_count": 0,
                }
            )
        elif table_name == "track_sources":
            source_id = max(
                (row["id"] for row in tables.get("track_sources", [])),
                default=0,
            ) + 1
            tables.setdefault("track_sources", []).append(
                {
                    "id": source_id,
                    "provider": "youtube",
                    "resource_type": "video",
                    "canonical_identifier": "fk-validation-probe",
                    "track_id": track_id,
                    "mapping_status": mapping_status
                    if mapping_status is not None
                    else ("unmapped" if track_id is None else "confirmed"),
                }
            )
        else:
            raise AssertionError(f"Unsupported catalog FK table: {table_name}")
        return LegacySnapshot(
            snapshot.dialect,
            snapshot.sqlite_schema_version,
            dict(snapshot.columns),
            tables,
        )

    def _new_migrated_target(self, name: str) -> str:
        target_path = Path(self.directory.name) / f"{name}.sqlite3"
        target_url = f"sqlite:///{target_path.as_posix()}"
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("sqlalchemy.url", target_url)
        with patch.dict(os.environ, {"DATABASE_URL": target_url}):
            command.upgrade(config, "head")
        return target_url

    def _import_snapshot(
        self,
        snapshot: LegacySnapshot,
        target_url: str,
        source_key: str,
        *,
        merge_existing: bool = False,
    ) -> dict[str, Any]:
        with patch(
            "app.database.legacy_backfill.read_legacy_snapshot",
            return_value=snapshot,
        ):
            return run_legacy_backfill(
                self.source_url,
                target_url,
                source_key,
                apply=True,
                merge_existing=merge_existing,
            )

    def test_dry_run_does_not_change_target(self) -> None:
        self._seed()
        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                before = connection.execute(
                    text("SELECT COUNT(*) FROM catalog_tracks")
                ).scalar_one()
            report = run_legacy_backfill(
                self.source_url,
                self.target_url,
                "local-library",
            )
            with engine.connect() as connection:
                after = connection.execute(
                    text("SELECT COUNT(*) FROM catalog_tracks")
                ).scalar_one()
                imports = connection.execute(
                    select(LegacyImportSource.source_key)
                ).all()
            self.assertEqual(report["status"], "dry_run")
            self.assertEqual(report["counts"]["tracks"], 2)
            self.assertEqual(report["counts"]["metadata_tracks"], 1)
            self.assertEqual(before, after)
            self.assertEqual(imports, [])
        finally:
            engine.dispose()

    def test_runtime_backfill_merges_existing_normalized_library_data(self) -> None:
        self._seed()
        repository = self.legacy.library_repository
        self.assertTrue(repository.create_playlist(42, "Favorites"))
        favorites_id = repository.list_playlists(42)[0]["id"]
        existing_track_id, _, _ = repository.add_audio_to_library(
            42,
            100,
            200,
            "First track",
            "Artist",
            "audio",
            "unique-file",
            release_title="Album",
            musicbrainz_recording_id="00000000-0000-0000-0000-000000000001",
            telegram_file_id="telegram-file",
            duration_seconds=210,
            mime_type="audio/mpeg",
            original_filename="track.mp3",
            release_year=2024,
        )
        self.assertTrue(
            repository.add_track_to_collection(42, existing_track_id, favorites_id)
        )
        self.assertTrue(repository.set_track_rating(42, existing_track_id, 4))
        self.assertTrue(repository.set_delivery_mode(42, "copy"))
        self.assertTrue(repository.set_shared_archive_consent(42, True))

        backfill_legacy_library(self.source_url)
        backfill_legacy_library(self.source_url)

        self.assertEqual(len(repository.list_library(42)), 2)
        self.assertEqual(len(repository.list_playlists(42)), 2)
        self.assertEqual(len(repository.list_tracks_by_id(42, favorites_id)), 1)
        self.assertEqual(
            repository.get_track(42, existing_track_id)["rating"],
            4,
        )
        self.assertEqual(
            repository.get_track(42, existing_track_id)["note"],
            "Keep this note",
        )
        self.assertEqual(
            repository.list_track_tags(42, existing_track_id),
            ["favorites"],
        )
        self.assertEqual(repository.get_delivery_mode(42), "copy")
        self.assertTrue(repository.has_shared_archive_consent(42))
        engine = create_database_engine(self.source_url)
        try:
            with engine.connect() as connection:
                marker = connection.execute(
                    select(LegacyImportSource.source_key).where(
                        LegacyImportSource.source_key
                        == RUNTIME_BACKFILL_SOURCE_KEY
                    )
                ).scalar_one()
                catalog_track_count = connection.execute(
                    text("SELECT COUNT(*) FROM catalog_tracks")
                ).scalar_one()
        finally:
            engine.dispose()
        self.assertEqual(marker, RUNTIME_BACKFILL_SOURCE_KEY)
        self.assertEqual(catalog_track_count, 2)

    def test_imports_early_sqlite_schema_without_optional_tables(self) -> None:
        old_source_path = Path(self.directory.name) / "version1.sqlite3"
        with sqlite3.connect(old_source_path) as connection:
            connection.executescript(
                """
                CREATE TABLE playlists (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE tracks (
                    id INTEGER PRIMARY KEY,
                    playlist_id INTEGER NOT NULL,
                    source_chat_id INTEGER NOT NULL,
                    source_message_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    performer TEXT,
                    media_type TEXT NOT NULL,
                    file_unique_id TEXT,
                    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO playlists (id, user_id, name) VALUES (9, 77, 'Old');
                INSERT INTO tracks (
                    id, playlist_id, source_chat_id, source_message_id,
                    title, performer, media_type, file_unique_id
                ) VALUES (12, 9, 101, 202, 'Version one track',
                          'Version one artist', 'audio', 'old-file');
                PRAGMA user_version = 1;
                """
            )

        report = run_legacy_backfill(
            f"sqlite:///{old_source_path.as_posix()}",
            self.target_url,
            "version-one",
            apply=True,
        )
        self.assertEqual(report["status"], "applied")
        self.assertEqual(report["sqlite_schema_version"], 1)
        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(
                        select(CatalogTrack.title)
                    ).scalar_one(),
                    "Version one track",
                )
                self.assertEqual(
                    connection.execute(
                        select(TelegramSourceReference.telegram_file_unique_id)
                    ).scalar_one(),
                    "old-file",
                )
        finally:
            engine.dispose()

    def test_apply_preserves_data_allows_reused_message_and_is_idempotent(self) -> None:
        legacy_track_id, second_track_id, metadata_track_id = self._seed()
        report = run_legacy_backfill(
            self.source_url,
            self.target_url,
            "local-library",
            apply=True,
        )
        self.assertEqual(report["status"], "applied")
        self.assertEqual(report["counts"]["tracks_imported"], 2)
        self.assertEqual(report["counts"]["metadata_tracks_imported"], 1)

        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                source_track = connection.execute(
                    select(LegacyImportMap.target_id).where(
                        LegacyImportMap.source_key == "local-library",
                        LegacyImportMap.entity_type == "track",
                        LegacyImportMap.legacy_id == legacy_track_id,
                    )
                ).scalar_one()
                second_target_track = connection.execute(
                    select(LegacyImportMap.target_id).where(
                        LegacyImportMap.source_key == "local-library",
                        LegacyImportMap.entity_type == "track",
                        LegacyImportMap.legacy_id == second_track_id,
                    )
                ).scalar_one()
                metadata_target_track = connection.execute(
                    select(LegacyImportMap.target_id).where(
                        LegacyImportMap.source_key == "local-library",
                        LegacyImportMap.entity_type == "metadata_track",
                        LegacyImportMap.legacy_id == metadata_track_id,
                    )
                ).scalar_one()
                self.assertNotEqual(source_track, second_target_track)
                self.assertEqual(
                    connection.execute(
                        select(CatalogTrack.title).where(
                            CatalogTrack.id == source_track
                        )
                    ).scalar_one(),
                    "First track",
                )
                self.assertEqual(
                    connection.execute(
                        select(UserTrackRating.rating).where(
                            UserTrackRating.user_id == 42,
                            UserTrackRating.track_id == source_track,
                        )
                    ).scalar_one(),
                    5,
                )
                self.assertEqual(
                    connection.execute(
                        select(UserTrackNote.note).where(
                            UserTrackNote.user_id == 42,
                            UserTrackNote.track_id == source_track,
                        )
                    ).scalar_one(),
                    "Keep this note",
                )
                self.assertEqual(
                    connection.execute(
                        select(UserTrackTag.track_id).where(
                            UserTrackTag.user_id == 42,
                            UserTrackTag.track_id == source_track,
                        )
                    ).scalar_one(),
                    source_track,
                )
                self.assertEqual(
                    set(
                        connection.execute(
                            select(UserTag.name).where(UserTag.user_id == 42)
                        ).scalars()
                    ),
                    {"favorites", "unused"},
                )
                refs = connection.execute(
                    select(TelegramSourceReference.track_id).where(
                        TelegramSourceReference.user_id == 42,
                        TelegramSourceReference.source_chat_id == 100,
                        TelegramSourceReference.source_message_id == 200,
                    )
                ).scalars().all()
                self.assertEqual(set(refs), {source_track, second_target_track})
                self.assertEqual(
                    connection.execute(
                        select(UserPreference.delivery_mode).where(
                            UserPreference.user_id == 42
                        )
                    ).scalar_one(),
                    "forward",
                )
                self.assertEqual(
                    connection.execute(
                        select(LibraryEntry.track_id).where(
                            LibraryEntry.track_id == metadata_target_track
                        )
                    ).scalar_one(),
                    metadata_target_track,
                )
                self.assertEqual(
                    connection.execute(
                        select(PlaylistItem.track_id).where(
                            PlaylistItem.track_id == source_track
                        )
                    ).scalar_one(),
                    source_track,
                )
                self.assertEqual(
                    connection.execute(
                        select(TelegramSourceReference.mime_type).where(
                            TelegramSourceReference.track_id == source_track
                        )
                    ).scalar_one(),
                    "audio/mpeg",
                )
        finally:
            engine.dispose()

        repeated = run_legacy_backfill(
            self.source_url,
            self.target_url,
            "local-library",
            apply=True,
        )
        self.assertEqual(repeated["status"], "already_imported")

        self.legacy.create_playlist(42, "Changed after import")
        with self.assertRaisesRegex(ValueError, "source changed"):
            run_legacy_backfill(
                self.source_url,
                self.target_url,
                "local-library",
                apply=True,
            )

    def test_apply_links_only_unambiguous_archive_assets(self) -> None:
        self.legacy.create_playlist(42, "Archive")
        self.legacy.add_track(
            42,
            "Archive",
            100,
            201,
            "Known track",
            "Artist",
            "audio",
            "single-file",
            musicbrainz_recording_id="single-recording",
        )
        for message_id in (202, 203):
            self.legacy.add_track(
                42,
                "Archive",
                100,
                message_id,
                f"Ambiguous track {message_id}",
                "Artist",
                "audio",
                "ambiguous-file",
            )

        engine = self._target_engine()
        try:
            with engine.begin() as connection:
                connection.execute(
                    ArchiveAsset.__table__.insert(),
                    [
                        {
                            "archive_chat_id": -10012345,
                            "archive_message_id": 901,
                            "telegram_file_unique_id": "single-file",
                            "media_type": "audio",
                        },
                        {
                            "archive_chat_id": -10012345,
                            "archive_message_id": 902,
                            "telegram_file_unique_id": "ambiguous-file",
                            "media_type": "audio",
                        },
                    ],
                )
        finally:
            engine.dispose()

        run_legacy_backfill(
            self.source_url,
            self.target_url,
            "archive-linking",
            apply=True,
            merge_existing=True,
        )

        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                linked = dict(
                    connection.execute(
                        select(
                            ArchiveAsset.telegram_file_unique_id,
                            ArchiveAsset.track_id,
                        )
                    ).all()
                )
                linked_mbid = connection.execute(
                    select(CatalogTrack.musicbrainz_recording_id).where(
                        CatalogTrack.id == linked["single-file"]
                    )
                ).scalar_one()
        finally:
            engine.dispose()

        self.assertEqual(linked_mbid, "single-recording")
        self.assertIsNone(linked["ambiguous-file"])

    def test_import_upgrades_older_download_rows_conservatively(self) -> None:
        track_id = self.legacy.library_repository.create_metadata_only_track(
            42,
            "YouTube source",
            musicbrainz_recording_id="11111111-1111-4111-8111-111111111111",
            provider_url="https://music.youtube.com/watch?v=abc123DEF_-",
            source_provider="youtube_music",
        )
        download_repository = DownloadRepository(self.source_url)
        self.addCleanup(download_repository.close)
        job_id = download_repository.enqueue(
            42, "https://music.youtube.com/watch?v=abc123DEF_-", track_id=track_id
        )
        self.assertIsNotNone(job_id)

        original = read_legacy_snapshot(self.source_url)
        tables = {
            table_name: [dict(row) for row in rows]
            for table_name, rows in original.tables.items()
        }
        columns = dict(original.columns)
        tables.pop("track_sources", None)
        columns.pop("track_sources", None)
        tables.pop("catalog_track_identifiers", None)
        columns.pop("catalog_track_identifiers", None)
        tables.pop("download_delivery_attempts", None)
        columns.pop("download_delivery_attempts", None)
        for row in tables["download_jobs"]:
            row.pop("source_hash", None)
            row["status"] = "uploading"
        columns["download_jobs"] = tuple(
            column for column in columns["download_jobs"] if column != "source_hash"
        )
        older_snapshot = LegacySnapshot(
            original.dialect,
            original.sqlite_schema_version,
            columns,
            tables,
        )

        with patch(
            "app.database.legacy_backfill.read_legacy_snapshot",
            return_value=older_snapshot,
        ):
            run_legacy_backfill(
                self.source_url,
                self.target_url,
                "older-download-schema",
                apply=True,
            )

        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                imported_job = connection.execute(
                    select(DownloadJob).where(DownloadJob.id == job_id)
                ).mappings().one()
                source = connection.execute(
                    select(TrackSource).where(
                        TrackSource.provider == "youtube",
                        TrackSource.canonical_identifier == "abc123DEF_-",
                    )
                ).mappings().one()
                identifier = connection.execute(
                    select(CatalogTrackIdentifier).where(
                        CatalogTrackIdentifier.namespace == "musicbrainz_recording",
                        CatalogTrackIdentifier.normalized_value
                        == "11111111-1111-4111-8111-111111111111",
                    )
                ).mappings().one()
        finally:
            engine.dispose()
        self.assertEqual(imported_job["status"], "delivery_unknown")
        self.assertEqual(
            imported_job["source_hash"],
            download_repository.get(42, job_id)["source_hash"],
        )
        self.assertEqual(source["mapping_status"], "confirmed")
        self.assertEqual(source["track_id"], track_id)
        self.assertEqual(identifier["status"], "confirmed")
        self.assertEqual(identifier["track_id"], track_id)

    def test_snapshot_import_reconciles_absent_empty_and_partial_identifier_tables(
        self,
    ) -> None:
        original, track_id = self._identity_snapshot()
        variants = {
            "absent": None,
            "empty": set(),
            "only_isrc": {"isrc"},
            "only_mbid": {"musicbrainz_recording"},
        }

        for variant, namespaces in variants.items():
            with self.subTest(variant=variant):
                tables = {
                    name: [dict(row) for row in rows]
                    for name, rows in original.tables.items()
                }
                columns = dict(original.columns)
                if namespaces is None:
                    tables.pop("catalog_track_identifiers")
                    columns.pop("catalog_track_identifiers")
                elif not namespaces:
                    tables["catalog_track_identifiers"] = []
                else:
                    tables["catalog_track_identifiers"] = [
                        row
                        for row in tables["catalog_track_identifiers"]
                        if row["namespace"] in namespaces
                    ]
                snapshot = LegacySnapshot(
                    original.dialect,
                    original.sqlite_schema_version,
                    columns,
                    tables,
                )
                target_url = self._new_migrated_target(f"identity-{variant}")
                self._import_snapshot(
                    snapshot,
                    target_url,
                    f"identity-{variant}",
                )

                engine = create_database_engine(target_url)
                try:
                    with engine.connect() as connection:
                        identifiers = connection.execute(
                            select(CatalogTrackIdentifier)
                            .order_by(CatalogTrackIdentifier.namespace)
                        ).mappings().all()
                finally:
                    engine.dispose()

                self.assertEqual(
                    {
                        (
                            row["namespace"],
                            row["normalized_value"],
                            row["track_id"],
                            row["status"],
                        )
                        for row in identifiers
                    },
                    {
                        ("isrc", "USAAA2300001", track_id, "confirmed"),
                        (
                            "musicbrainz_recording",
                            "11111111-1111-4111-8111-111111111111",
                            track_id,
                            "confirmed",
                        ),
                    },
                )

    def test_snapshot_import_preserves_conflicting_identifier_as_conflict(self) -> None:
        original, _ = self._identity_snapshot()
        tables = {
            name: [dict(row) for row in rows]
            for name, rows in original.tables.items()
        }
        source_track = tables["catalog_tracks"][0]
        conflicting_track = dict(source_track)
        conflicting_track["id"] = max(
            int(row["id"]) for row in tables["catalog_tracks"]
        ) + 1
        conflicting_track["title"] = "Second track with conflicting source identity"
        conflicting_track["isrc"] = None
        conflicting_track["musicbrainz_recording_id"] = None
        tables["catalog_tracks"].append(conflicting_track)
        isrc = next(
            row
            for row in tables["catalog_track_identifiers"]
            if row["namespace"] == "isrc"
        )
        isrc["track_id"] = conflicting_track["id"]
        snapshot = LegacySnapshot(
            original.dialect,
            original.sqlite_schema_version,
            dict(original.columns),
            tables,
        )
        target_url = self._new_migrated_target("identity-conflict")

        with self.assertWarnsRegex(RuntimeWarning, "preserved 1 conflicting"):
            self._import_snapshot(
                snapshot,
                target_url,
                "identity-conflict",
            )

        engine = create_database_engine(target_url)
        try:
            with engine.connect() as connection:
                identifier = connection.execute(
                    select(CatalogTrackIdentifier).where(
                        CatalogTrackIdentifier.namespace == "isrc"
                    )
                ).mappings().one()
                track_count = connection.execute(
                    select(CatalogTrack.id)
                ).all()
        finally:
            engine.dispose()
        self.assertEqual(identifier["status"], "conflict")
        self.assertIsNone(identifier["track_id"])
        self.assertEqual(len(track_count), 2)

    def test_reimporting_snapshot_keeps_identifier_backfill_idempotent(self) -> None:
        snapshot, _ = self._identity_snapshot()
        target_url = self._new_migrated_target("identity-reimport")
        first = self._import_snapshot(snapshot, target_url, "identity-reimport")
        second = self._import_snapshot(snapshot, target_url, "identity-reimport")
        self.assertEqual(first["status"], "applied")
        self.assertEqual(second["status"], "already_imported")

        engine = create_database_engine(target_url)
        try:
            with engine.begin() as connection:
                tracks = [
                    dict(row)
                    for row in connection.execute(
                        select(CatalogTrack)
                    ).mappings()
                ]
                _backfill_catalog_identifiers(connection, tracks)
                _backfill_catalog_identifiers(connection, tracks)
                identifiers = connection.execute(
                    select(CatalogTrackIdentifier).order_by(
                        CatalogTrackIdentifier.namespace
                    )
                ).mappings().all()
        finally:
            engine.dispose()
        self.assertEqual(len(identifiers), 2)
        self.assertTrue(all(row["status"] == "confirmed" for row in identifiers))

    def test_snapshot_verification_detects_missing_expected_identifier(self) -> None:
        snapshot, _ = self._identity_snapshot()
        target_url = self._new_migrated_target("identity-verification")
        self._import_snapshot(snapshot, target_url, "identity-verification")

        engine = create_database_engine(target_url)
        try:
            with engine.begin() as connection:
                connection.execute(
                    CatalogTrackIdentifier.__table__.delete().where(
                        CatalogTrackIdentifier.namespace == "isrc"
                    )
                )
            with engine.connect() as connection:
                with self.assertRaisesRegex(
                    RuntimeError,
                    "missing catalog recording identifier",
                ):
                    _verify_normalized_snapshot(connection, snapshot)
        finally:
            engine.dispose()

    def test_catalog_track_ids_must_be_positive_integers(self) -> None:
        missing_id = object()
        invalid_id_cases = (
            ("fractional_pair", (1.1, 2.1)),
            ("boolean_ids", (True, False)),
            ("integral_float", (1.0,)),
            ("nan", (float("nan"),)),
            ("positive_infinity", (float("inf"),)),
            ("negative_infinity", (float("-inf"),)),
            ("numeric_string", ("1",)),
            ("decimal_string", ("1.0",)),
            ("null", (None,)),
            ("missing", (missing_id,)),
            ("zero", (0,)),
            ("negative", (-1,)),
        )
        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                for case, values in invalid_id_cases:
                    with self.subTest(case=case):
                        tracks = []
                        for index, value in enumerate(values):
                            row = {
                                "title": f"Malformed ID track {index}",
                                "isrc": "USAAA2300001",
                                "musicbrainz_recording_id": None,
                                "album_id": None,
                                "duration_seconds": None,
                                "release_year": None,
                            }
                            if value is not missing_id:
                                row["id"] = value
                            tracks.append(row)
                        snapshot = LegacySnapshot(
                            "sqlite",
                            None,
                            {},
                            {
                                "catalog_tracks": tracks,
                                "catalog_track_identifiers": [
                                    {
                                        "namespace": "isrc",
                                        "normalized_value": "USAAA2300001",
                                        "track_id": None,
                                        "status": "conflict",
                                    }
                                ],
                            },
                        )
                        with self.assertRaisesRegex(
                            ValueError,
                            "Catalog track IDs must be positive integers",
                        ):
                            _validate_normalized_snapshot(snapshot)
                        with self.assertRaisesRegex(
                            ValueError,
                            "Catalog track IDs must be positive integers",
                        ):
                            _verify_snapshot_catalog_identifiers(
                                connection,
                                snapshot,
                            )

                malformed_registry_ids = (
                    1.1,
                    True,
                    float("nan"),
                    float("inf"),
                    "1",
                    None,
                    0,
                    -1,
                )
                for value in malformed_registry_ids:
                    with self.subTest(registry_track_id=value):
                        snapshot = LegacySnapshot(
                            "sqlite",
                            None,
                            {},
                            {
                                "catalog_tracks": [
                                    {
                                        "id": 1,
                                        "title": "Valid track",
                                        "isrc": "USAAA2300001",
                                    }
                                ],
                                "catalog_track_identifiers": [
                                    {
                                        "namespace": "isrc",
                                        "normalized_value": "USAAA2300001",
                                        "track_id": value,
                                        "status": "confirmed",
                                    }
                                ],
                            },
                        )
                        with self.assertRaises(ValueError):
                            _validate_normalized_snapshot(snapshot)
                        with self.assertRaises(ValueError):
                            _verify_snapshot_catalog_identifiers(
                                connection,
                                snapshot,
                            )
        finally:
            engine.dispose()

    def test_catalog_track_foreign_keys_are_strictly_validated(self) -> None:
        snapshot, catalog_track_id = self._identity_snapshot()
        invalid_values = (
            True,
            False,
            1.0,
            1.1,
            "1",
            "invalid",
            0,
            -1,
        )
        foreign_key_tables = (
            (
                "download_jobs",
                DownloadJob,
                "A download job refers to a missing catalog track.",
            ),
            (
                "track_sources",
                TrackSource,
                "A track source refers to a missing catalog track.",
            ),
        )

        for table_name, model, missing_track_message in foreign_key_tables:
            with self.subTest(table=table_name):
                self.assertTrue(model.__table__.c.track_id.nullable)
                for value in invalid_values:
                    with self.subTest(value=value):
                        invalid_snapshot = self._snapshot_with_catalog_track_fk(
                            snapshot,
                            table_name,
                            value,
                        )
                        with self.assertRaisesRegex(
                            ValueError,
                            "Catalog track IDs must be positive integers",
                        ):
                            _validate_normalized_snapshot(invalid_snapshot)

                null_snapshot = self._snapshot_with_catalog_track_fk(
                    snapshot,
                    table_name,
                    None,
                )
                _validate_normalized_snapshot(null_snapshot)

                valid_snapshot = self._snapshot_with_catalog_track_fk(
                    snapshot,
                    table_name,
                    catalog_track_id,
                )
                _validate_normalized_snapshot(valid_snapshot)

                missing_snapshot = self._snapshot_with_catalog_track_fk(
                    snapshot,
                    table_name,
                    catalog_track_id + 1,
                )
                with self.assertRaisesRegex(
                    ValueError,
                    missing_track_message,
                ):
                    _validate_normalized_snapshot(missing_snapshot)

    def test_track_source_mapping_status_matches_track_id(self) -> None:
        snapshot, catalog_track_id = self._identity_snapshot()
        valid_cases = (
            ("confirmed with Track", catalog_track_id, "confirmed"),
            ("unmapped without Track", None, "unmapped"),
            ("conflict without Track", None, "conflict"),
        )
        for label, track_id, status in valid_cases:
            with self.subTest(case=label):
                valid_snapshot = self._snapshot_with_catalog_track_fk(
                    snapshot,
                    "track_sources",
                    track_id,
                    status,
                )
                _validate_normalized_snapshot(valid_snapshot)

        invalid_cases = (
            (
                "confirmed without Track",
                None,
                "confirmed",
                "A confirmed track source has no catalog track",
            ),
            (
                "unmapped with Track",
                catalog_track_id,
                "unmapped",
                "An unmapped or conflicting track source has a catalog track",
            ),
            (
                "conflict with Track",
                catalog_track_id,
                "conflict",
                "An unmapped or conflicting track source has a catalog track",
            ),
            (
                "unknown status",
                None,
                "unknown",
                "A track source has an unsupported mapping status",
            ),
            (
                "missing catalog Track",
                catalog_track_id + 1,
                "confirmed",
                "A track source refers to a missing catalog track",
            ),
        )
        for label, track_id, status, message in invalid_cases:
            with self.subTest(case=label):
                invalid_snapshot = self._snapshot_with_catalog_track_fk(
                    snapshot,
                    "track_sources",
                    track_id,
                    status,
                )
                with self.assertRaisesRegex(ValueError, message):
                    _validate_normalized_snapshot(invalid_snapshot)

        missing_track_id_snapshot = self._snapshot_with_catalog_track_fk(
            snapshot,
            "track_sources",
            None,
            "confirmed",
        )
        missing_track_id_snapshot.tables["track_sources"][-1].pop("track_id")
        with self.assertRaisesRegex(
            ValueError,
            "A confirmed track source has no catalog track",
        ):
            _validate_normalized_snapshot(missing_track_id_snapshot)

    def test_invalid_track_source_mapping_stops_before_persistence(self) -> None:
        snapshot, catalog_track_id = self._identity_snapshot()
        invalid_snapshot = self._snapshot_with_catalog_track_fk(
            snapshot,
            "track_sources",
            catalog_track_id,
            "conflict",
        )
        target_url = self._new_migrated_target("invalid-track-source-mapping")

        with self.assertRaisesRegex(
            ValueError,
            "An unmapped or conflicting track source has a catalog track",
        ):
            self._import_snapshot(
                invalid_snapshot,
                target_url,
                "invalid-track-source-mapping",
            )

        engine = create_database_engine(target_url)
        try:
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(
                        text("SELECT COUNT(*) FROM catalog_tracks")
                    ).scalar_one(),
                    0,
                )
                self.assertEqual(
                    connection.execute(
                        text("SELECT COUNT(*) FROM track_sources")
                    ).scalar_one(),
                    0,
                )
        finally:
            engine.dispose()

    def test_normalized_verification_rejects_changed_track_source_mapping(self) -> None:
        snapshot, catalog_track_id = self._identity_snapshot()
        source_row = next(
            row
            for row in snapshot.tables["track_sources"]
            if row["track_id"] == catalog_track_id
            and row["mapping_status"] == "confirmed"
        )
        target_url = self._new_migrated_target("track-source-verify")
        self._import_snapshot(
            snapshot,
            target_url,
            "track-source-verify",
        )

        engine = create_database_engine(target_url)
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE track_sources SET mapping_status = 'conflict' "
                        "WHERE canonical_identifier = :canonical_identifier"
                    ),
                    {"canonical_identifier": source_row["canonical_identifier"]},
                )
        finally:
            engine.dispose()

        with patch(
            "app.database.legacy_backfill.read_legacy_snapshot",
            return_value=snapshot,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Migration verification found changed track_sources data",
            ):
                run_legacy_backfill(
                    self.source_url,
                    target_url,
                    "track-source-verify",
                    verify_only=True,
                )

    def test_catalog_track_claims_count_distinct_valid_track_ids(self) -> None:
        repeated_track = {
            "id": 7,
            "title": "Repeated source row",
            "isrc": "USAAA2300001",
            "musicbrainz_recording_id": None,
        }
        repeated_snapshot = LegacySnapshot(
            "sqlite",
            None,
            {},
            {
                "catalog_tracks": [
                    dict(repeated_track),
                    dict(repeated_track),
                ],
            },
        )
        self.assertEqual(
            _snapshot_catalog_identifier_claims(repeated_snapshot)[
                ("isrc", "USAAA2300001")
            ],
            {7},
        )
        with self.assertRaisesRegex(ValueError, "duplicate IDs"):
            _validate_normalized_snapshot(repeated_snapshot)

        valid_mapping_snapshot = LegacySnapshot(
            "sqlite",
            None,
            {},
            {
                "catalog_tracks": [dict(repeated_track, id=7)],
                "catalog_track_identifiers": [
                    {
                        "namespace": "isrc",
                        "normalized_value": "USAAA2300001",
                        "track_id": 7,
                        "status": "confirmed",
                    }
                ],
            },
        )
        _validate_normalized_snapshot(valid_mapping_snapshot)

        duplicate_claim_snapshot = LegacySnapshot(
            "sqlite",
            None,
            {},
            {
                "catalog_tracks": [
                    dict(repeated_track, id=7),
                    dict(repeated_track, id=8, title="Second track"),
                ],
                "catalog_track_identifiers": [
                    {
                        "namespace": "isrc",
                        "normalized_value": "USAAA2300001",
                        "track_id": None,
                        "status": "conflict",
                    }
                ],
            },
        )
        self.assertEqual(
            _snapshot_catalog_identifier_claims(duplicate_claim_snapshot)[
                ("isrc", "USAAA2300001")
            ],
            {7, 8},
        )
        _validate_normalized_snapshot(duplicate_claim_snapshot)

    def test_snapshot_validation_rejects_unsupported_source_conflict(self) -> None:
        original, _ = self._identity_snapshot()
        tables = {
            name: [dict(row) for row in rows]
            for name, rows in original.tables.items()
        }
        isrc = next(
            row
            for row in tables["catalog_track_identifiers"]
            if row["namespace"] == "isrc"
        )
        isrc["status"] = "conflict"
        isrc["track_id"] = None
        snapshot = LegacySnapshot(
            original.dialect,
            original.sqlite_schema_version,
            dict(original.columns),
            tables,
        )
        target_url = self._new_migrated_target("identity-source-conflict")

        with self.assertRaisesRegex(
            ValueError,
            "conflicting recording identifier requires multiple Track claims",
        ):
            self._import_snapshot(
                snapshot,
                target_url,
                "identity-source-conflict",
            )

        engine = create_database_engine(target_url)
        try:
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(select(CatalogTrack.id)).all(),
                    [],
                )
                self.assertEqual(
                    connection.execute(
                        select(CatalogTrackIdentifier.id)
                    ).all(),
                    [],
                )
        finally:
            engine.dispose()

    def test_snapshot_verification_rejects_conflict_for_unique_identifier(self) -> None:
        original, _ = self._identity_snapshot()
        tables = {
            name: [dict(row) for row in rows]
            for name, rows in original.tables.items()
        }
        columns = dict(original.columns)
        tables.pop("catalog_track_identifiers")
        columns.pop("catalog_track_identifiers")
        snapshot = LegacySnapshot(
            original.dialect,
            original.sqlite_schema_version,
            columns,
            tables,
        )
        target_url = self._new_migrated_target("identity-unique-conflict")
        self._import_snapshot(snapshot, target_url, "identity-unique-conflict")

        engine = create_database_engine(target_url)
        try:
            with engine.begin() as connection:
                _verify_normalized_snapshot(connection, snapshot)
                connection.execute(
                    text(
                        "UPDATE catalog_track_identifiers "
                        "SET status = 'conflict', track_id = NULL "
                        "WHERE namespace = 'isrc' "
                        "AND normalized_value = 'USAAA2300001'"
                    )
                )
                with self.assertRaisesRegex(
                    RuntimeError,
                    "incorrect catalog recording identifier mapping",
                ):
                    _verify_normalized_snapshot(connection, snapshot)

                identifier = connection.execute(
                    select(CatalogTrackIdentifier).where(
                        CatalogTrackIdentifier.namespace == "isrc"
                    )
                ).mappings().one()
                track_ids = connection.execute(
                    select(CatalogTrack.id)
                ).scalars().all()
        finally:
            engine.dispose()

        self.assertEqual(identifier["status"], "conflict")
        self.assertIsNone(identifier["track_id"])
        self.assertEqual(len(track_ids), 1)

    def test_snapshot_verification_accepts_only_genuine_duplicate_conflicts(
        self,
    ) -> None:
        original, _ = self._identity_snapshot()
        tables = {
            name: [dict(row) for row in rows]
            for name, rows in original.tables.items()
        }
        duplicate = dict(tables["catalog_tracks"][0])
        duplicate["id"] = max(
            int(row["id"]) for row in tables["catalog_tracks"]
        ) + 1
        duplicate["title"] = "Second track with duplicate ISRC"
        duplicate["musicbrainz_recording_id"] = None
        duplicate["source_provider"] = None
        duplicate["source_identifier"] = None
        tables["catalog_tracks"].append(duplicate)
        isrc = next(
            row
            for row in tables["catalog_track_identifiers"]
            if row["namespace"] == "isrc"
        )
        snapshot = LegacySnapshot(
            original.dialect,
            original.sqlite_schema_version,
            dict(original.columns),
            tables,
        )
        target_url = self._new_migrated_target("identity-duplicate-conflict")

        with self.assertRaisesRegex(
            ValueError,
            "confirmed recording identifier cannot map to multiple Tracks",
        ):
            self._import_snapshot(
                snapshot,
                target_url,
                "identity-duplicate-conflict",
            )

        isrc["status"] = "conflict"
        isrc["track_id"] = None
        snapshot = LegacySnapshot(
            original.dialect,
            original.sqlite_schema_version,
            dict(original.columns),
            tables,
        )
        with self.assertWarnsRegex(RuntimeWarning, "preserved 1 conflicting"):
            self._import_snapshot(
                snapshot,
                target_url,
                "identity-duplicate-conflict",
            )

        engine = create_database_engine(target_url)
        try:
            with engine.begin() as connection:
                _verify_normalized_snapshot(connection, snapshot)
                identifier = connection.execute(
                    select(CatalogTrackIdentifier).where(
                        CatalogTrackIdentifier.namespace == "isrc"
                    )
                ).mappings().one()
                track_ids = connection.execute(
                    select(CatalogTrack.id).order_by(CatalogTrack.id)
                ).scalars().all()
                self.assertEqual(identifier["status"], "conflict")
                self.assertIsNone(identifier["track_id"])
                self.assertEqual(len(track_ids), 2)

                connection.execute(
                    text(
                        "UPDATE catalog_track_identifiers "
                        "SET status = 'confirmed', track_id = :track_id "
                        "WHERE namespace = 'isrc' "
                        "AND normalized_value = 'USAAA2300001'"
                    ),
                    {"track_id": track_ids[0]},
                )
                with self.assertRaisesRegex(
                    RuntimeError,
                    "unresolved catalog identifier conflict",
                ):
                    _verify_normalized_snapshot(connection, snapshot)

                connection.execute(
                    text(
                        "UPDATE catalog_track_identifiers "
                        "SET status = 'conflict', track_id = NULL "
                        "WHERE namespace = 'isrc' "
                        "AND normalized_value = 'USAAA2300001'"
                    )
                )
                _verify_normalized_snapshot(connection, snapshot)
        finally:
            engine.dispose()

    def test_apply_rolls_back_everything_when_target_conflicts(self) -> None:
        self._seed()
        engine = self._target_engine()
        try:
            with engine.begin() as connection:
                connection.execute(
                    text("INSERT INTO users (telegram_user_id) VALUES (42)")
                )
                connection.execute(
                    text(
                        "INSERT INTO user_playlists (user_id, name) "
                        "VALUES (42, 'favorites')"
                    )
                )
        finally:
            engine.dispose()

        with self.assertRaisesRegex(ValueError, "target must be empty"):
            run_legacy_backfill(
                self.source_url,
                self.target_url,
                "local-library",
                apply=True,
            )

        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(
                        text("SELECT COUNT(*) FROM catalog_tracks")
                    ).scalar_one(),
                    0,
                )
                self.assertEqual(
                    connection.execute(
                        select(LegacyImportSource.source_key)
                    ).all(),
                    [],
                )
                self.assertEqual(
                    connection.execute(
                        text("SELECT COUNT(*) FROM user_playlists")
                    ).scalar_one(),
                    1,
                )
        finally:
            engine.dispose()

    def test_downgrade_is_blocked_after_import_data_exists(self) -> None:
        self._seed()
        run_legacy_backfill(
            self.source_url,
            self.target_url,
            "local-library",
            apply=True,
        )
        config = Config(str(ROOT / "alembic.ini"))
        with patch.dict(os.environ, {"DATABASE_URL": self.target_url}):
            with self.assertRaisesRegex(RuntimeError, "intentionally irreversible"):
                command.downgrade(config, "3ac461e85b53")

        engine = self._target_engine()
        try:
            with engine.connect() as connection:
                self.assertEqual(
                    connection.execute(
                        select(LegacyImportSource.source_key)
                    ).scalar_one(),
                    "local-library",
                )
                self.assertEqual(
                    connection.execute(
                        select(LegacyImportMap.source_key)
                    ).first()[0],
                    "local-library",
                )
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
