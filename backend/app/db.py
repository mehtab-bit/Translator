from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.config import DB_BACKUP_KEEP, DB_PATH
from app.migrations import get_version, run_migrations

_WRITE_LOCK = threading.RLock()


class Database:
    """Thread-safe SQLite WAL repository manager."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or DB_PATH

    def init_schema(self) -> None:
        """Create or upgrade the schema. Safe to call on every startup."""
        run_migrations(self)

    def schema_version(self) -> int:
        return get_version(self.db_path)

    def backup(self, keep: int = DB_BACKUP_KEEP) -> Path | None:
        """Create a consistent SQLite backup and prune old copies."""
        if not self.db_path.exists():
            return None
        backup_dir = self.db_path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        dest = backup_dir / f"{self.db_path.stem}-{stamp}.db"
        with self.read_conn() as src:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
        backups = sorted(backup_dir.glob(f"{self.db_path.stem}-*.db"))
        for old in backups[:-keep]:
            old.unlink(missing_ok=True)
        return dest

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_conn(self) -> Iterator[sqlite3.Connection]:
        with _WRITE_LOCK:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def log_job(self, book_id: int, level: str, message: str) -> None:
        with self.write_conn() as conn:
            conn.execute(
                "INSERT INTO jobs_log (book_id, level, message) VALUES (?, ?, ?)",
                (book_id, level, message),
            )

    def refresh_book_counts(self, book_id: int) -> dict[str, int]:
        with self.write_conn() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_paras,
                    SUM(CASE WHEN status IN ('done', 'skipped', 'qa_flagged', 'suppressed') THEN 1 ELSE 0 END) AS done_paras,
                    SUM(CASE WHEN status = 'qa_flagged' THEN 1 ELSE 0 END) AS flagged_paras,
                    SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_paras
                FROM paragraphs
                WHERE book_id = ?
                """,
                (book_id,),
            ).fetchone()
            ch_row = conn.execute(
                "SELECT COUNT(*) AS total_chapters FROM chapters WHERE book_id = ?",
                (book_id,),
            ).fetchone()
            total_paras = int(row["total_paras"] or 0)
            done_paras = int(row["done_paras"] or 0)
            flagged_paras = int(row["flagged_paras"] or 0)
            error_paras = int(row["error_paras"] or 0)
            total_chapters = int(ch_row["total_chapters"] or 0)
            conn.execute(
                """
                UPDATE books
                SET total_chapters = ?, total_paras = ?, done_paras = ?, updated_at = datetime('now')
                WHERE id = ?
                """,
                (total_chapters, total_paras, done_paras, book_id),
            )
            return {
                "total_chapters": total_chapters,
                "total_paras": total_paras,
                "done_paras": done_paras,
                "flagged_paras": flagged_paras,
                "error_paras": error_paras,
            }

    @staticmethod
    def effective_translation(row: sqlite3.Row | dict[str, Any]) -> str | None:
        return row["manual_override"] or row["polish_text"] or row["trans_text"]

    @staticmethod
    def parse_json_field(value: str | None, default: Any) -> Any:
        if not value:
            return default
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
