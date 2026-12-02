# TuneShelf Database Design and Migration

## Existing schemas

### SQLite

`database.py` uses `PRAGMA user_version` and applies schema versions 1 through
8 to the legacy tables. Alembic then applies the normalized schema on startup.
The legacy and normalized archive tables coexist for backward compatibility;
the Alembic revision imports existing shared archive references into
`archive_assets`. Main legacy tables are:

- `users`, `playlists`, `tracks`
- `telegram_message_references`
- `telegram_archive_assets`
- `tags`, `track_tags`
- `metadata_only_tracks`
- `pending_tracks`, `user_states`, `user_settings`

`tracks.playlist_id` is the current ownership path. Track metadata, rating, and
note are stored on the playlist-specific track row. Personal tags are attached
through a user-owned tag table. Message references have an `owner_user_id` and
are checked against playlist ownership by repository queries.

Version 4 removes duplicate track rows within a playlist, retaining the lowest
ID for each source message. Version 6 introduces users and message references
and backfills references from existing tracks. The legacy startup migration
sequence is preserved. After Alembic upgrades, startup imports existing
personal-library rows into the normalized schema in-place once, preserving the
legacy tables. If normalized library rows already exist from a partial prior
import, the startup backfill reuses exact source-message references, Telegram
file unique IDs, or MusicBrainz recording IDs, keeps existing annotations and
preferences, and appends only missing playlist memberships. It does not merge by
title or artist.

### PostgreSQL

`postgres_database.py` creates legacy tables and indexes using `CREATE TABLE
IF NOT EXISTS`, performs selected `ADD COLUMN IF NOT EXISTS` operations, and
backfills users and message references. Alembic applies the normalized schema
on startup. Existing rows are imported into the normalized schema in-place
before runtime library operations, using the same stable-identifier merge rules
when normalized rows already exist. The explicit legacy importer remains the
path for SQLite-to-PostgreSQL transfer; one backend's startup does not read or
copy another backend's data.

## Target logical model

The target model separates shared catalog data, user-owned membership, and
Telegram storage:

- `users`
- `catalog_tracks`
- `artists`, `albums`, `genres`, and track association tables
- `archive_assets` for shared Telegram archive message references
- `library_entries` for a user's ownership/membership of a catalog track
- `user_track_tags`, `user_track_notes`, and `user_track_ratings`
- `user_playlists` and `playlist_items`
- `download_jobs` for queued, cancellable, retryable download lifecycle and batch
  processing

Key invariants:

1. A catalog track can be referenced by multiple users and playlists.
2. A playlist belongs to one user; playlist-track membership must be for a
   track in that same user's library.
3. A user can add a library track to multiple playlists without copying the
   track row or shared archive asset.
4. Playlist membership has a stable, unique position per playlist and does not
   imply ownership of the shared archive asset.
5. Personal metadata overrides, ratings, notes, and tags are scoped to a user
   and library entry, never written into shared catalog metadata.
6. Archive identifiers are references, not audio binaries. A track can have
   more than one archive asset, and an unavailable asset does not delete the
   track.
7. Database constraints should enforce ownership and uniqueness where
   practical; service-level checks alone are not sufficient for cross-entity
   ownership invariants.
8. Use UTC timestamps and transactions for related writes.

The Alembic revisions establish these owner-scoped foreign-key and uniqueness
rules. Further changes to them must use follow-up revisions rather than editing
an already deployed revision. The normalized archive asset can remain
unlinked to a catalog track when importing an old asset that has no surviving
track metadata; a later matching submission links it without replacing the
archived Telegram message.

## Additive schema foundation

The first Alembic revision is deliberately additive so the current bot and its
legacy tables can remain operational during the transition. It introduces:

- `catalog_tracks`, `artists`, `albums`, `genres`, and catalog association
  tables.
- `archive_assets` for shared archive messages and
  `telegram_source_references` for user-provided Telegram messages.
- `library_entries`, `user_playlists`, `playlist_items`, and separate personal
  metadata-override, tag, note, and rating tables.

The legacy `users` table is reused because both current adapters already have
the required Telegram ID primary key. The migration creates it only when
missing and intentionally leaves it in place on downgrade. Other legacy tables
are neither renamed nor dropped. New playlist items have composite foreign
keys to both their user-owned playlist and that same user's library entry;
position and membership are unique per playlist. Personal annotations and
source references similarly reference an owner-scoped library entry.

The case-insensitive name indexes are written explicitly in the revision:
SQLite's Alembic reflection cannot compare expression-based indexes reliably,
so those indexes should be reviewed manually in future generated revisions.

Alembic runs automatically at bot startup, or can be run manually with
`alembic upgrade head`. Its schema changes are additive; the archive-assets
revision copies existing shared archive rows. After schema upgrades, the bot
imports a non-empty legacy library into normalized tables in the same database
once, then routes library and playlist operations to the normalized
repository. Legacy tables are kept intact. A later revision adds per-user
metadata overrides so editing one user's title or performer does not modify
the shared catalog.

