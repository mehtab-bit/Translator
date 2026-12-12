# PRD: Local AI Novel Translator (EPUB → Natural English)

**Status:** Draft Specification (Ready for Implementation)  
**Target Workspace:** `D:\CS\Projects\AI Translator`  
**Owner Hardware Profile:** Windows Desktop · NVIDIA GeForce RTX 3050 LP (6144 MiB VRAM, Ampere) · 12 GB DDR3 System RAM  
**Available Host Toolchains:** Python, `uv`, Node.js / `npm`, Git  

---

## 1. Executive Summary & Objective

Build a **fully local, automated, crash-safe EPUB translation platform** with a **simple, clean Web UI** optimized specifically for translating massive **Chinese Xianxia/Wuxia** (default) and **Japanese Light Novel** EPUBs (from 100 pages up to 10,000+ pages) into **natural, human-sounding, non-literal English**.

Because a 10,000-page novel (~4–5 million English tokens) takes **30–75+ hours** on a 6 GB GPU, the system MUST treat **resumability, zero host-RAM bloat, strict VRAM containment, glossary consistency, and lossless EPUB handling** as first-class architectural requirements.

### Core Success Criteria
1. **Zero `C:\` Drive Pollution:** All virtual environments, Python/npm/uv caches, `llama.cpp` binaries, GGUF models, SQLite databases, uploaded EPUBs, and exported EPUBs live exclusively inside `D:\CS\Projects\AI Translator\`.
2. **Strict 6 GB VRAM / 12 GB DDR3 Budget:** 100% of LLM layers + KV cache fit inside the RTX 3050's 6 GB VRAM (zero slow DDR3 layer offloading). Total host RAM for FastAPI + SQLite + `llama-server` + static Web UI stays under **~550 MB**.
3. **Human-Quality Translation on 4B–8B Models:** Overcomes small-model limitations via rolling story context, dynamic per-chunk glossary injection, genre-tuned prompts (`zh_cultivation` default, `ja_ln`), deterministic QA checks with auto-retry, and optional 2nd-pass literary polish.
4. **Universal EPUB Compatibility:** Handles EPUB 2 & EPUB 3, broken/scraped Chinese webnovel HTML (`<br>`-delimited text, monolithic chapters, ad watermarks), and Japanese LNs (`<ruby>/<rt>` furigana, vertical/RTL layouts), with two export modes from the same SQLite database.

---

## 2. Explicit Assumptions & Boundaries

### Assumptions
1. Single-user local desktop web app accessed on `http://127.0.0.1:8000` (no authentication/multi-tenancy required).
2. Target inference runtime is portable Windows CUDA **`llama-server.exe`** (`llama.cpp` prebuilt CUDA release), with generic OpenAI-compatible HTTP support so Ollama or LM Studio can also be pointed to if desired.
3. No Node.js dev server runs during actual book translation; the frontend compiles to static assets (`frontend/dist/`) served directly by FastAPI.
4. Default novel preset is **Chinese Xianxia/Wuxia (`zh_cultivation`)**; **Japanese Light Novel (`ja_ln`)** is a first-class preset selectable per book.

