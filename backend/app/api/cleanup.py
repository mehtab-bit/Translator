from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.deps import app_state
from app.epub.cleanup import (
    CleanupError,
    decisions,
    reclassify,
    review_items,
    set_decision,
    summary,
)

router = APIRouter(prefix="/api/cleanup", tags=["cleanup"])


class DecisionRequest(BaseModel):
    text_hash: str
    decision: str  # 'suppress' | 'keep'
    block_class: str = "unknown"
    sample_text: str = ""


@router.get("/{book_id}")
def get_cleanup(book_id: int, limit: int = 200) -> dict[str, Any]:
    return {
        "summary": summary(app_state.db, book_id),
        "items": review_items(app_state.db, book_id, limit),
        "decisions": decisions(app_state.db, book_id),
    }


@router.post("/{book_id}/decisions")
def post_decision(book_id: int, body: DecisionRequest) -> dict[str, Any]:
    try:
        result = set_decision(
            app_state.db,
            book_id,
            body.text_hash,
            body.decision,
            block_class=body.block_class,
            sample_text=body.sample_text,
        )
    except CleanupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**result, "summary": summary(app_state.db, book_id)}


@router.post("/{book_id}/reclassify")
def post_reclassify(book_id: int) -> dict[str, Any]:
    return reclassify(app_state.db, book_id)
