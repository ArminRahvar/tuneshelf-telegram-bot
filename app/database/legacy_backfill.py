import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import os
import warnings
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    String,
    and_,
    func,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.pool import NullPool

from app.database.engine import create_database_engine
from app.database.source_identity import (
    ProviderIdentityValidationError,
    normalize_isrc,
    normalize_musicbrainz_recording_id,
    provider_asset_identity,
    source_hash,
)
from app.database.models import (
    Album,
    ArchiveAsset,
    Artist,
    Base,
    CatalogTrack,
    CatalogTrackIdentifier,
    CatalogTrackArtist,
    LegacyImportMap,
    LegacyImportSource,
    LibraryEntry,
    PlaylistItem,
    TelegramSourceReference,
    User,
    UserPlaylist,
    UserPreference,
    UserTag,
    UserTrackNote,
    UserTrackRating,
    UserTrackTag,
)


REQUIRED_SOURCE_TABLES = {"playlists", "tracks"}
SOURCE_TABLES = {
    "alembic_version",
    "albums",
    "archive_assets",
    "artists",
    "catalog_track_artists",
    "catalog_track_genres",
    "catalog_track_identifiers",
    "catalog_tracks",
    "download_jobs",
    "download_delivery_attempts",
    "genres",
    "legacy_import_maps",
    "legacy_import_sources",
    "library_entries",
    "metadata_only_tracks",
    "pending_tracks",
    "pending_track_submissions",
    "playlist_items",
    "playlists",
    "tags",
    "telegram_archive_assets",
    "telegram_message_references",
    "telegram_source_references",
    "track_tags",
    "track_sources",
    "tracks",
    "user_settings",
    "user_interaction_states",
    "user_preferences",
    "user_playlists",
    "user_states",
    "user_tags",
    "user_track_metadata",
    "user_track_notes",
    "user_track_ratings",
    "user_track_tags",
    "users",
}
SOURCE_COLUMNS = {
    "playlists": {"id", "user_id", "name", "created_at"},
    "tracks": {
        "id",
        "playlist_id",
        "source_chat_id",
        "source_message_id",
        "title",
        "media_type",
        "added_at",
    },
    "catalog_track_identifiers": {
        "id",
        "namespace",
        "normalized_value",
        "track_id",
        "status",
    },
    "metadata_only_tracks": {"id", "owner_user_id", "title", "created_at"},
    "tags": {"id", "owner_user_id", "name", "created_at"},
    "telegram_message_references": {
        "track_id",
        "owner_user_id",
        "source_chat_id",
        "source_message_id",
        "media_type",
        "created_at",
        "last_verified_at",
    },
    "track_tags": {"track_id", "tag_id"},
    "user_settings": {"user_id", "delivery_mode"},
    "users": {"telegram_user_id", "created_at"},
    "telegram_archive_assets": {
        "id",
        "archive_chat_id",
        "archive_message_id",
        "media_type",
        "created_at",
    },
    "pending_tracks": {
        "user_id",
        "source_chat_id",
        "source_message_id",
        "title",
        "media_type",
    },
    "pending_track_submissions": {
        "user_id",
        "source_chat_id",
        "source_message_id",
        "title",
        "media_type",
    },
    "user_states": {"user_id", "action"},
    "user_interaction_states": {"user_id", "action"},
}
TARGET_TABLES = set(Base.metadata.tables)
NORMALIZED_IMPORT_ORDER = (
    "users",
    "albums",
    "artists",
    "genres",
    "catalog_tracks",
    "catalog_track_identifiers",
    "track_sources",
    "catalog_track_artists",
    "catalog_track_genres",
    "user_playlists",
    "library_entries",
    "playlist_items",
    "user_tags",
    "user_track_metadata",
    "user_track_notes",
    "user_track_ratings",
    "user_preferences",
    "user_track_tags",
    "telegram_source_references",
    "archive_assets",
    "download_jobs",
    "download_delivery_attempts",
    "pending_track_submissions",
    "pending_tracks",
    "user_interaction_states",
    "user_states",
    "legacy_import_sources",
    "legacy_import_maps",
)
SOURCE_TARGET_TABLES = {
    "pending_tracks": "pending_track_submissions",
    "user_states": "user_interaction_states",
}


@dataclass(frozen=True)
class LegacySnapshot:
    dialect: str
    sqlite_schema_version: int | None
    columns: dict[str, tuple[str, ...]]
    tables: dict[str, list[dict[str, Any]]]


def _read_only_source_engine(url: str) -> Engine:
    parsed_url = make_url(url)
    if parsed_url.get_backend_name() not in {"sqlite", "postgresql"}:
        raise ValueError("The legacy source must be SQLite or PostgreSQL.")
    if (
        parsed_url.get_backend_name() == "sqlite"
        and parsed_url.database not in (None, "", ":memory:")
        and not Path(parsed_url.database).is_file()
    ):
        raise FileNotFoundError("The SQLite source database does not exist.")
    if parsed_url.get_backend_name() == "sqlite" and parsed_url.database not in (
        None,
        "",
        ":memory:",
    ):
        query = dict(parsed_url.query)
        query.update({"mode": "ro", "uri": "true"})
        parsed_url = parsed_url.set(
            database=f"file:{parsed_url.database}",
            query=query,
        )
        url = parsed_url.render_as_string(hide_password=False)
    return create_database_engine(url, poolclass=NullPool)


def _source_table_rows(connection: Connection, table_name: str) -> list[dict[str, Any]]:
    primary_key = inspect(connection).get_pk_constraint(table_name)["constrained_columns"]
    query = f'SELECT * FROM "{table_name}"'
    if primary_key:
        query += " ORDER BY " + ", ".join(f'"{name}"' for name in primary_key)
    return [dict(row) for row in connection.execute(text(query)).mappings()]


