from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.deps import app_state
from app.epub.exporter import export_book_epub
from app.epub.snapshots import SnapshotBlocked, SnapshotError, build_snapshot, chapter_readiness
from app.main import app


def _make_book(
    db: Database, tmp_path: Path, chapters: int = 3, paras_per_chapter: int = 2
) -> int:
    """Create a book directly in the DB so chapters can span a range."""
    with db.write_conn() as conn:
        conn.execute(
            """
            INSERT INTO books
                (title_src, title_en, author_src, source_lang, genre_preset,
                 epub_path, opf_path, total_paras, done_paras)
            VALUES ('测试', 'Test Novel', '作者', 'zh', 'zh_cultivation', ?, 'OPS/package.opf', ?, ?)
            """,
            (str(tmp_path / "missing.epub"), chapters * paras_per_chapter, chapters * paras_per_chapter),
        )
        book_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        for index in range(1, chapters + 1):
            conn.execute(
                """
                INSERT INTO chapters
                    (book_id, chapter_index, title_src, title_en, spine_href, status)
                VALUES (?, ?, ?, ?, ?, 'done')
                """,
                (
                    book_id,
                    index,
                    f"第{index}章",
                    f"Chapter {index}",
                    f"text/ch{index}.xhtml",
                ),
            )
            chapter_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            for para_index in range(paras_per_chapter):
                src = f"第{index}章第{para_index}段原文"
                conn.execute(
                    """
                    INSERT INTO paragraphs
                        (book_id, chapter_id, para_index, spine_href, node_xpath, raw_html,
                         src_text, src_clean_text, trans_text, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'done')
                    """,
                    (
                        book_id,
                        chapter_id,
                        para_index,
                        f"text/ch{index}.xhtml",
                        f"/p[{para_index + 1}]",
                        f"<p>{src}</p>",
                        src,
                        src,
                        f"Chapter {index} paragraph {para_index} text.",
                    ),
                )
    return book_id


def _read_epub_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return "\n".join(
            zf.read(name).decode("utf-8", errors="replace")
            for name in zf.namelist()
            if name.endswith((".xhtml", ".html"))
        )


def test_readiness_reports_per_chapter_state(tmp_path: Path) -> None:
    db = Database(tmp_path / "r.db")
    db.init_schema()
    book_id = _make_book(db, tmp_path)
    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET status = 'pending', trans_text = NULL WHERE book_id = ? AND para_index = 1",
            (book_id,),
        )

    readiness = chapter_readiness(db, book_id, 1, 2)
    assert readiness["totals"]["pending"] == 2
    assert readiness["eligible"] is False
    assert [c["eligible"] for c in readiness["chapters"]] == [False, False]
    # Chapter 3 is outside the range.
    assert [c["chapter_index"] for c in readiness["chapters"]] == [1, 2]


def test_early_snapshot_covers_only_requested_range(tmp_path: Path) -> None:
    db = Database(tmp_path / "s.db")
    db.init_schema()
    book_id = _make_book(db, tmp_path)

    row = build_snapshot(db, book_id, "early", 1, 2, output_dir=tmp_path / "exports")

    assert row["kind"] == "early"
    assert row["chapter_from"] == 1 and row["chapter_to"] == 2
    assert row["glossary_rev"] == 0
    assert row["file_size"] > 0

    out_path = Path(row["file_path"])
    assert out_path.exists()
    assert out_path.parent == (tmp_path / "exports")
    assert hashlib.sha256(out_path.read_bytes()).hexdigest() == row["file_sha256"]

    text = _read_epub_text(out_path)
    assert "Chapter 1 paragraph 0 text." in text
    assert "Chapter 2 paragraph 1 text." in text
    assert "Chapter 3 paragraph 0 text." not in text

    manifest_path = out_path.with_name(out_path.stem + ".manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["chapter_from"] == 1
    assert [c["chapter_index"] for c in manifest["chapters"]] == [1, 2]
    assert all(len(c["sha256"]) == 64 for c in manifest["chapters"])


def test_snapshot_blocks_on_pending_and_error(tmp_path: Path) -> None:
    db = Database(tmp_path / "b.db")
    db.init_schema()
    book_id = _make_book(db, tmp_path)
    exports = tmp_path / "exports"

    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET status = 'pending', trans_text = NULL WHERE book_id = ? AND chapter_id = 1 AND para_index = 0",
            (book_id,),
        )
    with pytest.raises(SnapshotBlocked) as pending:
        build_snapshot(db, book_id, "early", 1, 1, output_dir=exports)
    assert pending.value.readiness["totals"]["pending"] == 1

    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET status = 'done', trans_text = 'ok' WHERE book_id = ? AND chapter_id = 1 AND para_index = 0",
            (book_id,),
        )
        conn.execute(
            "UPDATE paragraphs SET status = 'error', trans_text = NULL WHERE book_id = ? AND chapter_id = 2 AND para_index = 1",
            (book_id,),
        )
    with pytest.raises(SnapshotBlocked) as failed:
        build_snapshot(db, book_id, "early", 1, 2, output_dir=exports)
    assert failed.value.readiness["totals"]["error"] == 1

    # Nothing half-written: no EPUB, no snapshot row.
    assert not exports.exists() or not any(exports.glob("*.epub"))
    with db.read_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM export_snapshots").fetchone()[0] == 0