Before a backfill, `python -m app.database.legacy_inventory` performs a
read-only inventory of legacy table counts and ownership/duplicate anomalies.
It emits aggregate counts only, requires an existing SQLite source file, and
does not create tables or modify the source database.

`python -m app.database.legacy_backfill --source-key <stable-label>` is the
reviewed complete-snapshot transfer tool. It snapshots every supported legacy
and normalized table, includes the source columns and rows in a stable
fingerprint, and opens SQLite sources in read-only URI mode. Unknown source
tables and foreign-key or ownership violations stop preflight rather than being
silently skipped. Use a verified SQLite backup as the source and leave the
original file untouched.

The PostgreSQL target must first be upgraded to Alembic head and must be empty
of application data. Dry-run validates the source graph, mappings, supported
columns, target schema, and target readiness without writing. Apply imports
normalized tables with their existing IDs, maps legacy-only data, and verifies
the entire snapshot in a single target transaction. Conflicting normalized
records, ambiguous legacy-to-normalized source references, or existing target
rows are rejected. A database-wide advisory lock serializes PostgreSQL
migration attempts, including attempts with different source keys.
The fingerprint and source-key record make retries safe; the same completed
source is verified and treated as a no-op, while changed data under that key
is rejected.

Legacy pending rows are copied field-for-field into
`pending_track_submissions`; legacy `user_states` rows are copied verbatim into
`user_interaction_states`. These distinct names avoid collisions with the
legacy compatibility tables created by the PostgreSQL adapter. Existing
normalized pending/state rows are also copied and conflicts between duplicate
representations are surfaced. Download jobs, including failed status and
attempt/error data, are copied as-is and are never automatically requeued.
Normalized catalog/library rows without legacy mappings, playlist positions,
personal metadata/ratings/notes/tags, archive assets, source references,
preferences, and existing `legacy_import_sources`/`legacy_import_maps` are
preserved. Archive asset legacy IDs receive explicit mappings.

The CLI operations are:

```sh
DATABASE_URL='postgresql://<user>:<password>@<host>:5432/<empty-test-db>' \
  alembic upgrade head

LEGACY_DATABASE_URL='sqlite:////absolute/path/to/verified-snapshot.sqlite3' \
DATABASE_URL='postgresql://<user>:<password>@<host>:5432/<empty-test-db>' \
  python -m app.database.legacy_backfill --source-key <stable-label>

LEGACY_DATABASE_URL='sqlite:////absolute/path/to/verified-snapshot.sqlite3' \
DATABASE_URL='postgresql://<user>:<password>@<host>:5432/<empty-test-db>' \
  python -m app.database.legacy_backfill --source-key <stable-label> --apply

LEGACY_DATABASE_URL='sqlite:////absolute/path/to/verified-snapshot.sqlite3' \
DATABASE_URL='postgresql://<user>:<password>@<host>:5432/<empty-test-db>' \
  python -m app.database.legacy_backfill --source-key <stable-label> --verify
```

The command only prepares and verifies a separate target. It does not change
the original SQLite database, switch runtime configuration, or perform
production cutover.

## Migration-safe path

Do not modify or discard the current SQLite database or PostgreSQL tables in
place as an initial experiment. The migration should be a separately testable,
auditable operation:

1. Take a verified backup and record source backend/schema version.
2. Create and test the new versioned schema on an empty database. The additive
   schema foundation is now in place.
3. Inventory the verified SQLite snapshot using counts and relationship
   checks, without exporting media or credentials.
4. Apply the full-snapshot importer to an empty disposable PostgreSQL target;
   verify normalized and legacy data, pending interactions, jobs, archive
   records, and migration lineage before considering cutover.
5. Preserve source Telegram references as source references. Do not treat them
   as shared archive assets until a real archive copy exists.
6. Preserve normalized IDs and record explicit legacy mappings for playlists,
   playable tracks, metadata-only tracks, tags, and legacy archive assets.
7. Avoid heuristic merging in the first migration. Exact duplicate evidence
   (such as the same source message) may be handled deterministically; uncertain
   title/artist matches should remain separate pending a reviewed deduplication
   policy.
8. If multiple playlist copies map to one user/track membership, reconcile
   differing ratings, notes, tags, and metadata explicitly. Do not silently
   select one conflicting value.
9. Run post-migration checks for row counts, foreign keys, ownership,
   references, annotations, and playlist ordering.
10. Keep the original SQLite database and verified backup unchanged after
    migration validation. Production cutover and retirement of SQLite runtime
    support require separate approval.

Switching `DATABASE_URL` still only selects a backend; it does not copy data.
SQLite-to-PostgreSQL transfer uses the explicit backfill command and remains
separate from bot startup and schema migration.

