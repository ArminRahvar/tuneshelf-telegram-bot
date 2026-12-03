from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    column,
    false,
    func,
    true,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


ID_TYPE = BigInteger().with_variant(Integer(), "sqlite")


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    telegram_user_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class PendingTrack(Base):
    __tablename__ = "pending_track_submissions"
    __table_args__ = (
        CheckConstraint(
            "source_message_id > 0",
            name="ck_pending_track_source_message_id",
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="ck_pending_track_duration",
        ),
        CheckConstraint(
            "release_year IS NULL OR release_year BETWEEN 1000 AND 9999",
            name="ck_pending_track_release_year",
        ),
    )

    user_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("users.telegram_user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_chat_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    source_message_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    performer: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(Text, nullable=False)
    file_unique_id: Mapped[str | None] = mapped_column(Text)
    release_title: Mapped[str | None] = mapped_column(Text)
    musicbrainz_recording_id: Mapped[str | None] = mapped_column(Text)
    telegram_file_id: Mapped[str | None] = mapped_column(Text)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    mime_type: Mapped[str | None] = mapped_column(Text)
    original_filename: Mapped[str | None] = mapped_column(Text)
    release_year: Mapped[int | None] = mapped_column(Integer)


class UserState(Base):
    __tablename__ = "user_interaction_states"

    user_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("users.telegram_user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    action: Mapped[str] = mapped_column(Text, nullable=False)


class Artist(Base):
    __tablename__ = "artists"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="ck_artists_name_nonempty"),
        Index("ix_artists_name_lower", func.lower(column("name"))),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    musicbrainz_artist_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class Album(Base):
    __tablename__ = "albums"
    __table_args__ = (
        CheckConstraint("length(trim(title)) > 0", name="ck_albums_title_nonempty"),
        CheckConstraint(
            "release_year IS NULL OR release_year BETWEEN 1000 AND 9999",
            name="ck_albums_release_year",
        ),
        Index("ix_albums_musicbrainz_release_id", "musicbrainz_release_id"),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    release_year: Mapped[int | None] = mapped_column(Integer)
    musicbrainz_release_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class Genre(Base):
    __tablename__ = "genres"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="ck_genres_name_nonempty"),
        Index("ix_genres_name_lower", func.lower(column("name"))),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    parent_genre_id: Mapped[int | None] = mapped_column(
        ID_TYPE, ForeignKey("genres.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class CatalogTrack(Base):
    __tablename__ = "catalog_tracks"
    __table_args__ = (
        CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_catalog_tracks_title_nonempty",
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="ck_catalog_tracks_duration",
        ),
        CheckConstraint(
            "release_year IS NULL OR release_year BETWEEN 1000 AND 9999",
            name="ck_catalog_tracks_release_year",
        ),
        Index("ix_catalog_tracks_isrc", "isrc"),
        Index("ix_catalog_tracks_musicbrainz_recording_id", "musicbrainz_recording_id"),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    album_id: Mapped[int | None] = mapped_column(
        ID_TYPE, ForeignKey("albums.id", ondelete="SET NULL")
    )
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    release_date: Mapped[date | None] = mapped_column(Date)
    release_year: Mapped[int | None] = mapped_column(Integer)
    isrc: Mapped[str | None] = mapped_column(String(12))
    musicbrainz_recording_id: Mapped[str | None] = mapped_column(String(36))
    cover_art_url: Mapped[str | None] = mapped_column(String(2048))
    source_provider: Mapped[str | None] = mapped_column(String(64))
    source_identifier: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class CatalogTrackIdentifier(Base):
    __tablename__ = "catalog_track_identifiers"
    __table_args__ = (
        UniqueConstraint(
            "namespace",
            "normalized_value",
            name="uq_catalog_track_identifier",
        ),
        CheckConstraint(
            "namespace IN ('isrc', 'musicbrainz_recording')",
            name="ck_catalog_track_identifier_namespace",
        ),
        CheckConstraint(
            "status IN ('confirmed', 'conflict')",
            name="ck_catalog_track_identifier_status",
        ),
        CheckConstraint(
            "(status = 'confirmed' AND track_id IS NOT NULL) OR "
            "(status = 'conflict' AND track_id IS NULL)",
            name="ck_catalog_track_identifier_mapping",
        ),
        CheckConstraint(
            "length(trim(normalized_value)) > 0",
            name="ck_catalog_track_identifier_value",
        ),
        Index("ix_catalog_track_identifiers_track", "track_id"),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    namespace: Mapped[str] = mapped_column(String(32), nullable=False)
    normalized_value: Mapped[str] = mapped_column(String(64), nullable=False)
    track_id: Mapped[int | None] = mapped_column(
        ID_TYPE, ForeignKey("catalog_tracks.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class TrackSource(Base):
    __tablename__ = "track_sources"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "resource_type",
            "canonical_identifier",
            name="uq_track_source_identity",
        ),
        CheckConstraint(
            "mapping_status IN ('unmapped', 'confirmed', 'conflict')",
            name="ck_track_source_mapping_status",
        ),
        CheckConstraint(
            "length(trim(provider)) > 0 AND length(trim(resource_type)) > 0 "
            "AND length(trim(canonical_identifier)) > 0",
            name="ck_track_source_identity_nonempty",
        ),
        Index("ix_track_sources_track", "track_id"),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    track_id: Mapped[int | None] = mapped_column(
        ID_TYPE, ForeignKey("catalog_tracks.id", ondelete="SET NULL")
    )
    mapping_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="unmapped"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class CatalogTrackArtist(Base):
    __tablename__ = "catalog_track_artists"
    __table_args__ = (
        CheckConstraint("position >= 0", name="ck_track_artist_position"),
        UniqueConstraint("track_id", "position", name="uq_track_artist_position"),
    )

    track_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("catalog_tracks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    artist_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("artists.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class CatalogTrackGenre(Base):
    __tablename__ = "catalog_track_genres"

    track_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("catalog_tracks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    genre_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("genres.id", ondelete="RESTRICT"),
        primary_key=True,
    )


class ArchiveAsset(Base):
    __tablename__ = "archive_assets"
    __table_args__ = (
        UniqueConstraint(
            "archive_chat_id",
            "archive_message_id",
            name="uq_archive_asset_message",
        ),
        UniqueConstraint(
            "archive_chat_id",
            "telegram_file_unique_id",
            name="uq_archive_asset_file",
        ),
        CheckConstraint(
            "archive_message_id > 0",
            name="ck_archive_asset_message_id",
        ),
        Index("ix_archive_assets_track_available", "track_id", "is_available"),
        Index("ix_archive_assets_file_unique_id", "telegram_file_unique_id"),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    track_id: Mapped[int | None] = mapped_column(
        ID_TYPE,
        ForeignKey("catalog_tracks.id", ondelete="SET NULL"),
        nullable=True,
    )
    archive_chat_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    archive_message_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    telegram_file_id: Mapped[str | None] = mapped_column(Text)
    telegram_file_unique_id: Mapped[str | None] = mapped_column(Text)
    original_filename: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    is_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=true()
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class LibraryEntry(Base):
    __tablename__ = "library_entries"

    user_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("users.telegram_user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    track_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("catalog_tracks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class TelegramSourceReference(Base):
    __tablename__ = "telegram_source_references"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "track_id"],
            ["library_entries.user_id", "library_entries.track_id"],
            ondelete="CASCADE",
            name="fk_source_reference_library_entry",
        ),
        UniqueConstraint(
            "user_id",
            "track_id",
            "source_chat_id",
            "source_message_id",
            name="uq_source_reference_message",
        ),
        CheckConstraint(
            "source_message_id > 0",
            name="ck_source_reference_message_id",
        ),
        Index(
            "ix_source_references_file_unique_id",
            "telegram_file_unique_id",
        ),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    track_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    source_chat_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    source_message_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    telegram_file_id: Mapped[str | None] = mapped_column(Text)
    telegram_file_unique_id: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(255))
    original_filename: Mapped[str | None] = mapped_column(Text)
    is_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=true()
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class UserPlaylist(Base):
    __tablename__ = "user_playlists"
    __table_args__ = (
        CheckConstraint(
            "length(trim(name)) BETWEEN 1 AND 64",
            name="ck_user_playlist_name_length",
        ),
        UniqueConstraint("id", "user_id", name="uq_user_playlist_id_owner"),
        Index(
            "uq_user_playlist_name_lower",
            "user_id",
            func.lower(column("name")),
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("users.telegram_user_id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class PlaylistItem(Base):
    __tablename__ = "playlist_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["playlist_id", "user_id"],
            ["user_playlists.id", "user_playlists.user_id"],
            ondelete="CASCADE",
            name="fk_playlist_item_playlist_owner",
        ),
        ForeignKeyConstraint(
            ["user_id", "track_id"],
            ["library_entries.user_id", "library_entries.track_id"],
            ondelete="CASCADE",
            name="fk_playlist_item_library_entry",
        ),
        UniqueConstraint(
            "playlist_id",
            "position",
            name="uq_playlist_item_position",
        ),
        CheckConstraint("position >= 0", name="ck_playlist_item_position"),
    )

    playlist_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    track_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    user_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class UserTrackNote(Base):
    __tablename__ = "user_track_notes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "track_id"],
            ["library_entries.user_id", "library_entries.track_id"],
            ondelete="CASCADE",
            name="fk_user_track_note_library_entry",
        ),
        CheckConstraint("length(note) <= 1000", name="ck_user_track_note_length"),
    )

    user_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    track_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class UserTrackMetadata(Base):
    __tablename__ = "user_track_metadata"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "track_id"],
            ["library_entries.user_id", "library_entries.track_id"],
            ondelete="CASCADE",
            name="fk_user_track_metadata_library_entry",
        ),
        CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_user_track_metadata_title_nonempty",
        ),
    )

    user_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    track_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    performer: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class UserTrackRating(Base):
    __tablename__ = "user_track_ratings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "track_id"],
            ["library_entries.user_id", "library_entries.track_id"],
            ondelete="CASCADE",
            name="fk_user_track_rating_library_entry",
        ),
        CheckConstraint("rating BETWEEN 1 AND 5", name="ck_user_track_rating_range"),
    )

    user_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    track_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class UserTag(Base):
    __tablename__ = "user_tags"
    __table_args__ = (
        CheckConstraint(
            "length(trim(name)) BETWEEN 1 AND 32",
            name="ck_user_tag_name_length",
        ),
        UniqueConstraint("id", "user_id", name="uq_user_tag_id_owner"),
        Index(
            "uq_user_tag_name_lower",
            "user_id",
            func.lower(column("name")),
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("users.telegram_user_id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class UserTrackTag(Base):
    __tablename__ = "user_track_tags"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "track_id"],
            ["library_entries.user_id", "library_entries.track_id"],
            ondelete="CASCADE",
            name="fk_user_track_tag_library_entry",
        ),
        ForeignKeyConstraint(
            ["tag_id", "user_id"],
            ["user_tags.id", "user_tags.user_id"],
            ondelete="CASCADE",
            name="fk_user_track_tag_tag_owner",
        ),
    )

    user_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    track_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    tag_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)


