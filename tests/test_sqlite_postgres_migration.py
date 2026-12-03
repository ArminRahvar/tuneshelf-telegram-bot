import hashlib
import os
import sqlite3
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine.url import make_url

from app.database.engine import create_database_engine
from app.database.download_repository import DownloadRepository
from app.database.healthcheck import check_database
from app.database.legacy_backfill import run_legacy_backfill
from app.database.models import (
    Album,
    ArchiveAsset,
    Artist,
    CatalogTrack,
    CatalogTrackArtist,
    CatalogTrackGenre,
    DownloadJob,
    Genre,
    LegacyImportMap,
    LegacyImportSource,
    LibraryEntry,
    PlaylistItem,
    TelegramSourceReference,
    User,
    UserPlaylist,
    UserPreference,
    UserTag,
    UserTrackMetadata,
    UserTrackNote,
    UserTrackRating,
    UserTrackTag,
)
from app.database.source_identity import source_hash
from app.database.runtime import RuntimeDatabase
import bot
from database import Database
from postgres_database import PostgresDatabase


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_TEST_URL = os.environ.get("MIGRATION_TEST_POSTGRES_URL", "").strip()


class SQLiteToPostgreSQLMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not MIGRATION_TEST_URL:
            raise unittest.SkipTest(
                "Set MIGRATION_TEST_POSTGRES_URL to a disposable PostgreSQL test database."
            )
        parsed_url = make_url(MIGRATION_TEST_URL)
        if (
            parsed_url.get_backend_name() not in {"postgresql", "postgres"}
            or parsed_url.host not in {"localhost", "127.0.0.1"}
            or parsed_url.username != "armin"
            or parsed_url.port not in {None, 5432}
        ):
            raise ValueError(
                "MIGRATION_TEST_POSTGRES_URL must use local PostgreSQL as armin."
            )
        if parsed_url.database != "tuneshelf_migration_test":
            raise ValueError(
                "Migration integration tests require tuneshelf_migration_test."
            )
        cls.database_url = MIGRATION_TEST_URL

    def setUp(self) -> None:
        import psycopg
        from psycopg import sql

        self.schema = f"migration_{uuid.uuid4().hex}"
        with patch.dict(os.environ, {"PGOPTIONS": ""}):
            with psycopg.connect(self.database_url) as connection:
                connection.execute(
                    sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema))
                )

        self.environment = patch.dict(
            os.environ,
            {
                "DATABASE_URL": self.database_url,
                "PGOPTIONS": f"-c search_path={self.schema}",
            },
        )
        self.environment.start()
        config = Config(str(ROOT / "alembic.ini"))
        command.upgrade(config, "head")

        self.directory = tempfile.TemporaryDirectory()
        self.source_path = Path(self.directory.name) / "mixed-source.sqlite3"
        self.source_url = f"sqlite:///{self.source_path.as_posix()}"
        Database(self.source_path)
        self._seed_source()

    def tearDown(self) -> None:
        import psycopg
        from psycopg import sql

        if hasattr(self, "source_engine"):
            self.source_engine.dispose()
        self.directory.cleanup()
        self.environment.stop()
        with psycopg.connect(self.database_url) as connection:
            connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(
                    sql.Identifier(self.schema)
                )
            )

    def _seed_source(self) -> None:
        self.source_engine = create_database_engine(self.source_url)
        created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with self.source_engine.begin() as connection:
            connection.execute(
                User.__table__.insert(),
                [
                    {"telegram_user_id": 11, "created_at": created},
                    {"telegram_user_id": 22, "created_at": created},
                ],
            )
            connection.execute(
                Album.__table__.insert(),
                {"id": 31, "title": "Normalized album", "release_year": 2024},
            )
            connection.execute(
                Artist.__table__.insert(),
                {"id": 41, "name": "Normalized artist"},
            )
            connection.execute(
                Genre.__table__.insert(),
                {"id": 51, "name": "Alternative"},
            )
            connection.execute(
                CatalogTrack.__table__.insert(),
                [
                    {
                        "id": 701,
                        "title": "Mapped normalized track",
                        "album_id": 31,
                        "release_year": 2024,
                    },
                    {
                        "id": 702,
                        "title": "Second user's normalized track",
                        "album_id": 31,
                        "release_year": 2023,
                    },
                    {
                        "id": 703,
                        "title": "Unmapped catalog-only track",
                        "album_id": 31,
                        "release_year": 2022,
                    },
                ],
            )
            connection.execute(
                CatalogTrackArtist.__table__.insert(),
                [
                    {"track_id": track_id, "artist_id": 41, "position": 0}
                    for track_id in (701, 702, 703)
                ],
            )
            connection.execute(
                CatalogTrackGenre.__table__.insert(),
                [
                    {"track_id": 701, "genre_id": 51},
                    {"track_id": 702, "genre_id": 51},
                ],
            )
            connection.execute(
                UserPlaylist.__table__.insert(),
                [
                    {"id": 801, "user_id": 11, "name": "Private one"},
                    {"id": 802, "user_id": 22, "name": "Private two"},
                ],
            )
            connection.execute(
                LibraryEntry.__table__.insert(),
                [
                    {"user_id": 11, "track_id": 701},
                    {"user_id": 22, "track_id": 702},
                ],
            )
            connection.execute(
                PlaylistItem.__table__.insert(),
                [
                    {
                        "playlist_id": 801,
                        "track_id": 701,
                        "user_id": 11,
                        "position": 3,
                    },
                    {
                        "playlist_id": 802,
                        "track_id": 702,
                        "user_id": 22,
                        "position": 0,
                    },
                ],
            )
            connection.execute(
                TelegramSourceReference.__table__.insert(),
                [
                    {
                        "id": 2001,
                        "user_id": 11,
                        "track_id": 701,
                        "source_chat_id": -100,
                        "source_message_id": 500,
                        "telegram_file_unique_id": "normalized-file-701",
                        "media_type": "audio",
                    },
                    {
                        "id": 2002,
                        "user_id": 22,
                        "track_id": 702,
                        "source_chat_id": -200,
                        "source_message_id": 600,
                        "telegram_file_unique_id": "normalized-file-702",
                        "media_type": "audio",
                    },
                ],
            )
            connection.execute(
                UserTrackMetadata.__table__.insert(),
                {
                    "user_id": 11,
                    "track_id": 701,
                    "title": "Owner's title",
                    "performer": "Owner's artist",
                },
            )
            connection.execute(
                UserTrackNote.__table__.insert(),
                [
                    {"user_id": 11, "track_id": 701, "note": "normalized note"},
                    {"user_id": 22, "track_id": 702, "note": "private note"},
                ],
            )
            connection.execute(
                UserTrackRating.__table__.insert(),
                [
                    {"user_id": 11, "track_id": 701, "rating": 4},
                    {"user_id": 22, "track_id": 702, "rating": 5},
                ],
            )
            connection.execute(
                UserTag.__table__.insert(),
                [
                    {"id": 901, "user_id": 11, "name": "normalized tag"},
                    {"id": 902, "user_id": 22, "name": "private tag"},
                ],
            )
            connection.execute(
                UserTrackTag.__table__.insert(),
                [
                    {"user_id": 11, "track_id": 701, "tag_id": 901},
                    {"user_id": 22, "track_id": 702, "tag_id": 902},
                ],
            )
            connection.execute(
                UserPreference.__table__.insert(),
                {
                    "user_id": 11,
                    "delivery_mode": "copy",
                    "shared_archive_consent": True,
                },
            )
            connection.execute(
                ArchiveAsset.__table__.insert(),
                [
                    {
                        "id": 3001,
                        "archive_chat_id": -300,
                        "archive_message_id": 9001,
                        "telegram_file_unique_id": "normalized-archive-unlinked",
                        "media_type": "audio",
                        "track_id": None,
                    },
                    {
                        "id": 3002,
                        "archive_chat_id": -300,
                        "archive_message_id": 9002,
                        "telegram_file_unique_id": "normalized-archive-linked",
                        "media_type": "audio",
                        "track_id": 702,
                    },
                ],
            )
            connection.execute(
                DownloadJob.__table__.insert(),
                [
                    {
                        "id": 4001,
                        "user_id": 11,
                        "track_id": 701,
                        "source_url": "https://example.invalid/failed",
                        "source_hash": source_hash("https://example.invalid/failed"),
                        "status": "failed",
                        "progress": 35,
                        "error": "fixture failure",
                        "attempt_count": 2,
                        "batch_id": None,
                        "created_at": created,
                        "started_at": created,
                        "completed_at": None,
                        "updated_at": created,
                    },
                    {
                        "id": 4002,
                        "user_id": 22,
                        "track_id": 702,
                        "source_url": "https://example.invalid/completed",
                        "source_hash": source_hash("https://example.invalid/completed"),
                        "status": "completed",
                        "progress": 100,
                        "error": None,
                        "attempt_count": 1,
                        "batch_id": None,
                        "created_at": created,
                        "started_at": created,
                        "updated_at": created,
                        "completed_at": created,
                    },
                ],
            )
            connection.execute(
                LegacyImportSource.__table__.insert(),
                {
                    "source_key": "previous-import",
                    "fingerprint": "a" * 64,
                    "source_dialect": "sqlite",
                    "sqlite_schema_version": 8,
                },
            )
            connection.execute(
                LegacyImportMap.__table__.insert(),
                {
                    "source_key": "previous-import",
                    "entity_type": "track",
                    "legacy_id": 1002,
                    "target_id": 701,
                },
            )

            connection.execute(
                text(
                    """
                    INSERT INTO playlists (id, user_id, name, created_at)
                    VALUES
                        (1, 11, 'Legacy one', '2026-01-01 00:00:00'),
                        (2, 22, 'Legacy two', '2026-01-01 00:00:00')
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO tracks (
                        id, playlist_id, source_chat_id, source_message_id,
                        title, performer, media_type, file_unique_id, added_at,
                        release_title, musicbrainz_recording_id, telegram_file_id,
                        duration_seconds, mime_type, original_filename, rating,
                        note, release_year
                    ) VALUES
                        (1001, 1, -11, 8101, 'Legacy-only track', 'Legacy artist',
                         'audio', 'legacy-file-1001', '2026-01-01 00:00:01',
                         'Legacy album', NULL, 'legacy-tg-1001', 180,
                         'audio/mpeg', 'legacy.mp3', 3, 'legacy note', 2021),
                        (1002, 1, -100, 500, 'Old normalized copy', 'Old artist',
                         'audio', 'normalized-file-701', '2026-01-01 00:00:02',
                         NULL, NULL, 'old-tg-701', 200, 'audio/mpeg',
                         'old.mp3', 5, 'older note', 2020),
                        (1003, 2, -22, 8201, 'Second legacy-only track',
                         'Second artist', 'audio', 'legacy-file-1003',
                         '2026-01-01 00:00:03', NULL, NULL, 'legacy-tg-1003',
                         190, 'audio/mpeg', 'second.mp3', NULL, NULL, NULL)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO telegram_message_references (
                        id, track_id, owner_user_id, source_chat_id,
                        source_message_id, telegram_file_id,
                        telegram_file_unique_id, media_type, original_filename,
                        created_at, last_verified_at, is_available
                    ) VALUES
                        (21, 1001, 11, -11, 8102, 'extra-file-1001',
                         'legacy-extra-1001', 'audio', 'extra.mp3',
                         '2026-01-01 00:00:04', NULL, 1),
                        (22, 1002, 11, -100, 500, 'old-tg-701',
                         'normalized-file-701', 'audio', 'old.mp3',
                         '2026-01-01 00:00:05', NULL, 1),
                        (23, 1003, 22, -22, 8201, 'legacy-tg-1003',
                         'legacy-file-1003', 'audio', 'second.mp3',
                         '2026-01-01 00:00:06', NULL, 1)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO tags (id, owner_user_id, name, created_at)
                    VALUES
                        (11, 11, 'legacy tag one', '2026-01-01 00:00:00'),
                        (12, 22, 'legacy tag two', '2026-01-01 00:00:00')
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO track_tags (track_id, tag_id)
                    VALUES (1001, 11), (1003, 12)
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO metadata_only_tracks (
                        id, owner_user_id, title, performer, release_title,
                        musicbrainz_recording_id, provider_url, created_at,
                        release_year
                    ) VALUES (
                        900, 22, 'Metadata result', 'Metadata artist',
                        'Metadata album', '00000000-0000-0000-0000-000000000009',
                        'https://example.invalid/metadata',
                        '2026-01-01 00:00:07', 2025
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO user_settings (user_id, delivery_mode)
                    VALUES (22, 'forward')
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO telegram_archive_assets (
                        id, telegram_file_unique_id, archive_chat_id,
                        archive_message_id, telegram_file_id, media_type,
                        original_filename, is_available, last_verified_at,
                        created_at
                    ) VALUES (
                        501, 'legacy-archive-file', -501, 9501,
                        'legacy-archive-tg', 'audio', 'archive.mp3', 1, NULL,
                        '2026-01-01 00:00:08'
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO pending_tracks (
                        user_id, source_chat_id, source_message_id, title,
                        performer, media_type, file_unique_id, release_title,
                        musicbrainz_recording_id, telegram_file_id,
                        duration_seconds, mime_type, original_filename, release_year
                    ) VALUES (
                        11, -11, 7001, 'Pending submission', 'Pending artist',
                        'audio', 'pending-file', 'Pending album',
                        '00000000-0000-0000-0000-000000000010',
                        'pending-tg-file', 211, 'audio/mpeg', 'pending.mp3', 2022
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO user_states (user_id, action)
                    VALUES (22, 'search_results:[{\"id\":\"fixture-1\"}]')
                    """
                )
            )

    def _target_engine(self):
        return create_database_engine(self.database_url)

    def _migrate(self, *, apply: bool = False, verify_only: bool = False):
        return run_legacy_backfill(
            self.source_url,
            self.database_url,
            "phase2-fixture",
            apply=apply,
            verify_only=verify_only,
        )

    def test_migrates_and_reconciles_mixed_source_repeatably(self) -> None:
        source_hash = hashlib.sha256(self.source_path.read_bytes()).hexdigest()
        dry_run = self._migrate()
        self.assertEqual(dry_run["status"], "dry_run")
        self.assertEqual(dry_run["counts"]["tables"]["catalog_tracks"], 3)
        self.assertEqual(dry_run["counts"]["pending_tracks"], 1)
        self.assertEqual(dry_run["counts"]["user_states"], 1)
        self.assertEqual(dry_run["counts"]["download_jobs"], 2)

        target = self._target_engine()
        try:
            with target.connect() as connection:
                self.assertEqual(
                    connection.execute(select(CatalogTrack.id)).all(),
                    [],
                )
        finally:
            target.dispose()

        applied = self._migrate(apply=True)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["counts"]["verified"]["normalized_rows"] > 0, True)
        self.assertEqual(
            applied["counts"]["verified"]["legacy_entities"][
                "legacy_annotation_conflicts"
            ],
            {"rating": 1, "note": 1},
        )

        target = self._target_engine()
        try:
            with target.connect() as connection:
                self.assertEqual(
                    set(connection.execute(select(CatalogTrack.id)).scalars()),
                    {701, 702, 703, 704, 705, 706},
                )
                self.assertEqual(
                    connection.execute(
                        select(DownloadJob.id, DownloadJob.status).order_by(
                            DownloadJob.id
                        )
                    ).all(),
                    [(4001, "failed"), (4002, "completed")],
                )
                pending = connection.execute(
                    text(
                        """
                        SELECT user_id, source_chat_id, source_message_id, title,
                               performer, media_type, file_unique_id, release_title,
                               musicbrainz_recording_id, telegram_file_id,
                               duration_seconds, mime_type, original_filename,
                               release_year
                        FROM pending_track_submissions
                        """
                    )
                ).one()
                self.assertEqual(
                    tuple(pending),
                    (
                        11,
                        -11,
                        7001,
                        "Pending submission",
                        "Pending artist",
                        "audio",
                        "pending-file",
                        "Pending album",
                        "00000000-0000-0000-0000-000000000010",
                        "pending-tg-file",
                        211,
                        "audio/mpeg",
                        "pending.mp3",
                        2022,
                    ),
                )
                self.assertEqual(
                    connection.execute(
                        text("SELECT user_id, action FROM user_interaction_states")
                    ).one(),
                    (22, 'search_results:[{"id":"fixture-1"}]'),
                )
                self.assertEqual(
                    connection.execute(
                        select(ArchiveAsset.archive_message_id).order_by(
                            ArchiveAsset.archive_message_id
                        )
                    ).scalars().all(),
                    [9001, 9002, 9501],
                )
                self.assertEqual(
                    connection.execute(
                        select(TelegramSourceReference.id).where(
                            TelegramSourceReference.track_id == 701
                        )
                    ).scalars().all(),
                    [2001],
                )
                self.assertEqual(
                    connection.execute(
                        select(UserTrackRating.rating).where(
                            UserTrackRating.user_id == 11,
                            UserTrackRating.track_id == 701,
                        )
                    ).scalar_one(),
                    4,
                )
                self.assertEqual(
                    connection.execute(
                        select(UserTrackNote.note).where(
                            UserTrackNote.user_id == 11,
                            UserTrackNote.track_id == 701,
                        )
                    ).scalar_one(),
                    "normalized note",
                )
                self.assertEqual(
                    connection.execute(
                        select(UserTrackMetadata.title).where(
                            UserTrackMetadata.user_id == 11,
                            UserTrackMetadata.track_id == 701,
                        )
                    ).scalar_one(),
                    "Owner's title",
                )
                self.assertEqual(
                    connection.execute(
                        select(UserPreference.delivery_mode)
                        .where(UserPreference.user_id == 22)
                    ).scalar_one(),
                    "forward",
                )
                self.assertTrue(
                    connection.execute(
                        select(UserPreference.shared_archive_consent).where(
                            UserPreference.user_id == 11
                        )
                    ).scalar_one()
                )
                legacy_track_map = dict(
                    connection.execute(
                        select(
                            LegacyImportMap.legacy_id,
                            LegacyImportMap.target_id,
                        ).where(
                            LegacyImportMap.source_key == "phase2-fixture",
                            LegacyImportMap.entity_type == "track",
                        )
                    ).all()
                )
                self.assertEqual(legacy_track_map[1002], 701)
                self.assertEqual(
                    connection.execute(
                        select(LegacyImportSource.fingerprint).where(
                            LegacyImportSource.source_key == "previous-import"
                        )
                    ).scalar_one(),
                    "a" * 64,
                )
                self.assertEqual(
                    connection.execute(
                        select(LegacyImportMap.target_id).where(
                            LegacyImportMap.source_key == "previous-import",
                            LegacyImportMap.legacy_id == 1002,
                        )
                    ).scalar_one(),
                    701,
                )
                self.assertEqual(
                    connection.execute(
                        select(UserPlaylist.user_id, UserPlaylist.name).order_by(
                            UserPlaylist.user_id, UserPlaylist.name
                        )
                    ).all(),
                    [
                        (11, "Legacy one"),
                        (11, "Private one"),
                        (22, "Legacy two"),
                        (22, "Private two"),
                    ],
                )
                playlist_tracks = connection.execute(
                    select(PlaylistItem.user_id, PlaylistItem.playlist_id,
                           PlaylistItem.track_id, PlaylistItem.position)
                    .order_by(PlaylistItem.playlist_id, PlaylistItem.position)
                ).all()
                self.assertEqual(len(playlist_tracks), 5)
                legacy_playlist_ids = dict(
                    connection.execute(
                        select(
                            LegacyImportMap.legacy_id,
                            LegacyImportMap.target_id,
                        ).where(
                            LegacyImportMap.source_key == "phase2-fixture",
                            LegacyImportMap.entity_type == "playlist",
                        )
                    ).all()
                )
                self.assertEqual(
                    connection.execute(
                        select(PlaylistItem.track_id)
                        .where(
                            PlaylistItem.playlist_id == legacy_playlist_ids[1]
                        )
                        .order_by(PlaylistItem.position)
                    ).scalars().all(),
                    [legacy_track_map[1001], 701],
                )
                self.assertEqual(
                    connection.execute(
                        select(PlaylistItem.position).where(
                            PlaylistItem.playlist_id == 801,
                            PlaylistItem.track_id == 701,
                        )
                    ).scalar_one(),
                    3,
                )
                self.assertEqual(
                    connection.execute(
                        text(
                            "SELECT count(*) FROM library_entries WHERE user_id = 11"
                        )
                    ).scalar_one(),
                    2,
                )
                self.assertEqual(
                    connection.execute(
                        text(
                            "SELECT count(*) FROM library_entries WHERE user_id = 22"
                        )
                    ).scalar_one(),
                    3,
                )
        finally:
            target.dispose()

        verified = self._migrate(verify_only=True)
        self.assertEqual(verified["status"], "verified")
        repeated = self._migrate(apply=True)
        self.assertEqual(repeated["status"], "already_imported")
        self.assertEqual(
            hashlib.sha256(self.source_path.read_bytes()).hexdigest(),
            source_hash,
        )

    def test_ambiguous_source_reference_conflict_is_rejected(self) -> None:
        with self.source_engine.begin() as connection:
            connection.execute(
                LibraryEntry.__table__.insert().values(user_id=11, track_id=703)
            )
            connection.execute(
                TelegramSourceReference.__table__.insert().values(
                    id=2003,
                    user_id=11,
                    track_id=703,
                    source_chat_id=-100,
                    source_message_id=500,
                    telegram_file_unique_id="ambiguous-normalized-file",
                    media_type="audio",
                )
            )

        with self.assertRaisesRegex(ValueError, "multiple normalized tracks"):
            self._migrate()

        target = self._target_engine()
        try:
            with target.connect() as connection:
                self.assertEqual(
                    connection.execute(select(CatalogTrack.id)).all(),
                    [],
                )
        finally:
            target.dispose()

    def test_interrupted_apply_rolls_back_all_target_rows(self) -> None:
        with patch(
            "app.database.legacy_backfill._import_snapshot",
            side_effect=RuntimeError("injected migration interruption"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected migration interruption"):
                self._migrate(apply=True)

        target = self._target_engine()
        try:
            with target.connect() as connection:
                for table in (
                    "users",
                    "catalog_tracks",
                    "library_entries",
                    "pending_track_submissions",
                    "user_interaction_states",
                    "legacy_import_sources",
                    "legacy_import_maps",
                ):
                    self.assertEqual(
                        connection.execute(
                            text(f"SELECT count(*) FROM {table}")
                        ).scalar_one(),
                        0,
                        table,
                    )
        finally:
            target.dispose()
        restarted = self._migrate(apply=True)
        self.assertEqual(restarted["status"], "applied")

    def test_invalid_ownership_and_nonempty_target_are_rejected(self) -> None:
        raw = sqlite3.connect(self.source_path)
        try:
            raw.execute("PRAGMA foreign_keys = OFF")
            raw.execute(
                """
                INSERT INTO playlist_items (
                    playlist_id, track_id, user_id, position, added_at
                ) VALUES (801, 702, 11, 4, '2026-01-03 00:00:00')
                """
            )
            raw.commit()
        finally:
            raw.close()
        with self.assertRaisesRegex(ValueError, "foreign-key violations"):
            self._migrate()

        # A fresh source is required for the second check because the first is invalid.
        self.directory.cleanup()
        self.directory = tempfile.TemporaryDirectory()
        self.source_path = Path(self.directory.name) / "empty-source.sqlite3"
        self.source_url = f"sqlite:///{self.source_path.as_posix()}"
        Database(self.source_path)
        self._seed_source()

        target = self._target_engine()
        try:
            with target.begin() as connection:
                connection.execute(
                    User.__table__.insert().values(telegram_user_id=999)
                )
        finally:
            target.dispose()

        with self.assertRaisesRegex(ValueError, "target must be empty"):
            self._migrate(apply=True)

        target = self._target_engine()
        try:
            with target.connect() as connection:
                self.assertEqual(
                    connection.execute(select(User.telegram_user_id)).scalars().all(),
                    [999],
                )
                self.assertEqual(
                    connection.execute(select(CatalogTrack.id)).all(),
                    [],
                )
        finally:
            target.dispose()

    def test_conflicting_preexisting_target_is_not_overwritten(self) -> None:
        target = self._target_engine()
        try:
            with target.begin() as connection:
                connection.execute(
                    CatalogTrack.__table__.insert().values(
                        id=701,
                        title="Conflicting rehearsal-only row",
                    )
                )
        finally:
            target.dispose()

        with self.assertRaisesRegex(ValueError, "target must be empty"):
            self._migrate(apply=True)

        target = self._target_engine()
        try:
            with target.connect() as connection:
                self.assertEqual(
                    connection.execute(
                        select(CatalogTrack.title).where(CatalogTrack.id == 701)
                    ).scalar_one(),
                    "Conflicting rehearsal-only row",
                )
                self.assertEqual(
                    connection.execute(select(User.telegram_user_id)).all(),
                    [],
                )
        finally:
            target.dispose()

    def test_postgresql_enforces_owner_scoped_foreign_keys(self) -> None:
        target = self._target_engine()
        try:
            with target.begin() as connection:
                connection.execute(
                    User.__table__.insert(),
                    [
                        {"telegram_user_id": 11},
                        {"telegram_user_id": 22},
                    ],
                )
                connection.execute(
                    CatalogTrack.__table__.insert(),
                    {"id": 701, "title": "Owner-scoped track"},
                )
                connection.execute(
                    UserPlaylist.__table__.insert(),
                    {"id": 801, "user_id": 11, "name": "Owner one"},
                )
                connection.execute(
                    LibraryEntry.__table__.insert(),
                    {"user_id": 22, "track_id": 701},
                )
            with self.assertRaises(IntegrityError):
                with target.begin() as connection:
                    connection.execute(
                        PlaylistItem.__table__.insert().values(
                            playlist_id=801,
                            track_id=701,
                            user_id=11,
                            position=0,
                        )
                    )
        finally:
            target.dispose()

    def test_postgresql_runtime_state_downloads_and_startup_shutdown(self) -> None:
        self.assertEqual(check_database(self.database_url)["status"], "ready")
        user_id = 77001
        runtime = RuntimeDatabase(PostgresDatabase(self.database_url))
        try:
            self.assertTrue(runtime.create_playlist(user_id, "Runtime playlist"))
            playlist_id = runtime.list_playlists(user_id)[0]["id"]
            track_id, added_to_library, _ = (
                runtime.library_repository.add_audio_to_library(
                    user_id,
                    -77001,
                    902,
                    "Runtime compatibility track",
                    "Runtime artist",
                    "audio",
                    "runtime-compatible-file",
                    playlist_id=playlist_id,
                )
            )
            self.assertTrue(added_to_library)
            self.assertEqual(
                [
                    track["id"]
                    for track in runtime.search_tracks(
                        user_id,
                        "Runtime compatibility",
                        10,
                    )
                ],
                [track_id],
            )
            self.assertEqual(runtime.list_library(user_id)[0]["id"], track_id)
            self.assertIsNone(runtime.get_track(user_id + 1, track_id))
            self.assertTrue(
                runtime.library_repository.set_track_rating(user_id, track_id, 5)
            )
            self.assertTrue(
                runtime.library_repository.set_track_note(
                    user_id,
                    track_id,
                    "PostgreSQL runtime note",
                )
            )
            self.assertTrue(
                runtime.library_repository.add_track_tag(
                    user_id,
                    track_id,
                    "Runtime tag",
                )
            )
            self.assertEqual(
                runtime.library_repository.get_track(user_id, track_id)["rating"],
                5,
            )
            self.assertEqual(
                runtime.library_repository.list_track_tags(user_id, track_id),
                ["Runtime tag"],
            )
            self.assertTrue(
                runtime.library_repository.remove_track_by_id(
                    user_id,
                    playlist_id,
                    track_id,
                )
            )
            self.assertIsNotNone(runtime.get_track(user_id, track_id))
            self.assertTrue(runtime.delete_playlist_by_id(user_id, playlist_id))
            self.assertIsNotNone(runtime.get_track(user_id, track_id))

            runtime.set_user_state(user_id, 'search_results:[{"id":"runtime"}]')
            self.assertEqual(
                runtime.get_user_state(user_id),
                'search_results:[{"id":"runtime"}]',
            )
            runtime.save_pending_track(
                user_id,
                -77001,
                901,
                "Pending runtime track",
                "Pending artist",
                "audio",
                "runtime-file",
                "Runtime release",
                "runtime-recording",
                "runtime-telegram-file",
                123,
                "audio/mpeg",
                "runtime.mp3",
                2025,
            )
            pending = runtime.get_pending_track(user_id, -77001, 901)
            self.assertEqual(pending["title"], "Pending runtime track")
            self.assertEqual(pending["release_year"], 2025)
            runtime.delete_pending_track(user_id, -77001, 901)
            self.assertIsNone(runtime.get_pending_track(user_id, -77001, 901))
            runtime.clear_user_state(user_id)
            self.assertIsNone(runtime.get_user_state(user_id))

            download_repository = DownloadRepository(
                "",
                engine=runtime.library_repository.engine,
            )
            job_id = download_repository.enqueue(
                user_id,
                "https://example.invalid/runtime-test",
            )
            self.assertIsNotNone(job_id)
            self.assertTrue(
                download_repository.set_status(
                    int(job_id),
                    "failed",
                    error="fixture-only failure",
                )
            )
            self.assertEqual(
                download_repository.get(user_id, int(job_id))["status"],
                "failed",
            )
        finally:
            runtime.close()

        api = Mock()
        api.call.side_effect = KeyboardInterrupt
        worker = Mock()
        worker.is_alive.return_value = False
        stop_event = Mock()
        close_runtime = RuntimeDatabase.close
        with (
            patch.object(bot, "load_dotenv"),
            patch.object(bot, "TelegramAPI", return_value=api),
            patch.object(
                bot,
                "_start_download_worker",
                return_value=(worker, stop_event),
            ),
            patch.object(
                RuntimeDatabase,
                "close",
                autospec=True,
                side_effect=lambda instance: close_runtime(instance),
            ) as close,
            patch.dict(
                os.environ,
                {
                    "BOT_TOKEN": "test-only-token",
                    "DATABASE_URL": self.database_url,
                    "ARCHIVE_CHAT_ID": "",
                    "YTMUSIC_ENABLED": "false",
                },
            ),
        ):
            bot.run()
        stop_event.set.assert_called_once()
        worker.join.assert_called_once_with(timeout=15)
        close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
