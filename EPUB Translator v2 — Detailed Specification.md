# EPUB Translator v2 — Detailed Specification

Prepared for Smoothy · December 2026 · Builds on the current state described in AGENTS.md (FastAPI + React, local llama-server, SQLite)

## 1. Goals and non-goals

**Goals**

- Translate Chinese and Japanese novels of any length into natural English, fully offline, on a 6 GB GPU and 12 GB RAM.
- Use a swappable model profile per language.
- Clean the source before translation (ads, watermarks, garbage headings) and the output after it (capitalization, punctuation, heading format) without ever losing real content.
- Let the user export an early draft of any chapter range while the rest of the book keeps translating.
- Keep early drafts permanently untouched. A separate, book-wide final pass produces the polished version.
- Survive multi-day runs, crashes and restarts without losing work.

**Non-goals**

- Several books translating at once.
- Cloud models, OCR of image-only pages, manga or illustrated text.
- Matching a professional human translator. The target is consistently readable, accurate, correctly named.

## 2. Guiding principles

1. **Nothing is destroyed.** Source text is never edited. Removing junk means setting a flag with a reason, never deleting a row.
2. **Exports are immutable.** Once built, an export file and its record never change.
3. **Deterministic before LLM.** Rules and statistics handle everything they safely can. The model handles only the ambiguous remainder.
4. **Every stage is idempotent and resumable.** Progress lives in row status, not in memory or chapter pointers.
5. **Everything is version-stamped.** Each translated paragraph records the pipeline revision and glossary revision that produced it.
6. **Schema changes go through migrations only.** No more `CREATE TABLE IF NOT EXISTS` as the only mechanism.

## 3. Pipeline overview

| Phase | Name | Scope | Method | Status in current app |
| --- | --- | --- | --- | --- |
| A | Ingest and classify | Whole book, before translation | Rules, statistics, optional LLM for ambiguous blocks | New |
| B | Scout | Whole book, evenly sampled | LLM | Exists, needs revisions and character sheet |
| C | Translate | Chapter by chapter, priority-aware | LLM plus QA, critic, consistency | Exists, needs priority ranges |
| D | Backward revision | Whole book, after or during C | Glossary diff, search, selective re-translation | New |
| E | Final pass | Whole book | Global consistency, optional polish, typography | Partly exists (polish, consistency) |
| F | Export | Any range or whole book | Rules | Exists, needs snapshots |

Phases A and B run first. Phase C is the long one. Early exports (section 8) can be built at any time after a chapter finishes Phase C. Phases D and E are the only ones allowed to rewrite earlier chapters, and they never touch an existing export.

## 4. Model profiles

A profile is a JSON file in `models/profiles/`, one per language, plus any experimental ones.

**Fields**

- Name and display label.
- Source language: `ja`, `zh`, or `any`.
- GGUF filename, context size ladder (for example 8192, 4096, 3072), GPU layer count.
- Prompt template: system prompt, per-chunk instruction, glossary format, context format.
- Sampling: temperature, top-p, repeat penalty, max output tokens.
- Roles: which stages may use this profile (`translate`, `critic`, `polish`, `classify`).
- Optional per-profile QA thresholds, such as expected output-to-input length ratio.

**Rules**

- A book stores its profile names per role in `books.settings_json`. No schema change is needed.
- Language is detected at upload by the proportion of kana versus Han characters. The user can override it.
- The server swaps models only between jobs or passes, never mid-chapter. On 6 GB only one model fits, so a swap means stopping llama-server and starting it with the new file.
- Using a different model for the critic is allowed, but it runs as a separate pass after translation (two reloads per book at most).
- Each profile must pass the benchmark gate (section 16) before it can be set as default for a language.

## 5. Phase A: ingest, classify, clean

### 5.1 Normalization

Runs on every paragraph, producing normalized text while keeping the original.

- Unicode normalization, full-width digits and Latin letters to half-width, stray control characters and zero-width characters removed.
- Collapse repeated whitespace. Preserve intentional blank lines between scenes.
- Repair broken inline tags without changing visible text.
- Record the original text hash for later change detection.

### 5.2 Block classes

