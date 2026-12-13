from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from app.config import (
    DB_BACKUP_EVERY_BATCHES,
    MAX_CONSECUTIVE_BATCH_FAILURES,
    MAX_PARAGRAPH_RETRIES,
    PIPELINE_REV,
    BookTranslationDefaults,
)
from app.db import Database
from app.epub.inline_tags import strip_inline_markers
from app.glossary_revisions import (
    normalize_style,
    save_paragraph_revision,
    style_instructions,
)
from app.llm.client import (
    CONSISTENCY_JSON_SCHEMA,
    CRITIC_JSON_SCHEMA,
    TRANSLATION_JSON_SCHEMA,
    LocalLLMClient,
)
from app.llm.server_mgr import LlamaServerManager
from app.model_profiles import ModelProfile, resolve_profile
from app.priority import refresh_priority_ranges
from app.translator.consistency import (
    apply_replacements_to_db,
    is_valid_title,
    sanitize_replacements,
)
from app.translator.prompts import (
    build_book_consistency_messages,
    build_chapter_consistency_messages,
    build_critic_messages,
    build_polish_messages,
    build_repair_messages,
    build_summary_messages,
    build_translation_messages,
)
from app.translator.qa import check_batch_qa

logger = logging.getLogger(__name__)


def estimate_cjk_tokens(text: str) -> int:
    """Rough token count: CJK chars average ~1–1.5 tokens/char; ASCII ~0.35 tokens/char."""
    cjk = sum(1 for ch in text if "\u3040" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(cjk * 1.25 + other * 0.35))


