from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any
import httpx

from app.config import LLM_REQUEST_TIMEOUT_SECONDS


TRANSLATION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "en": {"type": "string"},
                },
                "required": ["id", "en"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["translations"],
    "additionalProperties": False,
}

SCOUT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "src_term": {"type": "string"},
                    "en_term": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": [
                            "character",
                            "realm",
                            "technique",
                            "location",
                            "sect",
                            "title",
                            "item",
                            "term",
                        ],
                    },
                    "gender_pronoun": {
                        "type": ["string", "null"],
                        "enum": ["he/him", "she/her", "they/them", "it", None],
                    },
                    "notes": {"type": "string"},
                },
                "required": ["src_term", "en_term", "category"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["terms"],
    "additionalProperties": False,
}

CRITIC_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "categories": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": [
                                "mistranslation",
                                "omission",
                                "addition",
                                "wrong_pronoun",
                                "terminology",
                                "unnatural",
                            ],
                        },
                    },
                    "fixed_en": {"type": "string"},
                },
                "required": ["id", "categories", "fixed_en"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["issues"],
    "additionalProperties": False,
}

CONSISTENCY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "replacements": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "from": {"type": "string"},
                    "to": {"type": "string"},
                },
                "required": ["from", "to"],
                "additionalProperties": False,
            },
        },
        "titles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "en": {"type": "string"},
                },
                "required": ["id", "en"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["replacements", "titles"],
    "additionalProperties": False,
}


@dataclass
class CompletionResult:
    content: str
    tokens_out: int
    elapsed_sec: float
    tokens_per_sec: float


def extract_json_payload(raw: str) -> dict[str, Any]:
    """Parse JSON cleanly even if an external endpoint wrapped it in markdown fences."""
    cleaned = raw.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


class LocalLLMClient:
    """Async OpenAI-compatible client tuned for llama-server & Ollama."""

    def __init__(
        self,
        base_url: str,
        model: str = "local",
        timeout: float = LLM_REQUEST_TIMEOUT_SECONDS,
        use_prompt_cache: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.use_prompt_cache = use_prompt_cache

    async def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: dict[str, Any],
        schema_name: str = "response",
        temperature: float = 0.3,
        max_tokens: int = 2048,
        timeout: float | None = None,
    ) -> tuple[dict[str, Any], CompletionResult]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                },
            },
        }
        if self.use_prompt_cache:
            payload["cache_prompt"] = True

        request_timeout = timeout if timeout is not None else self.timeout
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=request_timeout) as client:
            resp = await client.post(f"{self.base_url}/v1/chat/completions", json=payload)
            if resp.status_code == 400:
                # Fallback for endpoints that only accept json_object
                payload["response_format"] = {"type": "json_object"}
                resp = await client.post(f"{self.base_url}/v1/chat/completions", json=payload)
            resp.raise_for_status()
            data = resp.json()

        elapsed = max(0.01, time.perf_counter() - t0)
        content = data["choices"][0]["message"]["content"]
        usage = data.get("usage") or {}
        tokens_out = int(usage.get("completion_tokens") or max(1, len(content) // 4))
        tps = round(tokens_out / elapsed, 1)

        parsed = extract_json_payload(content)
        return parsed, CompletionResult(
            content=content,
            tokens_out=tokens_out,
            elapsed_sec=elapsed,
            tokens_per_sec=tps,
        )

    async def chat_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.25,
        max_tokens: int = 512,
        timeout: float | None = None,
    ) -> CompletionResult:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        request_timeout = timeout if timeout is not None else self.timeout
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=request_timeout) as client:
            resp = await client.post(f"{self.base_url}/v1/chat/completions", json=payload)
            resp.raise_for_status()
            data = resp.json()

        elapsed = max(0.01, time.perf_counter() - t0)
        content = data["choices"][0]["message"]["content"].strip()
        usage = data.get("usage") or {}
        tokens_out = int(usage.get("completion_tokens") or max(1, len(content) // 4))
        return CompletionResult(
            content=content,
            tokens_out=tokens_out,
            elapsed_sec=elapsed,
            tokens_per_sec=round(tokens_out / elapsed, 1),
        )