Every block gets exactly one class.

| Class | Examples | Default action |
| --- | --- | --- |
| body | Narrative and dialogue | Translate |
| heading | Chapter and volume titles | Translate title part, normalize number |
| scene\_break | Ornament lines, asterisks, blank dividers | Keep as standard break |
| author\_note | Request for votes or tickets, schedule notices, thanks | User setting: drop, keep translated, or keep in an Author Notes appendix |
| promo | Site names, download notices, group numbers, URLs, QR-code text | Suppress |
| watermark | Repeated site banner lines | Suppress |
| navigation | Previous/next links, table of contents echoes | Suppress |
| front\_back\_matter | Copyright page, colophon, publisher ads | Keep or suppress by book setting; default keep copyright, suppress ads |
| unknown | Anything the classifier cannot place | Translate as body and flag for review |

### 5.3 Detection signals

1. **Cross-chapter repetition.** A line that appears nearly identically in more than a set fraction of chapters (start with 5%) in the same position is a header or footer. This is the strongest signal and needs no language knowledge.
2. **Position.** Blocks at the very start or end of a chapter file are far more likely junk than blocks in the middle.
3. **Pattern lists.** Per-language regular expressions for URLs, e-mail addresses, group or account numbers, download or "latest chapters" phrases, and vote-request phrases. The lists live in editable files, not code.
4. **Shape.** Very short blocks with no sentence punctuation, or blocks that are mostly Latin characters and digits inside a CJK book.
5. **LLM check.** Only for blocks the rules cannot settle. The model sees the block plus its neighbours and returns a class and a reason. It never rewrites text.

### 5.4 Confidence tiers

| Tier | Condition | Action |
| --- | --- | --- |
| High | Two or more independent signals agree | Auto-suppress, log the reason |
| Medium | One strong signal, or LLM-only decision | Keep in the book, add to the review queue |
| Low | Weak hint | Keep, no queue entry, count only in statistics |

Nothing in the middle of a chapter is auto-suppressed unless it matches a cross-chapter repetition or a URL/contact pattern. This protects dialogue that happens to mention a website or a number.

### 5.5 Review queue

A new tab or panel lists every suppressed and every medium-confidence block, grouped by reason and by repeated text, with context lines above and below. One click restores or confirms. Confirming a repeated line applies to all its occurrences. The user decision is stored and overrides the classifier on later re-runs.

### 5.6 Heading cleanup

- Parse the numbering from the source heading (Arabic, Chinese and Japanese numerals, "第N章", "第N話", volume markers) into an integer and a title part.
- Strip garbage around the title: decorative brackets, trailing site tags, author-note fragments such as vote requests, repeated chapter numbers.
- The title part is translated by the model. The number is formatted by code, for example `Chapter 12: The Broken Seal`.
- Detect and report gaps and duplicates in chapter numbering instead of silently renumbering.
- Book title and author names are translated once and cached.

### 5.7 Safety rules for cleanup

- The suppression counts per class are shown after Phase A. An unusually high number (for example more than 3% of blocks) pauses the run and asks for review.
- Suppression is stored per paragraph with class, confidence, reason, and rule or signal name.
- Exports can include an optional appendix listing what was removed.

## 6. Phase B: scout and glossary

- Keep the evenly sampled scouting across the whole book.
- Add a **character sheet** per character: name variants, gender, relationships, speech style (formal, rough, archaic). Gender matters most for Japanese, where subjects are dropped, and for Chinese, where the spoken pronoun is the same for all genders.
- Add an **style sheet** per book: honorific policy (keep or drop), treatment of cultivation or game terms, preferred spelling variant (US or UK), name order (Western or original).
- Every glossary entry has a revision number. The book carries a single `glossary_rev` that increases on every edit.
- Glossary edits made by the user are authoritative and never overwritten by later scouting.

## 7. Phase C: translation core

**Context given to the model for each chunk**

- Matching glossary and character entries only, not the whole glossary.
- A rolling summary of the previous chapters, kept short.
- The last few translated paragraphs as continuity context.
- The style sheet.

**Chunking.** Chunks follow scene and dialogue boundaries where possible. They never split a quoted line across chunks.