## Phase 3 backup and rehearsal runbook

The rehearsal CLI uses SQLite's online backup API. It opens the specified
source read-only, writes a new backup with mode `0600` into a directory owned by
the current user and inaccessible to group/other, then compares inventories,
row counts, and full schema/data fingerprints. The backup must pass
`PRAGMA integrity_check` and `PRAGMA foreign_key_check`. A changed source
fingerprint during capture, an unsupported source schema, or any mismatch stops
the workflow. The SQLite source is never used as the import source; only the
verified copy is.

Do not place backups or reports in the repository. The default destination is
`~/.local/state/tuneshelf/rehearsals/`. Keep that directory on encrypted durable
storage with access limited to the database operators. Backup and report
creation is non-overwriting; a failed/partial backup is left with a `.partial`
suffix for investigation and must not be used for migration.

Create and verify a backup, substituting the confirmed absolute SQLite path:

```sh
python3 -m app.database.rehearsal backup \
  --source /absolute/path/to/playlist_bot.sqlite3

python3 -m app.database.rehearsal verify-backup \
  --backup /home/<operator>/.local/state/tuneshelf/rehearsals/<backup>.sqlite3
```

The backup command produces a JSON manifest next to the SQLite file. Later
verification compares the backup's full fingerprint and inventory to this
manifest as well as running both SQLite integrity pragmas. Keep the backup and
manifest together. The manifest contains schema/table metadata, counts, and
fingerprints, not row contents.

Test restoration to a new, non-existing path. This creates a separate copy and
leaves it in place for inspection; it never replaces the backup or source:

```sh
python3 -m app.database.rehearsal restore-check \
  --backup /secure/rehearsal/<backup>.sqlite3 \
  --destination /secure/rehearsal/restore-check.sqlite3
python3 -m app.database.rehearsal verify-backup \
  --backup /secure/rehearsal/restore-check.sqlite3
```

Use only a local, disposable PostgreSQL database whose name begins
`tuneshelf_phase3_`. The rehearsal command rejects remote hosts, password-bearing
URLs, and differently named databases. Apply the Alembic schema before import:

```sh
createdb tuneshelf_phase3_rehearsal
DATABASE_URL='postgresql://<local-role>@/tuneshelf_phase3_rehearsal' \
  alembic upgrade head
DATABASE_URL='postgresql://<local-role>@/tuneshelf_phase3_rehearsal' \
  python3 -m app.database.healthcheck
```

Point `MIGRATION_TEST_POSTGRES_URL` only at that disposable target. The source
key is a stable non-secret label; reports default to the backup directory and
are written as mode-`0600` JSON and text files:

```sh
export MIGRATION_TEST_POSTGRES_URL='postgresql://<local-role>@/tuneshelf_phase3_rehearsal'
python3 -m app.database.rehearsal migrate \
  --backup /secure/rehearsal/<backup>.sqlite3 \
  --source-key rehearsal-2026-11 --operation dry-run
python3 -m app.database.rehearsal migrate \
  --backup /secure/rehearsal/<backup>.sqlite3 \
  --source-key rehearsal-2026-11 --operation apply
python3 -m app.database.rehearsal migrate \
  --backup /secure/rehearsal/<backup>.sqlite3 \
  --source-key rehearsal-2026-11 --operation verify
```

The target import runs in one transaction. A failed operation rolls back all
imported rows and can be restarted with the same backup and source key. Repeated
apply is idempotent and verifies the completed import. A non-empty/conflicting
target is rejected; do not merge or overwrite it as a recovery shortcut. Create
a fresh disposable target after reviewing the conflict. Unknown tables,
foreign-key violations, invalid ownership, and source/target mismatches stop
preflight or reconciliation.

Operational recovery boundaries:

1. If PostgreSQL is unavailable before rehearsal apply, no target rows are
   imported; restore availability and rerun from the verified backup.
2. If PostgreSQL becomes unavailable or an exception occurs during apply, the
   PostgreSQL transaction rolls back. The SQLite source and backup remain
   unchanged. Restart using the same backup/source key after confirming target
   health.
3. If an apply is interrupted after commit but before the operator sees the
   result, `--verify` determines whether the source key was fully committed;
   repeating `--apply` is idempotent.
4. Restore only to a new path and verify its integrity/fingerprint before
   changing any application configuration. Keep the original file untouched.
5. Before production PostgreSQL accepts writes, returning to the SQLite
   runtime may be possible because SQLite remains authoritative. After
   PostgreSQL accepts production writes, the old SQLite file is stale; a
   rollback must first reconcile/preserve those writes. This project has not
   rehearsed a post-cutover rollback and must not claim it is lossless.

