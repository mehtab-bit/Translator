"""Glossary revisions (Phase B) and backward revision planning (Phase D).

The book carries one monotonically increasing ``books.glossary_rev``. Every
meaningful glossary edit bumps it, stamps the row's own ``rev`` and appends an
audit row to ``glossary_revisions``. Phase D diffs that audit log, finds the
paragraphs the changed terms can affect, applies cosmetic renames
deterministically and marks the rest ``stale`` for re-translation.

``stale`` is a flag, never a status: stale rows keep their text and their
``done`` status, so progress counts and exports stay stable while they wait in
the queue. ``manual_override`` is never touched.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.db import Database
from app.translator.consistency import apply_pairs_to_text, is_safe_pair, normalize_key

# Fields that change what the translation should say. `locked` only affects
# queueing and is not a revision trigger.
SEMANTIC_FIELDS = (
    "gender_pronoun",
    "category",
    "speech_style",
    "relationships",
    "name_variants",
    "notes",
    "reading",
)
REVISION_FIELDS = ("en_term",) + SEMANTIC_FIELDS

STYLE_DEFAULTS: dict[str, str] = {
    "term_treatment": "keep",
    "spelling": "US",
    "name_order": "western",
}
TERM_TREATMENTS = ("keep", "translate", "explain")
SPELLINGS = ("US", "UK")
NAME_ORDERS = ("western", "original")

DEFAULT_REVISION_LIMIT = 200

def _is_latin_term(value: str) -> bool:
    return bool(value) and value.isascii() and any(ch.isalnum() for ch in value)


@dataclass
class TermChange:
    """One glossary edit, as Phase D sees it."""

    glossary_id: int | None
    src_term: str
    field: str
    old_value: str | None
    new_value: str | None
    kind: str  # 'cosmetic' | 'semantic'

    def as_dict(self) -> dict[str, Any]:
        return {
            "glossary_id": self.glossary_id,
            "src_term": self.src_term,
            "field": self.field,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "kind": self.kind,
        }


@dataclass
class ChangedTerm:
    """All changed fields for one glossary entry."""

    glossary_id: int | None
    src_term: str
    en_term: str | None
    name_variants: str = ""
    changes: list[TermChange] = field(default_factory=list)

    @property
    def kind(self) -> str:
        if any(c.kind == "semantic" for c in self.changes):
            return "semantic"
        return "cosmetic"

    def source_forms(self) -> list[str]:
        forms = [self.src_term]
        forms.extend(v.strip() for v in (self.name_variants or "").split(","))
        return [f for f in dict.fromkeys(forms) if f]

    def rename_pairs(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for change in self.changes:
            if change.field != "en_term":
                continue
            old = (change.old_value or "").strip()
            new = (change.new_value or "").strip()
            if old and new and is_safe_pair(old, new):
                pairs.append((old, new))
        return pairs

    def as_dict(self) -> dict[str, Any]:
        return {
            "glossary_id": self.glossary_id,
            "src_term": self.src_term,
            "en_term": self.en_term,
            "name_variants": self.name_variants,
            "kind": self.kind,
            "changes": [c.as_dict() for c in self.changes],
        }


def classify_field_change(field_name: str, old: Any, new: Any) -> str | None:
    """Cosmetic changes can be applied by rules; everything else needs the model."""
    old_s = "" if old is None else str(old).strip()
    new_s = "" if new is None else str(new).strip()
    if old_s == new_s:
        return None
    if field_name == "en_term":
        if old_s and new_s and normalize_key(old_s) == normalize_key(new_s):
            return "cosmetic"
        return "semantic"
    if field_name in SEMANTIC_FIELDS:
        return "semantic"
    return None


def bump_glossary_rev(conn: Any, book_id: int) -> int:
    """Increase the book's glossary revision and return the new value."""
    row = conn.execute(
        """
        UPDATE books
        SET glossary_rev = glossary_rev + 1, updated_at = datetime('now')
        WHERE id = ?
        RETURNING glossary_rev
        """,
        (book_id,),
    ).fetchone()
    return int(row["glossary_rev"]) if row else 0


