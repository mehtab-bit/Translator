"""Numbered schema migrations.

Rules:
- Never edit a migration that has shipped. Add a new one.
- The authoritative version lives in SQLite's ``user_version`` pragma; the
  ``schema_migrations`` table is an audit trail.
- The whole database is backed up before the first pending migration runs.
  On failure the backup is restored and the error is re-raised, so a broken
  migration can never leave a half-upgraded database behind.

``Database.init_schema()`` calls :func:`run_migrations`; nothing else should.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class MigrationError(RuntimeError):
    """A migration failed and the pre-migration backup was restored."""


class SchemaTooNewError(RuntimeError):
    """The database was written by a newer version of the app than this code."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


BASELINE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS books (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title_src       TEXT NOT NULL,
    title_en        TEXT,
    author_src      TEXT,
    author_en       TEXT,
    source_lang     TEXT NOT NULL CHECK (source_lang IN ('zh', 'ja')),
    genre_preset    TEXT NOT NULL CHECK (genre_preset IN ('zh_cultivation', 'zh_general', 'ja_ln', 'ja_general')),
    honorifics_mode TEXT NOT NULL DEFAULT 'keep' CHECK (honorifics_mode IN ('keep', 'localize', 'drop')),
    epub_path       TEXT NOT NULL,
    opf_path        TEXT NOT NULL,
    is_rtl          INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'paused', 'completed', 'error')),
    total_chapters  INTEGER NOT NULL DEFAULT 0,
    total_paras     INTEGER NOT NULL DEFAULT 0,
    done_paras      INTEGER NOT NULL DEFAULT 0,
    settings_json   TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS chapters (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_index   INTEGER NOT NULL,
    spine_href      TEXT NOT NULL,
    title_src       TEXT,
    title_en        TEXT,
    rolling_summary TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'in_progress', 'done', 'error')),
    UNIQUE(book_id, chapter_index)
);

CREATE TABLE IF NOT EXISTS paragraphs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_id      INTEGER NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    para_index      INTEGER NOT NULL,
    spine_href      TEXT NOT NULL,
    node_xpath      TEXT NOT NULL,
    sub_index       INTEGER NOT NULL DEFAULT 0,
    raw_html        TEXT NOT NULL,
    src_text        TEXT NOT NULL,
    src_clean_text  TEXT NOT NULL,
    trans_text      TEXT,
    polish_text     TEXT,
    manual_override TEXT,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'qa_flagged', 'skipped', 'error')),
    qa_flags_json   TEXT NOT NULL DEFAULT '[]',
    retry_count     INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(book_id, chapter_id, para_index)
);

CREATE INDEX IF NOT EXISTS idx_paras_work
    ON paragraphs(book_id, status, chapter_id, para_index);

CREATE INDEX IF NOT EXISTS idx_paras_spine
    ON paragraphs(book_id, spine_href, para_index);

CREATE TABLE IF NOT EXISTS glossary (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER REFERENCES books(id) ON DELETE CASCADE,
    src_term        TEXT NOT NULL,
    reading         TEXT,
    en_term         TEXT NOT NULL,
    category        TEXT NOT NULL DEFAULT 'term' CHECK (category IN ('character', 'realm', 'technique', 'location', 'sect', 'title', 'item', 'term')),
    gender_pronoun  TEXT CHECK (gender_pronoun IN ('he/him', 'she/her', 'they/them', 'it') OR gender_pronoun IS NULL),
    notes           TEXT NOT NULL DEFAULT '',
    locked          INTEGER NOT NULL DEFAULT 0,
    occurrences     INTEGER NOT NULL DEFAULT 1,
    UNIQUE(book_id, src_term)
);

CREATE TABLE IF NOT EXISTS ruby_hints (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    surface         TEXT NOT NULL,
    reading         TEXT NOT NULL,
    occurrences     INTEGER NOT NULL DEFAULT 1,
    UNIQUE(book_id, surface, reading)
);