**Per-chapter stages (existing, kept):** batch translate, deterministic QA, repair, LLM critic, chapter consistency. A chapter is *complete* only when all enabled stages have run on it.

**Priority queue.** The worker selects the next pending paragraph by `(priority_rank, chapter_order, paragraph_order)`. Normal books use one default rank. A user-requested range (section 8) gets a higher rank. Resume still relies on paragraph status, so nothing else changes.

**Paragraph status values:** `pending`, `translated`, `qa_flagged`, `error`, plus `suppressed` (new). Suppressed paragraphs count as done for progress.

## 8. Early range export

### 8.1 Concept

An early export is a **frozen snapshot** of a chosen chapter range, built from the current best text while the rest of the book keeps translating. Once built, it is never modified by any later stage. The polished version is a different output (section 10).

### 8.2 Inputs

- First and last chapter number, validated against the book's chapter list (gaps are reported).
- Policy for chapters that still have error paragraphs: **block** (default), **include with a visible marker**, or **skip those chapters**.
- Include or exclude author notes. Include or exclude the removed-content appendix.
- A title-page note and EPUB metadata marking it as an early draft.

### 8.3 Flow

1. **Readiness check.** The UI shows per-chapter counts of translated, flagged, error, pending and suppressed paragraphs for the range.
2. **Prioritize (optional).** Creates a priority range. Pending paragraphs in it get a higher rank, and the worker moves to them after finishing its current batch. This requires Phase B to be complete, so the glossary exists.
3. **Wait.** The monitor shows progress for just that range. Translation of the rest resumes automatically afterwards.
4. **Build.** Runs on the CPU with no LLM involved, so it does not slow translation.

**Out-of-order caveat.** If a prioritized chapter's predecessors are not translated, the rolling summary comes from a short summary of the *source* chapters. Those chapters are tagged `out_of_order` so that Phase D re-checks them later. The early export is still built from them, and the manifest records the tag.

### 8.4 Eligibility rule

A chapter is eligible when all non-suppressed paragraphs are `translated` or `qa_flagged`, and every enabled chapter-level stage (critic, consistency) has run on it.

### 8.5 Snapshot record and file

- File: `exports/<book>_early_ch<from>-<to>_<snapshot_id>.epub`. The snapshot ID is part of the name, so a new build never overwrites an old one.
- Record in `export_snapshots`: kind (`early`), range, file path, SHA-256, creation time, pipeline revision, glossary revision, model profile names, and a manifest listing each chapter with a hash of its exported text and its tags.
- The same manifest is written next to the file as JSON.

### 8.6 Immutability guarantees

- No code path updates or deletes a snapshot row or file except an explicit user delete.
- The build writes to a temporary file and renames it atomically. The database row is created only after the rename succeeds.
- The build reads inside one read transaction (SQLite WAL), so a batch committing during the build cannot produce a half-updated chapter.
- Download verifies the stored SHA-256.
- Backups include `export_snapshots` and the `exports/` directory.

### 8.7 Later comparison

Building the same range again creates a new snapshot. A compare view can show paragraph-level differences between any early snapshot and the current text or the final export.

## 9. Phase D: backward revision

**Purpose.** Fix earlier chapters using information learned later, such as a character's real gender, a corrected name, or a term whose meaning only becomes clear in a later volume. It must never touch an export.

### 9.1 Triggers

- A glossary or character-sheet edit, which raises `glossary_rev`.
- A later scout run that proposes changes (these need user approval).
- A consistency check that finds variants across chapters.

### 9.2 Mechanism

1. Diff the glossary between the old and new revision to list the entries that changed.
2. Find affected paragraphs using FTS5 on source text (source forms and variants) and on translated text (English variants), limited to paragraphs whose `glossary_rev_used` is older than the change.
3. Classify each change.
   - **Cosmetic** (spelling or casing variants that normalize to the same key): fixed deterministically by the existing consistency rules, which only allow whole-word replacements that cannot change meaning.
   - **Semantic** (gender, pronouns, term meaning, titles, relationships): mark the paragraph `stale` and queue it for re-translation.