def record_glossary_change(
    conn: Any,
    book_id: int,
    glossary_id: int | None,
    src_term: str,
    action: str,
    changes: list[tuple[str, Any, Any]],
    bump: bool = True,
) -> int | None:
    """Audit one edit; bump the book revision once if anything meaningful changed.

    Returns the new book revision, or None when no tracked field changed.
    """
    interesting = [
        (name, old, new)
        for name, old, new in changes
        if name in REVISION_FIELDS and classify_field_change(name, old, new) is not None
    ]
    if not interesting:
        return None

    rev = bump_glossary_rev(conn, book_id) if bump else _current_rev(conn, book_id)
    if glossary_id is not None:
        conn.execute("UPDATE glossary SET rev = ? WHERE id = ?", (rev, glossary_id))
    for name, old, new in interesting:
        conn.execute(
            """
            INSERT INTO glossary_revisions
                (book_id, glossary_id, rev, action, field, old_value, new_value, src_term)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                book_id,
                glossary_id,
                rev,
                action,
                name,
                None if old is None else str(old),
                None if new is None else str(new),
                src_term,
            ),
        )
    return rev


def _current_rev(conn: Any, book_id: int) -> int:
    row = conn.execute("SELECT glossary_rev FROM books WHERE id = ?", (book_id,)).fetchone()
    return int(row["glossary_rev"]) if row else 0


def _row_dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}


def term_changes_from_audit(conn: Any, book_id: int, since_rev: int) -> list[ChangedTerm]:
    rows = conn.execute(
        """
        SELECT r.*, g.en_term AS current_en, g.name_variants AS current_variants
        FROM glossary_revisions r
        LEFT JOIN glossary g ON g.id = r.glossary_id
        WHERE r.book_id = ? AND r.rev > ?
        ORDER BY r.rev ASC, r.id ASC
        """,
        (book_id, since_rev),
    ).fetchall()
    grouped: dict[tuple[Any, str], ChangedTerm] = {}
    for row in rows:
        key = (row["glossary_id"], row["src_term"])
        term = grouped.get(key)
        if term is None:
            term = ChangedTerm(
                glossary_id=row["glossary_id"],
                src_term=row["src_term"],
                en_term=row["current_en"],
                name_variants=row["current_variants"] or "",
            )
            grouped[key] = term
        kind = classify_field_change(row["field"], row["old_value"], row["new_value"]) or "semantic"
        term.changes.append(
            TermChange(
                glossary_id=row["glossary_id"],
                src_term=row["src_term"],
                field=row["field"],
                old_value=row["old_value"],
                new_value=row["new_value"],
                kind=kind,
            )
        )
    return list(grouped.values())


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def find_affected_paragraphs(
    conn: Any,
    book_id: int,
    terms: list[ChangedTerm],
    limit: int = DEFAULT_REVISION_LIMIT,
) -> tuple[list[dict[str, Any]], bool]:
    """Paragraphs whose current text mentions a changed term.

    Source matching uses LIKE rather than FTS5: the unicode61 tokenizer keeps a
    whole CJK sentence as one token, so a name inside a sentence would never
    match a MATCH query. English old names use FTS5, where Latin word
    tokenisation works correctly.
    """
    if not terms:
        return [], False

    sql_parts: list[str] = []
    params: list[Any] = []
    for term in terms:
        for form in term.source_forms():
            sql_parts.append("p.src_text LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(form)}%")

    # Old English spellings of renamed terms: match translated text too.
    for term in terms:
        for change in term.changes:
            old = (change.old_value or "").strip()
            if change.field != "en_term" or not old or old == change.new_value:
                continue
            if not _is_latin_term(old):
                continue
            if len(old) < 3:
                continue
            sql_parts.append("lower(p.src_text) LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(old.casefold())}%")
            sql_parts.append("lower(p.trans_text) LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(old.casefold())}%")

    if not sql_parts:
        return [], False

    where = " OR ".join(sql_parts)
    rows = conn.execute(
        f"""
        SELECT p.id, p.chapter_id, p.para_index, p.status, p.src_text,
               COALESCE(p.manual_override, p.polish_text, p.trans_text) AS current_text,
               c.chapter_index
        FROM paragraphs p
        JOIN chapters c ON c.id = p.chapter_id
        WHERE p.book_id = ?
          AND p.status IN ('done', 'qa_flagged')
          AND ({where})
        ORDER BY c.chapter_index ASC, p.para_index ASC
        LIMIT ?
        """,
        (book_id, *params, limit + 1),
    ).fetchall()
    capped = len(rows) > limit
    rows = rows[:limit]

    affected: list[dict[str, Any]] = []
    for row in rows:
        matched_terms = [
            term
            for term in terms
            if any(form in (row["src_text"] or "") for form in term.source_forms())
        ]
        kind = "semantic" if any(t.kind == "semantic" for t in matched_terms) else "cosmetic"
        affected.append(
            {
                "paragraph_id": row["id"],
                "chapter_id": row["chapter_id"],
                "chapter_index": row["chapter_index"],
                "para_index": row["para_index"],
                "status": row["status"],
                "src": _snippet(row["src_text"]),
                "current": _snippet(row["current_text"]),
                "terms": [t.src_term for t in matched_terms],
                "kind": kind,
            }
        )
    return affected, capped


def _snippet(text: str | None, limit: int = 160) -> str:
    value = (text or "").strip().replace("\n", " ")
    return value if len(value) <= limit else value[: limit - 1] + "…"


def plan_revision(
    db: Database,
    book_id: int,
    since_rev: int | None = 0,
    limit: int = DEFAULT_REVISION_LIMIT,
) -> dict[str, Any]:
    """Preview what a revision run would touch, without changing anything."""
    with db.read_conn() as conn:
        book = conn.execute("SELECT glossary_rev FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            raise ValueError(f"Book {book_id} not found")
        current_rev = int(book["glossary_rev"])
        since = 0 if since_rev is None else max(0, min(int(since_rev), current_rev))
        terms = term_changes_from_audit(conn, book_id, since)
        affected, capped = find_affected_paragraphs(conn, book_id, terms, limit)

    cosmetic_terms = [t for t in terms if t.kind == "cosmetic"]
    semantic_terms = [t for t in terms if t.kind == "semantic"]
    cosmetic_paragraphs = [p for p in affected if p["kind"] == "cosmetic"]
    semantic_paragraphs = [p for p in affected if p["kind"] == "semantic"]
    return {
        "book_id": book_id,
        "glossary_rev": current_rev,
        "since_rev": since,
        "changed_terms": [t.as_dict() for t in terms],
        "cosmetic_terms": [t.as_dict() for t in cosmetic_terms],
        "semantic_terms": [t.as_dict() for t in semantic_terms],
        "affected": affected,
        "affected_count": len(affected),
        "cosmetic_count": len(cosmetic_paragraphs),
        "semantic_count": len(semantic_paragraphs),
        "cosmetic_paragraphs": cosmetic_paragraphs,
        "semantic_paragraphs": semantic_paragraphs,
        "capped": capped,
        "limit": limit,
        "can_apply": bool(terms and affected),
    }


def save_paragraph_revision(
    conn: Any,
    paragraph_id: int,
    book_id: int,
    text: str | None,
    stage: str,
    glossary_rev: int,
) -> None:
    """Keep the outgoing text so a revision can be undone."""
    row = conn.execute(
        "SELECT COALESCE(MAX(rev), 0) + 1 AS next_rev FROM paragraph_revisions WHERE paragraph_id = ?",
        (paragraph_id,),
    ).fetchone()
    next_rev = int(row["next_rev"]) if row else 1
    conn.execute(
        """
        INSERT INTO paragraph_revisions (paragraph_id, book_id, rev, text, stage, glossary_rev)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (paragraph_id, book_id, next_rev, text, stage, glossary_rev),
    )