CREATE TABLE IF NOT EXISTS jobs_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    level           TEXT NOT NULL DEFAULT 'info',
    message         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE VIRTUAL TABLE IF NOT EXISTS paragraphs_fts USING fts5(
    src_text,
    trans_text,
    content='paragraphs',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS paragraphs_ai AFTER INSERT ON paragraphs BEGIN
    INSERT INTO paragraphs_fts(rowid, src_text, trans_text)
    VALUES (new.id, new.src_text, coalesce(new.manual_override, new.polish_text, new.trans_text, ''));
END;

CREATE TRIGGER IF NOT EXISTS paragraphs_ad AFTER DELETE ON paragraphs BEGIN
    INSERT INTO paragraphs_fts(paragraphs_fts, rowid, src_text, trans_text)
    VALUES ('delete', old.id, old.src_text, coalesce(old.manual_override, old.polish_text, old.trans_text, ''));
END;

CREATE TRIGGER IF NOT EXISTS paragraphs_au AFTER UPDATE ON paragraphs BEGIN
    INSERT INTO paragraphs_fts(paragraphs_fts, rowid, src_text, trans_text)
    VALUES ('delete', old.id, old.src_text, coalesce(old.manual_override, old.polish_text, old.trans_text, ''));
    INSERT INTO paragraphs_fts(rowid, src_text, trans_text)
    VALUES (new.id, new.src_text, coalesce(new.manual_override, new.polish_text, new.trans_text, ''));
END;
"""

# Migration 2: track who owns a glossary row so a later scout run can never
# silently revert a user edit. Existing rows become 'legacy' and are treated
# as user-owned from now on.
GLOSSARY_SOURCE_SQL = """
ALTER TABLE glossary ADD COLUMN source TEXT NOT NULL DEFAULT 'legacy'
    CHECK (source IN ('legacy', 'seed', 'scout', 'user'));

CREATE INDEX IF NOT EXISTS idx_glossary_source ON glossary(book_id, source);
"""


# Migration 3: immutable export snapshots. A snapshot row is only written
# after the EPUB has been renamed into place atomically.
EXPORT_SNAPSHOTS_SQL = """
CREATE TABLE IF NOT EXISTS export_snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    snapshot_id     TEXT NOT NULL UNIQUE,
    kind            TEXT NOT NULL CHECK (kind IN ('early', 'final')),
    chapter_from    INTEGER NOT NULL,
    chapter_to      INTEGER NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'clean' CHECK (mode IN ('clean', 'preserve')),
    file_path       TEXT NOT NULL,
    file_sha256     TEXT NOT NULL,
    file_size       INTEGER NOT NULL DEFAULT 0,
    pipeline_rev    TEXT NOT NULL,
    glossary_rev    INTEGER NOT NULL DEFAULT 0,
    model_profile   TEXT,
    manifest_json   TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(book_id, snapshot_id)
);

CREATE INDEX IF NOT EXISTS idx_snapshots_book
    ON export_snapshots(book_id, created_at);
"""


# Migration 4: priority ranges let the user pull a later chapter range forward
# without losing resume semantics (status stays the only progress pointer).
PRIORITY_RANGES_SQL = """
ALTER TABLE paragraphs ADD COLUMN priority_rank INTEGER NOT NULL DEFAULT 0;
ALTER TABLE paragraphs ADD COLUMN out_of_order INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_paras_priority
    ON paragraphs(book_id, status, priority_rank DESC, chapter_id, para_index);

CREATE TABLE IF NOT EXISTS priority_ranges (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_from    INTEGER NOT NULL,
    chapter_to      INTEGER NOT NULL,
    rank            INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'completed', 'cancelled')),
    total_paras     INTEGER NOT NULL DEFAULT 0,
    done_paras      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_priority_ranges_book
    ON priority_ranges(book_id, status);
"""


# Migration 5: Phase A cleanup. `suppressed` becomes a paragraph status, so the
# paragraphs table is rebuilt (SQLite cannot alter a CHECK constraint). Columns
# for the block class and suppression evidence are additive, and user decisions
# are stored per book + text hash so they survive re-runs.
CLEANUP_PHASE_A_SQL = """
CREATE TABLE paragraphs_new (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_id      INTEGER NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    para_index      INTEGER NOT NULL,
    spine_href      TEXT NOT NULL,
    node_xpath      TEXT NOT NULL,
    sub_index       INTEGER NOT NULL DEFAULT 0,
    raw_html        TEXT NOT NULL,
    src_text        TEXT NOT NULL,
    src_clean_text  TEXT NOT NULL,
    trans_text      TEXT,
    polish_text     TEXT,
    manual_override TEXT,
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'done', 'qa_flagged', 'skipped', 'error', 'suppressed')),
    qa_flags_json   TEXT NOT NULL DEFAULT '[]',
    retry_count     INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER NOT NULL DEFAULT 0,
    priority_rank   INTEGER NOT NULL DEFAULT 0,
    out_of_order    INTEGER NOT NULL DEFAULT 0,
    block_class     TEXT NOT NULL DEFAULT 'body',
    suppress_state  TEXT CHECK (suppress_state IN ('auto', 'user', 'confirmed', 'restored')
                                OR suppress_state IS NULL),
    suppress_confidence TEXT CHECK (suppress_confidence IN ('high', 'medium', 'low')
                                    OR suppress_confidence IS NULL),
    suppress_reason TEXT,
    suppress_rule   TEXT,
    source_hash     TEXT,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(book_id, chapter_id, para_index)
);

