from __future__ import annotations

import os
from pathlib import Path
from pydantic import BaseModel


def _resolve_root() -> Path:
    env_root = os.environ.get("AI_TRANSLATOR_ROOT")
    if env_root:
        return Path(env_root).resolve()
    return Path(__file__).resolve().parents[2]


PROJECT_ROOT: Path = _resolve_root()
CACHE_DIR: Path = PROJECT_ROOT / ".cache"
TMP_CACHE_DIR: Path = CACHE_DIR / "tmp"
BIN_LLAMA_DIR: Path = PROJECT_ROOT / "bin" / "llama"
LLAMA_SERVER_EXE: Path = BIN_LLAMA_DIR / "llama-server.exe"
MODELS_DIR: Path = PROJECT_ROOT / "models"
DATA_DIR: Path = PROJECT_ROOT / "data"
UPLOADS_DIR: Path = DATA_DIR / "uploads"
TMP_DATA_DIR: Path = DATA_DIR / "tmp"
EXPORTS_DIR: Path = PROJECT_ROOT / "exports"
LOG_DIR: Path = DATA_DIR / "logs"
BACKUP_DIR: Path = DATA_DIR / "backups"
DB_PATH: Path = DATA_DIR / "translator.db"
FRONTEND_DIST_DIR: Path = PROJECT_ROOT / "frontend" / "dist"

# Long-run safety. A book can run for days, so do not let one bad batch stop it,
# but do stop when the inference server or pipeline is clearly broken.
AUTO_RESUME_ACTIVE_BOOK: bool = True
MAX_CONSECUTIVE_BATCH_FAILURES: int = 5
MAX_PARAGRAPH_RETRIES: int = 3
LLM_REQUEST_TIMEOUT_SECONDS: float = 600.0
DB_BACKUP_KEEP: int = 3
DB_BACKUP_EVERY_BATCHES: int = 100

# Bumped when translation/QA behaviour changes in a way that makes older
# paragraphs incomparable. Stored on every export snapshot.
PIPELINE_REV: str = "2.0-m3"


def ensure_local_dirs() -> None:
    """Create all workspace directories and keep temp/cache env vars on D:."""
    for d in (
        CACHE_DIR,
        TMP_CACHE_DIR,
        BIN_LLAMA_DIR,
        MODELS_DIR,
        DATA_DIR,
        UPLOADS_DIR,
        TMP_DATA_DIR,
        EXPORTS_DIR,
        LOG_DIR,
        BACKUP_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)

    os.environ.setdefault("UV_CACHE_DIR", str(CACHE_DIR / "uv"))
    os.environ.setdefault("UV_PYTHON_INSTALL_DIR", str(CACHE_DIR / "python"))
    os.environ.setdefault("PIP_CACHE_DIR", str(CACHE_DIR / "pip"))
    os.environ.setdefault("HF_HOME", str(CACHE_DIR / "hf"))
    os.environ["TEMP"] = str(TMP_CACHE_DIR)
    os.environ["TMP"] = str(TMP_CACHE_DIR)


class LlamaRuntimeConfig(BaseModel):
    """RTX 3050 6GB LP VRAM-safe defaults for llama-server."""

    host: str = "127.0.0.1"
    port: int = 8081
    ctx_size: int = 8192
    n_gpu_layers: int = 99
    flash_attn: bool = True
    cache_type_k: str = "q8_0"
    cache_type_v: str = "q8_0"
    parallel: int = 1
    external_base_url: str | None = None  # Optional Ollama/LM Studio URL


class BookTranslationDefaults(BaseModel):
    """Default translation settings tuned for Chinese Xianxia/Wuxia first."""

    source_lang: str = "zh"
    genre_preset: str = "zh_cultivation"
    honorifics_mode: str = "keep"
    max_batch_src_tokens: int = 1200
    max_batch_paras: int = 12
    context_prev_paras: int = 6
    temperature: float = 0.3
    polish_enabled: bool = False
    critic_enabled: bool = True
    consistency_enabled: bool = True
    seed_cultivation_glossary: bool = True
    filter_watermarks: bool = True