`python3 -m app.database.postgres_backup` creates a PostgreSQL custom-format
`pg_dump`, checks that `pg_restore --list` can read it, stores it with mode
`0600`, and prunes only expired files matching its own generated filename
pattern. The default retention is 30 days; configure backup storage on
encrypted, durable, access-controlled storage. When `DATABASE_URL` contains a
password, the command writes a temporary mode-`0600` `PGPASSFILE` and removes it
after `pg_dump` and verification. It never prints the URL or server output.
`pg_restore --list` validates the archive format but is not a restore test;
restore to a newly created disposable database and compare table inventories
and counts before trusting the procedure:

```sh
DATABASE_URL='postgresql://<local-role>@/tuneshelf_phase3_rehearsal' \
  python3 -m app.database.postgres_backup --retention-days 30
createdb tuneshelf_phase3_restorecheck
pg_restore --exit-on-error --no-owner --no-acl \
  --dbname='postgresql://<local-role>@/tuneshelf_phase3_restorecheck' \
  /secure/postgres-backups/<generated-backup>.dump
```

Schedule the backup command daily using a protected system service or scheduler
that injects `DATABASE_URL` from an approved secret manager. Do not put a
password-bearing URL in a crontab, service command line, or repository file.
Scheduling is not installed by this repository; operators must verify that the
job runs, alert on failures, monitor free space, and periodically execute a
full restore drill. Keep at least 30 days unless the service's approved
retention policy specifies otherwise. The retention command deletes only
old, generated TuneShelf dump files within the configured backup directory.

`python3 -m app.database.healthcheck` checks connectivity and the current
Alembic revision without printing a URL. PostgreSQL engines enable
`pool_pre_ping`; database failures are logged as structured event/backend/error
type fields without SQL parameters or connection strings. This does not replace
operator monitoring. Automated PostgreSQL backup scheduling, off-host storage,
restore alarms, and deployment monitoring are not configured in this
repository and remain operator responsibilities.

### Phase 3 cutover-readiness checklist

| Check | Status | Evidence / remaining work |
| --- | --- | --- |
| Confirmed-source online SQLite backup | PASS | Source/backup fingerprint and table inventories matched; original file hash unchanged. |
| Backup integrity and foreign keys | PASS | `integrity_check=ok`; zero FK violations. |
| Restore verification | PASS | SQLite restore matched its backup fingerprint/inventory; PostgreSQL dump restored into a separate database with all 24 public-table counts matching. |
| Full migration to disposable PostgreSQL | PASS | Alembic head, transactional apply, record-level importer verification, and repeat verify/apply succeeded. |
| Pending state, download jobs, archive records | PASS | Fixture integration tests cover pending rows, state, failed/completed jobs, archive assets and source references. |
| PostgreSQL repository/runtime compatibility | PASS | Local disposable PostgreSQL tests cover owner isolation, playlists, metadata/tags, archive lifecycle, pending/state, jobs, and bot startup/shutdown with Telegram mocked. |
| Interrupted migration and conflict recovery | PASS | Injected mid-transaction failure rolled back; restart completed. Conflicting target rows were rejected without overwrite. |
| Playlist reorder workflow | NOT VERIFIED | No reorder operation exists in the current repository. |
| Production PostgreSQL configuration/credentials | NOT VERIFIED | `.env` and production secrets were intentionally not read. |
| PostgreSQL backup generation and retention behavior | PASS | `pg_dump`/`pg_restore --list`, mode `0600`, and bounded 30-day filename-scoped retention implemented and tested. |
| Scheduled PostgreSQL backups and alerting | NOT VERIFIED | No scheduler, secret injection, or alerting is configured in this repository. |
| Production monitoring and alerting | NOT VERIFIED | Only sanitized structured database events and an executable healthcheck exist. |
| Production cutover and post-cutover rollback | NOT VERIFIED | Explicitly out of scope; production remains on the existing SQLite source. |

## Required migration tests

- Fresh schema creation and upgrade through SQLite user_version 8.
- Automatic Alembic startup migration and preservation of old archive assets.
- Automatic in-place backfill of legacy library rows, preserving playlist
  memberships, source references, annotations, and repeat-startup idempotency.
- Upgrade from representative earlier SQLite versions, including version 1.
- Idempotency and recovery behavior for interrupted migrations on disposable
  PostgreSQL.
- Full source-to-target reconciliation including normalized-only records,
  pending submissions, transient states, archive assets, Telegram references,
  failed/completed download jobs, and historical import lineage.
- Preservation of playlists, tracks, source references, metadata, ratings,
  notes, tags, settings, and metadata-only records.
- Ownership isolation and rejection of cross-user playlist/library membership.
- Duplicate playlist membership prevention and stable ordering.
- PostgreSQL schema creation, migration, and repository behavior against a
  disposable PostgreSQL instance.
- Dry-run/report output and post-migration integrity checks for any data
  transfer.