class EventBus:
    """Lightweight in-process SSE broadcaster."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        msg = {"event": event_type, "data": data}
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass


class TranslationWorker:
    """Pausable, crash-safe background worker processing one book at a time."""

    def __init__(
        self,
        db: Database,
        server_mgr: LlamaServerManager,
        bus: EventBus,
    ) -> None:
        self.db = db
        self.server_mgr = server_mgr
        self.bus = bus
        self._task: asyncio.Task[None] | None = None
        self._pause_requested = False
        self._shutdown_requested = False
        self._user_pause_requested = False
        self._consecutive_batch_failures = 0
        self._batches_since_backup = 0
        self.max_consecutive_batch_failures = MAX_CONSECUTIVE_BATCH_FAILURES
        self.backup_every_batches = DB_BACKUP_EVERY_BATCHES
        self.active_book_id: int | None = None
        self.last_tps: float = 0.0
        self.tokens_recent: list[tuple[float, int]] = []

    def is_busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def is_pausing(self) -> bool:
        return self.is_busy() and self._pause_requested

    async def start_book(self, book_id: int) -> None:
        if self.is_busy():
            if self.active_book_id == book_id:
                return
            raise RuntimeError(f"Book {self.active_book_id} is currently translating. Pause it first.")

        self._pause_requested = False
        self._shutdown_requested = False
        self._user_pause_requested = False
        self._consecutive_batch_failures = 0
        self._batches_since_backup = 0
        self.active_book_id = book_id
        with self.db.write_conn() as conn:
            conn.execute(
                "UPDATE books SET status = 'running', updated_at = datetime('now') WHERE id = ?",
                (book_id,),
            )
        logger.info("Starting translation for book %s", book_id)
        self._task = asyncio.create_task(self._run_book_loop(book_id))

    def request_pause(self) -> None:
        """Ask the worker to stop after the current batch, without blocking the caller."""
        self._pause_requested = True
        self._user_pause_requested = True

    async def pause(self) -> None:
        self._pause_requested = True
        self._user_pause_requested = True
        if self._task and not self._task.done():
            await self._task

    async def shutdown(self, timeout: float = 15.0) -> None:
        """Give the worker a short chance to finish, then cancel so app shutdown cannot hang."""
        self._pause_requested = True
        self._shutdown_requested = True
        if self._task and not self._task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("Translation worker did not stop cleanly; cancelling")
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass

    def _profile_for(self, book: dict[str, Any], role: str = "translate") -> ModelProfile | None:
        settings = self.db.parse_json_field(book["settings_json"], {})
        # An explicit model choice is the legacy way of pinning a model; do not
        # let the implicit language default silently override it.
        return resolve_profile(
            settings,
            book["source_lang"],
            role,
            use_language_default=not bool(settings.get("model_name")),
        )

    def _model_name(self, book: dict[str, Any], role: str = "translate") -> str:
        settings = self.db.parse_json_field(book["settings_json"], {})
        profile = self._profile_for(book, role)
        if profile is not None and profile.model_file:
            return profile.model_file
        model_name = settings.get("model_name")
        if not model_name:
            local_models = self.server_mgr.list_local_models()
            if not local_models:
                raise RuntimeError("No .gguf models found in models/. Download a model first.")
            model_name = local_models[0]["name"]
        return str(model_name)

    def _temperature_ladder(self, book: dict[str, Any]) -> list[float]:
        profile = self._profile_for(book)
        if profile is None:
            return [0.3, 0.15, 0.05]
        return [profile.temperature, *profile.retry_temperatures]

    async def _ensure_llm(self, book: dict[str, Any]) -> LocalLLMClient:
        if not self.server_mgr.config.external_base_url:
            profile = self._profile_for(book)
            await self.server_mgr.ensure_running(
                self._model_name(book),
                ctx_size=profile.ctx_ladder[0] if profile else None,
                ctx_ladder=profile.ctx_ladder if profile else None,
            )
        return LocalLLMClient(
            base_url=self.server_mgr.base_url,
            use_prompt_cache=not bool(self.server_mgr.config.external_base_url),
        )

    async def _ensure_server(self, book: dict[str, Any]) -> None:
        """Re-check the local server between batches so a crash does not poison the book."""
        if not self.server_mgr.config.external_base_url:
            profile = self._profile_for(book)
            await self.server_mgr.ensure_running(
                self._model_name(book),
                ctx_size=profile.ctx_ladder[0] if profile else None,
                ctx_ladder=profile.ctx_ladder if profile else None,
            )

    def _match_glossary(self, book_id: int, batch_texts: list[str], limit: int = 35) -> list[dict[str, Any]]:
        combined = "\n".join(batch_texts)
        with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT src_term, en_term, category, gender_pronoun, notes, locked,
                       COALESCE(speech_style, '') AS speech_style,
                       COALESCE(relationships, '') AS relationships,
                       COALESCE(name_variants, '') AS name_variants
                FROM glossary
                WHERE book_id = ?
                ORDER BY length(src_term) DESC
                """,
                (book_id,),
            ).fetchall()
        matched: list[dict[str, Any]] = []
        for r in rows:
            forms = [r["src_term"]] + [
                v.strip() for v in r["name_variants"].split(",") if v.strip()
            ]
            if any(form and form in combined for form in forms):
                matched.append(dict(r))
                if len(matched) >= limit:
                    break
        return matched

    async def _translate_chapter_title(
        self,
        llm: LocalLLMClient,
        book: dict[str, Any],
        chapter: dict[str, Any],
    ) -> str | None:
        title_src = (chapter["title_src"] or "").strip()
        if not title_src or chapter["title_en"]:
            return chapter["title_en"]
        matched = self._match_glossary(book["id"], [title_src])
        sys_p, usr_p = build_translation_messages(
            genre_preset=book["genre_preset"],
            honorifics_mode=book["honorifics_mode"],
            batch_items=[{"id": 0, "text": title_src}],
            matched_glossary=matched,
            prev_context=[],
            rolling_summary="",
        )
        try:
            data, _ = await llm.chat_json(
                sys_p, usr_p, TRANSLATION_JSON_SCHEMA, schema_name="title_trans", temperature=0.2, max_tokens=160
            )
            items = data.get("translations") or []
            if items and items[0].get("en"):
                en_title = strip_inline_markers(str(items[0]["en"]).strip())
                with self.db.write_conn() as conn:
                    conn.execute("UPDATE chapters SET title_en = ? WHERE id = ?", (en_title, chapter["id"]))
                return en_title
        except Exception:
            pass
        return None

    async def _translate_batch_with_retries(
        self,
        llm: LocalLLMClient,
        book: dict[str, Any],
        chapter: dict[str, Any],
        batch_rows: list[dict[str, Any]],
        prev_context: list[dict[str, str]],
        polish_enabled: bool,
        max_output_tokens: int = 2400,
        glossary_limit: int = 35,
        critic_enabled: bool = True,
        style_sheet: str | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        batch_items = [{"id": r["id"], "text": r["src_clean_text"]} for r in batch_rows]
        matched_glossary = self._match_glossary(
            book["id"], [r["src_clean_text"] for r in batch_rows], limit=glossary_limit
        )
        sys_p, usr_p = build_translation_messages(
            genre_preset=book["genre_preset"],
            honorifics_mode=book["honorifics_mode"],
            batch_items=batch_items,
            matched_glossary=matched_glossary,
            prev_context=prev_context,
            rolling_summary=chapter["rolling_summary"] or "",
            chapter_title_src=chapter["title_en"] or chapter["title_src"],
            style_sheet=style_sheet,
        )

        temps = self._temperature_ladder(book)
        best_map: dict[int, str] = {}
        best_flags: dict[int, list[str]] = {}
        total_tps = 0.0
        attempts = 0

        for attempt, temp in enumerate(temps):
            attempts += 1
            try:
                data, res = await llm.chat_json(
                    sys_p,
                    usr_p,
                    TRANSLATION_JSON_SCHEMA,
                    schema_name="batch_translation",
                    temperature=temp,
                    max_tokens=max_output_tokens,
                )
                total_tps = res.tokens_per_sec
                translations = data.get("translations") or []
                ok, flags_by_id = check_batch_qa(batch_items, translations, matched_glossary)

                cur_map = {int(t["id"]): str(t["en"]).strip() for t in translations if "id" in t and "en" in t}
                if cur_map:
                    best_map = cur_map
                    best_flags = flags_by_id

                if ok:
                    break
            except Exception as exc:
                best_flags = {r["id"]: [f"llm_error:{type(exc).__name__}"] for r in batch_rows}

            # If a large batch fails alignment, split into single paragraphs on final retry
            if attempt == 1 and len(batch_rows) > 1 and any("missing_id" in fl for fl in best_flags.values()):
                split_results: list[dict[str, Any]] = []
                for row in batch_rows:
                    sub_res, sub_tps = await self._translate_batch_with_retries(
                        llm,
                        book,
                        chapter,
                        [row],
                        prev_context,
                        polish_enabled,
                        max_output_tokens=max_output_tokens,
                        glossary_limit=glossary_limit,
                        critic_enabled=critic_enabled,
                        style_sheet=style_sheet,
                    )
                    split_results.extend(sub_res)
                    total_tps = sub_tps or total_tps
                return split_results, total_tps

        # Targeted repair: only paragraphs with soft QA issues, never a full re-translation.
        repair_ids = {
            pid
            for pid, flags in best_flags.items()
            if flags
            and pid in best_map
            and not any(flag in ("missing_id", "empty_output") or flag.startswith("llm_error") for flag in flags)
        }
        if repair_ids:
            repair_items = [
                {
                    "id": r["id"],
                    "src": r["src_clean_text"],
                    "draft_en": best_map[r["id"]],
                    "issues": best_flags[r["id"]],
                }
                for r in batch_rows
                if r["id"] in repair_ids
            ]
            try:
                rsys, rusr = build_repair_messages(book["genre_preset"], repair_items, matched_glossary)
                rdata, rres = await llm.chat_json(
                    rsys,
                    rusr,
                    TRANSLATION_JSON_SCHEMA,
                    schema_name="repair",
                    temperature=0.1,
                    max_tokens=max_output_tokens,
                )
                repaired = {
                    int(item["id"]): str(item["en"]).strip()
                    for item in (rdata.get("translations") or [])
                    if "id" in item and "en" in item and str(item["en"]).strip()
                }
                for pid, en_text in repaired.items():
                    if pid in best_map:
                        best_map[pid] = en_text
                if repaired:
                    _, rechecked = check_batch_qa(
                        batch_items,
                        [{"id": pid, "en": en} for pid, en in best_map.items()],
                        matched_glossary,
                    )
                    for pid in repair_ids:
                        best_flags[pid] = rechecked.get(pid, [])
                    total_tps = rres.tokens_per_sec or total_tps
            except Exception as exc:
                logger.warning("Repair pass failed for book %s: %s", book["id"], exc)

        # LLM critic: catch semantic drift (wrong meaning, dropped clauses, wrong
        # speaker) that deterministic string checks cannot see. Only run when every
        # paragraph has a draft, so QA results stay comparable.
        if critic_enabled and batch_rows and len(best_map) == len(batch_rows):
            try:
                critic_items = [
                    {
                        "id": r["id"],
                        "source": r["src_clean_text"],
                        "draft_en": best_map[r["id"]],
                        "known_issues": best_flags.get(r["id"], []),
                    }
                    for r in batch_rows
                ]
                csys, cusr = build_critic_messages(
                    book["genre_preset"],
                    chapter["title_en"] or chapter["title_src"] or "",
                    critic_items,
                    matched_glossary,
                )
                cdata, cres = await llm.chat_json(
                    csys,
                    cusr,
                    CRITIC_JSON_SCHEMA,
                    schema_name="critic",
                    temperature=0.1,
                    max_tokens=max_output_tokens,
                )
                fixes: dict[int, str] = {}
                for item in cdata.get("issues") or []:
                    try:
                        pid = int(item["id"])
                        fixed = str(item["fixed_en"]).strip()
                    except (KeyError, TypeError, ValueError):
                        continue
                    if pid in best_map and fixed and fixed != best_map[pid]:
                        fixes[pid] = fixed

                if fixes:
                    hard_markers = (
                        "empty_output",
                        "cjk_leak",
                        "repetition_loop",
                        "meta_preamble",
                        "too_short",
                        "too_long_hallucination",
                    )
                    candidate = dict(best_map)
                    candidate.update(fixes)
                    _, rechecked = check_batch_qa(
                        batch_items,
                        [{"id": pid, "en": en} for pid, en in candidate.items()],
                        matched_glossary,
                    )
                    accepted = 0
                    for pid, fixed in fixes.items():
                        pid_flags = rechecked.get(pid, [])
                        if any(marker in flag for flag in pid_flags for marker in hard_markers):
                            continue  # keep the original draft rather than accept a broken fix
                        best_map[pid] = fixed
                        accepted += 1
                    if accepted:
                        total_tps = cres.tokens_per_sec or total_tps
                        _, final_flags = check_batch_qa(
                            batch_items,
                            [{"id": pid, "en": en} for pid, en in best_map.items()],
                            matched_glossary,
                        )
                        for pid in best_map:
                            best_flags[pid] = final_flags.get(pid, [])
            except Exception as exc:
                logger.warning("Critic pass failed for book %s: %s", book["id"], exc)

        results: list[dict[str, Any]] = []
        polished_map: dict[int, str] = {}

        if polish_enabled and best_map and not any(
            fl for fls in best_flags.values() for fl in fls if fl in ("missing_id", "empty_output")
        ):
            try:
                p_items = [
                    {"id": r["id"], "src": r["src_clean_text"], "en": best_map[r["id"]]}
                    for r in batch_rows
                    if r["id"] in best_map
                ]
                if p_items:
                    psys, pusr = build_polish_messages(book["genre_preset"], p_items)
                    pdata, _ = await llm.chat_json(
                        psys, pusr, TRANSLATION_JSON_SCHEMA, schema_name="polish",
                        temperature=0.25, max_tokens=max_output_tokens,
                    )
                    for item in pdata.get("translations") or []:
                        polished_map[int(item["id"])] = str(item["en"]).strip()
            except Exception:
                pass

        for r in batch_rows:
            pid = r["id"]
            en_text = best_map.get(pid)
            p_flags = best_flags.get(pid, [])
            status = "done" if (en_text and not p_flags) else ("qa_flagged" if en_text else "error")
            results.append(
                {
                    "id": pid,
                    "src_text": r["src_text"],
                    "en_text": en_text or "",
                    "polish_text": polished_map.get(pid),
                    "status": status,
                    "qa_flags": p_flags,
                    "retry_count": attempts - 1,
                    "tokens_out": max(1, len(en_text or "") // 4),
                }
            )
        return results, total_tps

    async def _run_chapter_consistency(
        self,
        llm: LocalLLMClient,
        book: dict[str, Any],
        chapter: dict[str, Any],
        max_output_tokens: int = 700,
    ) -> None:
        """Fix variant name/term spellings inside a finished chapter, and its title."""
        with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT COALESCE(manual_override, polish_text, trans_text) AS en
                FROM paragraphs
                WHERE chapter_id = ? AND status IN ('done', 'qa_flagged', 'skipped')
                ORDER BY para_index
                """,
                (chapter["id"],),
            ).fetchall()
        text = "\n".join(r["en"] for r in rows if r["en"])
        if len(text) < 200:
            return

        matched = self._match_glossary(book["id"], [text[:6000]])
        max_chars = 9000 if (
            self.server_mgr.config.external_base_url or self.server_mgr.active_ctx_size >= 6000
        ) else 3000
        sys_p, usr_p = build_chapter_consistency_messages(
            chapter["title_en"] or chapter["title_src"] or "", matched, text, max_chars=max_chars
        )
        try:
            data, _ = await llm.chat_json(
                sys_p,
                usr_p,
                CONSISTENCY_JSON_SCHEMA,
                schema_name="chapter_consistency",
                temperature=0.1,
                max_tokens=max_output_tokens,
            )
        except Exception as exc:
            logger.warning("Chapter consistency pass failed for chapter %s: %s", chapter["id"], exc)
            return

        pairs = sanitize_replacements(data.get("replacements"))
        changed = apply_replacements_to_db(self.db, pairs, chapter_id=chapter["id"])

        title_changed = False
        for item in data.get("titles") or []:
            try:
                cid = int(item["id"])
                candidate = str(item["en"]).strip()
            except (KeyError, TypeError, ValueError):
                continue
            if cid != int(chapter["id"]):
                continue
            current = chapter["title_en"] or chapter["title_src"] or ""
            if is_valid_title(candidate, current):
                with self.db.write_conn() as conn:
                    conn.execute(
                        "UPDATE chapters SET title_en = ? WHERE id = ?",
                        (candidate, chapter["id"]),
                    )
                chapter["title_en"] = candidate
                title_changed = True

        if changed or title_changed:
            parts = []
            if changed:
                parts.append(f"{changed} paragraph(s) normalized")
            if title_changed:
                parts.append("chapter title normalized")
            self.db.log_job(book["id"], "info", "Consistency pass: " + ", ".join(parts) + ".")
            logger.info("Chapter consistency pass for chapter %s: %s", chapter["id"], ", ".join(parts))

    async def _run_book_consistency(
        self,
        llm: LocalLLMClient,
        book: dict[str, Any],
        max_output_tokens: int = 700,
    ) -> None:
        """Normalize the chapter-title series and canonicalize terms across the book."""
        with self.db.read_conn() as conn:
            chapters = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, title_en FROM chapters
                    WHERE book_id = ? AND title_en IS NOT NULL AND title_en != ''
                    ORDER BY chapter_index
                    """,
                    (book["id"],),
                ).fetchall()
            ]
            glossary = [
                dict(r)
                for r in conn.execute(
                    "SELECT src_term, en_term FROM glossary WHERE book_id = ? ORDER BY length(src_term) DESC LIMIT 60",
                    (book["id"],),
                ).fetchall()
            ]
        if len(chapters) < 3:
            return

        sys_p, usr_p = build_book_consistency_messages(
            book["title_en"] or book["title_src"],
            glossary,
            [{"id": c["id"], "title": c["title_en"]} for c in chapters],
        )
        try:
            data, _ = await llm.chat_json(
                sys_p,
                usr_p,
                CONSISTENCY_JSON_SCHEMA,
                schema_name="book_consistency",
                temperature=0.1,
                max_tokens=max_output_tokens,
            )
        except Exception as exc:
            logger.warning("Book consistency pass failed for book %s: %s", book["id"], exc)
            return

        pairs = sanitize_replacements(data.get("replacements"))
        changed = apply_replacements_to_db(self.db, pairs, book_id=book["id"])

        current_titles = {c["id"]: c["title_en"] for c in chapters}
        title_updates: list[tuple[str, int]] = []
        for item in data.get("titles") or []:
            try:
                cid = int(item["id"])
                candidate = str(item["en"]).strip()
            except (KeyError, TypeError, ValueError):
                continue
            if cid in current_titles and is_valid_title(candidate, current_titles[cid]):
                title_updates.append((candidate, cid))
        if title_updates:
            with self.db.write_conn() as conn:
                conn.executemany("UPDATE chapters SET title_en = ? WHERE id = ?", title_updates)

        if changed or title_updates:
            self.db.log_job(
                book["id"],
                "info",
                f"Book consistency pass: {len(title_updates)} title(s), {changed} paragraph(s) normalized.",
            )

    async def _run_book_loop(self, book_id: int) -> None:
        defaults = BookTranslationDefaults()
        try:
            with self.db.read_conn() as conn:
                book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
                if not book_row:
                    return
                book = dict(book_row)

            llm = await self._ensure_llm(book)
            settings = self.db.parse_json_field(book["settings_json"], {})
            polish_enabled = bool(settings.get("polish_enabled", defaults.polish_enabled))
            style_sheet = style_instructions(normalize_style(book))
            summary_chapter_id: int | None = None
            summary_buffer: list[str] = []
            summary_pending = 0

            self.db.log_job(book_id, "info", f"Translation started (preset={book['genre_preset']}).")
            logger.info("Translation worker started for book %s", book_id)
            self.bus.publish("job_status", {"book_id": book_id, "status": "running"})

            while not self._pause_requested:
                with self.db.read_conn() as conn:
                    book_row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
                    if not book_row:
                        break
                    book = dict(book_row)
                    settings = self.db.parse_json_field(book["settings_json"], {})
                    polish_enabled = bool(settings.get("polish_enabled", defaults.polish_enabled))
                    critic_enabled = bool(settings.get("critic_enabled", defaults.critic_enabled))
                    consistency_enabled = bool(
                        settings.get("consistency_enabled", defaults.consistency_enabled)
                    )
                    max_src_tokens = int(settings.get("max_batch_src_tokens", defaults.max_batch_src_tokens))
                    max_paras = int(settings.get("max_batch_paras", defaults.max_batch_paras))

                    # Scale the prompt/context budget to the context the server actually
                    # managed to load. A 7B fallback at 4K must not be sent an 8K prompt.
                    ctx_size = (
                        8192
                        if self.server_mgr.config.external_base_url
                        else self.server_mgr.active_ctx_size
                    )
                    prev_limit = int(
                        settings.get(
                            "context_prev_paras",
                            6 if ctx_size >= 6000 else 3,
                        )
                    )
                    prev_limit = min(prev_limit, 6 if ctx_size >= 6000 else 3)
                    src_budget = max_src_tokens if ctx_size >= 6000 else min(max_src_tokens, 500)
                    max_output_tokens = max(700, min(3200, ctx_size - 2500))
                    profile = self._profile_for(book)
                    if profile is not None and profile.max_output_tokens:
                        max_output_tokens = min(max_output_tokens, profile.max_output_tokens)
                    glossary_limit = 60 if ctx_size >= 6000 else 35

                    # Next pending paragraph determines the current chapter.
                    # A priority range (M4) raises priority_rank so a later
                    # range jumps the queue; everything else stays in order.
                    # Paragraphs flagged `stale` by a glossary revision are
                    # re-translated only after all ordinary work is done.
                    next_p = conn.execute(
                        """
                        SELECT chapter_id, priority_rank FROM paragraphs
                        WHERE book_id = ? AND (status = 'pending' OR stale = 1)
                        ORDER BY (stale = 1) ASC, priority_rank DESC,
                                 chapter_id ASC, para_index ASC
                        LIMIT 1
                        """,
                        (book_id,),
                    ).fetchone()

                    if not next_p:
                        # Completed! Normalize chapter titles and term spellings once
                        # more with the whole book in view, then finish.
                        if consistency_enabled and not self._pause_requested:
                            await self._run_book_consistency(llm, book)
                        with self.db.write_conn() as wconn:
                            wconn.execute(
                                "UPDATE books SET status = 'completed', updated_at = datetime('now') WHERE id = ?",
                                (book_id,),
                            )
                        counts = self.db.refresh_book_counts(book_id)
                        self.db.log_job(
                            book_id,
                            "info",
                            f"Translation completed ({counts['flagged_paras']} QA-flagged, "
                            f"{counts['error_paras']} failed paragraphs).",
                        )
                        if counts["error_paras"]:
                            self.db.log_job(
                                book_id,
                                "error",
                                f"{counts['error_paras']} paragraph(s) still failed after retries. "
                                "Retranslate them from the Reader before exporting if needed.",
                            )
                        logger.info("Book %s completed with %s flagged paragraphs", book_id, counts["flagged_paras"])
                        self.bus.publish("job_status", {"book_id": book_id, "status": "completed"})
                        break

                    ch_id = next_p["chapter_id"]
                    chapter = dict(
                        conn.execute("SELECT * FROM chapters WHERE id = ?", (ch_id,)).fetchone()
                    )

                    pending_rows = [
                        dict(r)
                        for r in conn.execute(
                            """
                            SELECT * FROM paragraphs
                            WHERE chapter_id = ? AND (status = 'pending' OR stale = 1)
                            ORDER BY (stale = 1) ASC, para_index ASC
                            LIMIT ?
                            """,
                            (ch_id, max_paras),
                        ).fetchall()
                    ]

                    prev_rows = [
                        dict(r)
                        for r in conn.execute(
                            """
                            SELECT COALESCE(manual_override, polish_text, trans_text) AS en
                            FROM paragraphs
                            WHERE chapter_id = ? AND para_index < ? AND status IN ('done', 'qa_flagged')
                              AND COALESCE(manual_override, polish_text, trans_text) IS NOT NULL
                            ORDER BY para_index DESC
                            LIMIT ?
                            """,
                            (ch_id, pending_rows[0]["para_index"], prev_limit),
                        ).fetchall()
                    ]
                    prev_rows.reverse()

                await self._ensure_server(book)
                await self._translate_chapter_title(llm, book, chapter)

                # Trim batch to token budget
                batch: list[dict[str, Any]] = []
                tok_sum = 0
                for row in pending_rows:
                    est = estimate_cjk_tokens(row["src_clean_text"])
                    if batch and (tok_sum + est > src_budget):
                        break
                    batch.append(row)
                    tok_sum += est

                results, tps = await self._translate_batch_with_retries(
                    llm,
                    book,
                    chapter,
                    batch,
                    prev_rows,
                    polish_enabled,
                    max_output_tokens=max_output_tokens,
                    glossary_limit=glossary_limit,
                    critic_enabled=critic_enabled,
                    style_sheet=style_sheet,
                )
                if tps > 0:
                    self.last_tps = tps

                now = time.time()
                batch_tokens = sum(r["tokens_out"] for r in results)
                self.tokens_recent.append((now, batch_tokens))
                self.tokens_recent = [(t, n) for t, n in self.tokens_recent if now - t < 120]

                # A batch where every paragraph failed usually means the server died,
                # the model was unloaded, or the prompt/schema is broken. Do not burn
                # the rest of the book marking paragraphs as errors: retry the same
                # batch after a short backoff, then stop cleanly if it keeps failing.
                if results and all(r["status"] == "error" for r in results):
                    self._consecutive_batch_failures += 1
                    self.db.log_job(
                        book_id,
                        "error",
                        f"Entire batch failed ({self._consecutive_batch_failures}/"
                        f"{self.max_consecutive_batch_failures}); will retry.",
                    )
                    logger.warning(
                        "Entire batch failed for book %s (%s/%s)",
                        book_id,
                        self._consecutive_batch_failures,
                        self.max_consecutive_batch_failures,
                    )
                    if self._consecutive_batch_failures >= self.max_consecutive_batch_failures:
                        raise RuntimeError(
                            "Translation stopped after repeated whole-batch failures. "
                            "Check the model/server and resume from the last committed batch."
                        )
                    await asyncio.sleep(min(30.0, 2.0 ** self._consecutive_batch_failures))
                    continue
                self._consecutive_batch_failures = 0

                batch_stale = {row["id"]: bool(row.get("stale")) for row in batch}
                with self.db.write_conn() as wconn:
                    wconn.execute("UPDATE chapters SET status = 'in_progress' WHERE id = ?", (ch_id,))
                    rev_row = wconn.execute(
                        "SELECT glossary_rev FROM books WHERE id = ?", (book_id,)
                    ).fetchone()
                    book_rev = int(rev_row["glossary_rev"]) if rev_row else 0
                    for res in results:
                        was_stale = batch_stale.get(res["id"], False)
                        previous = wconn.execute(
                            """
                            SELECT COALESCE(manual_override, polish_text, trans_text) AS eff,
                                   status AS prev_status
                            FROM paragraphs WHERE id = ?
                            """,
                            (res["id"],),
                        ).fetchone()
                        failed = res["status"] == "error"
                        if not failed and previous and previous["eff"]:
                            # Phase D: keep the outgoing text so a revision can
                            # be undone. First translations have none.
                            save_paragraph_revision(
                                wconn,
                                res["id"],
                                book_id,
                                previous["eff"],
                                "revision" if was_stale else "retranslation",
                                book_rev,
                            )
                        # A failed revision must not destroy a good existing
                        # translation: keep its status and leave it stale.
                        keep_old = failed and was_stale and previous is not None
                        status_value = previous["prev_status"] if keep_old else res["status"]
                        wconn.execute(
                            """
                            UPDATE paragraphs
                            SET trans_text = COALESCE(NULLIF(?, ''), trans_text),
                                polish_text = CASE WHEN ? = 1 THEN polish_text ELSE ? END,
                                status = ?, qa_flags_json = ?, retry_count = retry_count + ?,
                                tokens_out = ?,
                                stale = CASE WHEN ? = 1 THEN stale ELSE 0 END,
                                glossary_rev_used = CASE WHEN ? = 1 THEN glossary_rev_used ELSE ? END,
                                pipeline_rev = CASE WHEN ? = 1 THEN pipeline_rev ELSE ? END,
                                out_of_order = CASE WHEN priority_rank > 0 THEN 1 ELSE out_of_order END,
                                updated_at = datetime('now')
                            WHERE id = ?
                            """,
                            (
                                res["en_text"],
                                int(keep_old),
                                res["polish_text"],
                                status_value,
                                json.dumps(res["qa_flags"]),
                                res["retry_count"],
                                res["tokens_out"],
                                int(keep_old),
                                int(keep_old),
                                book_rev,
                                int(keep_old),
                                PIPELINE_REV,
                                res["id"],
                            ),
                        )

                    # Give hard-failed paragraphs another pass while they still have
                    # retry budget. This keeps a single bad paragraph from sitting
                    # untranslated until the end of a multi-day book.
                    requeued = wconn.execute(
                        """
                        UPDATE paragraphs
                        SET status = 'pending', updated_at = datetime('now')
                        WHERE book_id = ? AND status = 'error' AND retry_count < ?
                        """,
                        (book_id, MAX_PARAGRAPH_RETRIES),
                    ).rowcount
                    if requeued:
                        wconn.execute(
                            "INSERT INTO jobs_log (book_id, level, message) VALUES (?, 'info', ?)",
                            (book_id, f"Requeued {requeued} failed paragraph(s) for retry."),
                        )

                    # Mark chapter done if no pending or stale work is left in it
                    rem = wconn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM paragraphs
                        WHERE chapter_id = ? AND (status = 'pending' OR stale = 1)
                        """,
                        (ch_id,),
                    ).fetchone()["cnt"]
                    chapter_finished = rem == 0
                    if chapter_finished:
                        wconn.execute("UPDATE chapters SET status = 'done' WHERE id = ?", (ch_id,))

                counts = self.db.refresh_book_counts(book_id)
                refresh_priority_ranges(self.db, book_id)

                # One cheap per-chapter consistency call fixes variant spellings while
                # the chapter is still fresh and before the book-level title pass.
                if chapter_finished and consistency_enabled and not self._pause_requested:
                    await self._run_chapter_consistency(llm, book, chapter)

                # Update the rolling summary from a real window, not from a fragile modulo check.
                recent_en = [r["polish_text"] or r["en_text"] for r in results if r["en_text"]]
                if recent_en:
                    if summary_chapter_id != ch_id:
                        summary_chapter_id = ch_id
                        summary_buffer = []
                        summary_pending = 0
                    summary_buffer.extend(recent_en)
                    summary_pending += len(recent_en)
                    if summary_pending >= 15:
                        try:
                            ssys, susr = build_summary_messages(chapter["rolling_summary"] or "", summary_buffer)
                            sres = await llm.chat_text(ssys, susr, temperature=0.2, max_tokens=140)
                            with self.db.write_conn() as wconn:
                                wconn.execute(
                                    "UPDATE chapters SET rolling_summary = ? WHERE id = ?",
                                    (sres.content, ch_id),
                                )
                            chapter["rolling_summary"] = sres.content
                        except Exception as exc:
                            logger.warning("Rolling summary failed for book %s: %s", book_id, exc)
                        summary_buffer = []
                        summary_pending = 0

                self._batches_since_backup += 1
                if self.backup_every_batches > 0 and self._batches_since_backup >= self.backup_every_batches:
                    try:
                        backup_path = await asyncio.to_thread(self.db.backup)
                        if backup_path:
                            self.db.log_job(book_id, "info", f"Database backup written: {backup_path.name}")
                        self._batches_since_backup = 0
                    except Exception as exc:
                        logger.warning("Database backup failed: %s", exc)

                self.bus.publish(
                    "batch_done",
                    {
                        "book_id": book_id,
                        "chapter_index": chapter["chapter_index"],
                        "chapter_title": chapter["title_en"] or chapter["title_src"],
                        "done_paras": counts["done_paras"],
                        "total_paras": counts["total_paras"],
                        "tps": self.last_tps,
                        "items": [
                            {
                                "id": r["id"],
                                "src": r["src_text"],
                                "en": r["polish_text"] or r["en_text"],
                                "status": r["status"],
                                "qa_flags": r["qa_flags"],
                            }
                            for r in results
                        ],
                    },
                )

            if self._pause_requested:
                if self._user_pause_requested or not self._shutdown_requested:
                    with self.db.write_conn() as conn:
                        conn.execute(
                            "UPDATE books SET status = 'paused', updated_at = datetime('now') WHERE id = ?",
                            (book_id,),
                        )
                    self.db.log_job(book_id, "info", "Translation paused cleanly.")
                    logger.info("Book %s paused", book_id)
                    self.bus.publish("job_status", {"book_id": book_id, "status": "paused"})
                else:
                    self.db.log_job(
                        book_id,
                        "info",
                        "Translation stopped during app shutdown; will auto-resume on next start.",
                    )
                    logger.info("Book %s stopped during shutdown; leaving it running for auto-resume", book_id)

        except asyncio.CancelledError:
            if self._user_pause_requested or not self._shutdown_requested:
                with self.db.write_conn() as conn:
                    conn.execute(
                        "UPDATE books SET status = 'paused', updated_at = datetime('now') WHERE id = ?",
                        (book_id,),
                    )
                self.db.log_job(book_id, "info", "Translation stopped during app shutdown.")
            else:
                self.db.log_job(
                    book_id,
                    "info",
                    "Translation interrupted during app shutdown; will auto-resume on next start.",
                )
            raise
        except Exception as exc:
            with self.db.write_conn() as conn:
                conn.execute(
                    "UPDATE books SET status = 'error', updated_at = datetime('now') WHERE id = ?",
                    (book_id,),
                )
            self.db.log_job(book_id, "error", f"Worker error: {exc}")
            logger.exception("Translation worker failed for book %s", book_id)
            self.bus.publish("job_status", {"book_id": book_id, "status": "error", "error": str(exc)})
        finally:
            self.active_book_id = None
