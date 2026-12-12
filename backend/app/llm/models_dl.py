from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import httpx

from app.config import MODELS_DIR

CURATED_MODELS: list[dict[str, Any]] = [
    {
        "id": "qwen3-4b-instruct",
        "label": "Qwen3 4B Instruct (2507) — Fast & High VRAM Headroom",
        "repo_id": "unsloth/Qwen3-4B-Instruct-2507-GGUF",
        "quant_hint": "Q4_K_M",
        "recommended_for": "Best balance of speed, 6K context headroom, and ZH/JA fluency on RTX 3050 6GB",
        "approx_gb": 2.5,
    },
    {
        "id": "qwen2.5-7b-instruct",
        "label": "Qwen2.5 7B Instruct — Strongest Chinese Xianxia Idioms",
        "repo_id": "bartowski/Qwen2.5-7B-Instruct-GGUF",
        "quant_hint": "Q4_K_M",
        "recommended_for": "Rich Chinese idioms (chengyu) & glossary adherence (fits 6GB VRAM at 4K ctx)",
        "approx_gb": 4.7,
    },
    {
        "id": "hunyuan-mt-7b",
        "label": "Hunyuan-MT 7B — Dedicated CJK Translation Specialist",
        "repo_id": "mradermacher/Hunyuan-MT-7B-GGUF",
        "quant_hint": "Q4_K_M",
        "recommended_for": "Purpose-built Chinese/Japanese -> English translation accuracy",
        "approx_gb": 4.6,
    },
    {
        "id": "translategemma-4b",
        "label": "TranslateGemma 4B IT — Lightweight Dedicated Translator",
        "repo_id": "mradermacher/translategemma-4b-it-GGUF",
        "quant_hint": "Q4_K_M",
        "recommended_for": "Fast dedicated translation with generous VRAM headroom",
        "approx_gb": 2.6,
    },
]


@dataclass
class DownloadState:
    active: bool = False
    model_id: str = ""
    filename: str = ""
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_mbps: float = 0.0
    status: str = "idle"
    error: str | None = None
    _task: asyncio.Task[None] | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        pct = round((self.downloaded_bytes / self.total_bytes) * 100, 1) if self.total_bytes > 0 else 0.0
        return {
            "active": self.active,
            "model_id": self.model_id,
            "filename": self.filename,
            "downloaded_mb": round(self.downloaded_bytes / (1024 * 1024), 1),
            "total_mb": round(self.total_bytes / (1024 * 1024), 1),
            "speed_mbps": self.speed_mbps,
            "percent": pct,
            "status": self.status,
            "error": self.error,
        }


class ModelDownloader:
    """Downloads GGUF weights from Hugging Face directly into D:\\...\\models with resume support."""

    def __init__(self) -> None:
        self.state = DownloadState()

    async def resolve_gguf_file(self, repo_id: str, quant_hint: str = "Q4_K_M") -> tuple[str, str]:
        api_url = f"https://huggingface.co/api/models/{repo_id}/tree/main"
        headers = {"User-Agent": "ai-novel-translator/0.1"}
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers=headers) as client:
            resp = await client.get(api_url)
            resp.raise_for_status()
            files = resp.json()

        ggufs = [
            f["path"]
            for f in files
            if f.get("type") == "file" and f.get("path", "").lower().endswith(".gguf")
        ]
        if not ggufs:
            raise ValueError(f"No .gguf files found in {repo_id}")

        hint_low = quant_hint.lower()
        single_matches = [
            g for g in ggufs if hint_low in g.lower() and "-of-" not in g.lower()
        ]
        if single_matches:
            chosen = single_matches[0]
        else:
            non_split = [g for g in ggufs if "-of-" not in g.lower()]
            chosen = next((g for g in non_split if hint_low in g.lower()), non_split[0] if non_split else ggufs[0])

        dl_url = f"https://huggingface.co/{repo_id}/resolve/main/{chosen}"
        return Path(chosen).name, dl_url

    def start_download(self, model_id_or_repo: str, quant_hint: str = "Q4_K_M") -> DownloadState:
        if self.state.active:
            raise RuntimeError("A model download is already in progress")

        preset = next((m for m in CURATED_MODELS if m["id"] == model_id_or_repo), None)
        repo_id = preset["repo_id"] if preset else model_id_or_repo
        q_hint = preset["quant_hint"] if preset else quant_hint

        self.state = DownloadState(
            active=True,
            model_id=model_id_or_repo,
            status="resolving",
        )
        self.state._task = asyncio.create_task(self._run_download(repo_id, q_hint))
        return self.state

    async def cancel(self) -> None:
        if self.state._task and not self.state._task.done():
            self.state._task.cancel()
            try:
                await self.state._task
            except asyncio.CancelledError:
                pass
        self.state.active = False
        self.state.status = "cancelled"
        self.state.speed_mbps = 0.0

    async def _run_download(self, repo_id: str, quant_hint: str) -> None:
        try:
            MODELS_DIR.mkdir(parents=True, exist_ok=True)
            filename, url = await self.resolve_gguf_file(repo_id, quant_hint)
            self.state.filename = filename
            dest = MODELS_DIR / filename
            part = MODELS_DIR / f"{filename}.part"

            if dest.exists():
                self.state.downloaded_bytes = dest.stat().st_size
                self.state.total_bytes = dest.stat().st_size
                self.state.status = "completed"
                self.state.active = False
                return

            existing = part.stat().st_size if part.exists() else 0
            headers = {"User-Agent": "ai-novel-translator/0.1"}
            if existing > 0:
                headers["Range"] = f"bytes={existing}-"

            self.state.status = "downloading"
            self.state.downloaded_bytes = existing

            timeout = httpx.Timeout(connect=25.0, read=60.0, write=25.0, pool=25.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                async with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code == 200 and existing > 0:
                        existing = 0
                        self.state.downloaded_bytes = 0
                    resp.raise_for_status()
                    content_len = int(resp.headers.get("content-length") or 0)
                    self.state.total_bytes = existing + content_len
                    mode = "ab" if existing > 0 and resp.status_code == 206 else "wb"

                    t_last = time.perf_counter()
                    bytes_since = 0

                    with open(part, mode) as fp:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                            fp.write(chunk)
                            clen = len(chunk)
                            self.state.downloaded_bytes += clen
                            bytes_since += clen
                            now = time.perf_counter()
                            dt = now - t_last
                            if dt >= 0.5:
                                self.state.speed_mbps = round(bytes_since / (1024 * 1024 * dt), 2)
                                t_last = now
                                bytes_since = 0

            part.replace(dest)
            self.state.speed_mbps = 0.0
            self.state.status = "completed"
        except asyncio.CancelledError:
            self.state.status = "cancelled"
            self.state.speed_mbps = 0.0
            raise
        except Exception as exc:
            self.state.status = "error"
            self.state.speed_mbps = 0.0
            self.state.error = str(exc) or type(exc).__name__
        finally:
            self.state.active = False