INSERT INTO paragraphs_new (
    id, book_id, chapter_id, para_index, spine_href, node_xpath, sub_index,
    raw_html, src_text, src_clean_text, trans_text, polish_text, manual_override,
    status, qa_flags_json, retry_count, tokens_out, priority_rank, out_of_order,
    updated_at
)
SELECT
    id, book_id, chapter_id, para_index, spine_href, node_xpath, sub_index,
    raw_html, src_text, src_clean_text, trans_text, polish_text, manual_override,
    status, qa_flags_json, retry_count, tokens_out, priority_rank, out_of_order,
    updated_at
FROM paragraphs;

DROP TABLE paragraphs;
ALTER TABLE paragraphs_new RENAME TO paragraphs;

CREATE INDEX IF NOT EXISTS idx_paras_work
    ON paragraphs(book_id, status, chapter_id, para_index);

CREATE INDEX IF NOT EXISTS idx_paras_spine
    ON paragraphs(book_id, spine_href, para_index);

CREATE INDEX IF NOT EXISTS idx_paras_priority
    ON paragraphs(book_id, status, priority_rank DESC, chapter_id, para_index);

CREATE INDEX IF NOT EXISTS idx_paras_cleanup
    ON paragraphs(book_id, block_class, status);

CREATE TRIGGER paragraphs_ai AFTER INSERT ON paragraphs BEGIN
    INSERT INTO paragraphs_fts(rowid, src_text, trans_text)
    VALUES (new.id, new.src_text, coalesce(new.manual_override, new.polish_text, new.trans_text, ''));
END;

CREATE TRIGGER paragraphs_ad AFTER DELETE ON paragraphs BEGIN
    INSERT INTO paragraphs_fts(paragraphs_fts, rowid, src_text, trans_text)
    VALUES ('delete', old.id, old.src_text, coalesce(old.manual_override, old.polish_text, old.trans_text, ''));
END;

CREATE TRIGGER paragraphs_au AFTER UPDATE ON paragraphs BEGIN
    INSERT INTO paragraphs_fts(paragraphs_fts, rowid, src_text, trans_text)
    VALUES ('delete', old.id, old.src_text, coalesce(old.manual_override, old.polish_text, old.trans_text, ''));
    INSERT INTO paragraphs_fts(rowid, src_text, trans_text)
    VALUES (new.id, new.src_text, coalesce(new.manual_override, new.polish_text, new.trans_text, ''));
END;

INSERT INTO paragraphs_fts(paragraphs_fts) VALUES ('rebuild');

CREATE TABLE IF NOT EXISTS cleanup_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    text_hash   TEXT NOT NULL,
    block_class TEXT NOT NULL,
    decision    TEXT NOT NULL CHECK (decision IN ('suppress', 'keep')),
    source      TEXT NOT NULL DEFAULT 'user' CHECK (source IN ('user', 'rule')),
    sample_text TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(book_id, text_hash)
);

CREATE INDEX IF NOT EXISTS idx_cleanup_decisions_book
    ON cleanup_decisions(book_id, decision);
"""


# Migration 6: glossary revisions. A book carries one monotonically increasing
# `glossary_rev`; every user edit bumps it and records what changed in
# `glossary_revisions`, which is what Phase D diffs against. Paragraphs remember
# the revision they were translated under and can be flagged `stale` (a flag,
# not a status) for selective re-translation.
GLOSSARY_REVISIONS_SQL = """
ALTER TABLE books ADD COLUMN glossary_rev INTEGER NOT NULL DEFAULT 0;