4. Re-translate stale paragraphs one at a time, with their neighbours as context and the current glossary. Run the normal QA and critic on the result.
5. Save the previous text in `paragraph_revisions` before replacing it, so any change can be undone.
6. Clear `polish_text` on revised paragraphs so the final pass redoes it. `manual_override` is never touched, and the precedence `manual_override > polish_text > trans_text` is unchanged.

### 9.3 Controls

- Revision runs at low priority behind normal translation, or immediately on a "revise now" button.
- The UI shows how many paragraphs would change before the user confirms, with a sample diff.
- A per-run cap on changes prevents a bad glossary edit from rewriting the whole book unnoticed.
- Existing exports are listed as "older than current text" for information only, with an option to build a new snapshot.

## 10. Phase E: final pass and final export

**Preconditions.** All chapters complete, no `stale` or `pending` paragraphs, and the cleanup review queue resolved or explicitly acknowledged. The user can override with a warning.

**Steps**

1. Run Phase D to clear anything stale.
2. Book-wide consistency: names, terms, honorifics, spelling variant, units, recurring phrases.
3. Optional polish pass (off by default, about 20% more time). It sees each paragraph with its neighbours and must preserve glossary terms, numbers and quote structure. A result is rejected if deterministic QA fails or if the length ratio or similarity falls outside configured bounds.
4. Re-run deterministic QA on every changed paragraph.
5. Final checks: leftover CJK text, empty or duplicated chapters, numbering gaps, suppressed-content totals.
6. Build the final export as kind `final` with a version number (v1, then v2 on rebuild). Early snapshots stay as they are.
7. Produce a short report: chapters, paragraphs revised, polished, flagged, suppressed, time taken.

## 11. Typography and formatting

Applied when an export is built, as a deterministic and idempotent pass over a copy of the text. Stored text is not changed, so early and final exports follow the same rules.

- Capitalize sentence starts, the first word after an opening quote, and the pronoun "I".
- Glossary casing is authoritative, so names and terms are never recased.
- Headings use title case with a list of small words that stay lowercase.
- Curly quotes with correct nesting, and punctuation placed correctly relative to closing quotes.
- Normalize ellipses and dashes, remove spaces before punctuation, collapse double spaces, trim line ends.
- Scene breaks become one standard centered ornament.
- Chapter headings formatted as `Chapter N: Title` or the book's chosen pattern.
- Never alter text inside glossary-protected tokens, numbers, or code-like strings.
- Tested with golden input/output pairs, and running the pass twice must give identical output.

## 12. Data model changes

All changes arrive through numbered migrations (see milestone M0). Names are proposals.

| Table | Change |
| --- | --- |
| `schema_version` | New. Current version and applied time. |
| `paragraphs` | Add `block_class`, `suppress_state`, `suppress_reason`, `suppress_confidence`, `source_hash`, `glossary_rev_used`, `pipeline_rev`, `stale`, `priority_rank`, `out_of_order`. |
| `paragraph_revisions` | New. Paragraph, revision number, text, producing stage, glossary revision, time. |
| `glossary_entries` | Add `rev`. Add character-sheet fields (gender, speech style, relationships). |
| `books` | Add `glossary_rev`. Model profile names stay in `settings_json`. |
| `cleanup_decisions` | New. Book, text hash or pattern, class, decision, source (rule or user). User decisions override rules on re-runs. |
| `priority_ranges` | New. Book, first and last chapter, rank, status, time. |
| `export_snapshots` | New. As described in section 8.5. |

**Migration rules**

- Each migration runs in a transaction and is applied in order.
- The database is backed up automatically before any migration runs.
- If a migration fails, the backup is restored and the app refuses to start, with a clear message.
- If the database version is newer than the code, the app refuses to start.

## 13. API additions

- `GET /api/books/{id}/cleanup`: classification summary and review queue.
- `POST /api/books/{id}/cleanup/decisions`: confirm or restore blocks, singly or by repeated text.
- `GET /api/profiles` and `PUT /api/books/{id}/profiles`: list profiles, set per-role profiles for a book.
- `POST /api/books/{id}/priority-ranges` and `GET` and `DELETE` counterparts.
- `GET /api/books/{id}/exports/readiness?from=&to=`: per-chapter status counts.
- `POST /api/books/{id}/exports`: build an early or final export.
- `GET /api/books/{id}/exports` and `GET /api/exports/{id}/download` and `GET /api/exports/{a}/compare/{b}`.
- `POST /api/books/{id}/revision/preview` and `POST /api/books/{id}/revision/run`.
- `POST /api/books/{id}/final-pass`.

