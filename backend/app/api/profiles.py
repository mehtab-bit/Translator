from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.model_profiles import load_profiles

router = APIRouter(prefix="/api/profiles", tags=["profiles"])


@router.get("")
def list_profiles() -> list[dict[str, Any]]:
    return [profile.to_dict() for profile in load_profiles().values()]
