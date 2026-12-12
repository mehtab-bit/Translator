from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.config import LLAMA_SERVER_EXE, MODELS_DIR, PROJECT_ROOT
from app.deps import app_state
from app.llm.models_dl import CURATED_MODELS
from app.llm.server_mgr import LlamaServerManager

router = APIRouter(prefix="/api/system", tags=["system"])


class LlamaStartRequest(BaseModel):
    model_name: str
    ctx_size: int | None = None


class RuntimeConfigRequest(BaseModel):
    ctx_size: int | None = None
    cache_type_k: str | None = None
    cache_type_v: str | None = None
    external_base_url: str | None = None


class ModelDownloadRequest(BaseModel):
    model_id_or_repo: str
    quant_hint: str = "Q4_K_M"


@router.get("/status")
async def get_system_status() -> dict[str, Any]:
    disk = shutil.disk_usage(PROJECT_ROOT)
    healthy = await app_state.server_mgr.is_healthy()
    return {
        "project_root": str(PROJECT_ROOT),
        "disk_free_gb": round(disk.free / (1024**3), 1),
        "gpu": LlamaServerManager.get_gpu_stats(),
        "llama_binary_present": LLAMA_SERVER_EXE.exists(),
        "llama_running": app_state.server_mgr.is_running(),
        "llama_healthy": healthy,
        "active_model": app_state.server_mgr.active_model.name if app_state.server_mgr.active_model else None,
        "runtime_config": app_state.server_mgr.config.model_dump(),
        "local_models": app_state.server_mgr.list_local_models(),
        "curated_models": CURATED_MODELS,
        "download_state": app_state.downloader.state.to_dict(),
        "worker_busy": app_state.worker.is_busy() if app_state.worker else False,
        "worker_pausing": app_state.worker.is_pausing() if app_state.worker else False,
        "active_book_id": app_state.worker.active_book_id if app_state.worker else None,
        "last_error": app_state.server_mgr.last_error,
        "schema_version": app_state.db.schema_version(),
    }


@router.post("/llama/start")
async def start_llama(body: LlamaStartRequest) -> dict[str, Any]:
    try:
        await app_state.server_mgr.start(body.model_name, ctx_size=body.ctx_size)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"status": "running", "active_model": body.model_name}


@router.post("/llama/stop")
async def stop_llama() -> dict[str, str]:
    if app_state.worker and app_state.worker.is_busy():
        app_state.worker.request_pause()
    await app_state.server_mgr.stop()
    return {"status": "stopped"}


@router.post("/runtime")
def update_runtime(body: RuntimeConfigRequest) -> dict[str, Any]:
    cfg = app_state.server_mgr.config
    if body.ctx_size is not None:
        cfg.ctx_size = max(2048, min(8192, body.ctx_size))
    if body.cache_type_k in ("f16", "q8_0", "q4_0"):
        cfg.cache_type_k = body.cache_type_k
    if body.cache_type_v in ("f16", "q8_0", "q4_0"):
        cfg.cache_type_v = body.cache_type_v
    if body.external_base_url is not None:
        cfg.external_base_url = body.external_base_url.strip() or None
    return cfg.model_dump()


@router.post("/models/download")
async def download_model(body: ModelDownloadRequest) -> dict[str, Any]:
    try:
        state = app_state.downloader.start_download(body.model_id_or_repo, body.quant_hint)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return state.to_dict()


@router.post("/models/download/cancel")
async def cancel_download() -> dict[str, Any]:
    await app_state.downloader.cancel()
    return app_state.downloader.state.to_dict()


@router.delete("/models/{filename}")
async def delete_model(filename: str) -> dict[str, str]:
    safe_path = (MODELS_DIR / Path(filename).name).resolve()
    if safe_path.parent != MODELS_DIR.resolve():
        raise HTTPException(status_code=400, detail="Invalid model filename")
    if (
        app_state.server_mgr.active_model is not None
        and app_state.server_mgr.active_model.resolve() == safe_path
        and app_state.server_mgr.is_running()
    ):
        if app_state.worker and app_state.worker.is_busy():
            raise HTTPException(status_code=409, detail="Pause active translation before deleting loaded model")
        await app_state.server_mgr.stop()
    if not safe_path.exists():
        raise HTTPException(status_code=404, detail="Model file not found")
    safe_path.unlink()
    Path(f"{safe_path}.part").unlink(missing_ok=True)
    return {"deleted": safe_path.name}