def apply_revision(
    db: Database,
    book_id: int,
    since_rev: int | None = 0,
    limit: int = DEFAULT_REVISION_LIMIT,
    mode: str = "all",
) -> dict[str, Any]:
    """Apply a planned revision run.

    ``mode='cosmetic'`` only rewrites safe spelling variants; ``mode='semantic'``
    only marks paragraphs stale; ``mode='all'`` does both.
    """
    plan = plan_revision(db, book_id, since_rev, limit)
    if not plan["changed_terms"]:
        return {**plan, "renamed": 0, "marked_stale": 0}

    current_rev = plan["glossary_rev"]
    pairs: list[tuple[str, str]] = []
    if mode in ("all", "cosmetic"):
        for term in plan["cosmetic_terms"]:
            pairs.extend(_pairs_from_dict(term))

    renamed = 0
    marked_stale = 0
    stale_ids = [p["paragraph_id"] for p in plan["semantic_paragraphs"]]
    cosmetic_ids = [p["paragraph_id"] for p in plan["cosmetic_paragraphs"]]

    with db.write_conn() as conn:
        if pairs and cosmetic_ids:
            rows = conn.execute(
                f"""
                SELECT id, trans_text, polish_text, manual_override,
                       COALESCE(manual_override, polish_text, trans_text) AS effective
                FROM paragraphs
                WHERE id IN ({','.join('?' * len(cosmetic_ids))})
                """,
                cosmetic_ids,
            ).fetchall()
            for row in rows:
                if row["manual_override"]:
                    # A manual override is authoritative: never rewrite it.
                    continue
                trans = row["trans_text"]
                polish = row["polish_text"]
                new_trans = apply_pairs_to_text(trans, pairs) if trans else trans
                new_polish = apply_pairs_to_text(polish, pairs) if polish else polish
                if new_trans == trans and new_polish == polish:
                    continue
                save_paragraph_revision(
                    conn,
                    row["id"],
                    book_id,
                    row["effective"],
                    "cosmetic_revision",
                    current_rev,
                )
                conn.execute(
                    """
                    UPDATE paragraphs
                    SET trans_text = ?, polish_text = ?,
                        glossary_rev_used = ?, updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (new_trans, new_polish, current_rev, row["id"]),
                )
                renamed += 1

        if stale_ids and mode in ("all", "semantic"):
            placeholders = ",".join("?" * len(stale_ids))
            marked_stale = conn.execute(
                f"""
                UPDATE paragraphs
                SET stale = 1, updated_at = datetime('now')
                WHERE id IN ({placeholders}) AND stale = 0
                """,
                stale_ids,
            ).rowcount

        detail = f"{renamed} paragraph(s) renamed"
        if marked_stale:
            detail += f", {marked_stale} marked stale for re-translation"
        conn.execute(
            "INSERT INTO jobs_log (book_id, level, message) VALUES (?, 'info', ?)",
            (
                book_id,
                f"Glossary revision {plan['since_rev']} -> {current_rev}: {detail}.",
            ),
        )

    return {**plan, "renamed": renamed, "marked_stale": marked_stale}


def _pairs_from_dict(term: dict[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for change in term.get("changes", []):
        if change.get("field") != "en_term" or change.get("kind") != "cosmetic":
            continue
        old = (change.get("old_value") or "").strip()
        new = (change.get("new_value") or "").strip()
        if old and new and is_safe_pair(old, new):
            pairs.append((old, new))
    return pairs


def mark_stale(db: Database, book_id: int, paragraph_ids: list[int]) -> int:
    if not paragraph_ids:
        return 0
    with db.write_conn() as conn:
        placeholders = ",".join("?" * len(paragraph_ids))
        return conn.execute(
            f"UPDATE paragraphs SET stale = 1 WHERE book_id = ? AND id IN ({placeholders})",
            (book_id, *paragraph_ids),
        ).rowcount


def revision_history(db: Database, book_id: int, limit: int = 100) -> dict[str, Any]:
    with db.read_conn() as conn:
        book = conn.execute("SELECT glossary_rev FROM books WHERE id = ?", (book_id,)).fetchone()
        rows = conn.execute(
            """
            SELECT rev, action, field, old_value, new_value, src_term, created_at
            FROM glossary_revisions
            WHERE book_id = ?
            ORDER BY rev DESC, id DESC
            LIMIT ?
            """,
            (book_id, limit),
        ).fetchall()
    return {
        "book_id": book_id,
        "glossary_rev": int(book["glossary_rev"]) if book else 0,
        "entries": [dict(r) for r in rows],
    }


# --- style sheet -----------------------------------------------------------


def normalize_style(book: Any) -> dict[str, str]:
    """Book-level style sheet, stored in ``books.settings_json['style']``."""
    raw = _row_dict(book)
    settings = Database.parse_json_field(raw.get("settings_json"), {}) or {}
    style = dict(STYLE_DEFAULTS)
    style["honorific_policy"] = raw.get("honorifics_mode") or "keep"
    stored = settings.get("style")
    if isinstance(stored, dict):
        for key in STYLE_DEFAULTS:
            value = stored.get(key)
            if isinstance(value, str) and value in _allowed(key):
                style[key] = value
        policy = stored.get("honorific_policy")
        if policy in ("keep", "localize", "drop"):
            style["honorific_policy"] = policy
    return style


def _allowed(key: str) -> tuple[str, ...]:
    return {
        "term_treatment": TERM_TREATMENTS,
        "spelling": SPELLINGS,
        "name_order": NAME_ORDERS,
        "honorific_policy": ("keep", "localize", "drop"),
    }[key]


def style_instructions(style: dict[str, str]) -> str:
    """Human-readable style sheet for the translation prompt."""
    lines: list[str] = []
    treatment = style.get("term_treatment", "keep")
    if treatment == "keep":
        lines.append(
            "Cultivation/game terms: keep the established glossary translation, "
            "never invent synonyms."
        )
    elif treatment == "translate":
        lines.append(
            "Cultivation/game terms: translate them into plain descriptive English "
            "unless the glossary fixes a term."
        )
    else:
        lines.append(
            "Cultivation/game terms: keep the glossary term and make its meaning "
            "clear from context on first use."
        )
    spelling = style.get("spelling", "US")
    lines.append(f"Spelling: use {spelling} English consistently (color/colour, -ize/-ise).")
    order = style.get("name_order", "western")
    if order == "western":
        lines.append("Name order: given name first, family name last (Western order).")
    else:
        lines.append("Name order: keep the original family-name-first order.")
    return "Style sheet:\n" + "\n".join(f"- {line}" for line in lines)


def style_update(settings: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a style patch into a settings dict, dropping invalid values."""
    updated = dict(settings or {})
    current = updated.get("style")
    style = dict(current) if isinstance(current, dict) else {}
    for key in STYLE_DEFAULTS:
        if key not in patch:
            continue
        value = patch[key]
        if value is None:
            style.pop(key, None)
        elif isinstance(value, str) and value in _allowed(key):
            style[key] = value
    if style:
        updated["style"] = style
    else:
        updated.pop("style", None)
    return updated


__all__ = [
    "DEFAULT_REVISION_LIMIT",
    "ChangedTerm",
    "TermChange",
    "apply_revision",
    "bump_glossary_rev",
    "classify_field_change",
    "find_affected_paragraphs",
    "mark_stale",
    "normalize_style",
    "plan_revision",
    "record_glossary_change",
    "revision_history",
    "save_paragraph_revision",
    "style_instructions",
    "style_update",
]