class UserPreference(Base):
    __tablename__ = "user_preferences"
    __table_args__ = (
        CheckConstraint(
            "delivery_mode IN ('copy', 'forward')",
            name="ck_user_preference_delivery_mode",
        ),
    )

    user_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("users.telegram_user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    delivery_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    shared_archive_consent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )


class DownloadJob(Base):
    __tablename__ = "download_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'converting', 'uploading', "
            "'delivery_unknown', 'completed', 'failed', 'cancelled')",
            name="ck_download_jobs_status",
        ),
        CheckConstraint(
            "progress BETWEEN 0 AND 100",
            name="ck_download_jobs_progress",
        ),
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_download_jobs_attempt_count",
        ),
        Index("ix_download_jobs_status_created", "status", "created_at"),
        Index("ix_download_jobs_user_status", "user_id", "status"),
        Index("ix_download_jobs_batch", "batch_id"),
        Index(
            "uq_download_jobs_active_source",
            "user_id",
            "source_hash",
            unique=True,
            sqlite_where=text(
                "status IN ('pending', 'processing', 'converting', "
                "'uploading', 'delivery_unknown')"
            ),
            postgresql_where=text(
                "status IN ('pending', 'processing', 'converting', "
                "'uploading', 'delivery_unknown')"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ID_TYPE,
        ForeignKey("users.telegram_user_id", ondelete="CASCADE"),
        nullable=False,
    )
    track_id: Mapped[int | None] = mapped_column(
        ID_TYPE,
        ForeignKey("catalog_tracks.id", ondelete="SET NULL"),
    )
    batch_id: Mapped[str | None] = mapped_column(String(64))
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="pending",
        server_default="pending",
    )
    progress: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    error: Mapped[str | None] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_of_job_id: Mapped[int | None] = mapped_column(
        ID_TYPE, ForeignKey("download_jobs.id", ondelete="SET NULL")
    )
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution: Mapped[str | None] = mapped_column(String(32))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class DownloadDeliveryAttempt(Base):
    __tablename__ = "download_delivery_attempts"
    __table_args__ = (
        UniqueConstraint("job_id", "attempt_number", name="uq_delivery_attempt_number"),
        UniqueConstraint(
            "recipient_chat_id",
            "telegram_message_id",
            name="uq_delivery_chat_message",
        ),
        CheckConstraint("attempt_number > 0", name="ck_delivery_attempt_number"),
        CheckConstraint(
            "attempt_status IN ('sending', 'receipt_persisted', 'rejected', "
            "'unknown', 'user_confirmed', 'resend_authorized', 'registered')",
            name="ck_delivery_attempt_status",
        ),
        CheckConstraint(
            "outcome IN ('unknown', 'confirmed', 'rejected')",
            name="ck_delivery_attempt_outcome",
        ),
    )

    id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        ID_TYPE, ForeignKey("download_jobs.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ID_TYPE, ForeignKey("users.telegram_user_id", ondelete="CASCADE"), nullable=False
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    recipient_chat_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    telegram_message_id: Mapped[int | None] = mapped_column(ID_TYPE)
    telegram_file_id: Mapped[str | None] = mapped_column(Text)
    telegram_file_unique_id: Mapped[str | None] = mapped_column(Text)
    mime_type: Mapped[str | None] = mapped_column(String(255))
    original_filename: Mapped[str | None] = mapped_column(Text)
    attempt_status: Mapped[str] = mapped_column(String(24), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    error_classification: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LegacyImportMap(Base):
    __tablename__ = "legacy_import_maps"
    __table_args__ = (
        CheckConstraint(
            "entity_type IN ('playlist', 'track', 'metadata_track', 'tag', "
            "'archive_asset')",
            name="ck_legacy_import_map_entity_type",
        ),
        CheckConstraint(
            "length(trim(source_key)) BETWEEN 1 AND 128",
            name="ck_legacy_import_map_source_key",
        ),
        CheckConstraint("legacy_id > 0", name="ck_legacy_import_map_legacy_id"),
        CheckConstraint("target_id > 0", name="ck_legacy_import_map_target_id"),
        Index("ix_legacy_import_maps_target", "entity_type", "target_id"),
    )

    source_key: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("legacy_import_sources.source_key", ondelete="RESTRICT"),
        primary_key=True,
    )
    entity_type: Mapped[str] = mapped_column(String(24), primary_key=True)
    legacy_id: Mapped[int] = mapped_column(ID_TYPE, primary_key=True)
    target_id: Mapped[int] = mapped_column(ID_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )


class LegacyImportSource(Base):
    __tablename__ = "legacy_import_sources"
    __table_args__ = (
        CheckConstraint(
            "length(trim(source_key)) BETWEEN 1 AND 128",
            name="ck_legacy_import_source_key",
        ),
        CheckConstraint(
            "length(fingerprint) = 64",
            name="ck_legacy_import_source_fingerprint",
        ),
        CheckConstraint(
            "source_dialect IN ('sqlite', 'postgresql')",
            name="ck_legacy_import_source_dialect",
        ),
    )

    source_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_dialect: Mapped[str] = mapped_column(String(16), nullable=False)
    sqlite_schema_version: Mapped[int | None] = mapped_column(Integer)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )
