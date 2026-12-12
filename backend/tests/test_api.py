from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

from app.db import Database
from app.deps import app_state
from app.main import app


def test_api_upload_glossary_reader_export(tmp_path: Path, monkeypatch, make_chinese_br_epub) -> None:
    test_db = Database(tmp_path / "api.db")
    test_db.init_schema()
    monkeypatch.setattr(app_state, "db", test_db)
    monkeypatch.setattr(app_state.worker, "db", test_db)
    monkeypatch.setattr("app.api.books.UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr("app.api.books.EXPORTS_DIR", tmp_path / "exports")

    epub_path = make_chinese_br_epub(tmp_path / "sample.epub")

    with TestClient(app) as client:
        # 1. Upload
        with open(epub_path, "rb") as fp:
            res = client.post(
                "/api/books/upload",
                files={"file": ("sample.epub", fp, "application/epub+zip")},
                data={"genre_preset": "zh_cultivation"},
            )
        assert res.status_code == 200
        book_id = res.json()["book_id"]

        # 2. List books
        books = client.get("/api/books").json()
        assert len(books) == 1
        assert books[0]["id"] == book_id

        # 3. Upsert glossary
        g_res = client.post(
            f"/api/glossary/{book_id}",
            json={
                "src_term": "林枫",
                "en_term": "Lin Feng",
                "category": "character",
                "gender_pronoun": "he/him",
                "locked": True,
            },
        )
        assert g_res.status_code == 200
        assert g_res.json()["en_term"] == "Lin Feng"

        # 4. Reader chapters + edit + FTS5 search
        chs = client.get(f"/api/reader/{book_id}/chapters").json()
        assert len(chs) >= 1
        ch_data = client.get(f"/api/reader/{book_id}/chapters/{chs[0]['id']}").json()
        p_id = ch_data["paragraphs"][0]["id"]

        patch_res = client.patch(
            f"/api/reader/paragraphs/{p_id}",
            json={"manual_override": "Chapter 1: Entering Azure Cloud Sect", "clear_flags": True},
        )
        assert patch_res.status_code == 200

        search_res = client.get(f"/api/reader/{book_id}/search?q=Azure").json()
        assert len(search_res) == 1

        # 5. System status & async model download endpoint
        sys_res = client.get("/api/system/status")
        assert sys_res.status_code == 200
        assert "local_models" in sys_res.json()

        async def _fake_run(_repo: str, _q: str) -> None:
            app_state.downloader.state.status = "completed"
            app_state.downloader.state.active = False

        monkeypatch.setattr(app_state.downloader, "_run_download", _fake_run)
        dl_res = client.post("/api/system/models/download", json={"model_id_or_repo": "qwen3-4b-instruct"})
        assert dl_res.status_code == 200
        assert dl_res.json()["model_id"] == "qwen3-4b-instruct"

        cancel_res = client.post("/api/system/models/download/cancel")
        assert cancel_res.status_code == 200

        # 6. Delete book cleanly
        del_res = client.delete(f"/api/books/{book_id}")
        assert del_res.status_code == 200
        assert del_res.json()["deleted"] == book_id
        assert client.get("/api/books").json() == []
        assert list((tmp_path / "uploads").glob("*.epub")) == []