### Agent / Implementation Boundaries
* **Always do:**
  * Resolve all storage paths relative to `PROJECT_ROOT` (`D:\CS\Projects\AI Translator`) and explicitly set cache environment variables (`UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `PIP_CACHE_DIR`, `npm_config_cache`, `HF_HOME`) inside `.cache\`.
  * Commit every translated batch atomically to SQLite (WAL mode) before moving to the next batch.
  * Run unit & integration tests (`pytest`) against fixture EPUBs (Chinese `<br>`-soup + Japanese `<ruby>` RTL) before considering a module done.
* **Ask first:**
  * Changing SQLite schema migrations once real user books exist in `data\translator.db`.
  * Downloading large GGUF model weights (>2 GB) automatically without user confirmation in UI/CLI.
* **Never do:**
  * Write caches, temp files, models, or databases to `C:\Users\...` or `%TEMP%` on `C:\`.
  * Offload model layers to DDR3 RAM (`-ngl` must remain all-GPU unless explicitly overridden by user).
  * Send raw HTML tags or unprocessed `<ruby><rt>...</rt></ruby>` furigana directly into translation prose without parsing.

---

## 3. Tech Stack & Runtime Architecture

| Layer | Technology | Rationale |
| :--- | :--- | :--- |
| **Inference Runtime** | Portable **`llama.cpp` (`llama-server.exe`)** CUDA 12.x build in `bin\llama\` | Lightweight C++ (~150 MB RAM), Flash Attention (`-fa on`), KV-cache quantization (`-ctk q8_0 -ctv q8_0` or `q4_0`), full GPU offload (`-ngl 99`), and **JSON Schema / GBNF grammar constrained decoding** so paragraph alignment never breaks. |
| **LLM Models (`Q4_K_M`)** | **Qwen2.5-7B-Instruct / Qwen3-4B / Qwen3-8B**, **Hunyuan-MT-7B**, **TranslateGemma-4B** | Proven CJK→EN capabilities fitting in 6 GB VRAM. Stored in `models\`. Model selection is configurable per job. |
| **Backend & Worker** | **Python 3.12+** (managed via `uv` in `.venv`), **FastAPI**, **Uvicorn**, **`httpx`**, **`pydantic` v2** | Async API + SSE live progress + single in-process `asyncio` translation worker (~100 MB RAM). |
| **Database** | **SQLite 3** (`WAL` mode, `synchronous=NORMAL`, `FTS5` search) | Zero-daemon, ACID crash-safe checkpointing per batch; instant pause/resume on 10,000-page books. |
| **EPUB / XML Engine** | Python stdlib **`zipfile`** + **`lxml`** (with `html` & `etree` recovery parser) | Far more resilient than `ebooklib` alone on malformed Chinese webnovel HTML, arbitrary `.opf` layouts, `<ruby>` extraction, and CSS `vertical-rl` → `horizontal-tb` patching. |
| **Frontend UI** | **React + TypeScript + Vite + Tailwind CSS** (built into `frontend/dist/`) | Clean 4-tab SPA served statically by FastAPI (**0 MB** Node runtime overhead while translating). |

---

## 4. Directory Layout & Self-Contained Environment

All scripts (`setup.ps1`, `start.ps1`) MUST enforce local paths on `D:\`:

```text
D:\CS\Projects\AI Translator\
├── .cache\                      # UV_CACHE_DIR, UV_PYTHON_INSTALL_DIR, PIP_CACHE_DIR, npm_config_cache, HF_HOME
├── .venv\                       # Isolated Python 3.12+ environment
├── bin\
│   └── llama\                   # llama-server.exe + ggml/CUDA DLLs (portable release)
├── models\                      # .gguf model files (e.g., Qwen3-4B-Q4_K_M.gguf)
├── data\
│   ├── translator.db            # SQLite database (books, chapters, paragraphs, glossary, jobs)
│   ├── uploads\                 # Original uploaded .epub files (untouched source of truth)
│   └── tmp\                     # Scratch EPUB extraction/packing temp files (cleaned per job)
├── exports\                     # Output English .epub files
├── backend\
│   ├── app\
│   │   ├── main.py              # FastAPI app, static mount, lifespan worker startup
│   │   ├── config.py            # Paths, hardware defaults, VRAM-safe llama presets
│   │   ├── db.py                # SQLite connection pool, schema migrations, queries
│   │   ├── epub\
│   │   │   ├── parser.py        # container.xml -> OPF -> spine -> DOM block extractor
│   │   │   ├── normalizer.py    # <br>-splitting, furigana extraction, watermark stripping
│   │   │   ├── exporter.py      # Mode A (in-place patch) & Mode B (clean EPUB 3)
│   │   │   └── inline_tags.py   # Placeholder preservation for <em>, <strong>, <a>
│   │   ├── llm\
│   │   │   ├── server_mgr.py    # Starts/monitors/stops llama-server.exe subprocess
│   │   │   ├── client.py        # Async OpenAI-compatible client (with JSON schema/GBNF)
│   │   │   └── models_dl.py     # Resumable HuggingFace GGUF downloader into models\
│   │   ├── translator\
│   │   │   ├── pipeline.py      # Batching, rolling context, glossary injection, retries
│   │   │   ├── prompts.py       # zh_cultivation, ja_ln, general, polish, scout prompts
│   │   │   ├── presets.py       # Starter cultivation glossary & JP honorifics policies
│   │   │   ├── scout.py         # Entity/term discovery pass -> glossary suggestions
│   │   │   └── qa.py            # Deterministic checks (CJK leak, alignment, loops, terms)
│   │   └── api\
│   │       ├── books.py         # Upload, list, delete, metadata, export endpoints
│   │       ├── jobs.py          # Start, pause, resume, re-queue chapters, SSE stream
│   │       ├── glossary.py      # CRUD, CSV/JSON import-export, bulk lock/re-apply
│   │       ├── reader.py        # Chapter paragraphs, inline manual edit, polish single para
│   │       └── system.py        # GPU/VRAM stats (nvidia-smi), llama-server control, models
│   ├── tests\
│   │   ├── fixtures\            # Synthetic messy CN <br> EPUB & JP <ruby> RTL EPUB
│   │   └── ...
│   └── pyproject.toml
├── frontend\
│   ├── src\
│   │   ├── api\                 # Typed fetch + EventSource (SSE) hooks
│   │   ├── pages\
│   │   │   ├── LibraryPage.tsx
│   │   │   ├── MonitorPage.tsx
│   │   │   ├── GlossaryPage.tsx
│   │   │   └── ReaderPage.tsx
│   │   └── components\
│   ├── package.json
│   └── vite.config.ts
├── setup.ps1                    # One-time setup: local .cache vars, uv venv, llama.cpp download, UI build
├── start.ps1                    # Launches FastAPI (which manages llama-server) & opens browser
└── PRD.md
```

---

## 5. Hardware & `llama-server` Optimization Profile (RTX 3050 6 GB)

To prevent OOM crashes and DDR3 paging during multi-day runs:

1. **Default `llama-server.exe` launch flags:**
   * `-m <model>.gguf`
   * `-ngl 99` (force 100% of layers onto RTX 3050 VRAM)
   * `-fa on` (Flash Attention — critical on Ampere for VRAM & speed)
   * `-ctk q8_0 -ctv q8_0` (quantized KV cache; drop to `q4_0` automatically if a 7B/8B model needs extra context headroom)
   * `-c 4096` (4K context default; configurable up to `6144` for 4B models; never exceed `8192` on 6 GB VRAM)
   * `-np 1` (single parallel slot — guarantees maximum VRAM stays available for context and prevents batch thrashing)
   * `--host 127.0.0.1 --port 8081`
2. **VRAM Watchdog:** Poll `nvidia-smi` (or `llama-server` `/health` + `/metrics`) every 30s for UI telemetry (VRAM used / 6144 MiB, GPU temp, tokens/sec).

---

## 6. Capability Map & Build Order

| Module ID | Responsibility | Depends On |
| :--- | :--- | :--- |
| `infra-env` | `setup.ps1`, `start.ps1`, `D:\` cache env enforcement, portable `llama-server` fetch, `pyproject.toml` | — |
| `db-core` | SQLite WAL schema, migrations, FTS5 indexing, state repositories | `infra-env` |
| `epub-engine` | Resilient EPUB 2/3 parser, `<br>` normalization, `<ruby>` reading extractor, inline tag placeholders, Mode A & Mode B exporters | `db-core` |
| `llm-runtime` | `llama-server` lifecycle manager, OpenAI-compatible async client with JSON schema constraints, GGUF downloader | `infra-env` |
| `translation-engine` | Genre prompts (`zh_cultivation`, `ja_ln`), rolling context, dynamic glossary injection, entity scout, deterministic QA gate, background queue worker | `db-core`, `epub-engine`, `llm-runtime` |
| `api-server` | FastAPI REST + SSE endpoints for library, jobs, glossary, reader, system/models | `translation-engine` |
| `web-ui` | Clean 4-view React/TS SPA compiled to `frontend/dist/` | `api-server` |

**Build Order:** `infra-env` → `db-core` → `epub-engine` & `llm-runtime` (parallelizable) → `translation-engine` → `api-server` → `web-ui` → End-to-End Verification.

---

## 7. EPUB Parsing, Normalization & Export Specification

### 7.1 Ingestion & Structural Normalization (`epub/parser.py`, `epub/normalizer.py`)
1. **Dynamic Discovery:** Read `META-INF/container.xml` to locate the `.opf` package file (regardless of folder naming). Parse `<metadata>`, `<manifest>`, and `<spine>` linear reading order. Map both `toc.ncx` (EPUB 2) and `nav.xhtml` (EPUB 3) entries to spine documents + fragment IDs.
2. **Block Extraction Rules (per spine XHTML):**
   * Use `lxml.html` / `lxml.etree` recovery parser so unclosed tags or mixed encodings (`UTF-8`, `GB18030`, `Shift_JIS`) don't crash ingestion.
   * **Standard Blocks:** Extract `h1..h6`, `p`, `li`, `blockquote`, `figcaption`, `dt`, `dd`. Assign each block a deterministic `dom_selector` / `node_index`.
   * **`<br>`-Delimited Webnovel Containers:** When a `<div>` or `<p>` contains `<br/>` tags separating multiple lines/paragraphs of prose (very common in Chinese scraped EPUBs), split into individual logical `paragraphs` rows with a shared `parent_node_index` and `sub_index`, so translation happens paragraph-by-paragraph and re-joins with `<p>` or `<br/>` cleanly on export.
   * **Giant Monolithic Files:** If a single spine XHTML contains >150 paragraphs or multiple embedded headings (`h1`/`h2`/`h3` or `第...章` patterns), split logically into virtual `chapter` segments in SQLite while recording the exact source spine file + node indices for lossless Mode A patching.
   * **Non-Translatable Blocks (Untouched):** Pure image containers (`<img>`, `<svg>`), whitespace-only nodes, and pure ornamental dividers (`***`, `◇`, `———`, `<hr/>`).
   * **Watermark / Ad Filtering (Configurable Regex List):** Detect and optionally mark common scraped Chinese ad lines (e.g., `"请记住本书首发域名"`, `"本章未完"`, `"求月票"`, `"最新章节"`) as `status='skipped'` so the LLM never wastes tokens translating spam.
3. **Japanese `<ruby>` Furigana Handling:**
   * Before stripping `<ruby>剣聖<rt>けんせい</rt></ruby>`, extract `(surface="剣聖", reading="けんせい")` into `ruby_hints` table/candidate list for the glossary scout.
   * Strip `<rt>` and `<rp>` tags from the working source text sent to the LLM.
4. **Inline Tag Preservation (`inline_tags.py`):**
   * Preserve `<em>`, `<i>`, `<strong>`, `<b>`, and footnote links (`<a href="...">`) using numbered inline markers like `[[i:1]]...[[/i:1]]` or `[[fn:1]]...[[/fn:1]]`. If the model drops or corrupts markers on return, fall back cleanly to plain text rather than producing invalid XML.

### 7.2 Output Modes (`epub/exporter.py`)
Exports can be generated **at any time** (including partial books, e.g., Chapters 1–150 translated so far; untranslated chapters either keep original text or are omitted per user toggle).

* **Mode A — Structure-Preserving EPUB (Default):**
  * Clones the original ZIP archive assets (images, covers, fonts, CSS, SVG pages).
  * Patches translated text back into each XHTML DOM node cleanly.
  * Translates `.opf` metadata (`dc:title`, `dc:description`) and sets `<dc:language>en</dc:language>`.
  * Translates all TOC entries (`toc.ncx` & `nav.xhtml`).
  * **RTL/Vertical Fix (for Japanese LNs):** Automatically updates `page-progression-direction="rtl"` → `"ltr"` in `.opf` `<spine>`, and injects/overrides CSS `writing-mode: horizontal-tb !important; -epub-writing-mode: horizontal-tb !important;` so English text renders left-to-right horizontally on Kindle, Kobo, and Calibre.
* **Mode B — Clean Reflowable EPUB 3 (Optional Export):**
  * Generates clean, semantic EPUB 3 XHTML chapters (`<h2>` + `<p>`), preserving cover image and inline illustrations in reading order, stripping broken scraped CSS/font tags, with a clean, readable serif/sans stylesheet and translated `nav.xhtml` + `toc.ncx`.

---

## 8. Database Schema (`data/translator.db` — SQLite WAL)

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE books (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title_src       TEXT NOT NULL,
    title_en        TEXT,
    author_src      TEXT,
    author_en       TEXT,
    source_lang     TEXT NOT NULL CHECK (source_lang IN ('zh', 'ja')),
    genre_preset    TEXT NOT NULL CHECK (genre_preset IN ('zh_cultivation', 'zh_general', 'ja_ln', 'ja_general')),
    honorifics_mode TEXT NOT NULL DEFAULT 'keep' CHECK (honorifics_mode IN ('keep', 'localize', 'drop')),
    epub_path       TEXT NOT NULL,
    opf_path        TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'paused', 'completed', 'error')),
    total_chapters  INTEGER NOT NULL DEFAULT 0,
    total_paras     INTEGER NOT NULL DEFAULT 0,
    done_paras      INTEGER NOT NULL DEFAULT 0,
    settings_json   TEXT NOT NULL DEFAULT '{}', -- model_name, batch_tokens, polish_enabled, etc.
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE chapters (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_index   INTEGER NOT NULL,
    spine_href      TEXT NOT NULL,
    title_src       TEXT,
    title_en        TEXT,
    rolling_summary TEXT DEFAULT '', -- 2-3 sentence summary updated as chapter translates
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'in_progress', 'done', 'error')),
    UNIQUE(book_id, chapter_index)
);

CREATE TABLE paragraphs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    chapter_id      INTEGER NOT NULL REFERENCES chapters(id) ON DELETE CASCADE,
    para_index      INTEGER NOT NULL,
    spine_href      TEXT NOT NULL,
    node_xpath      TEXT NOT NULL,
    sub_index       INTEGER NOT NULL DEFAULT 0, -- >0 when split from <br> container
    raw_html        TEXT NOT NULL,
    src_text        TEXT NOT NULL,
    src_clean_text  TEXT NOT NULL,              -- ruby-stripped & marker-encoded text
    trans_text      TEXT,
    polish_text     TEXT,                       -- populated only if 2nd pass polish runs
    manual_override TEXT,                       -- user edit from Side-by-Side Reader
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'qa_flagged', 'skipped', 'error')),
    qa_flags_json   TEXT DEFAULT '[]',
    retry_count     INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER DEFAULT 0,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(book_id, chapter_id, para_index)
);

CREATE INDEX idx_paras_work ON paragraphs(book_id, status, chapter_id, para_index);

CREATE TABLE glossary (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER REFERENCES books(id) ON DELETE CASCADE, -- NULL = global preset seed
    src_term        TEXT NOT NULL,
    reading         TEXT,                       -- pinyin or furigana hint
    en_term         TEXT NOT NULL,
    category        TEXT NOT NULL DEFAULT 'term' CHECK (category IN ('character', 'realm', 'technique', 'location', 'sect', 'title', 'item', 'term')),
    gender_pronoun  TEXT CHECK (gender_pronoun IN ('he/him', 'she/her', 'they/them', 'it', NULL)),
    notes           TEXT DEFAULT '',
    locked          INTEGER NOT NULL DEFAULT 0, -- 1 = user-confirmed/protected from scout overwrite
    occurrences     INTEGER NOT NULL DEFAULT 1,
    UNIQUE(book_id, src_term)
);

CREATE TABLE jobs_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    level           TEXT NOT NULL,
    message         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- FTS5 virtual table for instant Reader / Glossary search across 10,000+ pages
CREATE VIRTUAL TABLE paragraphs_fts USING fts5(
    src_text, trans_text, content='paragraphs', content_rowid='id'
);
```

---

## 9. Translation Engine, Prompting & Quality Pipeline

### 9.1 Batching Strategy
* Group consecutive `pending` paragraphs in the same chapter up to **`max_batch_src_tokens = 550`** (typically 4–8 paragraphs) or `max_batch_paras = 8`.
* Never span two chapters in one batch.

### 9.2 Prompt Context Assembly (Fits comfortably within 4,096 context window)
Each LLM request contains:
1. **System Prompt (Genre-Specific):**
   * **`zh_cultivation` (Default):** Translates Chinese Xianxia/Wuxia into fluent, atmospheric English. Enforces idiomatic rendering of `成语` (never literal word-for-word), natural martial/Daoist cadence, clear combat choreography, consistent cultivation terminology, and strict zero-preamble JSON output.
   * **`ja_ln`:** Translates Japanese Light Novels into crisp, natural English with distinct character voice (`俺/僕/私/わし` register preserved in English phrasing), resolves dropped subjects (`Ø`) from context, and obeys the book's `honorifics_mode` (`keep` / `localize` / `drop`).
2. **Matched Glossary Injection:** Scan `src_clean_text` of the current batch against `glossary` (longest-match-first, plus global seed if enabled) and inject **only matching terms** (e.g., `林枫 -> Lin Feng (male, he/him)`, `筑基期 -> Foundation Establishment`).
3. **Rolling Context (Read-Only):**
   * `chapter_summary` (≤ 80 words, updated every ~15 paragraphs or at chapter boundaries).
   * Last **3 already-translated paragraphs** (`[Prev -3]`, `[Prev -2]`, `[Prev -1]`) so pronouns and dialogue back-and-forth stay coherent.
4. **Input Payload & Constrained Output Schema:**
   * Input: `{"paragraphs": [{"id": 101, "text": "..."}, {"id": 102, "text": "..."}]}`
   * Output JSON Schema (enforced via `llama-server` `response_format` `json_schema`):
     ```json
     {
       "type": "object",
       "properties": {
         "translations": {
           "type": "array",
           "items": {
             "type": "object",
             "properties": {
               "id": { "type": "integer" },
               "en": { "type": "string" }
             },
             "required": ["id", "en"],
             "additionalProperties": false
           }
         }
       },
       "required": ["translations"],
       "additionalProperties": false
     }
     ```

### 9.3 Automated Entity Scout (`scout.py`)
* Runs on chapter 1–3 upon book import (or on-demand per chapter range) + periodically on new chapters.
* Uses Japanese `<ruby>` readings + frequency heuristics + an LLM extraction prompt to propose `character` (with inferred gender), `realm`, `sect`, `technique`, and `location` terms into `glossary` (`locked = 0`).
* Users can lock, rename, or set pronouns in the Glossary UI; locked terms are never overwritten.

### 9.4 Deterministic QA Gate & Auto-Retry (`qa.py`)
Every returned batch is checked in Python before committing as `done`:
1. **ID Parity:** Returned `id` list must match input `id` list 1:1.
2. **CJK Leakage:** Any remaining Hanzi/Hiragana/Katakana characters (excluding allowed SFX/symbol exceptions) triggers a retry.
3. **Repetition / Loop Detection:** N-gram repetition check (catches small-model degeneration loops like `"the sword the sword the sword..."`).
4. **Length Ratio Sanity:** Flag if `len(en_words)` is absurdly short (<15% of expected ratio) or bloated (>4x, indicating model hallucination/continuation).
5. **Glossary Compliance:** If a locked `src_term` appeared in `src_clean_text`, check that `en_term` (case-insensitive) appears in `en` (allow minor inflection, flag blatant mismatch).
6. **Retry Policy:** Up to 2 automatic retries (adjusting `temperature` slightly e.g. `0.3 -> 0.15` or halving batch size to 2 paragraphs on failure). If still flagged, save output with `status='qa_flagged'` and log reason so the pipeline **never stalls indefinitely** during a 50-hour run, while surfacing flagged lines in the Reader UI.

### 9.5 Optional 2nd-Pass Literary Polish
* Toggleable per book or on-demand per chapter (`"Polish Mode"`): runs a light editing prompt over translated paragraphs (or only `qa_flagged`/clunky ones) to smooth awkward phrasing without altering names or plot facts.

---

## 10. API Contract (FastAPI + SSE)

| Endpoint | Method | Purpose |
| :--- | :--- | :--- |
| `/api/books` | `GET` | List all books with progress %, ETA, status |
| `/api/books/upload` | `POST` | Upload `.epub`, parse spine/chapters/ruby hints, seed glossary, return book ID |
| `/api/books/{id}` | `GET` / `PATCH` / `DELETE` | View/update book settings (`genre_preset`, `honorifics_mode`, `model_name`, `polish_enabled`) or delete |
| `/api/books/{id}/export` | `POST` | Generate Mode A or Mode B `.epub` into `exports\` and return download URL |
| `/api/jobs/{book_id}/start` | `POST` | Start or resume background translation |
| `/api/jobs/{book_id}/pause` | `POST` | Gracefully finish current batch and pause |
| `/api/jobs/{book_id}/requeue` | `POST` | Re-queue `qa_flagged` lines or a specific chapter range (e.g., after editing Glossary) |
| `/api/jobs/stream` | `GET` | **SSE stream** (`progress`, `batch_done`, `log`, `gpu_stats`) |
| `/api/glossary/{book_id}` | `GET` / `POST` / `PATCH` / `DELETE` | List, search, create, lock/edit glossary entries + JSON/CSV import & export |
| `/api/glossary/{book_id}/scout` | `POST` | Trigger entity discovery across selected chapters |
| `/api/reader/{book_id}/chapters` | `GET` | Chapter list with status & QA flag counts |
| `/api/reader/{book_id}/chapters/{ch_id}` | `GET` | Side-by-side paragraphs (`src_text`, `trans_text`, `qa_flags`) |
| `/api/reader/paragraphs/{para_id}` | `PATCH` / `POST` | Save manual edit or trigger single-paragraph retranslate/polish |
| `/api/system/status` | `GET` | RTX 3050 VRAM/temp (`nvidia-smi`), `llama-server` health, `models\` list, `D:\` free space |
| `/api/system/models/download` | `POST` | Download approved GGUF model into `models\` with progress stream |

---

## 11. Simple, Clean Web UI Specification (`frontend/`)

Design philosophy: **Clean, high-contrast dark/light reading-first interface, minimal clutter, zero heavy animations.**

1. **Library & Queue (`/`):**
   * Drag-and-drop `.epub` uploader.
   * Per-book card: Source language badge (`ZH` / `JA`), Genre preset (`Xianxia / Wuxia` default), Progress bar (`3,420 / 12,800 paragraphs`), Start/Pause toggle, Export dropdown (`Mode A: Structure-Preserving` | `Mode B: Clean Reflowable`).
2. **Live Monitor (`/monitor`):**
   * Top strip: GPU VRAM (`e.g. 5.1 / 6.0 GB`), GPU Temp, Speed (`tok/s`), ETA.
   * Live feed of the latest translated batch (Source on left, English on right) + expandable QA/Error log.
3. **Glossary & Character Bible (`/glossary`):**
   * Filterable table (`Character`, `Realm`, `Technique`, `Location`, `Sect`) with `Source`, `Reading`, `English`, `Gender/Pronoun`, `Lock`, `Occurrences`.
   * One-click **"Scan Chapters for New Terms"** button and **"Re-translate chapters using updated term"** helper.
4. **Side-by-Side Reader (`/reader`):**
   * Chapter sidebar (highlighting chapters with `qa_flagged` items in amber).
   * Clean dual-column or toggled view; click any paragraph to edit manually, retranslate with updated glossary, or polish.
   * Full-text search (`FTS5`) across the entire translated novel.

---

## 12. Commands & Verification Strategy

*(All commands execute in Windows PowerShell from `D:\CS\Projects\AI Translator` with local `.cache` env vars active.)*

```powershell
# Initial one-time setup (creates .venv, downloads portable CUDA llama-server, builds frontend)
.\setup.ps1

# Run backend tests (EPUB fixtures, SQLite state, QA gate, mocked LLM pipeline)
.\.venv\Scripts\python.exe -m pytest backend\tests -v

# Build frontend static bundle into frontend\dist\
npm --prefix frontend run build

# Start application (starts llama-server on :8081 + FastAPI UI on :8000)
.\start.ps1
```

### Verification Plan (Definition of Done per Phase)
1. **Unit Tests (`pytest`):**
   * Messy Chinese `<br>`-soup EPUB with watermark lines parses cleanly, translates via mock LLM, and exports valid EPUB passing structural XML checks in both Mode A and Mode B.
   * Japanese RTL `<ruby>` EPUB extracts `(kanji, reading)` pairs, strips `<rt>`, preserves `<em>`/footnote `<a>` markers, and flips exported CSS/OPF to `ltr` + `horizontal-tb`.
   * Kill/interrupt mid-chapter simulation resumes from the exact next `pending` paragraph without duplicate work.
   * QA gate catches CJK leakage, ID mismatch, and repetition loops and triggers retry.
2. **Hardware Benchmark Gate (Real RTX 3050 6 GB):**
   * Verify `llama-server.exe` runs `Qwen3-4B-Q4_K_M.gguf` and `Qwen2.5-7B-Instruct-Q4_K_M.gguf` (or `Hunyuan-MT-7B-Q4_K_M.gguf`) with **0 layers offloaded to system RAM** (`nvidia-smi` confirms process VRAM < 5,900 MiB) and sustained throughput without host RAM growth.
3. **End-to-End Smoke Test:**
   * Upload a real Chinese Xianxia sample EPUB and Japanese LN sample EPUB in the Web UI, verify SSE live progress, edit a glossary character name, export both Mode A and Mode B, and verify the output `.epub` files open cleanly.

---

## 13. Phased Implementation Plan (For Handoff Continuity)

Any developer or AI picking up this project should execute phases strictly in order and check off items here as they complete:

- [x] **Phase 1 — Workspace & Portable Runtime (`infra-env`):** Create `setup.ps1` / `start.ps1` enforcing `D:\CS\Projects\AI Translator\.cache`, initialize `uv` `.venv`, fetch portable Windows CUDA `llama-server.exe` into `bin\llama\`, set up `backend\pyproject.toml`.
- [x] **Phase 2 — Database & EPUB Engine (`db-core`, `epub-engine`):** Implement SQLite schema + WAL/FTS5, resilient `lxml` EPUB 2/3 parser, `<br>` splitter, `<ruby>` extractor, inline tag placeholders, Mode A & Mode B exporters + fixture tests.
- [x] **Phase 3 — LLM Runtime & Translation Pipeline (`llm-runtime`, `translation-engine`):** Implement `llama-server` subprocess manager, JSON-schema constrained `httpx` client, GGUF downloader, `zh_cultivation` + `ja_ln` prompts, starter cultivation glossary, rolling context, entity scout, QA gate, and pausable async worker.
- [x] **Phase 4 — FastAPI Server & Web UI (`api-server`, `web-ui`):** Build REST + SSE endpoints, build clean 4-view React/TS static bundle, verify GPU telemetry (`nvidia-smi`).
- [ ] **Phase 5 — Hardware Tuning & Real-Book Validation:** Automated unit/integration tests pass; remaining step is downloading a `.gguf` model in the UI and running a live RTX 3050 6 GB benchmark on a real Chinese/Japanese EPUB.
