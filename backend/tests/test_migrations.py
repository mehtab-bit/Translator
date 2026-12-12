from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app import migrations
from app.db import Database
from app.migrations import LATEST_VERSION, MigrationError, SchemaTooNewError, get_version
from app.translator.scout import run_entity_scout


def _make_v1_db(path: Path) -> Database:
    """Build a database as it looked before the glossary-source migration."""
    baseline = migrations.MIGRATIONS[0]
    original_migrations = migrations.MIGRATIONS
    original_latest = migrations.LATEST_VERSION
    try:
        migrations.MIGRATIONS = (baseline,)
        migrations.LATEST_VERSION = baseline.version
        db = Database(path)
        db.init_schema()
        return db
    finally:
        migrations.MIGRATIONS = original_migrations
        migrations.LATEST_VERSION = original_latest


def test_fresh_db_migrates_to_latest(tmp_path: Path) -> None:
    db = Database(tmp_path / "fresh.db")
    db.init_schema()

    assert get_version(db.db_path) == LATEST_VERSION
    assert db.schema_version() == LATEST_VERSION

    with db.read_conn() as conn:
        applied = [
            r["version"]
            for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
        glossary_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(glossary)").fetchall()
        }

    assert applied == [m.version for m in migrations.MIGRATIONS]
    assert "source" in glossary_cols

    # Idempotent: a second startup must not re-apply anything.
    db.init_schema()
    assert get_version(db.db_path) == LATEST_VERSION


def test_v1_database_upgrades_in_place(tmp_path: Path) -> None:
    db = _make_v1_db(tmp_path / "v1.db")
    assert db.schema_version() == 1

    with db.write_conn() as conn:
        conn.execute(
            """
            INSERT INTO books (title_src, source_lang, genre_preset, epub_path, opf_path)
            VALUES ('Test', 'zh', 'zh_cultivation', 'a.epub', 'content.opf')
            """
        )
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term) VALUES (1, '林枫', 'Lin Feng')"
        )

    db.init_schema()

    assert db.schema_version() == LATEST_VERSION
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT en_term, source FROM glossary WHERE src_term = '林枫'"
        ).fetchone()
    assert row["en_term"] == "Lin Feng"
    # Existing rows are treated as user-owned, so scout can never revert them.
    assert row["source"] == "legacy"


def test_newer_database_refuses_to_start(tmp_path: Path) -> None:
    db_path = tmp_path / "newer.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(f"PRAGMA user_version = {LATEST_VERSION + 1}")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(SchemaTooNewError):
        Database(db_path).init_schema()


def test_failed_migration_restores_backup(tmp_path: Path) -> None:
    db = _make_v1_db(tmp_path / "broken.db")
    with db.write_conn() as conn:
        conn.execute(
            """
            INSERT INTO books (title_src, source_lang, genre_preset, epub_path, opf_path)
            VALUES ('Test', 'zh', 'zh_cultivation', 'a.epub', 'content.opf')
            """
        )
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term) VALUES (1, '林枫', 'Lin Feng')"
        )

    bad = migrations.Migration(
        LATEST_VERSION + 1, "explode", "ALTER TABLE does_not_exist ADD COLUMN x INTEGER;"
    )
    original_migrations = migrations.MIGRATIONS
    original_latest = migrations.LATEST_VERSION
    try:
        migrations.MIGRATIONS = original_migrations + (bad,)
        migrations.LATEST_VERSION = bad.version
        with pytest.raises(MigrationError):
            db.init_schema()
    finally:
        migrations.MIGRATIONS = original_migrations
        migrations.LATEST_VERSION = original_latest

    # Restored to the pre-migration state: old version, data intact, no
    # half-applied column from the failed script.
    assert get_version(db.db_path) == 1
    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT en_term FROM glossary WHERE src_term = '林枫'"
        ).fetchone()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(glossary)").fetchall()}
    assert row["en_term"] == "Lin Feng"
    assert "source" not in cols


async def test_scout_cannot_overwrite_user_glossary(tmp_path: Path) -> None:
    db = Database(tmp_path / "scout.db")
    db.init_schema()
    with db.write_conn() as conn:
        conn.execute(
            """
            INSERT INTO books (title_src, source_lang, genre_preset, epub_path, opf_path)
            VALUES ('Test', 'zh', 'zh_cultivation', 'a.epub', 'content.opf')
            """
        )
        conn.execute(
            "INSERT INTO chapters (book_id, chapter_index, spine_href) VALUES (1, 1, 'ch1')"
        )
        conn.execute(
            """
            INSERT INTO paragraphs
                (book_id, chapter_id, para_index, spine_href, node_xpath, raw_html,
                 src_text, src_clean_text, status)
            VALUES (1, 1, 0, 'ch1', '/p[1]', '<p>林枫站在山门前</p>', '林枫站在山门前', '林枫站在山门前', 'pending')
            """
        )
        conn.execute(
            "INSERT INTO glossary (book_id, src_term, en_term, source) VALUES (1, '林枫', 'Lin Feng', 'user')"
        )

    class FakeLLM:
        async def chat_json(self, **kwargs: object) -> tuple[dict[str, object], object]:
            return (
                {"terms": [{"src_term": "林枫", "en_term": "Lin Feng Jr", "category": "character"}]},
                None,
            )

    discovered = await run_entity_scout(db, FakeLLM(), 1)  # type: ignore[arg-type]

    with db.read_conn() as conn:
        row = conn.execute(
            "SELECT en_term, occurrences FROM glossary WHERE src_term = '林枫'"
        ).fetchone()
    # Nothing was inserted or updated, so the scout reports no changes; the
    # occurrence counter still moves so the glossary stays sorted by usage.
    assert discovered == []
    assert row["en_term"] == "Lin Feng"
    assert row["occurrences"] == 2