ALTER TABLE glossary ADD COLUMN rev INTEGER NOT NULL DEFAULT 0;
ALTER TABLE glossary ADD COLUMN speech_style TEXT;
ALTER TABLE glossary ADD COLUMN relationships TEXT NOT NULL DEFAULT '';
ALTER TABLE glossary ADD COLUMN name_variants TEXT NOT NULL DEFAULT '';

ALTER TABLE paragraphs ADD COLUMN glossary_rev_used INTEGER NOT NULL DEFAULT 0;
ALTER TABLE paragraphs ADD COLUMN pipeline_rev TEXT NOT NULL DEFAULT '';
ALTER TABLE paragraphs ADD COLUMN stale INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_paras_stale
    ON paragraphs(book_id, stale, chapter_id, para_index);

CREATE TABLE IF NOT EXISTS glossary_revisions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    glossary_id     INTEGER,
    rev             INTEGER NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('create', 'update', 'delete')),
    field           TEXT NOT NULL DEFAULT '',
    old_value       TEXT,
    new_value       TEXT,
    src_term        TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_glossary_revisions_book
    ON glossary_revisions(book_id, rev);

CREATE TABLE IF NOT EXISTS paragraph_revisions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    paragraph_id    INTEGER NOT NULL REFERENCES paragraphs(id) ON DELETE CASCADE,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    rev             INTEGER NOT NULL,
    text            TEXT,
    stage           TEXT NOT NULL,
    glossary_rev    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_paragraph_revisions_para
    ON paragraph_revisions(paragraph_id, rev DESC);
"""


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline", BASELINE_SQL),
    Migration(2, "glossary_source", GLOSSARY_SOURCE_SQL),
    Migration(3, "export_snapshots", EXPORT_SNAPSHOTS_SQL),
    Migration(4, "priority_ranges", PRIORITY_RANGES_SQL),
    Migration(5, "cleanup_phase_a", CLEANUP_PHASE_A_SQL),
    Migration(6, "glossary_revisions", GLOSSARY_REVISIONS_SQL),
)

LATEST_VERSION: int = MIGRATIONS[-1].version


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def get_version(db_path: Path) -> int:
    """Return the schema version of an existing database (0 if absent)."""
    db_path = Path(db_path)
    if not db_path.exists():
        return 0
    conn = _connect(db_path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _apply(conn: sqlite3.Connection, migration: Migration) -> None:
    script = (
        "BEGIN;\n"
        f"{migration.sql}\n"
        "INSERT INTO schema_migrations (version, name) VALUES "
        f"({migration.version}, '{migration.name}');\n"
        f"PRAGMA user_version = {migration.version};\n"
        "COMMIT;"
    )
    conn.executescript(script)


def _restore(db_path: Path, backup_path: Path | None) -> None:
    for suffix in ("-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    if backup_path is not None:
        shutil.copy2(backup_path, db_path)
    else:
        db_path.unlink(missing_ok=True)


def run_migrations(db: Any) -> None:
    """Upgrade ``db.db_path`` to LATEST_VERSION, backing up first."""
    db_path = Path(db.db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Capture this before connecting: opening a WAL database writes the header,
    # which would make a brand-new file look like it already had data.
    had_data = db_path.exists() and db_path.stat().st_size > 0

    conn = _connect(db_path)
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > LATEST_VERSION:
            raise SchemaTooNewError(
                f"Database schema is v{version} but this build only knows v{LATEST_VERSION}. "
                "Upgrade the application or restore an older database backup."
            )
        if version == LATEST_VERSION:
            return

        pending = [m for m in MIGRATIONS if m.version > version]
        backup_path = db.backup() if had_data else None
        if backup_path is not None:
            logger.info("Pre-migration backup: %s", backup_path)

        logger.info(
            "Migrating database schema v%s -> v%s (%s)",
            version,
            LATEST_VERSION,
            ", ".join(m.name for m in pending),
        )
        try:
            for migration in pending:
                _apply(conn, migration)
                logger.info("Applied migration %s (%s)", migration.version, migration.name)
        except Exception as exc:
            conn.close()
            _restore(db_path, backup_path)
            if backup_path is not None:
                logger.error("Migration failed; restored %s", backup_path)
            raise MigrationError(
                f"Migration to v{LATEST_VERSION} failed: {exc}. "
                "The database was restored from the pre-migration backup."
            ) from exc
    finally:
        conn.close()
