# AGENTS.md

Windows-only local EPUB translator: FastAPI backend + React/TS frontend, ZH/JA novels → English via a local `llama-server.exe`. One book translates at a time; long unattended runs (days) are the design target.

## Commands

Run from the repo root in PowerShell. Setup needs `uv` and Node/npm on `PATH`.

```powershell
.\setup.ps1                                  # one-time: .venv, deps, llama.cpp CUDA binary, frontend build
.\start.ps1                                  # FastAPI on :8000; llama-server starts on :8081 on demand
.\start.ps1 -Port 9000 -NoBrowser            # alternatives
.\.venv\Scripts\python.exe -m pytest backend\tests -v
.\.venv\Scripts\python.exe -m pytest backend\tests\test_api.py::test_api_upload_glossary_reader_export -v
npm --prefix frontend run build              # tsc -b && vite build -> frontend/dist
npm --prefix frontend run dev                # Vite dev server, proxies /api to 127.0.0.1:8000
.\.venv\Scripts\python.exe scripts\benchmark.py "book.epub" --chapters 1   # real-model run; scratch DB under data\bench
.\.venv\Scripts\python.exe scripts\benchmark.py "book.epub" --profile ja_default --chapters 1
.\.venv\Scripts\python.exe scripts\trim_epub.py "book.epub" --chapters 3 --out data\bench\book_3ch.epub
```

- No lint/format script. The only typecheck is `tsc -b` inside `npm run build`.
- `pytest` settings live in `backend/pyproject.toml` (`testpaths=tests`, `asyncio_mode=auto`, so async tests need no decorator). Tests mock the LLM — no GPU, model, or server needed, and they finish in seconds.

## Repo state

- Git repo on `master`; the M0 baseline commit is the first. `.gitignore` already excludes `data/`, `models/`, `bin/`, `.venv/`, `.cache/`, `exports/`, `frontend/node_modules`, `frontend/dist`, `*.epub`, `*.opdownload`. Do not add those; do not use `git add -f` on them.
- No README. `PRD.md` describes intent but is stale (Tailwind is not installed; there is no URL routing). `EPUB Translator v2 — Detailed Specification.md` is the v2 roadmap; it is design input, not implemented behaviour.

## Structure

- `backend/app/main.py` — FastAPI app + lifespan (logging, backup, crash recovery, auto-resume, shutdown). Serves `frontend/dist` via a catch-all; UI edits at `:8000` need `npm run build`.
- `backend/app/deps.py` — module-level `app_state` singleton: DB, `LlamaServerManager`, `EventBus`, model downloader, single `TranslationWorker`.
- `backend/app/api/*` — routers `books`, `jobs`, `glossary`, `reader`, `system`, `profiles`, `cleanup`.
- `backend/app/translator/pipeline.py` — worker loop: batch translate → deterministic QA → repair → LLM critic → chapter consistency; retries, resume, completion.
- `backend/app/translator/consistency.py` — safe name/term variant fixes (`from`/`to` must normalize to the same key, so meaning cannot change).
- `backend/app/translator/scout.py` — glossary entity discovery; ranges wider than 12 chapters are sampled evenly, not just the opening.
- `backend/app/db.py` — schema and queries; DB at `data/translator.db` (WAL, FTS5). `Database.backup()` writes `data/backups/`. `init_schema()` runs migrations.
- `backend/app/migrations.py` — numbered migrations; version in `PRAGMA user_version`, audit in `schema_migrations`, pre-migration backup + automatic restore on failure.
- `backend/app/model_profiles.py` + `backend/app/profiles/*.json` — per-language model profiles (GGUF file, ctx ladder, sampling, roles). Loaded once per process.
- `backend/app/epub/exporter.py` — `export_book_epub(db, book_id, mode, output_dir=..., chapter_from=..., chapter_to=..., error_placeholder=..., out_path=...)`; clean mode is the only one that supports ranges. Export-time formatting comes from `ExportStyle` (glossary terms + heading pattern).
- `backend/app/epub/typography.py` — deterministic, idempotent export typography: curly quotes/nesting, sentence and title case, ellipsis/em-dash normalisation, spacing, `i` → `I`, chapter-heading parsing (`第12章`, `Chapter 3:`, `序章`, `番外`) and `Chapter {n}: {title}` formatting.
- `backend/app/epub/snapshots.py` — immutable range snapshots: readiness gate, `export_snapshots` row, `.manifest.json` beside the EPUB, sha256 recorded. Files are temp-written then `os.replace`d before the row is inserted.
- `backend/app/epub/classify.py` — Phase A: `normalize_source`, `text_hash`, `position_bucket`, `detect_repetition`, `classify_block` (block class + confidence + suppression verdict). Deterministic only; no LLM.
- `backend/app/epub/cleanup.py` — review queue (`review_items` grouped by text hash), `set_decision`, `reclassify`, `summary` (3% suppression warning), `log_summary` called after ingest.
- `backend/app/priority.py` — priority ranges: raises `paragraphs.priority_rank` for pending rows; the worker picks `ORDER BY priority_rank DESC, chapter_id, para_index`. Ranks increase per book, so the newest request wins.
- `backend/app/glossary_revisions.py` — Phase B/D: `books.glossary_rev`, per-term `rev`, audit in `glossary_revisions`, `plan_revision` (cosmetic vs semantic + affected paragraphs), `apply_revision` (deterministic renames + `stale` flags), `normalize_style`/`style_instructions` for the per-book style sheet. Outgoing text is saved in `paragraph_revisions` before a revision replaces it.
- `backend/app/logging_setup.py` — rotating file log at `data/logs/app.log`.
- `frontend/src/App.tsx` — 5-tab SPA (Library/Monitor/Glossary/Cleanup/Reader), no router; hand-written CSS variables in `src/index.css`. Backend response fields must be mirrored in `src/api/client.ts`.
- `scripts/benchmark.py` / `scripts/trim_epub.py` — isolated real-model test harness; `--fresh` deletes the scratch DB, omit it to resume.

