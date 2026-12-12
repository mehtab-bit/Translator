from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.config import EXPORTS_DIR, UPLOADS_DIR
from app.deps import app_state
from app.epub.exporter import export_book_epub
from app.epub.parser import ingest_epub_to_db
from app.model_profiles import ProfileError, get_profile

router = APIRouter(prefix="/api/books", tags=["books"])


class BookPatchRequest(BaseModel):
    title_en: str | None = None
    author_en: str | None = None
    genre_preset: str | None = None
    honorifics_mode: str | None = None
    model_name: str | None = None
    profile: str | None = None
    polish_enabled: bool | None = None
    critic_enabled: bool | None = None
    consistency_enabled: bool | None = None
    max_batch_src_tokens: int | None = None
    max_batch_paras: int | None = None


class ExportRequest(BaseModel):
    mode: str = "preserve"  # 'preserve' or 'clean'
    include_untranslated: bool = True


@router.get("")
def list_books() -> list[dict[str, Any]]:
    with app_state.db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT b.*,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.book_id = b.id AND p.status = 'qa_flagged') AS qa_flagged_count,
                (SELECT COUNT(*) FROM paragraphs p WHERE p.book_id = b.id AND p.status = 'error') AS error_count,
                (SELECT COUNT(*) FROM glossary g WHERE g.book_id = b.id) AS glossary_count
            FROM books b
            ORDER BY b.updated_at DESC, b.id DESC
            """
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["settings"] = app_state.db.parse_json_field(d.pop("settings_json", "{}"), {})
        pct = round((d["done_paras"] / d["total_paras"]) * 100, 1) if d["total_paras"] > 0 else 0.0
        d["progress_pct"] = pct
        items.append(d)
    return items


@router.post("/upload")
async def upload_epub(
    file: UploadFile = File(...),
    genre_preset: str | None = Form(None),
    honorifics_mode: str = Form("keep"),
    source_lang: str | None = Form(None),
    filter_watermarks: bool = Form(True),
    seed_cultivation_glossary: bool = Form(True),
) -> dict[str, Any]:
    if not file.filename or not file.filename.lower().endswith(".epub"):
        raise HTTPException(status_code=400, detail="Only .epub files are supported")

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = f"{uuid.uuid4().hex[:8]}_{Path(file.filename).name}"
    dest_path = UPLOADS_DIR / safe_name

    with open(dest_path, "wb") as fp:
        shutil.copyfileobj(file.file, fp)

    try:
        book_id = ingest_epub_to_db(
            db=app_state.db,
            epub_path=dest_path,
            genre_preset=genre_preset or None,
            honorifics_mode=honorifics_mode,
            lang_override=source_lang or None,
            filter_watermarks=filter_watermarks,
            seed_cultivation_glossary=seed_cultivation_glossary,
        )
    except Exception as exc:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Failed to parse EPUB: {exc}") from exc

    return {"book_id": book_id}


@router.get("/{book_id}")
def get_book(book_id: int) -> dict[str, Any]:
    with app_state.db.read_conn() as conn:
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Book not found")
        d = dict(row)
        d["settings"] = app_state.db.parse_json_field(d.pop("settings_json", "{}"), {})
        return d


@router.patch("/{book_id}")
def update_book(book_id: int, body: BookPatchRequest) -> dict[str, Any]:
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Book not found")
        settings = app_state.db.parse_json_field(row["settings_json"], {})
        if body.model_name is not None:
            settings["model_name"] = body.model_name
        if body.profile is not None:
            if body.profile == "":
                settings.pop("profile", None)
            else:
                try:
                    profile = get_profile(body.profile)
                except ProfileError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                if "translate" not in profile.roles:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Profile {profile.name!r} cannot be used for translation",
                    )
                settings["profile"] = body.profile
        if body.polish_enabled is not None:
            settings["polish_enabled"] = body.polish_enabled
        if body.critic_enabled is not None:
            settings["critic_enabled"] = body.critic_enabled
        if body.consistency_enabled is not None:
            settings["consistency_enabled"] = body.consistency_enabled
        if body.max_batch_src_tokens is not None:
            settings["max_batch_src_tokens"] = max(200, min(1200, body.max_batch_src_tokens))
        if body.max_batch_paras is not None:
            settings["max_batch_paras"] = max(1, min(16, body.max_batch_paras))

        conn.execute(
            """
            UPDATE books
            SET title_en = COALESCE(?, title_en),
                author_en = COALESCE(?, author_en),
                genre_preset = COALESCE(?, genre_preset),
                honorifics_mode = COALESCE(?, honorifics_mode),
                settings_json = ?,
                updated_at = datetime('now')
            WHERE id = ?
            """,
            (
                body.title_en,
                body.author_en,
                body.genre_preset,
                body.honorifics_mode,
                json.dumps(settings),
                book_id,
            ),
        )
    return get_book(book_id)


@router.delete("/{book_id}")
def delete_book(book_id: int) -> dict[str, Any]:
    if app_state.worker and app_state.worker.is_busy() and app_state.worker.active_book_id == book_id:
        raise HTTPException(status_code=409, detail="Pause translation before deleting this book")
    with app_state.db.write_conn() as conn:
        row = conn.execute("SELECT epub_path FROM books WHERE id = ?", (book_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Book not found")
        epub_path = Path(row["epub_path"])
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
    epub_path.unlink(missing_ok=True)
    return {"deleted": book_id}


@router.post("/{book_id}/export")
def export_book(book_id: int, body: ExportRequest) -> dict[str, str]:
    if body.mode not in ("preserve", "clean"):
        raise HTTPException(status_code=400, detail="mode must be 'preserve' or 'clean'")
    try:
        out_path = export_book_epub(
            db=app_state.db,
            book_id=book_id,
            mode=body.mode,
            include_untranslated=body.include_untranslated,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "filename": out_path.name,
        "path": str(out_path),
        "download_url": f"/api/books/exports/{out_path.name}",
    }


@router.get("/exports/{filename}")
def download_export(filename: str) -> FileResponse:
    safe_path = (EXPORTS_DIR / Path(filename).name).resolve()
    if safe_path.parent != EXPORTS_DIR.resolve() or not safe_path.exists():
        raise HTTPException(status_code=404, detail="Export file not found")
    return FileResponse(
        path=safe_path,
        media_type="application/epub+zip",
        filename=safe_path.name,
    )