def test_allow_errors_inserts_placeholder(tmp_path: Path) -> None:
    db = Database(tmp_path / "p.db")
    db.init_schema()
    book_id = _make_book(db, tmp_path, chapters=1)
    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET status = 'error', trans_text = NULL WHERE book_id = ? AND para_index = 0",
            (book_id,),
        )

    row = build_snapshot(
        db, book_id, "early", 1, 1, allow_errors=True, output_dir=tmp_path / "exports"
    )
    text = _read_epub_text(Path(row["file_path"]))
    assert "[Translation unavailable]" in text
    assert "第1章第0段原文" not in text


def test_snapshots_are_immutable(tmp_path: Path) -> None:
    db = Database(tmp_path / "i.db")
    db.init_schema()
    book_id = _make_book(db, tmp_path, chapters=1)

    first = build_snapshot(db, book_id, "early", 1, 1, output_dir=tmp_path / "exports")
    first_path = Path(first["file_path"])
    first_bytes = first_path.read_bytes()

    with db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET trans_text = 'Rewritten paragraph.' WHERE book_id = ?",
            (book_id,),
        )

    second = build_snapshot(db, book_id, "early", 1, 1, output_dir=tmp_path / "exports")

    assert second["snapshot_id"] != first["snapshot_id"]
    assert second["file_path"] != first["file_path"]
    # The earlier snapshot is untouched by later edits.
    assert first_path.read_bytes() == first_bytes
    assert hashlib.sha256(first_bytes).hexdigest() == first["file_sha256"]
    assert "Rewritten paragraph." in _read_epub_text(Path(second["file_path"]))


def test_range_export_requires_clean_mode_and_valid_order(tmp_path: Path) -> None:
    db = Database(tmp_path / "v.db")
    db.init_schema()
    book_id = _make_book(db, tmp_path, chapters=2)

    with pytest.raises(ValueError):
        export_book_epub(db, book_id, mode="preserve", chapter_from=1, chapter_to=2)
    with pytest.raises(ValueError):
        export_book_epub(db, book_id, mode="clean", chapter_from=2, chapter_to=1)

    out = export_book_epub(
        db, book_id, mode="clean", chapter_from=2, chapter_to=2, output_dir=tmp_path
    )
    text = _read_epub_text(out)
    assert "Chapter 2 paragraph 0 text." in text
    assert "Chapter 1 paragraph 0 text." not in text


def test_snapshot_api_roundtrip(tmp_path: Path, monkeypatch: Any) -> None:
    test_db = Database(tmp_path / "api.db")
    test_db.init_schema()
    monkeypatch.setattr(app_state, "db", test_db)
    monkeypatch.setattr(app_state.worker, "db", test_db)
    exports = tmp_path / "exports"
    monkeypatch.setattr("app.api.books.EXPORTS_DIR", exports)
    monkeypatch.setattr("app.epub.snapshots.EXPORTS_DIR", exports)

    book_id = _make_book(test_db, tmp_path)

    with TestClient(app) as client:
        readiness = client.get(
            f"/api/books/{book_id}/readiness",
            params={"chapter_from": 1, "chapter_to": 2},
        )
        assert readiness.status_code == 200
        assert readiness.json()["totals"]["pending"] == 0

        created = client.post(
            f"/api/books/{book_id}/snapshots",
            json={"kind": "early", "chapter_from": 1, "chapter_to": 2},
        )
        assert created.status_code == 200, created.text
        snapshot = created.json()

        listed = client.get(f"/api/books/{book_id}/snapshots").json()
        assert [s["snapshot_id"] for s in listed] == [snapshot["snapshot_id"]]

        download = client.get(
            f"/api/books/{book_id}/snapshots/{snapshot['snapshot_id']}/download"
        )
        assert download.status_code == 200
        assert download.headers["content-type"] == "application/epub+zip"

        # A checksum mismatch is reported instead of shipping a tampered file.
        Path(snapshot["file_path"]).write_bytes(b"corrupted")
        tampered = client.get(
            f"/api/books/{book_id}/snapshots/{snapshot['snapshot_id']}/download"
        )
        assert tampered.status_code == 409


def test_snapshot_api_returns_readiness_when_blocked(tmp_path: Path, monkeypatch: Any) -> None:
    test_db = Database(tmp_path / "api2.db")
    test_db.init_schema()
    monkeypatch.setattr(app_state, "db", test_db)
    monkeypatch.setattr(app_state.worker, "db", test_db)
    exports = tmp_path / "exports"
    monkeypatch.setattr("app.api.books.EXPORTS_DIR", exports)
    monkeypatch.setattr("app.epub.snapshots.EXPORTS_DIR", exports)

    book_id = _make_book(test_db, tmp_path, chapters=1)
    with test_db.write_conn() as conn:
        conn.execute(
            "UPDATE paragraphs SET status = 'pending', trans_text = NULL WHERE book_id = ?",
            (book_id,),
        )

    with TestClient(app) as client:
        res = client.post(
            f"/api/books/{book_id}/snapshots",
            json={"kind": "early", "chapter_from": 1, "chapter_to": 1},
        )
        assert res.status_code == 409
        assert res.json()["detail"]["totals"]["pending"] == 2

        bad = client.get(
            f"/api/books/{book_id}/readiness", params={"chapter_from": 50, "chapter_to": 60}
        )
        assert bad.status_code == 400


def test_snapshot_rejects_non_clean_mode(tmp_path: Path) -> None:
    db = Database(tmp_path / "m.db")
    db.init_schema()
    book_id = _make_book(db, tmp_path, chapters=1)
    with pytest.raises(SnapshotError):
        build_snapshot(db, book_id, "early", 1, 1, mode="preserve")