## Gotchas

- Python imports are top-level `app.*`; uvicorn must start from `backend/` (`start.ps1` does `Set-Location backend`). `uvicorn app.main:app` from the root fails.
- Python is pinned `>=3.12,<3.14`; always use `.venv`.
- Everything must stay on `D:`. `setup.ps1`/`start.ps1` redirect `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `PIP_CACHE_DIR`, `npm_config_cache`, `HF_HOME`, `TEMP`, `TMP` into `.cache/`. Don't run installs that bypass these.
- Schema changes go through `backend/app/migrations.py`: add a `Migration(n, name, sql)` and bump nothing else. `Database.init_schema()` applies pending migrations, backs up first, restores on failure, and refuses to open a DB newer than the code. Never edit an applied migration — add a new one.
- `ALTER TABLE` inside a migration runs in a transaction; keep `PRAGMA journal_mode`/`foreign_keys` out of migration SQL (the runner sets them per connection).
- Effective paragraph text always resolves `manual_override > polish_text > trans_text` (`Database.effective_translation`); the FTS triggers mirror exactly that order. Preserve it in every query and write.
- Only one book and one `llama-server` subprocess at a time. A leftover `llama-server` holds ~5 GB VRAM and port 8081 — kill it (and the python process) to free the GPU.
- `POST /api/jobs/pause` only requests a pause and returns immediately; the worker stops after the current batch. Shutdown cancels the worker after 15s and leaves the book `running` so it auto-resumes next start.
- On startup, books stuck in `running` are reset to `paused`, then the **first** such book is auto-resumed when a GGUF model or `external_base_url` exists (`AUTO_RESUME_ACTIVE_BOOK`).
- A batch where every paragraph fails is retried with backoff instead of poisoning rows; after `MAX_CONSECUTIVE_BATCH_FAILURES` the book goes `error`. Individually failed paragraphs are requeued up to `MAX_PARAGRAPH_RETRIES`, then left `error` and reported at completion.
- `llama-server` is re-checked between batches and restarted if it died; startup falls back through the profile's ctx ladder (default 8192 → 4096 → 3072). `active_ctx_size` is what actually loaded and drives prompt budgeting; runtime LLM settings are in-memory and reset on restart.
- Per-book quality toggles live in `books.settings_json`: `critic_enabled` (batch review vs source, default on), `consistency_enabled` (chapter name/term pass + book title pass, default on), `polish_enabled` (separate second pass, default off). Rough runtime cost: +40% / +10% / +20%. The critic only accepts a fix that passes deterministic QA.
- Consistency replacements are deliberately narrow: whole-word variants that normalize to the same `[a-z0-9]` key and contain a capital letter. Manual overrides are never rewritten.
- Glossary rows carry `source` (`seed`/`scout`/`user`/`legacy`). Scout only rewrites `scout` rows; `legacy` rows (pre-v2 databases) are treated as user-owned. Any `PATCH /api/glossary/item/{id}` marks the row `user`, so never "fix" that by removing the marker.
- Model profile precedence: explicit `settings.profile` (or `settings.profiles[role]`) > explicit `settings.model_name` > language-default profile > first local GGUF. Profiles are read once per process — restart the backend after editing `backend/app/profiles/*.json`. `GET /api/profiles` lists them; `scripts/benchmark.py --profile NAME` benchmarks one.
- `qa_flagged` counts toward progress but is an untranslated-quality flag; `error` is a missing translation and does not count.
- Phase A cleanup is deterministic and runs at ingest: `normalize_source` (full-width **alphanumerics** → ASCII, zero-width/control chars dropped, whitespace collapsed; full-width CJK punctuation is preserved) then `classify_block` per block. Blocks get `block_class`, `suppress_confidence`, `suppress_reason`, `suppress_rule`, `source_hash`.
- Suppression is a flagged state, never deletion: `status='suppressed'` keeps `src_text`, counts as done in `refresh_book_counts`, is skipped by both export modes, and is restorable in one call. `cleanup_decisions` is keyed by `(book_id, text_hash)` and survives `reclassify`.
- Auto-suppress gate is deliberately narrow — high confidence **and** either `repeat_same_position` (same line at the same position in ≥2 chapters) or a short/latin link-like block (`has_contact and (latin_heavy or ≤25 chars)`). Heading/scene_break/navigation/author_note are never auto-suppressed; dialogue that merely mentions a URL stays `promo`/medium and waits in the review queue.
- `skipped` is different from `suppressed`: those blocks are "not part of the book" (pure watermark lines, `——` dividers). `is_mostly_watermark()` decides — a narrative paragraph that merely *contains* an inline site URL is kept and translated. `reclassify` restores legacy `skipped` rows that only matched an ad pattern, but leaves dividers/pure ads skipped.
- `reclassify` is a whole-book synchronous pass (~25 s for 67k paragraphs); run it after rule changes. It never suppresses a row that already has a translation, except through an explicit user decision.
- Inline ads inside narrative paragraphs (trailing `本站最新网址…`, mid-sentence `www.xxx.com`) are *not* block-level junk and are left for the export-time text cleanup pass, not Phase A.
- Typography runs **only** when an export is built; stored `trans_text`/`polish_text`/`manual_override` are never rewritten. It is idempotent, so early and final exports of the same text match. `apply_typography` masks glossary `en_term`s (glossary casing wins), `[[i:1]]` inline markers and URLs/e-mails before touching anything, so markup and code-like strings survive.
- In clean exports a chapter heading is rendered once as `<h2>` (heading paragraphs are dropped from the body), formatted as `Chapter {n}: {title}` — override per book with `settings_json.heading_format` using `{n}`/`{title}` (not exposed in the UI). A number parsed from the title (`第12章`, `Chapter 3`) wins over `chapter_index`; prologue/epilogue/side-story headings keep no number.
- Scene breaks render as one centred `⁂` (`.scene-break`); only rows with `block_class='scene_break'` do. Books ingested before M2 need one `reclassify` for their `skipped` dividers to get that class.
- `reclassify` also refreshes `block_class` on rows that stay `skipped`, so dividers/watermarks get their class without changing status.
- Export snapshots are immutable: never overwrite a file in `exports/` or edit its row. A rebuilt range is a new snapshot with a new ID. Downloads verify `file_sha256` and refuse to serve a modified file; `EXPORTS_DIR` is monkeypatched in tests, so read it from `app.api.books` / pass `output_dir=` rather than importing it at call sites.
- Resume relies on `paragraphs.status='pending'`, not chapter pointers; each batch is committed before advancing. Priority ranges only change `priority_rank`, never status, so pausing or killing mid-range still resumes exactly.
- `data/bench/sancun_1ch.db` is a partially translated real-model scratch run (Qwen3-4B), not the library — don't confuse it with `data/translator.db`.
- Measured baseline on the 6 GB RTX 3050: Qwen3-4B-Instruct-2507-Q4_K_M at 8192 ctx ≈ 35 tok/s, ~4 s/paragraph with critic + consistency on (~130 h for 1455 chapters).
