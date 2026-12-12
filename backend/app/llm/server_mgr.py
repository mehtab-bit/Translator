from __future__ import annotations

import asyncio
import logging
import subprocess
import threading
from pathlib import Path
from typing import Any, Sequence
import httpx

from app.config import LLAMA_SERVER_EXE, MODELS_DIR, LlamaRuntimeConfig

logger = logging.getLogger(__name__)


class LlamaServerManager:
    """Manages local llama-server.exe lifecycle and GPU telemetry."""

    def __init__(self, config: LlamaRuntimeConfig | None = None) -> None:
        self.config = config or LlamaRuntimeConfig()
        self.process: subprocess.Popen[bytes] | None = None
        self.active_model: Path | None = None
        self.active_ctx_size: int = self.config.ctx_size
        self.last_error: str | None = None
        self._stderr_tail: bytes = b""
        self._start_lock = asyncio.Lock()

    @property
    def base_url(self) -> str:
        if self.config.external_base_url:
            return self.config.external_base_url.rstrip("/")
        return f"http://{self.config.host}:{self.config.port}"

    def list_local_models(self) -> list[dict[str, Any]]:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        for p in sorted(MODELS_DIR.glob("*.gguf")):
            stat = p.stat()
            items.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "size_mb": round(stat.st_size / (1024 * 1024), 1),
                    "active": self.active_model is not None and self.active_model.resolve() == p.resolve(),
                }
            )
        return items

    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    async def is_healthy(self) -> bool:
        if not self.config.external_base_url and not self.is_running():
            return False
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                if self.config.external_base_url:
                    resp = await client.get(f"{self.base_url}/v1/models")
                    return resp.status_code == 200
                resp = await client.get(f"{self.base_url}/health")
                return resp.status_code == 200
        except Exception:
            return False

    async def start(
        self,
        model_name_or_path: str | Path,
        ctx_size: int | None = None,
        ctx_ladder: Sequence[int] | None = None,
    ) -> None:
        if ctx_size is not None:
            self.config.ctx_size = ctx_size
        async with self._start_lock:
            await self._start_with_fallback_unlocked(model_name_or_path, ctx_size, ctx_ladder)

    async def ensure_running(
        self,
        model_name_or_path: str | Path,
        ctx_size: int | None = None,
        ctx_ladder: Sequence[int] | None = None,
    ) -> None:
        """Restart a dead/unhealthy local server before a long-running batch."""
        if self.config.external_base_url:
            return
        model_path = Path(model_name_or_path)
        if not model_path.is_absolute():
            model_path = MODELS_DIR / model_path
        async with self._start_lock:
            if (
                self.is_running()
                and self.active_model is not None
                and self.active_model.resolve() == model_path.resolve()
                and await self.is_healthy()
            ):
                return
            if self.is_running():
                logger.warning("llama-server is unhealthy or using another model; restarting")
                await self.stop()
            await self._start_with_fallback_unlocked(model_path, ctx_size, ctx_ladder)

    async def restart(
        self,
        model_name_or_path: str | Path,
        ctx_size: int | None = None,
        ctx_ladder: Sequence[int] | None = None,
    ) -> None:
        await self.stop()
        await self.start(model_name_or_path, ctx_size, ctx_ladder)

    async def _start_with_fallback_unlocked(
        self,
        model_name_or_path: str | Path,
        ctx_size: int | None,
        ctx_ladder: Sequence[int] | None = None,
    ) -> None:
        """Try the requested context, then smaller contexts if the GPU cannot fit it."""
        requested = ctx_size if ctx_size is not None else self.config.ctx_size
        candidates = [requested]
        ladder = list(ctx_ladder) if ctx_ladder else [8192, 4096, 3072]
        for candidate in ladder:
            if candidate < requested and candidate not in candidates:
                candidates.append(candidate)

        last_error: Exception | None = None
        for candidate in candidates:
            try:
                await self._start_unlocked(model_name_or_path, candidate)
                logger.info("llama-server running with ctx=%s (requested %s)", candidate, requested)
                return
            except Exception as exc:
                last_error = exc
                logger.warning("llama-server failed at ctx=%s: %s", candidate, exc)
                await self.stop()
        if last_error is not None:
            raise last_error

    async def _start_unlocked(
        self, model_name_or_path: str | Path, ctx_size: int | None = None
    ) -> None:
        if self.config.external_base_url:
            return

        if not LLAMA_SERVER_EXE.exists():
            raise FileNotFoundError(
                f"llama-server.exe not found at {LLAMA_SERVER_EXE}. Run setup.ps1 first."
            )

        model_path = Path(model_name_or_path)
        if not model_path.is_absolute():
            model_path = MODELS_DIR / model_path
        if not model_path.exists():
            raise FileNotFoundError(f"Model file not found: {model_path}")

        # If already running with same model, keep it alive
        if (
            self.is_running()
            and self.active_model is not None
            and self.active_model.resolve() == model_path.resolve()
            and (ctx_size is None or ctx_size == self.active_ctx_size)
        ):
            if await self.is_healthy():
                return

        await self.stop()

        if ctx_size is not None:
            self.active_ctx_size = ctx_size
        else:
            self.active_ctx_size = self.config.ctx_size

        cmd = [
            str(LLAMA_SERVER_EXE),
            "-m",
            str(model_path),
            "--host",
            self.config.host,
            "--port",
            str(self.config.port),
            "-ngl",
            str(self.config.n_gpu_layers),
            "-c",
            str(self.active_ctx_size),
            "-np",
            str(self.config.parallel),
            "-ctk",
            self.config.cache_type_k,
            "-ctv",
            self.config.cache_type_v,
        ]
        if self.config.flash_attn:
            cmd.extend(["-fa", "on"])

        self.last_error = None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        logger.info("Starting llama-server with %s (ctx=%s)", model_path.name, self.active_ctx_size)
        self.process = subprocess.Popen(
            cmd,
            cwd=str(LLAMA_SERVER_EXE.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
        self.active_model = model_path

        # Drain stderr in a background thread. Without this, llama-server can block
        # once the OS pipe buffer fills during a multi-day run.
        self._stderr_tail = b""
        if self.process.stderr is not None:
            threading.Thread(
                target=self._drain_stderr, args=(self.process,), daemon=True
            ).start()

        # Wait up to 45s for model load into VRAM
        for _ in range(90):
            if self.process.poll() is not None:
                self.last_error = self._stderr_tail.decode("utf-8", errors="replace")[-1200:]
                logger.error("llama-server exited early: %s", self.last_error)
                self.process = None
                self.active_model = None
                raise RuntimeError(f"llama-server exited early: {self.last_error}")
            if await self.is_healthy():
                return
            await asyncio.sleep(0.5)

        self.last_error = "Timed out waiting for llama-server /health"
        logger.error(self.last_error)
        raise TimeoutError(self.last_error)

    def _drain_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            assert proc.stderr is not None
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                self._stderr_tail = (self._stderr_tail + chunk)[-4000:]
        except Exception:
            pass

    async def stop(self) -> None:
        if self.process is not None:
            logger.info("Stopping llama-server")
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    await asyncio.to_thread(self.process.wait, 8)
                except subprocess.TimeoutExpired:
                    self.process.kill()
            self.process = None
            self.active_model = None

    @staticmethod
    def get_gpu_stats() -> dict[str, Any]:
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.used,memory.total,temperature.gpu,utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=creationflags,
            )
            if res.returncode == 0 and res.stdout.strip():
                line = res.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 5:
                    return {
                        "available": True,
                        "name": parts[0],
                        "vram_used_mb": int(float(parts[1])),
                        "vram_total_mb": int(float(parts[2])),
                        "temp_c": int(float(parts[3])),
                        "util_pct": int(float(parts[4])),
                    }
        except Exception:
            pass
        return {"available": False}
