from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import books, cleanup, glossary, jobs, profiles, reader, system
from app.config import AUTO_RESUME_ACTIVE_BOOK, FRONTEND_DIST_DIR, ensure_local_dirs
from app.deps import app_state
from app.logging_setup import configure_logging
from app.migrations import MigrationError, SchemaTooNewError

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    ensure_local_dirs()
    configure_logging()
    try:
        app_state.db.init_schema()
    except (SchemaTooNewError, MigrationError) as exc:
        logger.critical("Database schema error: %s", exc)
        raise
    try:
        await asyncio.to_thread(app_state.db.backup)
    except Exception:
        logger.exception("Startup database backup failed")

    # Recover cleanly if a previous run crashed while 'running'. Keep a note of
    # the book so it can be resumed automatically below.
    with app_state.db.write_conn() as conn:
        running_rows = conn.execute("SELECT id FROM books WHERE status = 'running'").fetchall()
        running_ids = [int(row["id"]) for row in running_rows]
        conn.execute("UPDATE books SET status = 'paused' WHERE status = 'running'")

    if AUTO_RESUME_ACTIVE_BOOK and running_ids:
        can_resume = bool(app_state.server_mgr.config.external_base_url) or bool(
            app_state.server_mgr.list_local_models()
        )
        if can_resume:
            book_id = running_ids[0]
            try:
                await app_state.worker.start_book(book_id)
                logger.info("Auto-resumed book %s after restart", book_id)
            except Exception:
                logger.exception("Auto-resume failed for book %s", book_id)
        else:
            logger.warning("Book(s) %s were running but no GGUF model is available", running_ids)

    yield

    if app_state.worker is not None:
        await app_state.worker.shutdown()
    await app_state.server_mgr.stop()


app = FastAPI(title="Local AI Novel Translator", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(books.router)
app.include_router(jobs.router)
app.include_router(glossary.router)
app.include_router(reader.router)
app.include_router(system.router)
app.include_router(profiles.router)
app.include_router(cleanup.router)

assets_dir = FRONTEND_DIST_DIR / "assets"
if assets_dir.exists():
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")


@app.get("/{full_path:path}")
def serve_spa(full_path: str) -> FileResponse:
    if full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="API route not found")
    index_file = FRONTEND_DIST_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(
            status_code=503,
            detail="Frontend bundle not built yet. Run `npm run build` in frontend/.",
        )
    target = (FRONTEND_DIST_DIR / full_path).resolve()
    if full_path and target.is_file() and str(target).startswith(str(FRONTEND_DIST_DIR.resolve())):
        return FileResponse(target)
    return FileResponse(index_file)