Every response field added here must be mirrored in `src/api/client.ts`.

## 14. UI additions

- **Library:** language and model profile selector per book, with the detected language shown.
- **Cleanup tab:** review queue grouped by reason, context lines, one-click restore or confirm, statistics.
- **Monitor:** priority range panel, stale paragraph count, current phase.
- **Exports tab:** range form, readiness table, build button, list of snapshots with kind badges (Early, Final), download and compare actions.
- **Glossary tab:** character sheet, style sheet, revision history, and an "apply to earlier chapters" preview showing how many paragraphs would change.

## 15. Failure handling

- **Crash during translation:** resume from paragraph status, unchanged from today.
- **Crash during export:** leftover temporary files are removed at startup, and no snapshot row exists until the rename succeeds.
- **llama-server dies:** existing restart logic stays, using the profile's context ladder.
- **Missing model file:** starting a job is blocked with a clear error naming the profile and path.
- **Failed migration:** automatic restore from the pre-migration backup.
- **Low disk space:** checked before backups and exports.
- **Pause and shutdown:** semantics unchanged. Revision and final-pass jobs obey the same pause rules.

## 16. Testing and evaluation

**Automated (mocked LLM, no GPU)**

- Classifier rules against real samples of ads, watermarks and author notes, including false-positive cases such as dialogue that mentions a website.
- Heading parser table tests for each numeral style.
- Typography golden pairs and idempotency.
- Migrations from a copy of the current database.
- **Export immutability:** build an export, run revision and the final pass, then verify the export bytes and hash are unchanged.
- Priority queue ordering, and resume after a kill during a prioritized range.
- Stale detection and undo through `paragraph_revisions`.

**Benchmark gate for model profiles**

Per language, a fixed set of about 30 paragraphs covering dropped subjects, idioms, honorifics, multi-speaker dialogue, names, numbers and classical phrases. For each candidate profile, record leftover CJK count, glossary hit rate, length ratio, speed, and a blind side-by-side rating from 1 to 5. A profile becomes the language default only if it beats the current one on rating and has no hard failures.

**Speed baseline.** Qwen3-4B-Instruct-2507-Q4\_K\_M at 8192 context is about 35 tokens per second, and about 130 hours for 1455 chapters with critic and consistency on. New stages must report their own cost against this.

**Soak test.** A 48-hour run with random process kills and restarts, checking that no paragraph is lost or duplicated.

## 17. Milestones

| # | Milestone | Depends on |
| --- | --- | --- |
| M0 | Foundations: `.gitignore`, first commit, migration framework, automatic backup before migrate | None |
| M1 | Model profiles, language detection, extended benchmark harness | M0 |
| M2 | Phase A: normalization, classifier, suppression, review UI | M0 |
| M3 | Export snapshots and range export with readiness checks, using the existing chapter order | M0 |
| M4 | Priority ranges for out-of-order translation | M3 |
| M5 | Glossary revisions, character and style sheets, stale detection, revision pass | M0, M3 |
| M6 | Typography and heading cleanup at export | M2 |
| M7 | Final pass and final export with report | M5, M6 |
| M8 | Hardening: failure tests and the 48-hour soak | All |

M3 delivers your early-chapters feature in its basic form (the first chapters are always translated first anyway). M4 adds the ability to request any later range.

## 18. Open decisions

1. Default policy for chapters with unresolved error paragraphs in an early export (this spec proposes **block**).
2. Author notes: drop, keep translated, or collect in an appendix.
3. Honorific policy for Japanese books (keep or drop), set per book.
4. Whether the polish pass is on by default for the final export.
5. Source of the EPUBs. This spec assumes scraped web novels, which is the strictest case for cleanup. Commercial releases would allow looser, simpler rules.