def read_legacy_snapshot(url: str) -> LegacySnapshot:
    engine = _read_only_source_engine(url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("PRAGMA query_only = ON")
                    schema_version = int(
                        connection.exec_driver_sql("PRAGMA user_version").scalar_one()
                    )
                else:
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    schema_version = None

                existing_tables = set(inspect(connection).get_table_names())
                missing = REQUIRED_SOURCE_TABLES - existing_tables
                if missing and "catalog_tracks" not in existing_tables:
                    names = ", ".join(sorted(missing))
                    raise ValueError(
                        "Migration source must contain either the legacy playlists "
                        "and tracks tables or normalized catalog_tracks."
                    )
                unsupported = existing_tables - SOURCE_TABLES
                if unsupported:
                    names = ", ".join(sorted(unsupported))
                    raise ValueError(
                        f"Migration source has unsupported tables: {names}."
                    )
                table_names = SOURCE_TABLES & existing_tables
                source_columns: dict[str, tuple[str, ...]] = {}
                for table_name in sorted(table_names):
                    available_columns = tuple(
                        column["name"]
                        for column in inspect(connection).get_columns(table_name)
                    )
                    source_columns[table_name] = available_columns
                    missing_columns = SOURCE_COLUMNS.get(table_name, set()) - set(
                        available_columns
                    )
                    if missing_columns:
                        names = ", ".join(sorted(missing_columns))
                        raise ValueError(
                            f"Legacy table {table_name} is missing required columns: "
                            f"{names}."
                        )
                rows = {
                    name: _source_table_rows(connection, name)
                    for name in sorted(table_names)
                }
                if connection.dialect.name == "sqlite":
                    violations = connection.exec_driver_sql(
                        "PRAGMA foreign_key_check"
                    ).all()
                    if violations:
                        raise ValueError(
                            "SQLite migration source has foreign-key violations: "
                            f"{len(violations)}."
                        )
                snapshot = LegacySnapshot(
                    dialect=connection.dialect.name,
                    sqlite_schema_version=schema_version,
                    columns=source_columns,
                    tables=rows,
                )
                transaction.commit()
                return snapshot
            except Exception:
                transaction.rollback()
                raise
    finally:
        engine.dispose()


def _value(row: dict[str, Any], key: str, default: Any = None) -> Any:
    return row.get(key, default)


def _datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("Legacy timestamp values must be datetime strings or values.")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _require_timestamp(row: dict[str, Any], key: str, description: str) -> None:
    if _datetime(_value(row, key)) is None:
        raise ValueError(f"{description} has no valid {key} timestamp.")


def _fingerprint(snapshot: LegacySnapshot) -> str:
    payload = {
        "dialect": snapshot.dialect,
        "sqlite_schema_version": snapshot.sqlite_schema_version,
        "columns": snapshot.columns,
        "tables": snapshot.tables,
    }
    encoded = json.dumps(
        payload,
        default=str,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_snapshot(snapshot: LegacySnapshot) -> dict[str, Any]:
    tables = snapshot.tables
    playlists = tables.get("playlists", [])
    tracks = tables.get("tracks", [])
    playlists_by_id: dict[int, dict[str, Any]] = {}
    tracks_by_id: dict[int, dict[str, Any]] = {}
    user_ids: set[int] = set()
    playlist_names: set[tuple[int, str]] = set()
    tag_names: set[tuple[int, str]] = set()

    for row in tables.get("users", []):
        user_id = int(row["telegram_user_id"])
        user_ids.add(user_id)
        _require_timestamp(row, "created_at", f"Legacy user {user_id}")

    for row in playlists:
        playlist_id = int(row["id"])
        user_id = int(row["user_id"])
        name = str(row["name"])
        if playlist_id <= 0 or not name.strip() or len(name) > 64:
            raise ValueError(f"Legacy playlist {playlist_id} cannot fit the target schema.")
        name_key = (user_id, name.casefold())
        if name_key in playlist_names:
            raise ValueError(
                f"Legacy playlist names collide case-insensitively for owner {user_id}."
            )
        playlist_names.add(name_key)
        playlists_by_id[playlist_id] = row
        user_ids.add(user_id)
        _require_timestamp(row, "created_at", f"Legacy playlist {playlist_id}")

    for row in tracks:
        track_id = int(row["id"])
        playlist_id = int(row["playlist_id"])
        title = str(row["title"])
        if track_id <= 0 or playlist_id not in playlists_by_id:
            raise ValueError(f"Legacy track {track_id} has no valid playlist.")
        if not title.strip():
            raise ValueError(f"Legacy track {track_id} has an empty title.")
        if int(row["source_message_id"]) <= 0:
            raise ValueError(f"Legacy track {track_id} has an invalid source message ID.")
        if len(str(row["media_type"])) > 32:
            raise ValueError(f"Legacy track {track_id} has an unsupported media type.")
        duration = _value(row, "duration_seconds")
        if duration is not None and int(duration) < 0:
            raise ValueError(f"Legacy track {track_id} has a negative duration.")
        year = _value(row, "release_year")
        if year is not None and not 1000 <= int(year) <= 9999:
            raise ValueError(f"Legacy track {track_id} has an invalid release year.")
        rating = _value(row, "rating")
        if rating is not None and not 1 <= int(rating) <= 5:
            raise ValueError(f"Legacy track {track_id} has an invalid rating.")
        note = _value(row, "note")
        if note is not None and len(str(note)) > 1000:
            raise ValueError(f"Legacy track {track_id} has a note longer than 1000 chars.")
        if len(str(_value(row, "mime_type", "") or "")) > 255:
            raise ValueError(f"Legacy track {track_id} has an oversized MIME type.")
        recording_id = _value(row, "musicbrainz_recording_id")
        if recording_id is not None and len(str(recording_id)) > 36:
            raise ValueError(
                f"Legacy track {track_id} has an oversized MusicBrainz ID."
            )
        tracks_by_id[track_id] = row
        user_ids.add(int(playlists_by_id[playlist_id]["user_id"]))
        _require_timestamp(row, "added_at", f"Legacy track {track_id}")

    for row in tables.get("metadata_only_tracks", []):
        track_id = int(row["id"])
        if track_id <= 0 or not str(row["title"]).strip():
            raise ValueError(f"Legacy metadata-only track {track_id} has an invalid title.")
        user_ids.add(int(row["owner_user_id"]))
        year = _value(row, "release_year")
        if year is not None and not 1000 <= int(year) <= 9999:
            raise ValueError(
                f"Legacy metadata-only track {track_id} has an invalid release year."
            )
        recording_id = _value(row, "musicbrainz_recording_id")
        provider_url = _value(row, "provider_url")
        if recording_id is not None and len(str(recording_id)) > 36:
            raise ValueError(
                f"Legacy metadata-only track {track_id} has an oversized MusicBrainz ID."
            )
        if provider_url is not None and len(str(provider_url)) > 255:
            raise ValueError(
                f"Legacy metadata-only track {track_id} has an oversized provider URL."
            )
        _require_timestamp(row, "created_at", f"Metadata-only track {track_id}")

    tag_owners: dict[int, int] = {}
    for row in tables.get("tags", []):
        tag_id = int(row["id"])
        user_id = int(row["owner_user_id"])
        name = str(row["name"])
        if tag_id <= 0 or not name.strip() or len(name) > 32:
            raise ValueError(f"Legacy tag {tag_id} cannot fit the target schema.")
        name_key = (user_id, name.casefold())
        if name_key in tag_names:
            raise ValueError(
                f"Legacy tag names collide case-insensitively for owner {user_id}."
            )
        tag_names.add(name_key)
        tag_owners[tag_id] = user_id
        user_ids.add(user_id)
        _require_timestamp(row, "created_at", f"Legacy tag {tag_id}")

    for row in tables.get("track_tags", []):
        track_id = int(row["track_id"])
        tag_id = int(row["tag_id"])
        if track_id not in tracks_by_id or tag_id not in tag_owners:
            raise ValueError("Legacy track-tag association refers to a missing row.")
        owner_id = int(playlists_by_id[int(tracks_by_id[track_id]["playlist_id"])]["user_id"])
        if tag_owners[tag_id] != owner_id:
            raise ValueError("Legacy track-tag association has a different owner.")

    for row in tables.get("telegram_message_references", []):
        track_id = int(row["track_id"])
        if track_id not in tracks_by_id:
            raise ValueError("Legacy Telegram reference points to a missing track.")
        owner_id = int(playlists_by_id[int(tracks_by_id[track_id]["playlist_id"])]["user_id"])
        if int(row["owner_user_id"]) != owner_id:
            raise ValueError("Legacy Telegram reference has a different owner.")
        if int(row["source_message_id"]) <= 0:
            raise ValueError("Legacy Telegram reference has an invalid message ID.")
        if len(str(row["media_type"])) > 32:
            raise ValueError("Legacy Telegram reference has an unsupported media type.")
        if len(str(_value(row, "mime_type", "") or "")) > 255:
            raise ValueError("Legacy Telegram reference has an oversized MIME type.")
        user_ids.add(owner_id)
        _require_timestamp(row, "created_at", "Legacy Telegram reference")
        _datetime(_value(row, "last_verified_at"))

    for row in tables.get("user_settings", []):
        if row["delivery_mode"] not in {"copy", "forward"}:
            raise ValueError("Legacy user settings contain an unsupported delivery mode.")
        user_ids.add(int(row["user_id"]))

    for table_name in ("pending_tracks", "pending_track_submissions"):
        for row in tables.get(table_name, []):
            user_ids.add(int(row["user_id"]))
            if int(row["source_message_id"]) <= 0:
                raise ValueError("A pending track has an invalid source message ID.")
            duration = _value(row, "duration_seconds")
            if duration is not None and int(duration) < 0:
                raise ValueError("A pending track has a negative duration.")
            year = _value(row, "release_year")
            if year is not None and not 1000 <= int(year) <= 9999:
                raise ValueError("A pending track has an invalid release year.")

    for table_name in ("user_states", "user_interaction_states"):
        for row in tables.get(table_name, []):
            user_id = int(row["user_id"])
            if row["action"] is None:
                raise ValueError(f"User {user_id} has a null interaction state.")
            user_ids.add(user_id)

    archive_messages: set[tuple[int, int]] = set()
    archive_files: set[tuple[int, str]] = set()
    for row in tables.get("telegram_archive_assets", []):
        message_key = (
            int(row["archive_chat_id"]),
            int(row["archive_message_id"]),
        )
        if message_key in archive_messages or message_key[1] <= 0:
            raise ValueError("Legacy archive assets contain a duplicate or invalid message.")
        archive_messages.add(message_key)
        file_unique_id = _value(row, "telegram_file_unique_id")
        if file_unique_id is not None:
            file_key = (message_key[0], str(file_unique_id))
            if file_key in archive_files:
                raise ValueError("Legacy archive assets contain a duplicate file key.")
            archive_files.add(file_key)

    return {
        "playlists_by_id": playlists_by_id,
        "tracks_by_id": tracks_by_id,
        "tag_owners": tag_owners,
        "user_ids": user_ids,
    }


def _validated_catalog_track_id(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("Catalog track IDs must be positive integers.")
    return value


def _snapshot_catalog_identifier_claims(
    snapshot: LegacySnapshot,
) -> defaultdict[tuple[str, str], set[int]]:
    track_ids: defaultdict[tuple[str, str], set[int]] = defaultdict(set)
    for row in snapshot.tables.get("catalog_tracks", []):
        track_id = _validated_catalog_track_id(row.get("id"))
        isrc = normalize_isrc(_value(row, "isrc"))
        mbid = normalize_musicbrainz_recording_id(
            _value(row, "musicbrainz_recording_id")
        )
        if isrc is not None:
            track_ids[("isrc", isrc)].add(track_id)
        if mbid is not None:
            track_ids[("musicbrainz_recording", mbid)].add(track_id)
    return track_ids


def _validate_normalized_snapshot(snapshot: LegacySnapshot) -> set[int]:
    tables = snapshot.tables
    normalized_user_ids = {
        int(row["telegram_user_id"])
        for row in tables.get("users", [])
    }
    identifier_claims = _snapshot_catalog_identifier_claims(snapshot)
    catalog_tracks: dict[int, dict[str, Any]] = {}
    for row in tables.get("catalog_tracks", []):
        track_id = _validated_catalog_track_id(row.get("id"))
        if track_id in catalog_tracks:
            raise ValueError("Catalog tracks contain duplicate IDs.")
        catalog_tracks[track_id] = row
    for row in tables.get("track_sources", []):
        mapping_status = _value(row, "mapping_status")
        if mapping_status not in {"unmapped", "confirmed", "conflict"}:
            raise ValueError("A track source has an unsupported mapping status.")
        track_id = _value(row, "track_id")
        if track_id is not None:
            track_id = _validated_catalog_track_id(track_id)
            if track_id not in catalog_tracks:
                raise ValueError("A track source refers to a missing catalog track.")
        if mapping_status == "confirmed":
            if track_id is None:
                raise ValueError("A confirmed track source has no catalog track.")
        elif track_id is not None:
            raise ValueError(
                "An unmapped or conflicting track source has a catalog track."
            )
    albums = {int(row["id"]) for row in tables.get("albums", [])}
    artists = {int(row["id"]) for row in tables.get("artists", [])}
    genres_by_id = {
        int(row["id"]): row for row in tables.get("genres", [])
    }
    playlists = {
        int(row["id"]): row for row in tables.get("user_playlists", [])
    }
    libraries = {
        (int(row["user_id"]), _validated_catalog_track_id(row.get("track_id")))
        for row in tables.get("library_entries", [])
    }
    tags = {
        (int(row["id"]), int(row["user_id"]))
        for row in tables.get("user_tags", [])
    }
    for row in tables.get("albums", []):
        if not str(row["title"]).strip():
            raise ValueError("An album has an empty title.")
        year = _value(row, "release_year")
        if year is not None and not 1000 <= int(year) <= 9999:
            raise ValueError("An album has an invalid release year.")

    for row in tables.get("artists", []):
        if not str(row["name"]).strip():
            raise ValueError("An artist has an empty name.")

    for row in tables.get("genres", []):
        if not str(row["name"]).strip():
            raise ValueError("A genre has an empty name.")

    for row in tables.get("catalog_tracks", []):
        if not str(row["title"]).strip():
            raise ValueError("A catalog track has an empty title.")
        duration = _value(row, "duration_seconds")
        if duration is not None and int(duration) < 0:
            raise ValueError("A catalog track has a negative duration.")
        year = _value(row, "release_year")
        if year is not None and not 1000 <= int(year) <= 9999:
            raise ValueError("A catalog track has an invalid release year.")
        album_id = _value(row, "album_id")
        if album_id is not None and int(album_id) not in albums:
            raise ValueError("A catalog track refers to a missing album.")

    identifier_keys: set[tuple[str, str]] = set()
    for row in tables.get("catalog_track_identifiers", []):
        namespace = str(row["namespace"])
        value = str(row["normalized_value"])
        track_id = _value(row, "track_id")
        status = str(row["status"])
        normalizer = {
            "isrc": normalize_isrc,
            "musicbrainz_recording": normalize_musicbrainz_recording_id,
        }.get(namespace)
        if normalizer is None or normalizer(value) != value:
            raise ValueError("A catalog recording identifier is invalid or noncanonical.")
        key = (namespace, value)
        if key in identifier_keys:
            raise ValueError("Catalog recording identifiers contain duplicate keys.")
        identifier_keys.add(key)
        if status == "confirmed":
            if track_id is None:
                raise ValueError("A confirmed recording identifier has no valid track.")
            if _validated_catalog_track_id(track_id) not in catalog_tracks:
                raise ValueError("A confirmed recording identifier has no valid track.")
            if len(identifier_claims.get(key, set())) > 1:
                raise ValueError(
                    "A confirmed recording identifier cannot map to multiple Tracks."
                )
        elif status == "conflict":
            if track_id is not None:
                raise ValueError("A conflicting recording identifier has a track.")
            if len(identifier_claims.get(key, set())) < 2:
                raise ValueError(
                    "A conflicting recording identifier requires multiple Track claims."
                )
        else:
            raise ValueError("A catalog recording identifier has an invalid status.")

    for row in tables.get("catalog_track_artists", []):
        if (
            _validated_catalog_track_id(row.get("track_id")) not in catalog_tracks
            or int(row["artist_id"]) not in artists
        ):
            raise ValueError("A catalog artist association refers to a missing row.")
        if int(row["position"]) < 0:
            raise ValueError("A catalog artist association has an invalid position.")

    for row in tables.get("catalog_track_genres", []):
        if (
            _validated_catalog_track_id(row.get("track_id")) not in catalog_tracks
            or int(row["genre_id"]) not in genres_by_id
        ):
            raise ValueError("A catalog genre association refers to a missing row.")

    for genre_id, row in genres_by_id.items():
        parent_id = _value(row, "parent_genre_id")
        if parent_id is not None and int(parent_id) not in genres_by_id:
            raise ValueError(f"Genre {genre_id} refers to a missing parent.")

    for row in tables.get("library_entries", []):
        user_id = int(row["user_id"])
        track_id = _validated_catalog_track_id(row.get("track_id"))
        if track_id not in catalog_tracks:
            raise ValueError("A library entry refers to a missing catalog track.")
        if user_id not in normalized_user_ids:
            raise ValueError("A library entry refers to a missing user.")

    for row in tables.get("user_playlists", []):
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A normalized playlist refers to a missing user.")
        if not 1 <= len(str(row["name"]).strip()) <= 64:
            raise ValueError("A normalized playlist has an invalid name.")

    for row in tables.get("user_tags", []):
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A normalized tag refers to a missing user.")
        if not 1 <= len(str(row["name"]).strip()) <= 32:
            raise ValueError("A normalized tag has an invalid name.")

    for row in tables.get("user_preferences", []):
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A user preference refers to a missing user.")
        if row["delivery_mode"] not in {"copy", "forward"}:
            raise ValueError("A user preference has an unsupported delivery mode.")

    playlist_positions: set[tuple[int, int]] = set()
    playlist_memberships: set[tuple[int, int, int]] = set()
    for row in tables.get("playlist_items", []):
        playlist_id = int(row["playlist_id"])
        user_id = int(row["user_id"])
        track_id = _validated_catalog_track_id(row.get("track_id"))
        playlist = playlists.get(playlist_id)
        if playlist is None or int(playlist["user_id"]) != user_id:
            raise ValueError("A playlist item has invalid playlist ownership.")
        if user_id not in normalized_user_ids:
            raise ValueError("A playlist item refers to a missing user.")
        if int(row["position"]) < 0:
            raise ValueError("A playlist item has an invalid position.")
        if (user_id, track_id) not in libraries:
            raise ValueError("A playlist item has no matching user library entry.")
        position_key = (playlist_id, int(row["position"]))
        membership_key = (playlist_id, user_id, track_id)
        if position_key in playlist_positions or membership_key in playlist_memberships:
            raise ValueError("Normalized playlist items contain duplicate positions or rows.")
        playlist_positions.add(position_key)
        playlist_memberships.add(membership_key)

    for row in tables.get("telegram_source_references", []):
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A Telegram source reference refers to a missing user.")
        if (
            int(row["user_id"]),
            _validated_catalog_track_id(row.get("track_id")),
        ) not in libraries:
            raise ValueError("A Telegram source reference has no owner-matching library entry.")
        if int(row["source_message_id"]) <= 0:
            raise ValueError("A Telegram source reference has an invalid message ID.")
        if len(str(row["media_type"])) > 32:
            raise ValueError("A Telegram source reference has an oversized media type.")
        mime_type = _value(row, "mime_type")
        if mime_type is not None and len(str(mime_type)) > 255:
            raise ValueError("A Telegram source reference has an oversized MIME type.")

    normalized_references: defaultdict[tuple[int, int, int], set[int]] = defaultdict(set)
    for row in tables.get("telegram_source_references", []):
        normalized_references[
            (
                int(row["user_id"]),
                int(row["source_chat_id"]),
                int(row["source_message_id"]),
            )
        ].add(_validated_catalog_track_id(row.get("track_id")))
    legacy_playlists = {
        int(row["id"]): int(row["user_id"])
        for row in tables.get("playlists", [])
    }
    for row in tables.get("tracks", []):
        user_id = legacy_playlists[int(row["playlist_id"])]
        key = (
            user_id,
            int(row["source_chat_id"]),
            int(row["source_message_id"]),
        )
        if len(normalized_references.get(key, set())) > 1:
            raise ValueError(
                "A legacy source message matches multiple normalized tracks for "
                "the same owner."
            )

    for table_name in (
        "user_track_metadata",
        "user_track_notes",
        "user_track_ratings",
    ):
        for row in tables.get(table_name, []):
            if int(row["user_id"]) not in normalized_user_ids:
                raise ValueError(f"A {table_name} row refers to a missing user.")
            if (
                int(row["user_id"]),
                _validated_catalog_track_id(row.get("track_id")),
            ) not in libraries:
                raise ValueError(
                    f"A {table_name} row has no owner-matching library entry."
                )
            if (
                table_name == "user_track_ratings"
                and not 1 <= int(row["rating"]) <= 5
            ):
                raise ValueError("A normalized track rating is outside the 1-5 range.")
            if (
                table_name == "user_track_notes"
                and len(str(row["note"])) > 1000
            ):
                raise ValueError("A normalized track note is too long.")
            if (
                table_name == "user_track_metadata"
                and not str(row["title"]).strip()
            ):
                raise ValueError("A personal metadata override has an empty title.")

    for row in tables.get("user_track_tags", []):
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A personal tag association refers to a missing user.")
        owner_key = (int(row["tag_id"]), int(row["user_id"]))
        library_key = (
            int(row["user_id"]),
            _validated_catalog_track_id(row.get("track_id")),
        )
        if owner_key not in tags or library_key not in libraries:
            raise ValueError("A personal tag association has invalid ownership.")

    for row in tables.get("archive_assets", []):
        if int(row["archive_message_id"]) <= 0:
            raise ValueError("A normalized archive asset has an invalid message ID.")
        track_id = _value(row, "track_id")
        if (
            track_id is not None
            and _validated_catalog_track_id(track_id) not in catalog_tracks
        ):
            raise ValueError("An archive asset refers to a missing catalog track.")

    download_jobs: dict[int, dict[str, Any]] = {}
    active_download_keys: set[tuple[int, str]] = set()
    for row in tables.get("download_jobs", []):
        job_id = int(row["id"])
        download_jobs[job_id] = row
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A download job refers to a missing user.")
        if not str(row.get("source_url", "")).strip():
            raise ValueError("A download job has an empty source URL.")
        try:
            calculated_hash = source_hash(str(row["source_url"]))
        except ValueError as error:
            raise ValueError("A download job has an invalid source URL.") from error
        stored_hash = row.get("source_hash")
        if stored_hash is not None and str(stored_hash) != calculated_hash:
            raise ValueError("A download job has an inconsistent source hash.")
        if row["status"] not in {
            "pending",
            "processing",
            "converting",
            "uploading",
            "delivery_unknown",
            "completed",
            "failed",
            "cancelled",
        }:
            raise ValueError("A download job has an unsupported status.")
        if not 0 <= int(row["progress"]) <= 100 or int(row["attempt_count"]) < 0:
            raise ValueError("A download job has invalid progress or attempt count.")
        if row["status"] in {
            "pending",
            "processing",
            "converting",
            "uploading",
            "delivery_unknown",
        }:
            key = (int(row["user_id"]), calculated_hash)
            if key in active_download_keys:
                raise ValueError(
                    "Download jobs contain duplicate active sources for a user."
                )
            active_download_keys.add(key)
        track_id = _value(row, "track_id")
        if track_id is not None:
            track_id = _validated_catalog_track_id(track_id)
            if track_id not in catalog_tracks:
                raise ValueError("A download job refers to a missing catalog track.")

    for attempt in tables.get("download_delivery_attempts", []):
        job = download_jobs.get(int(attempt["job_id"]))
        if job is None or int(job["user_id"]) != int(attempt["user_id"]):
            raise ValueError("A delivery attempt has invalid job ownership.")
        if attempt["attempt_status"] not in {
            "sending",
            "receipt_persisted",
            "rejected",
            "unknown",
            "user_confirmed",
            "resend_authorized",
            "registered",
        }:
            raise ValueError("A delivery attempt has an unsupported status.")
        if attempt["outcome"] not in {"unknown", "confirmed", "rejected"}:
            raise ValueError("A delivery attempt has an unsupported outcome.")
        if (
            attempt["outcome"] == "confirmed"
            and _value(attempt, "telegram_message_id") is None
        ):
            raise ValueError("A confirmed delivery attempt has no Telegram receipt.")

    for row in tables.get("pending_track_submissions", []):
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A normalized pending submission refers to a missing user.")

    for row in tables.get("user_interaction_states", []):
        if int(row["user_id"]) not in normalized_user_ids:
            raise ValueError("A normalized interaction state refers to a missing user.")

    import_sources = {
        str(row["source_key"])
        for row in tables.get("legacy_import_sources", [])
    }
    for row in tables.get("legacy_import_maps", []):
        if str(row["source_key"]) not in import_sources:
            raise ValueError("A legacy import mapping has no source record.")

    return normalized_user_ids


def _validate_target_string_lengths(snapshot: LegacySnapshot) -> None:
    for source_table_name in NORMALIZED_IMPORT_ORDER:
        if source_table_name not in snapshot.tables:
            continue
        target_table_name = SOURCE_TARGET_TABLES.get(
            source_table_name,
            source_table_name,
        )
        table = Base.metadata.tables[target_table_name]
        for row in snapshot.tables[source_table_name]:
            for column_name in snapshot.columns[source_table_name]:
                column = table.c.get(column_name)
                value = row.get(column_name)
                if (
                    column is not None
                    and isinstance(column.type, String)
                    and column.type.length is not None
                    and value is not None
                    and len(str(value)) > column.type.length
                ):
                    raise ValueError(
                        f"Source value for {source_table_name}.{column_name} "
                        f"exceeds the target length of {column.type.length}."
                    )


def _target_source_record(
    connection: Connection,
    source_key: str,
) -> dict[str, Any] | None:
    record = connection.execute(
        select(
            LegacyImportSource.source_key,
            LegacyImportSource.fingerprint,
            LegacyImportSource.source_dialect,
        ).where(LegacyImportSource.source_key == source_key)
    ).mappings().one_or_none()
    return dict(record) if record is not None else None


def _ensure_target_schema(connection: Connection) -> None:
    missing = TARGET_TABLES - set(inspect(connection).get_table_names())
    if missing:
        names = ", ".join(sorted(missing))
        raise ValueError(
            f"Target schema is incomplete; run Alembic upgrade first. Missing: {names}."
        )


def _ensure_empty_target(connection: Connection) -> None:
    non_empty = []
    for table_name in sorted(TARGET_TABLES):
        table = Base.metadata.tables[table_name]
        count = int(
            connection.execute(select(func.count()).select_from(table)).scalar_one()
        )
        if count:
            non_empty.append(f"{table_name}={count}")
    if non_empty:
        details = ", ".join(non_empty)
        raise ValueError(
            "The migration target must be empty; existing application rows found: "
            f"{details}."
        )


def _coerce_target_value(column: Any, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(column.type, DateTime):
        return _datetime(value)
    if isinstance(column.type, Date):
        if isinstance(value, datetime):
            return value.date()
        return value if isinstance(value, date) else date.fromisoformat(str(value))
    if isinstance(column.type, Boolean):
        return bool(value)
    return value


def _canonical_target_value(column: Any, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(column.type, DateTime):
        parsed = _datetime(value)
        return parsed.isoformat() if parsed is not None else None
    if isinstance(column.type, Date):
        parsed = value if isinstance(value, date) else date.fromisoformat(str(value))
        return parsed.isoformat()
    if isinstance(column.type, Boolean):
        return bool(value)
    return value


def _backfill_legacy_track_sources(
    connection: Connection,
    snapshot: LegacySnapshot,
) -> None:
    sources: defaultdict[tuple[str, str, str], set[int]] = defaultdict(set)
    for row in snapshot.tables.get("catalog_tracks", []):
        source_url = row.get("source_identifier")
        if not source_url:
            continue
        try:
            identity = provider_asset_identity(
                str(source_url),
                str(row.get("source_provider") or ""),
            )
        except ProviderIdentityValidationError:
            continue
        if identity is not None:
            sources[identity].add(_validated_catalog_track_id(row.get("id")))

    table = Base.metadata.tables["track_sources"]
    for identity, track_ids in sources.items():
        existing = connection.execute(
            select(table).where(
                table.c.provider == identity[0],
                table.c.resource_type == identity[1],
                table.c.canonical_identifier == identity[2],
            )
        ).mappings().one_or_none()
        track_id = next(iter(track_ids)) if len(track_ids) == 1 else None
        mapping_status = "confirmed" if track_id is not None else "conflict"
        if existing is not None:
            if (
                existing["track_id"] != track_id
                or existing["mapping_status"] != mapping_status
            ):
                raise ValueError(
                    "A legacy provider source conflicts with an existing mapping."
                )
            continue
        connection.execute(
            table.insert().values(
                provider=identity[0],
                resource_type=identity[1],
                canonical_identifier=identity[2],
                track_id=track_id,
                mapping_status=mapping_status,
            )
        )


def _backfill_catalog_identifiers(
    connection: Connection,
    tracks: list[dict[str, Any]],
) -> None:
    grouped: defaultdict[tuple[str, str], set[int]] = defaultdict(set)
    for row in tracks:
        track_id = _validated_catalog_track_id(row.get("id"))
        isrc = normalize_isrc(_value(row, "isrc"))
        mbid = normalize_musicbrainz_recording_id(
            _value(row, "musicbrainz_recording_id")
        )
        if isrc is not None:
            grouped[("isrc", isrc)].add(track_id)
        if mbid is not None:
            grouped[("musicbrainz_recording", mbid)].add(track_id)

    conflicts = 0
    table = CatalogTrackIdentifier.__table__
    for (namespace, value), track_ids in grouped.items():
        desired_track_id = next(iter(track_ids)) if len(track_ids) == 1 else None
        desired_status = "confirmed" if desired_track_id is not None else "conflict"
        existing = connection.execute(
            select(table).where(
                table.c.namespace == namespace,
                table.c.normalized_value == value,
            )
        ).mappings().one_or_none()
        verified_track_id = desired_track_id
        verified_status = desired_status
        if existing is None:
            connection.execute(
                table.insert().values(
                    namespace=namespace,
                    normalized_value=value,
                    track_id=desired_track_id,
                    status=desired_status,
                )
            )
            conflicts += int(desired_status == "conflict")
        elif (
            existing["status"] != "confirmed"
            or existing["track_id"] != desired_track_id
        ):
            conflicts += 1
            verified_track_id = None
            verified_status = "conflict"
            connection.execute(
                update(table)
                .where(table.c.id == existing["id"])
                .values(track_id=None, status="conflict")
            )
        persisted = connection.execute(
            select(table.c.track_id, table.c.status).where(
                table.c.namespace == namespace,
                table.c.normalized_value == value,
            )
        ).one()
        if (
            persisted.status != verified_status
            or persisted.track_id != verified_track_id
        ):
            raise RuntimeError("Recording identity backfill verification failed.")
    if conflicts:
        warnings.warn(
            f"Recording identity backfill preserved {conflicts} conflicting "
            "identifiers without merging tracks.",
            RuntimeWarning,
            stacklevel=2,
        )


def _backfill_legacy_import_identities(
    connection: Connection,
    source_key: str,
) -> None:
    target_ids = {
        int(row[0])
        for row in connection.execute(
            select(LegacyImportMap.target_id).where(
                LegacyImportMap.source_key == source_key,
                LegacyImportMap.entity_type.in_(("track", "metadata_track")),
            )
        ).all()
    }
    if not target_ids:
        return
    tracks = [
        dict(row)
        for row in connection.execute(
            select(CatalogTrack).where(CatalogTrack.id.in_(target_ids))
        ).mappings()
    ]
    _backfill_catalog_identifiers(connection, tracks)

    source_groups: defaultdict[tuple[str, str, str], set[int]] = defaultdict(set)
    for row in tracks:
        source_url = row.get("source_identifier")
        if not source_url:
            continue
        try:
            identity = provider_asset_identity(
                str(source_url),
                str(row.get("source_provider") or ""),
            )
        except ProviderIdentityValidationError:
            continue
        if identity is not None:
            source_groups[identity].add(int(row["id"]))

    source_table = Base.metadata.tables["track_sources"]
    for identity, track_ids in source_groups.items():
        existing = connection.execute(
            select(source_table).where(
                source_table.c.provider == identity[0],
                source_table.c.resource_type == identity[1],
                source_table.c.canonical_identifier == identity[2],
            )
        ).mappings().one_or_none()
        target_id = next(iter(track_ids)) if len(track_ids) == 1 else None
        mapping_status = "confirmed" if target_id is not None else "conflict"
        verified_target_id = target_id
        verified_status = mapping_status
        if existing is None:
            connection.execute(
                source_table.insert().values(
                    provider=identity[0],
                    resource_type=identity[1],
                    canonical_identifier=identity[2],
                    track_id=target_id,
                    mapping_status=mapping_status,
                )
            )
        elif (
            existing["mapping_status"] != mapping_status
            or existing["track_id"] != target_id
        ):
            verified_target_id = None
            verified_status = "conflict"
            connection.execute(
                update(source_table)
                .where(source_table.c.id == existing["id"])
                .values(track_id=None, mapping_status="conflict")
            )
        persisted = connection.execute(
            select(source_table.c.track_id, source_table.c.mapping_status).where(
                source_table.c.provider == identity[0],
                source_table.c.resource_type == identity[1],
                source_table.c.canonical_identifier == identity[2],
            )
        ).one()
        if (
            persisted.mapping_status != verified_status
            or persisted.track_id != verified_target_id
        ):
            raise RuntimeError("Provider source backfill verification failed.")


def _normalized_download_state(
    source_row: dict[str, Any],
    snapshot: LegacySnapshot,
) -> tuple[str, str | None]:
    status = str(source_row["status"])
    if status != "uploading":
        return status, None
    attempts = [
        row
        for row in snapshot.tables.get("download_delivery_attempts", [])
        if int(row["job_id"]) == int(source_row["id"])
    ]
    latest = max(attempts, key=lambda row: int(row["attempt_number"]), default=None)
    if latest is None:
        return "delivery_unknown", None
    attempt_status = str(latest["attempt_status"])
    if attempt_status == "receipt_persisted":
        return "uploading", None
    if attempt_status == "registered":
        return "completed", None
    if attempt_status == "rejected":
        return "failed", None
    return "delivery_unknown", "unknown"


def _copy_normalized_snapshot(
    connection: Connection,
    snapshot: LegacySnapshot,
    source_key: str,
    user_ids: set[int],
) -> dict[str, int]:
    existing_source_keys = {
        str(row["source_key"])
        for row in snapshot.tables.get("legacy_import_sources", [])
    }
    if source_key in existing_source_keys:
        raise ValueError(
            "source_key already exists in the source database's import lineage; "
            "choose a new stable label."
        )

    counts: dict[str, int] = {}
    if "users" not in snapshot.tables:
        for user_id in sorted(user_ids):
            _ensure_user(connection, user_id)
    for table_name in NORMALIZED_IMPORT_ORDER:
        if table_name not in snapshot.tables:
            continue
        target_table_name = SOURCE_TARGET_TABLES.get(table_name, table_name)
        table = Base.metadata.tables[target_table_name]
        source_column_names = set(snapshot.columns[table_name])
        target_column_names = set(table.c.keys())
        import_column_names = source_column_names & target_column_names
        primary_key_columns = tuple(table.primary_key.columns)
        if not primary_key_columns or any(
            column.name not in import_column_names for column in primary_key_columns
        ):
            raise ValueError(
                f"Source table {table_name} is missing target primary-key columns."
            )

        imported = 0
        for source_row in snapshot.tables[table_name]:
            values = {
                name: _coerce_target_value(table.c[name], source_row[name])
                for name in import_column_names
            }
            if table_name == "catalog_track_identifiers":
                existing_identifier = connection.execute(
                    select(table)
                    .where(
                        table.c.namespace == values["namespace"],
                        table.c.normalized_value == values["normalized_value"],
                    )
                ).mappings().one_or_none()
                if existing_identifier is not None:
                    if (
                        existing_identifier["status"] != values["status"]
                        or existing_identifier["track_id"] != values["track_id"]
                    ):
                        connection.execute(
                            update(table)
                            .where(table.c.id == existing_identifier["id"])
                            .values(track_id=None, status="conflict")
                        )
                    continue
            if table_name == "download_jobs":
                values.setdefault(
                    "source_hash",
                    source_hash(str(source_row["source_url"])),
                )
                values["status"], _ = _normalized_download_state(
                    source_row,
                    snapshot,
                )
            elif table_name == "download_delivery_attempts":
                source_job = next(
                    (
                        row
                        for row in snapshot.tables.get("download_jobs", [])
                        if int(row["id"]) == int(source_row["job_id"])
                    ),
                    None,
                )
                if (
                    source_job is not None
                    and source_job["status"] == "uploading"
                    and source_row["attempt_status"] == "sending"
                ):
                    values["attempt_status"] = "unknown"
                    values["outcome"] = "unknown"
            conditions = [
                column == values[column.name] for column in primary_key_columns
            ]
            existing = connection.execute(
                select(table).where(and_(*conditions))
            ).mappings().one_or_none()
            if existing is not None:
                conflicts = [
                    name
                    for name, value in values.items()
                    if _canonical_target_value(table.c[name], existing[name])
                    != _canonical_target_value(table.c[name], value)
                ]
                if conflicts:
                    names = ", ".join(sorted(conflicts))
                    raise ValueError(
                        f"Normalized target conflict in {table_name} at primary "
                        f"key {tuple(values[column.name] for column in primary_key_columns)} "
                        f"(columns: {names})."
                    )
                continue
            connection.execute(table.insert().values(**values))
            imported += 1
        counts[table_name] = imported

        if table_name == "catalog_tracks" and "track_sources" not in snapshot.tables:
            _backfill_legacy_track_sources(connection, snapshot)

        if table_name == "users":
            for user_id in sorted(user_ids):
                _ensure_user(connection, user_id)

    if "catalog_tracks" in snapshot.tables:
        _backfill_catalog_identifiers(
            connection,
            snapshot.tables.get("catalog_tracks", []),
        )

    for user_id in sorted(user_ids):
        _ensure_user(connection, user_id)
    return counts


def _verify_snapshot_catalog_identifiers(
    connection: Connection,
    snapshot: LegacySnapshot,
) -> int:
    legacy_track_ids = _snapshot_catalog_identifier_claims(snapshot)
    source_identifiers: dict[
        tuple[str, str],
        tuple[dict[str, Any], int | None],
    ] = {}
    normalizers = {
        "isrc": normalize_isrc,
        "musicbrainz_recording": normalize_musicbrainz_recording_id,
    }
    for row in snapshot.tables.get("catalog_track_identifiers", []):
        namespace = str(row["namespace"])
        value = str(row["normalized_value"])
        normalizer = normalizers.get(namespace)
        if normalizer is None or normalizer(value) != value:
            raise RuntimeError(
                "Migration verification found an invalid source recording identifier."
            )
        key = (namespace, value)
        if key in source_identifiers:
            raise RuntimeError(
                "Migration verification found duplicate source recording identifiers."
            )

        status = row["status"]
        if status == "confirmed":
            source_track_id = _validated_catalog_track_id(
                row.get("track_id")
            )
        elif status == "conflict":
            if row.get("track_id") is not None:
                raise RuntimeError(
                    "Migration verification found a conflicting identifier "
                    "with a Track assignment."
                )
            source_track_id = None
        else:
            raise RuntimeError(
                "Migration verification found an invalid source identifier status."
            )
        source_identifiers[key] = (row, source_track_id)

    expected_keys = set(legacy_track_ids) | set(source_identifiers)
    table = CatalogTrackIdentifier.__table__
    for key in expected_keys:
        target = connection.execute(
            select(table).where(
                table.c.namespace == key[0],
                table.c.normalized_value == key[1],
            )
        ).mappings().one_or_none()
        if target is None:
            raise RuntimeError(
                "Migration verification found a missing catalog recording identifier."
            )

        source_entry = source_identifiers.get(key)
        source = source_entry[0] if source_entry is not None else None
        source_track_id = source_entry[1] if source_entry is not None else None
        track_ids = legacy_track_ids.get(key, set())
        if (
            source is not None
            and source["status"] == "conflict"
            and len(track_ids) < 2
        ):
            raise RuntimeError(
                "Migration verification found a source conflict without "
                "multiple Track claims."
            )
        if (
            source is not None
            and source["status"] == "confirmed"
            and len(track_ids) > 1
        ):
            raise RuntimeError(
                "Migration verification found a confirmed identifier with "
                "multiple Track claims."
            )
        must_be_conflict = (
            len(track_ids) > 1
            or (
                source is not None
                and source["status"] == "confirmed"
                and bool(track_ids)
                and source_track_id not in track_ids
            )
        )
        if must_be_conflict:
            if target["status"] != "conflict" or target["track_id"] is not None:
                raise RuntimeError(
                    "Migration verification found an unresolved catalog "
                    "identifier conflict."
                )
            continue

        expected_track_id = (
            source_track_id
            if source is not None and source["status"] == "confirmed"
            else next(iter(track_ids), None)
        )
        if (
            target["status"] != "confirmed"
            or target["track_id"] != expected_track_id
        ):
            raise RuntimeError(
                "Migration verification found an incorrect catalog recording "
                "identifier mapping."
            )
    return len(expected_keys)


def _synchronize_postgresql_sequences(connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    for table in Base.metadata.sorted_tables:
        id_column = table.c.get("id")
        if id_column is None or not id_column.autoincrement:
            continue
        maximum = connection.execute(select(func.max(id_column))).scalar_one()
        if maximum is None:
            continue
        sequence_name = connection.execute(
            text("SELECT pg_get_serial_sequence(:table_name, 'id')"),
            {"table_name": table.fullname},
        ).scalar_one()
        if sequence_name is not None:
            connection.execute(
                text("SELECT setval(CAST(:sequence_name AS regclass), :maximum, true)"),
                {"sequence_name": sequence_name, "maximum": int(maximum)},
            )


def _verify_normalized_snapshot(
    connection: Connection,
    snapshot: LegacySnapshot,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table_name in NORMALIZED_IMPORT_ORDER:
        if table_name == "catalog_track_identifiers":
            if (
                table_name in snapshot.tables
                or "catalog_tracks" in snapshot.tables
            ):
                counts[table_name] = _verify_snapshot_catalog_identifiers(
                    connection,
                    snapshot,
                )
            continue
        if table_name not in snapshot.tables:
            continue
        target_table_name = SOURCE_TARGET_TABLES.get(table_name, table_name)
        table = Base.metadata.tables[target_table_name]
        source_column_names = set(snapshot.columns[table_name])
        import_column_names = source_column_names & set(table.c.keys())
        primary_key_columns = tuple(table.primary_key.columns)
        verified = 0
        for source_row in snapshot.tables[table_name]:
            values = {
                name: _coerce_target_value(table.c[name], source_row[name])
                for name in import_column_names
            }
            if table_name == "download_jobs":
                values.setdefault(
                    "source_hash",
                    source_hash(str(source_row["source_url"])),
                )
                values["status"], _ = _normalized_download_state(
                    source_row,
                    snapshot,
                )
            elif table_name == "download_delivery_attempts":
                source_job = next(
                    (
                        row
                        for row in snapshot.tables.get("download_jobs", [])
                        if int(row["id"]) == int(source_row["job_id"])
                    ),
                    None,
                )
                if (
                    source_job is not None
                    and source_job["status"] == "uploading"
                    and source_row["attempt_status"] == "sending"
                ):
                    values["attempt_status"] = "unknown"
                    values["outcome"] = "unknown"
            conditions = [
                column == values[column.name] for column in primary_key_columns
            ]
            target_row = connection.execute(
                select(table).where(and_(*conditions))
            ).mappings().one_or_none()
            if target_row is None:
                raise RuntimeError(
                    f"Migration verification failed for {table_name} primary key "
                    f"{tuple(values[column.name] for column in primary_key_columns)}."
                )
            conflicts = [
                name
                for name, value in values.items()
                if _canonical_target_value(table.c[name], target_row[name])
                != _canonical_target_value(table.c[name], value)
            ]
            if conflicts:
                names = ", ".join(sorted(conflicts))
                raise RuntimeError(
                    f"Migration verification found changed {table_name} data "
                    f"(columns: {names})."
                )
            verified += 1
        counts[table_name] = verified
    return counts


def _mapped_id(
    connection: Connection,
    source_key: str,
    entity_type: str,
    legacy_id: int,
) -> int | None:
    return connection.execute(
        select(LegacyImportMap.target_id).where(
            LegacyImportMap.source_key == source_key,
            LegacyImportMap.entity_type == entity_type,
            LegacyImportMap.legacy_id == legacy_id,
        )
    ).scalar_one_or_none()


def _record_mapping(
    connection: Connection,
    source_key: str,
    entity_type: str,
    legacy_id: int,
    target_id: int,
) -> None:
    connection.execute(
        LegacyImportMap.__table__.insert().values(
            source_key=source_key,
            entity_type=entity_type,
            legacy_id=legacy_id,
            target_id=target_id,
        )
    )


def _insert_id(connection: Connection, table: Any, values: dict[str, Any]) -> int:
    result = connection.execute(table.insert().values(**values))
    return int(result.inserted_primary_key[0])


def _ensure_user(
    connection: Connection,
    user_id: int,
    created_at: Any = None,
) -> None:
    exists = connection.execute(
        select(User.telegram_user_id).where(User.telegram_user_id == user_id)
    ).scalar_one_or_none()
    if exists is None:
        values: dict[str, Any] = {"telegram_user_id": user_id}
        if created_at is not None:
            values["created_at"] = _datetime(created_at)
        connection.execute(User.__table__.insert().values(**values))


def _ensure_preference(connection: Connection, row: dict[str, Any]) -> None:
    user_id = int(row["user_id"])
    delivery_mode = str(row["delivery_mode"])
    current = connection.execute(
        select(UserPreference.delivery_mode).where(UserPreference.user_id == user_id)
    ).scalar_one_or_none()
    if current is None:
        connection.execute(
            UserPreference.__table__.insert().values(
                user_id=user_id,
                delivery_mode=delivery_mode,
            )
        )
    elif current != delivery_mode:
        raise ValueError(
            f"Target user {user_id} already has a conflicting delivery preference."
        )


def _ensure_tag(connection: Connection, user_id: int, name: str, created_at: Any) -> int:
    tag_id = connection.execute(
        select(UserTag.id).where(
            UserTag.user_id == user_id,
            func.lower(UserTag.name) == name.lower(),
        )
    ).scalar_one_or_none()
    if tag_id is not None:
        return int(tag_id)
    values: dict[str, Any] = {"user_id": user_id, "name": name}
    if created_at is not None:
        values["created_at"] = _datetime(created_at)
    return _insert_id(connection, UserTag.__table__, values)


def _ensure_annotation(
    connection: Connection,
    table: Any,
    user_id: int,
    track_id: int,
    column_name: str,
    value: Any,
    *,
    preserve_existing: bool = False,
) -> None:
    if value is None:
        return
    target = table.c[column_name]
    current = connection.execute(
        select(target).where(
            table.c.user_id == user_id,
            table.c.track_id == track_id,
        )
    ).scalar_one_or_none()
    if current is None:
        connection.execute(
            table.insert().values(
                user_id=user_id,
                track_id=track_id,
                **{column_name: value},
            )
        )
    elif current != value and not preserve_existing:
        raise ValueError(
            f"Target annotation conflicts for owner {user_id}, track {track_id}."
        )


def _source_references(
    tables: dict[str, list[dict[str, Any]]],
    track: dict[str, Any],
) -> list[dict[str, Any]]:
    track_id = int(track["id"])
    references: dict[tuple[int, int], dict[str, Any]] = {}
    base = {
        "source_chat_id": int(track["source_chat_id"]),
        "source_message_id": int(track["source_message_id"]),
        "telegram_file_id": _value(track, "telegram_file_id"),
        "telegram_file_unique_id": _value(track, "file_unique_id"),
        "media_type": track["media_type"],
        "mime_type": _value(track, "mime_type"),
        "original_filename": _value(track, "original_filename"),
        "is_available": True,
        "created_at": _value(track, "added_at"),
        "last_verified_at": None,
    }
    base_key = (base["source_chat_id"], base["source_message_id"])
    references[base_key] = base

    for row in tables.get("telegram_message_references", []):
        if int(row["track_id"]) != track_id:
            continue
        reference = {
            "source_chat_id": int(row["source_chat_id"]),
            "source_message_id": int(row["source_message_id"]),
            "telegram_file_id": _value(row, "telegram_file_id"),
            "telegram_file_unique_id": _value(row, "telegram_file_unique_id")
            or _value(track, "file_unique_id"),
            "media_type": _value(row, "media_type", track["media_type"]),
            "mime_type": _value(row, "mime_type") or _value(track, "mime_type"),
            "original_filename": _value(row, "original_filename")
            or _value(track, "original_filename"),
            "is_available": bool(_value(row, "is_available", True)),
            "created_at": _value(row, "created_at", _value(track, "added_at")),
            "last_verified_at": _value(row, "last_verified_at"),
        }
        key = (reference["source_chat_id"], reference["source_message_id"])
        if key == base_key:
            reference["telegram_file_id"] = (
                reference["telegram_file_id"] or _value(track, "telegram_file_id")
            )
            reference["original_filename"] = (
                reference["original_filename"]
                or _value(track, "original_filename")
            )
        references[key] = reference
    return [references[key] for key in sorted(references)]


def _import_track(
    connection: Connection,
    source_key: str,
    row: dict[str, Any],
    user_id: int,
    references: list[dict[str, Any]],
    tag_ids: list[int],
    *,
    merge_existing: bool = False,
    normalized_track_ids: set[int] | None = None,
) -> int:
    legacy_id = int(row["id"])
    mapped_id = _mapped_id(connection, source_key, "track", legacy_id)
    if mapped_id is not None:
        return mapped_id
    if merge_existing:
        existing_track_id = _find_existing_legacy_track(
            connection,
            user_id,
            row,
            normalized_track_ids or set(),
        )
        if existing_track_id is not None:
            _merge_legacy_track_data(
                connection,
                source_key,
                legacy_id,
                row,
                user_id,
                existing_track_id,
                references,
                tag_ids,
            )
            return existing_track_id

    album_id = None
    release_title = _value(row, "release_title")
    if release_title and str(release_title).strip():
        album_id = _insert_id(
            connection,
            Album.__table__,
            {
                "title": str(release_title),
                "release_year": _value(row, "release_year"),
            },
        )

    track_id = _insert_id(
        connection,
        CatalogTrack.__table__,
        {
            "title": str(row["title"]),
            "album_id": album_id,
            "duration_seconds": _value(row, "duration_seconds"),
            "release_year": _value(row, "release_year"),
            "musicbrainz_recording_id": _value(row, "musicbrainz_recording_id"),
        },
    )
    performer = _value(row, "performer")
    if performer and str(performer).strip():
        artist_id = _insert_id(
            connection,
            Artist.__table__,
            {"name": str(performer)},
        )
        connection.execute(
            CatalogTrackArtist.__table__.insert().values(
                track_id=track_id,
                artist_id=artist_id,
                position=0,
            )
        )

    connection.execute(
        LibraryEntry.__table__.insert().values(
            user_id=user_id,
            track_id=track_id,
            added_at=_datetime(_value(row, "added_at")),
        )
    )
    rating = _value(row, "rating")
    _ensure_annotation(
        connection,
        UserTrackRating.__table__,
        user_id,
        track_id,
        "rating",
        int(rating) if rating is not None else None,
    )
    _ensure_annotation(
        connection,
        UserTrackNote.__table__,
        user_id,
        track_id,
        "note",
        _value(row, "note"),
    )

    for reference in references:
        connection.execute(
            TelegramSourceReference.__table__.insert().values(
                user_id=user_id,
                track_id=track_id,
                source_chat_id=reference["source_chat_id"],
                source_message_id=reference["source_message_id"],
                telegram_file_id=reference["telegram_file_id"],
                telegram_file_unique_id=reference["telegram_file_unique_id"],
                media_type=reference["media_type"],
                mime_type=reference["mime_type"],
                original_filename=reference["original_filename"],
                is_available=reference["is_available"],
                created_at=_datetime(reference["created_at"]),
                last_verified_at=_datetime(reference["last_verified_at"]),
            )
        )

    for tag_id in tag_ids:
        connection.execute(
            UserTrackTag.__table__.insert().values(
                user_id=user_id,
                track_id=track_id,
                tag_id=tag_id,
            )
        )

    _record_mapping(connection, source_key, "track", legacy_id, track_id)
    return track_id


def _find_existing_legacy_track(
    connection: Connection,
    user_id: int,
    row: dict[str, Any],
    normalized_track_ids: set[int],
) -> int | None:
    if not normalized_track_ids:
        return None
    reference_track_id = connection.execute(
        select(TelegramSourceReference.track_id).where(
            TelegramSourceReference.user_id == user_id,
            TelegramSourceReference.source_chat_id
            == int(row["source_chat_id"]),
            TelegramSourceReference.source_message_id
            == int(row["source_message_id"]),
            TelegramSourceReference.track_id.in_(normalized_track_ids),
        )
    ).scalar_one_or_none()
    if reference_track_id is not None:
        return int(reference_track_id)

    file_unique_id = _value(row, "file_unique_id")
    if file_unique_id:
        matching_track_ids = connection.execute(
            select(TelegramSourceReference.track_id)
            .where(
                TelegramSourceReference.user_id == user_id,
                TelegramSourceReference.telegram_file_unique_id == file_unique_id,
                TelegramSourceReference.track_id.in_(normalized_track_ids),
            )
            .distinct()
        ).scalars().all()
        if len(matching_track_ids) == 1:
            return int(matching_track_ids[0])

    recording_id = _value(row, "musicbrainz_recording_id")
    if recording_id:
        matching_track_ids = connection.execute(
            select(CatalogTrack.id)
            .join(LibraryEntry, LibraryEntry.track_id == CatalogTrack.id)
            .where(
                LibraryEntry.user_id == user_id,
                CatalogTrack.musicbrainz_recording_id == recording_id,
                CatalogTrack.id.in_(normalized_track_ids),
            )
            .distinct()
        ).scalars().all()
        if len(matching_track_ids) == 1:
            return int(matching_track_ids[0])
    return None


def _merge_legacy_track_data(
    connection: Connection,
    source_key: str,
    legacy_id: int,
    row: dict[str, Any],
    user_id: int,
    target_track_id: int,
    references: list[dict[str, Any]],
    tag_ids: list[int],
) -> None:
    library_entry = connection.execute(
        select(LibraryEntry.track_id).where(
            LibraryEntry.user_id == user_id,
            LibraryEntry.track_id == target_track_id,
        )
    ).first()
    if library_entry is None:
        connection.execute(
            LibraryEntry.__table__.insert().values(
                user_id=user_id,
                track_id=target_track_id,
                added_at=_datetime(_value(row, "added_at")),
            )
        )

    _ensure_annotation(
        connection,
        UserTrackRating.__table__,
        user_id,
        target_track_id,
        "rating",
        int(row["rating"]) if _value(row, "rating") is not None else None,
        preserve_existing=True,
    )
    _ensure_annotation(
        connection,
        UserTrackNote.__table__,
        user_id,
        target_track_id,
        "note",
        _value(row, "note"),
        preserve_existing=True,
    )

    for reference in references:
        existing_reference = connection.execute(
            select(TelegramSourceReference.track_id).where(
                TelegramSourceReference.user_id == user_id,
                TelegramSourceReference.source_chat_id
                == reference["source_chat_id"],
                TelegramSourceReference.source_message_id
                == reference["source_message_id"],
            )
        ).scalar_one_or_none()
        if existing_reference is not None:
            if int(existing_reference) != target_track_id:
                raise ValueError(
                    "A legacy Telegram source reference conflicts with existing "
                    "normalized ownership."
                )
            continue
        connection.execute(
            TelegramSourceReference.__table__.insert().values(
                user_id=user_id,
                track_id=target_track_id,
                telegram_file_id=reference["telegram_file_id"],
                telegram_file_unique_id=reference["telegram_file_unique_id"],
                source_chat_id=reference["source_chat_id"],
                source_message_id=reference["source_message_id"],
                media_type=reference["media_type"],
                mime_type=reference["mime_type"],
                original_filename=reference["original_filename"],
                is_available=reference["is_available"],
                created_at=_datetime(reference["created_at"]),
                last_verified_at=_datetime(reference["last_verified_at"]),
            )
        )

    for tag_id in tag_ids:
        existing_tag = connection.execute(
            select(UserTrackTag.track_id).where(
                UserTrackTag.user_id == user_id,
                UserTrackTag.track_id == target_track_id,
                UserTrackTag.tag_id == tag_id,
            )
        ).first()
        if existing_tag is None:
            connection.execute(
                UserTrackTag.__table__.insert().values(
                    user_id=user_id,
                    track_id=target_track_id,
                    tag_id=tag_id,
                )
            )

    _record_mapping(connection, source_key, "track", legacy_id, target_track_id)


def _link_unambiguous_archive_assets(
    connection: Connection,
    excluded_asset_ids: set[int] | None = None,
) -> None:
    candidates = (
        select(
            TelegramSourceReference.telegram_file_unique_id.label("file_unique_id"),
            func.min(TelegramSourceReference.track_id).label("track_id"),
        )
        .where(TelegramSourceReference.telegram_file_unique_id.is_not(None))
        .group_by(TelegramSourceReference.telegram_file_unique_id)
        .having(func.count(func.distinct(TelegramSourceReference.track_id)) == 1)
        .subquery()
    )
    statement = (
        select(ArchiveAsset.id, candidates.c.track_id)
        .join(
            candidates,
            candidates.c.file_unique_id == ArchiveAsset.telegram_file_unique_id,
        )
        .where(ArchiveAsset.track_id.is_(None))
    )
    if excluded_asset_ids:
        statement = statement.where(ArchiveAsset.id.not_in(excluded_asset_ids))
    assets = connection.execute(statement)
    for asset_id, track_id in assets:
        connection.execute(
            update(ArchiveAsset)
            .where(ArchiveAsset.id == asset_id, ArchiveAsset.track_id.is_(None))
            .values(track_id=track_id)
        )


def _import_legacy_archive_assets(
    connection: Connection,
    source_key: str,
    rows: list[dict[str, Any]],
) -> dict[str, int]:
    imported = 0
    reused = 0
    for row in rows:
        legacy_id = int(row["id"])
        target_id = _mapped_id(connection, source_key, "archive_asset", legacy_id)
        if target_id is not None:
            exists = connection.execute(
                select(ArchiveAsset.id).where(ArchiveAsset.id == target_id)
            ).scalar_one_or_none()
            if exists is None:
                raise ValueError(
                    f"Archive asset mapping {legacy_id} points to a missing target."
                )
            reused += 1
            continue

        archive_chat_id = int(row["archive_chat_id"])
        archive_message_id = int(row["archive_message_id"])
        file_unique_id = _value(row, "telegram_file_unique_id")
        existing_id = connection.execute(
            select(ArchiveAsset.id).where(
                ArchiveAsset.archive_chat_id == archive_chat_id,
                ArchiveAsset.archive_message_id == archive_message_id,
            )
        ).scalar_one_or_none()
        if existing_id is None and file_unique_id is not None:
            existing_id = connection.execute(
                select(ArchiveAsset.id).where(
                    ArchiveAsset.archive_chat_id == archive_chat_id,
                    ArchiveAsset.telegram_file_unique_id == str(file_unique_id),
                )
            ).scalar_one_or_none()

        values = {
            "archive_chat_id": archive_chat_id,
            "archive_message_id": archive_message_id,
            "telegram_file_id": _value(row, "telegram_file_id"),
            "telegram_file_unique_id": file_unique_id,
            "media_type": str(row["media_type"]),
            "original_filename": _value(row, "original_filename"),
            "is_available": bool(_value(row, "is_available", True)),
            "last_verified_at": _datetime(_value(row, "last_verified_at")),
            "created_at": _datetime(_value(row, "created_at")),
        }
        if existing_id is not None:
            current = connection.execute(
                select(ArchiveAsset.__table__).where(
                    ArchiveAsset.id == existing_id
                )
            ).mappings().one()
            for name, value in values.items():
                actual = current[name]
                if (
                    value is not None
                    and actual is not None
                    and _canonical_target_value(ArchiveAsset.__table__.c[name], value)
                    != _canonical_target_value(ArchiveAsset.__table__.c[name], actual)
                ):
                    raise ValueError(
                        "A legacy archive asset conflicts with an existing normalized "
                        f"asset at ({archive_chat_id}, {archive_message_id})."
                    )
            target_id = int(existing_id)
            reused += 1
        else:
            target_id = _insert_id(connection, ArchiveAsset.__table__, values)
            imported += 1

        _record_mapping(
            connection,
            source_key,
            "archive_asset",
            legacy_id,
            target_id,
        )
    return {"archive_assets_imported": imported, "archive_assets_reused": reused}


def _import_snapshot(
    connection: Connection,
    source_key: str,
    snapshot: LegacySnapshot,
    validated: dict[str, Any],
    fingerprint: str,
    *,
    merge_existing: bool = False,
) -> dict[str, int]:
    tables = snapshot.tables
    counts: defaultdict[str, int] = defaultdict(int)
    connection.execute(
        LegacyImportSource.__table__.insert().values(
            source_key=source_key,
            fingerprint=fingerprint,
            source_dialect=snapshot.dialect,
            sqlite_schema_version=snapshot.sqlite_schema_version,
        )
    )

    users_by_id = {
        int(row["telegram_user_id"]): row for row in tables.get("users", [])
    }
    for user_id in sorted(validated["user_ids"]):
        user = users_by_id.get(user_id, {})
        _ensure_user(connection, user_id, _value(user, "created_at"))
        counts["users_checked"] += 1

    for row in tables.get("user_settings", []):
        if merge_existing:
            existing_preference = connection.execute(
                select(UserPreference.user_id).where(
                    UserPreference.user_id == int(row["user_id"])
                )
            ).first()
            if existing_preference is not None:
                continue
        _ensure_preference(connection, row)
        counts["preferences_imported"] += 1

    tag_target_ids: dict[int, int] = {}
    for tag in tables.get("tags", []):
        legacy_tag_id = int(tag["id"])
        target_tag_id = _mapped_id(
            connection,
            source_key,
            "tag",
            legacy_tag_id,
        )
        if target_tag_id is None:
            target_tag_id = _ensure_tag(
                connection,
                int(tag["owner_user_id"]),
                str(tag["name"]),
                _value(tag, "created_at"),
            )
            _record_mapping(
                connection,
                source_key,
                "tag",
                legacy_tag_id,
                target_tag_id,
            )
            counts["tags_imported"] += 1
        tag_target_ids[legacy_tag_id] = target_tag_id

    for playlist in tables.get("playlists", []):
        legacy_id = int(playlist["id"])
        mapped_id = _mapped_id(connection, source_key, "playlist", legacy_id)
        if mapped_id is None:
            target_id = None
            if merge_existing:
                target_id = connection.execute(
                    select(UserPlaylist.id)
                    .where(
                        UserPlaylist.user_id == int(playlist["user_id"]),
                        func.lower(UserPlaylist.name)
                        == str(playlist["name"]).lower(),
                    )
                    .order_by(UserPlaylist.id)
                    .limit(1)
                ).scalar_one_or_none()
            if target_id is None:
                target_id = _insert_id(
                    connection,
                    UserPlaylist.__table__,
                    {
                        "user_id": int(playlist["user_id"]),
                        "name": str(playlist["name"]),
                        "created_at": _datetime(_value(playlist, "created_at")),
                    },
                )
                counts["playlists_imported"] += 1
            _record_mapping(connection, source_key, "playlist", legacy_id, target_id)

    tags_by_track: defaultdict[int, list[int]] = defaultdict(list)
    for association in tables.get("track_tags", []):
        track_id = int(association["track_id"])
        tag_id = int(association["tag_id"])
        tags_by_track[track_id].append(tag_target_ids[tag_id])

    track_playlist_positions: defaultdict[int, int] = defaultdict(int)
    normalized_track_ids = {
        int(row["id"]) for row in tables.get("catalog_tracks", [])
    }
    for track in tables.get("tracks", []):
        playlist = validated["playlists_by_id"][int(track["playlist_id"])]
        user_id = int(playlist["user_id"])
        target_playlist_id = _mapped_id(
            connection,
            source_key,
            "playlist",
            int(playlist["id"]),
        )
        if target_playlist_id is None:
            raise RuntimeError("Legacy playlist mapping was not created.")
        target_track_id = _import_track(
            connection,
            source_key,
            track,
            user_id,
            _source_references(tables, track),
            tags_by_track[int(track["id"])],
            merge_existing=merge_existing,
            normalized_track_ids=normalized_track_ids,
        )
        counts["tracks_imported"] += 1
        existing_item = None
        if merge_existing:
            existing_item = connection.execute(
                select(PlaylistItem.track_id).where(
                    PlaylistItem.playlist_id == target_playlist_id,
                    PlaylistItem.track_id == target_track_id,
                    PlaylistItem.user_id == user_id,
                )
            ).first()
        if existing_item is None:
            if merge_existing:
                position = connection.execute(
                    select(func.max(PlaylistItem.position)).where(
                        PlaylistItem.playlist_id == target_playlist_id,
                        PlaylistItem.user_id == user_id,
                    )
                ).scalar_one()
                position = 0 if position is None else int(position) + 1
            else:
                position = track_playlist_positions[target_playlist_id]
            connection.execute(
                PlaylistItem.__table__.insert().values(
                    playlist_id=target_playlist_id,
                    track_id=target_track_id,
                    user_id=user_id,
                    position=position,
                    added_at=_datetime(_value(track, "added_at")),
                )
            )
            track_playlist_positions[target_playlist_id] += 1

    for row in tables.get("metadata_only_tracks", []):
        legacy_id = int(row["id"])
        target_id = _mapped_id(connection, source_key, "metadata_track", legacy_id)
        if target_id is None and merge_existing:
            target_id = _find_existing_metadata_track(
                connection,
                row,
                normalized_track_ids,
            )
            if target_id is not None:
                user_id = int(row["owner_user_id"])
                existing_entry = connection.execute(
                    select(LibraryEntry.track_id).where(
                        LibraryEntry.user_id == user_id,
                        LibraryEntry.track_id == target_id,
                    )
                ).first()
                if existing_entry is None:
                    connection.execute(
                        LibraryEntry.__table__.insert().values(
                            user_id=user_id,
                            track_id=target_id,
                            added_at=_datetime(_value(row, "created_at")),
                        )
                    )
        if target_id is None:
            album_id = None
            release_title = _value(row, "release_title")
            if release_title and str(release_title).strip():
                album_id = _insert_id(
                    connection,
                    Album.__table__,
                    {
                        "title": str(release_title),
                        "release_year": _value(row, "release_year"),
                    },
                )
            target_id = _insert_id(
                connection,
                CatalogTrack.__table__,
                {
                    "title": str(row["title"]),
                    "album_id": album_id,
                    "release_year": _value(row, "release_year"),
                    "musicbrainz_recording_id": _value(
                        row, "musicbrainz_recording_id"
                    ),
                    "source_provider": "legacy_metadata",
                    "source_identifier": _value(row, "provider_url"),
                },
            )
            performer = _value(row, "performer")
            if performer and str(performer).strip():
                artist_id = _insert_id(
                    connection,
                    Artist.__table__,
                    {"name": str(performer)},
                )
                connection.execute(
                    CatalogTrackArtist.__table__.insert().values(
                        track_id=target_id,
                        artist_id=artist_id,
                        position=0,
                    )
                )
            user_id = int(row["owner_user_id"])
            connection.execute(
                LibraryEntry.__table__.insert().values(
                    user_id=user_id,
                    track_id=target_id,
                    added_at=_datetime(_value(row, "created_at")),
                )
            )
            counts["metadata_tracks_imported"] += 1
        _record_mapping(
            connection,
            source_key,
            "metadata_track",
            legacy_id,
            int(target_id),
        )

    counts.update(
        _import_legacy_archive_assets(
            connection,
            source_key,
            tables.get("telegram_archive_assets", []),
        )
    )
    _backfill_legacy_import_identities(connection, source_key)
    return dict(counts)


def _find_existing_metadata_track(
    connection: Connection,
    row: dict[str, Any],
    normalized_track_ids: set[int],
) -> int | None:
    if not normalized_track_ids:
        return None
    user_id = int(row["owner_user_id"])
    recording_id = _value(row, "musicbrainz_recording_id")
    provider_url = _value(row, "provider_url")
    conditions = []
    if recording_id:
        conditions.append(CatalogTrack.musicbrainz_recording_id == recording_id)
    if provider_url:
        conditions.append(CatalogTrack.source_identifier == provider_url)
    for condition in conditions:
        matching_track_ids = connection.execute(
            select(CatalogTrack.id)
            .join(LibraryEntry, LibraryEntry.track_id == CatalogTrack.id)
            .where(
                LibraryEntry.user_id == user_id,
                condition,
                CatalogTrack.id.in_(normalized_track_ids),
            )
            .distinct()
        ).scalars().all()
        if len(matching_track_ids) == 1:
            return int(matching_track_ids[0])
    return None


def _verify_import(
    connection: Connection,
    source_key: str,
    snapshot: LegacySnapshot,
    *,
    merge_existing: bool = False,
) -> dict[str, int]:
    if merge_existing:
        return _verify_merged_import(connection, source_key, snapshot)

    tables = snapshot.tables
    expected = {
        "playlist": len(tables.get("playlists", [])),
        "track": len(tables.get("tracks", [])),
        "metadata_track": len(tables.get("metadata_only_tracks", [])),
        "tag": len(tables.get("tags", [])),
    }
    mapping_counts: dict[str, int] = {}
    for entity_type, expected_count in expected.items():
        actual = connection.execute(
            select(func.count()).select_from(LegacyImportMap).where(
                LegacyImportMap.source_key == source_key,
                LegacyImportMap.entity_type == entity_type,
            )
        ).scalar_one()
        if actual != expected_count:
            raise RuntimeError(
                f"Post-import verification failed for {entity_type} mappings."
            )
        mapping_counts[f"{entity_type}_mappings"] = int(actual)

    track_map = {
        int(legacy_id): int(target_id)
        for legacy_id, target_id in connection.execute(
            select(LegacyImportMap.legacy_id, LegacyImportMap.target_id).where(
                LegacyImportMap.source_key == source_key,
                LegacyImportMap.entity_type == "track",
            )
        )
    }
    library_count = connection.execute(
        select(func.count())
        .select_from(LibraryEntry)
        .join(
            LegacyImportMap,
            LibraryEntry.track_id == LegacyImportMap.target_id,
        )
        .where(
            LegacyImportMap.source_key == source_key,
            LegacyImportMap.entity_type.in_(("track", "metadata_track")),
        )
    ).scalar_one()
    expected_library_count = expected["track"] + expected["metadata_track"]
    if library_count != expected_library_count:
        raise RuntimeError("Post-import verification failed for library entries.")

    track_count = connection.execute(
        select(func.count())
        .select_from(PlaylistItem)
        .join(
            LegacyImportMap,
            PlaylistItem.playlist_id == LegacyImportMap.target_id,
        )
        .where(
            LegacyImportMap.source_key == source_key,
            LegacyImportMap.entity_type == "playlist",
        )
    ).scalar_one()
    if track_count != len(tables.get("tracks", [])):
        raise RuntimeError("Post-import verification failed for playlist membership.")

    association_count = connection.execute(
        select(func.count())
        .select_from(UserTrackTag)
        .join(
            LegacyImportMap,
            UserTrackTag.track_id == LegacyImportMap.target_id,
        )
        .where(
            LegacyImportMap.source_key == source_key,
            LegacyImportMap.entity_type == "track",
        )
    ).scalar_one()
    expected_association_count = len(tables.get("track_tags", []))
    if association_count != expected_association_count:
        raise RuntimeError("Post-import verification failed for personal tags.")

    playlist_target_ids = {
        int(legacy_id): int(target_id)
        for legacy_id, target_id in connection.execute(
            select(LegacyImportMap.legacy_id, LegacyImportMap.target_id).where(
                LegacyImportMap.source_key == source_key,
                LegacyImportMap.entity_type == "playlist",
            )
        )
    }
    tracks_by_playlist: defaultdict[int, list[dict[str, Any]]] = defaultdict(list)
    for track in tables.get("tracks", []):
        tracks_by_playlist[int(track["playlist_id"])].append(track)
    for playlist_id, tracks in tracks_by_playlist.items():
        expected_track_ids = [
            track_map[int(track["id"])]
            for track in sorted(tracks, key=lambda row: int(row["id"]))
        ]
        actual_track_ids = list(
            connection.execute(
                select(PlaylistItem.track_id)
                .where(
                    PlaylistItem.playlist_id
                    == playlist_target_ids[playlist_id]
                )
                .order_by(PlaylistItem.position)
            ).scalars()
        )
        if actual_track_ids != expected_track_ids:
            raise RuntimeError("Post-import verification failed for playlist order.")

    reference_count = connection.execute(
        select(func.count())
        .select_from(TelegramSourceReference)
        .join(
            LegacyImportMap,
            TelegramSourceReference.track_id == LegacyImportMap.target_id,
        )
        .where(
            LegacyImportMap.source_key == source_key,
            LegacyImportMap.entity_type == "track",
        )
    ).scalar_one()
    expected_reference_count = sum(
        len(_source_references(tables, row))
        for row in tables.get("tracks", [])
    )
    if reference_count != expected_reference_count:
        raise RuntimeError("Post-import verification failed for Telegram references.")

    if connection.dialect.name == "sqlite":
        violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        if violations:
            raise RuntimeError("Post-import verification found foreign-key violations.")

    mapping_counts["library_entries"] = int(library_count)
    mapping_counts["playlist_items"] = int(track_count)
    mapping_counts["source_references"] = int(reference_count)
    return mapping_counts


def _verify_merged_import(
    connection: Connection,
    source_key: str,
    snapshot: LegacySnapshot,
) -> dict[str, int]:
    tables = snapshot.tables
    expected_counts = {
        "playlist": len(tables.get("playlists", [])),
        "track": len(tables.get("tracks", [])),
        "metadata_track": len(tables.get("metadata_only_tracks", [])),
        "tag": len(tables.get("tags", [])),
        "archive_asset": len(tables.get("telegram_archive_assets", [])),
    }
    mapping_counts: dict[str, int] = {}
    mappings: dict[str, dict[int, int]] = {}
    for entity_type, expected_count in expected_counts.items():
        rows = connection.execute(
            select(LegacyImportMap.legacy_id, LegacyImportMap.target_id).where(
                LegacyImportMap.source_key == source_key,
                LegacyImportMap.entity_type == entity_type,
            )
        ).all()
        if len(rows) != expected_count:
            raise RuntimeError(
                f"Post-import verification failed for {entity_type} mappings."
            )
        mappings[entity_type] = {
            int(legacy_id): int(target_id) for legacy_id, target_id in rows
        }
        mapping_counts[f"{entity_type}_mappings"] = len(rows)

    playlists_by_id = {
        int(row["id"]): row for row in tables.get("playlists", [])
    }
    expected_library_entries: set[tuple[int, int]] = set()
    expected_memberships: set[tuple[int, int, int]] = set()
    expected_references: set[tuple[int, int, int, int]] = set()
    legacy_tracks_by_playlist: defaultdict[int, list[int]] = defaultdict(list)
    for track in tables.get("tracks", []):
        playlist = playlists_by_id[int(track["playlist_id"])]
        user_id = int(playlist["user_id"])
        track_id = mappings["track"][int(track["id"])]
        playlist_id = mappings["playlist"][int(playlist["id"])]
        legacy_tracks_by_playlist[int(playlist["id"])].append(track_id)
        if connection.execute(
            select(LibraryEntry.track_id).where(
                LibraryEntry.user_id == user_id,
                LibraryEntry.track_id == track_id,
            )
        ).first() is None:
            raise RuntimeError("Post-import verification failed for library entries.")
        expected_library_entries.add((user_id, track_id))
        if connection.execute(
            select(PlaylistItem.track_id).where(
                PlaylistItem.user_id == user_id,
                PlaylistItem.playlist_id == playlist_id,
                PlaylistItem.track_id == track_id,
            )
        ).first() is None:
            raise RuntimeError("Post-import verification failed for playlist membership.")
        expected_memberships.add((user_id, playlist_id, track_id))
        for reference in _source_references(tables, track):
            reference_key = (
                user_id,
                track_id,
                reference["source_chat_id"],
                reference["source_message_id"],
            )
            expected_references.add(reference_key)
            if connection.execute(
                select(TelegramSourceReference.id).where(
                    TelegramSourceReference.user_id == user_id,
                    TelegramSourceReference.track_id == track_id,
                    TelegramSourceReference.source_chat_id
                    == reference["source_chat_id"],
                    TelegramSourceReference.source_message_id
                    == reference["source_message_id"],
                )
            ).first() is None:
                raise RuntimeError(
                    "Post-import verification failed for Telegram references."
                )

    for legacy_playlist_id, expected_track_ids in legacy_tracks_by_playlist.items():
        target_playlist_id = mappings["playlist"][legacy_playlist_id]
        expected_set = set(expected_track_ids)
        actual_order = list(
            connection.execute(
                select(PlaylistItem.track_id)
                .where(PlaylistItem.playlist_id == target_playlist_id)
                .order_by(PlaylistItem.position)
            ).scalars()
        )
        actual_legacy_order = [
            track_id for track_id in actual_order if track_id in expected_set
        ]
        if actual_legacy_order != expected_track_ids:
            raise RuntimeError(
                "Post-import verification failed for legacy playlist ordering."
            )

    annotation_conflicts = {"rating": 0, "note": 0}
    for track in tables.get("tracks", []):
        playlist = playlists_by_id[int(track["playlist_id"])]
        user_id = int(playlist["user_id"])
        track_id = mappings["track"][int(track["id"])]
        expected_rating = _value(track, "rating")
        if expected_rating is not None:
            actual_rating = connection.execute(
                select(UserTrackRating.rating).where(
                    UserTrackRating.user_id == user_id,
                    UserTrackRating.track_id == track_id,
                )
            ).scalar_one_or_none()
            if actual_rating != int(expected_rating):
                annotation_conflicts["rating"] += 1
        expected_note = _value(track, "note")
        if expected_note is not None:
            actual_note = connection.execute(
                select(UserTrackNote.note).where(
                    UserTrackNote.user_id == user_id,
                    UserTrackNote.track_id == track_id,
                )
            ).scalar_one_or_none()
            if actual_note != expected_note:
                annotation_conflicts["note"] += 1

    tags_by_track: defaultdict[int, list[int]] = defaultdict(list)
    for association in tables.get("track_tags", []):
        tags_by_track[int(association["track_id"])].append(
            mappings["tag"][int(association["tag_id"])]
        )
    expected_tag_associations: set[tuple[int, int, int]] = set()
    for track in tables.get("tracks", []):
        playlist = playlists_by_id[int(track["playlist_id"])]
        user_id = int(playlist["user_id"])
        track_id = mappings["track"][int(track["id"])]
        for tag_id in tags_by_track[int(track["id"])]:
            association = (user_id, track_id, tag_id)
            expected_tag_associations.add(association)
            if connection.execute(
                select(UserTrackTag.track_id).where(
                    UserTrackTag.user_id == user_id,
                    UserTrackTag.track_id == track_id,
                    UserTrackTag.tag_id == tag_id,
                )
            ).first() is None:
                raise RuntimeError("Post-import verification failed for personal tags.")

    for row in tables.get("metadata_only_tracks", []):
        user_id = int(row["owner_user_id"])
        track_id = mappings["metadata_track"][int(row["id"])]
        if connection.execute(
            select(LibraryEntry.track_id).where(
                LibraryEntry.user_id == user_id,
                LibraryEntry.track_id == track_id,
            )
        ).first() is None:
            raise RuntimeError(
                "Post-import verification failed for metadata-only library entries."
            )
        expected_library_entries.add((user_id, track_id))

    for row in tables.get("telegram_archive_assets", []):
        target_id = mappings["archive_asset"][int(row["id"])]
        target = connection.execute(
            select(ArchiveAsset.__table__).where(ArchiveAsset.id == target_id)
        ).mappings().one_or_none()
        if target is None:
            raise RuntimeError(
                "Post-import verification failed for legacy archive assets."
            )
        expected = {
            "archive_chat_id": int(row["archive_chat_id"]),
            "archive_message_id": int(row["archive_message_id"]),
            "telegram_file_id": _value(row, "telegram_file_id"),
            "telegram_file_unique_id": _value(row, "telegram_file_unique_id"),
            "media_type": str(row["media_type"]),
            "original_filename": _value(row, "original_filename"),
            "is_available": bool(_value(row, "is_available", True)),
            "last_verified_at": _datetime(_value(row, "last_verified_at")),
            "created_at": _datetime(_value(row, "created_at")),
        }
        for name, value in expected.items():
            if _canonical_target_value(ArchiveAsset.__table__.c[name], target[name]) != (
                _canonical_target_value(ArchiveAsset.__table__.c[name], value)
            ):
                raise RuntimeError(
                    "Post-import verification found changed legacy archive asset data."
                )

    if connection.dialect.name == "sqlite":
        violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        if violations:
            raise RuntimeError("Post-import verification found foreign-key violations.")

    mapping_counts["library_entries"] = len(expected_library_entries)
    mapping_counts["playlist_items"] = len(expected_memberships)
    mapping_counts["source_references"] = len(expected_references)
    mapping_counts["tag_associations"] = len(expected_tag_associations)
    mapping_counts["archive_assets"] = len(tables.get("telegram_archive_assets", []))
    mapping_counts["legacy_annotation_conflicts"] = annotation_conflicts
    return mapping_counts


def _verify_complete_snapshot(
    connection: Connection,
    source_key: str,
    snapshot: LegacySnapshot,
) -> dict[str, Any]:
    normalized_counts = _verify_normalized_snapshot(connection, snapshot)
    legacy_counts = _verify_merged_import(connection, source_key, snapshot)
    violations = []
    if connection.dialect.name == "sqlite":
        violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    elif connection.dialect.name == "postgresql":
        connection.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    if violations:
        raise RuntimeError(
            "Migration verification found foreign-key violations: "
            f"{len(violations)}."
        )
    return {
        "normalized_tables": normalized_counts,
        "normalized_rows": sum(normalized_counts.values()),
        "legacy_entities": legacy_counts,
    }


def run_legacy_backfill(
    source_url: str,
    target_url: str,
    source_key: str,
    *,
    apply: bool = False,
    merge_existing: bool = False,
    verify_only: bool = False,
) -> dict[str, Any]:
    if (
        not source_key.strip()
        or source_key != source_key.strip()
        or len(source_key) > 128
    ):
        raise ValueError("source_key must contain 1 to 128 characters.")
    snapshot = read_legacy_snapshot(source_url)
    validated = _validate_snapshot(snapshot)
    normalized_user_ids = _validate_normalized_snapshot(snapshot)
    _validate_target_string_lengths(snapshot)
    validated["user_ids"].update(normalized_user_ids)
    fingerprint = _fingerprint(snapshot)
    engine = create_database_engine(target_url, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            _ensure_target_schema(connection)
            if connection.dialect.name == "postgresql" and (apply or verify_only):
                connection.execute(
                    text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtextextended('tuneshelf-full-snapshot-migration', 0))"
                    )
                )
            existing = _target_source_record(connection, source_key)
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    transaction.rollback()
                    raise ValueError(
                        "The source changed after its first import. Use a new source key "
                        "only after reviewing target conflicts."
                    )
                if verify_only:
                    try:
                        verification = _verify_complete_snapshot(
                            connection,
                            source_key,
                            snapshot,
                        )
                        transaction.rollback()
                    except Exception:
                        transaction.rollback()
                        raise
                    return {
                        "status": "verified",
                        "source_key": source_key,
                        "source_dialect": snapshot.dialect,
                        "fingerprint": fingerprint,
                        "counts": verification,
                    }
                try:
                    verification = _verify_complete_snapshot(
                        connection,
                        source_key,
                        snapshot,
                    )
                    transaction.rollback()
                except Exception:
                    transaction.rollback()
                    raise
                return {
                    "status": "already_imported",
                    "source_key": source_key,
                    "source_dialect": snapshot.dialect,
                    "fingerprint": fingerprint,
                    "apply": apply,
                    "counts": {"verified": verification},
                }

            if verify_only:
                transaction.rollback()
                raise ValueError(
                    f"No completed migration exists for source_key {source_key!r}."
                )

            if not apply:
                if not merge_existing:
                    _ensure_empty_target(connection)
                transaction.rollback()
                return {
                    "status": "dry_run",
                    "source_key": source_key,
                    "source_dialect": snapshot.dialect,
                    "sqlite_schema_version": snapshot.sqlite_schema_version,
                    "fingerprint": fingerprint,
                    "apply": False,
                    "counts": {
                        "users": len(validated["user_ids"]),
                        "tables": {
                            table_name: len(rows)
                            for table_name, rows in sorted(snapshot.tables.items())
                        },
                        "playlists": len(snapshot.tables.get("playlists", [])),
                        "tracks": len(snapshot.tables.get("tracks", [])),
                        "metadata_tracks": len(
                            snapshot.tables.get("metadata_only_tracks", [])
                        ),
                        "source_references": sum(
                            len(_source_references(snapshot.tables, row))
                            for row in snapshot.tables.get("tracks", [])
                        ),
                        "pending_tracks": len(
                            snapshot.tables.get("pending_tracks", [])
                        ),
                        "user_states": len(snapshot.tables.get("user_states", [])),
                        "download_jobs": len(
                            snapshot.tables.get("download_jobs", [])
                        ),
                    },
                }

            try:
                if not merge_existing:
                    _ensure_empty_target(connection)
                normalized_counts = _copy_normalized_snapshot(
                    connection,
                    snapshot,
                    source_key,
                    validated["user_ids"],
                )
                _synchronize_postgresql_sequences(connection)
                counts = _import_snapshot(
                    connection,
                    source_key,
                    snapshot,
                    validated,
                    fingerprint,
                    merge_existing=True,
                )
                imported_archive_ids = {
                    int(row["id"])
                    for row in snapshot.tables.get("archive_assets", [])
                }
                imported_archive_ids.update(
                    int(target_id)
                    for target_id in connection.execute(
                        select(LegacyImportMap.target_id).where(
                            LegacyImportMap.source_key == source_key,
                            LegacyImportMap.entity_type == "archive_asset",
                        )
                    ).scalars()
                )
                _link_unambiguous_archive_assets(
                    connection,
                    excluded_asset_ids=imported_archive_ids,
                )
                _synchronize_postgresql_sequences(connection)
                counts["normalized"] = normalized_counts
                counts["verified"] = _verify_complete_snapshot(
                    connection,
                    source_key,
                    snapshot,
                )
                transaction.commit()
            except Exception:
                transaction.rollback()
                raise
            return {
                "status": "applied",
                "source_key": source_key,
                "source_dialect": snapshot.dialect,
                "sqlite_schema_version": snapshot.sqlite_schema_version,
                "fingerprint": fingerprint,
                "apply": True,
                "counts": counts,
            }
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate a complete TuneShelf SQLite snapshot to PostgreSQL."
    )
    parser.add_argument(
        "--source-key",
        required=True,
        help="Stable non-secret label used to make this import repeatable.",
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--apply",
        action="store_true",
        help="Commit the validated migration in one target transaction.",
    )
    operation.add_argument(
        "--verify",
        action="store_true",
        help="Verify an existing migration without changing either database.",
    )
    arguments = parser.parse_args()
    source_url = os.environ.get("LEGACY_DATABASE_URL", "").strip()
    target_url = os.environ.get("DATABASE_URL", "").strip()
    if not source_url or not target_url:
        raise SystemExit("Set LEGACY_DATABASE_URL and DATABASE_URL.")
    print(
        json.dumps(
            run_legacy_backfill(
                source_url,
                target_url,
                arguments.source_key,
                apply=arguments.apply,
                verify_only=arguments.verify,
            ),
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
