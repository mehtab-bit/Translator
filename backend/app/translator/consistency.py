from __future__ import annotations

import logging
import re
from typing import Any

from app.db import Database

logger = logging.getLogger(__name__)

CJK_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]")
MAX_REPLACEMENTS = 25
MAX_TERM_LEN = 80


def normalize_key(term: str) -> str:
    """Case/spacing/punctuation-insensitive identity for a proper noun."""
    return re.sub(r"[^a-z0-9]", "", term.casefold())


def is_safe_pair(src: str, dst: str) -> bool:
    """Only accept variants of the *same* term, so a bad model edit cannot rewrite prose.

    Allowed: case, spacing, hyphenation, and punctuation differences in a proper
    noun (e.g. 'LinFeng' -> 'Lin Feng', 'Qing Yun Sect' -> 'Qingyun Sect').
    Rejected: different words, ordinary lowercase words, CJK, or long text.
    """
    src = src.strip()
    dst = dst.strip()
    if not src or not dst or src == dst:
        return False
    if len(src) < 3 or len(dst) < 3 or len(src) > MAX_TERM_LEN or len(dst) > MAX_TERM_LEN:
        return False
    if normalize_key(src) != normalize_key(dst):
        return False
    if not (any(c.isupper() for c in src) or any(c.isupper() for c in dst)):
        return False
    if CJK_RE.search(src) or CJK_RE.search(dst):
        return False
    return True


def sanitize_replacements(raw: Any) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        src = str(item.get("from", "")).strip()
        dst = str(item.get("to", "")).strip()
        if not is_safe_pair(src, dst):
            continue
        key = (src.casefold(), dst)
        if key in seen:
            continue
        seen.add(key)
        pairs.append((src, dst))
        if len(pairs) >= MAX_REPLACEMENTS:
            break
    return pairs


def apply_pairs_to_text(text: str, pairs: list[tuple[str, str]]) -> str:
    """Replace whole-word variants, longest first, without touching substrings."""
    for src, dst in sorted(pairs, key=lambda p: len(p[0]), reverse=True):
        pattern = re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(src)}(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        text = pattern.sub(dst, text)
    return text


def is_valid_title(candidate: str, current: str) -> bool:
    candidate = candidate.strip()
    if not candidate or len(candidate) > 160:
        return False
    if candidate == (current or "").strip():
        return False
    if CJK_RE.search(candidate):
        return False
    return True


def apply_replacements_to_db(
    db: Database,
    pairs: list[tuple[str, str]],
    book_id: int | None = None,
    chapter_id: int | None = None,
) -> int:
    """Apply safe replacements in place. Manual overrides are never touched."""
    if not pairs:
        return 0
    if book_id is None and chapter_id is None:
        return 0

    if chapter_id is not None:
        scope_sql = "chapter_id = ?"
        params: tuple[Any, ...] = (chapter_id,)
    else:
        scope_sql = "book_id = ?"
        params = (book_id,)

    changed = 0
    with db.write_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT id, trans_text, polish_text
            FROM paragraphs
            WHERE {scope_sql}
              AND status IN ('done', 'qa_flagged', 'skipped')
            """,
            params,
        ).fetchall()
        updates: list[tuple[str | None, str | None, int]] = []
        for row in rows:
            trans = row["trans_text"]
            polish = row["polish_text"]
            new_trans = apply_pairs_to_text(trans, pairs) if trans else trans
            new_polish = apply_pairs_to_text(polish, pairs) if polish else polish
            if new_trans != trans or new_polish != polish:
                updates.append((new_trans, new_polish, row["id"]))
        if updates:
            conn.executemany(
                """
                UPDATE paragraphs
                SET trans_text = ?, polish_text = ?, updated_at = datetime('now')
                WHERE id = ?
                """,
                updates,
            )
            changed = len(updates)
    return changed
