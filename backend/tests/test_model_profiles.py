from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import model_profiles
from app.db import Database
from app.epub.normalizer import detect_cjk_language
from app.llm.server_mgr import LlamaServerManager
from app.model_profiles import (
    ProfileError,
    clear_profile_cache,
    get_profile,
    load_profiles,
    resolve_profile,
)
from app.translator.pipeline import EventBus, TranslationWorker


@pytest.fixture(autouse=True)
def _clean_cache() -> Any:
    clear_profile_cache()
    yield
    clear_profile_cache()


def test_default_profiles_are_valid() -> None:
    profiles = load_profiles()
    assert "zh_default" in profiles
    assert "ja_default" in profiles
    for profile in profiles.values():
        assert profile.ctx_ladder == tuple(sorted(profile.ctx_ladder, reverse=True))
        assert profile.ctx_ladder[0] >= 3072
        assert "translate" in profile.roles


def test_language_default_resolution() -> None:
    assert resolve_profile({}, "zh").name == "zh_default"  # type: ignore[union-attr]
    assert resolve_profile({}, "ja").name == "ja_default"  # type: ignore[union-attr]


def test_explicit_profile_wins_over_language_default() -> None:
    profile = resolve_profile({"profile": "ja_default"}, "zh")
    assert profile is not None and profile.name == "ja_default"


def test_unknown_profile_is_rejected() -> None:
    with pytest.raises(ProfileError):
        resolve_profile({"profile": "does_not_exist"}, "zh")


def test_language_default_can_be_disabled() -> None:
    assert resolve_profile({}, "zh", use_language_default=False) is None


def test_role_must_be_supported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "critic_only.json").write_text(
        json.dumps(
            {
                "name": "critic_only",
                "label": "Critic only",
                "source_lang": "any",
                "model_file": "some.gguf",
                "roles": ["critic"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(model_profiles, "PROFILES_DIR", tmp_path)
    clear_profile_cache()

    assert get_profile("critic_only").name == "critic_only"
    assert resolve_profile({"profile": "critic_only"}, "zh", "critic") is not None
    with pytest.raises(ProfileError):
        resolve_profile({"profile": "critic_only"}, "zh", "translate")


def test_invalid_profile_file_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "broken.json").write_text(
        json.dumps(
            {
                "name": "broken",
                "label": "Broken",
                "source_lang": "klingon",
                "model_file": "x.gguf",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(model_profiles, "PROFILES_DIR", tmp_path)
    clear_profile_cache()
    with pytest.raises(ProfileError):
        load_profiles()


def test_worker_prefers_explicit_profile_then_model_then_default(tmp_path: Path) -> None:
    worker = TranslationWorker(Database(tmp_path / "p.db"), LlamaServerManager(), EventBus())

    def book(settings: dict[str, Any], lang: str = "zh") -> dict[str, Any]:
        return {"settings_json": json.dumps(settings), "source_lang": lang}

    assert worker._model_name(book({"profile": "ja_default", "model_name": "custom.gguf"})) == (
        "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"
    )
    # An explicit model choice is not silently replaced by the language default.
    assert worker._model_name(book({"model_name": "custom.gguf"})) == "custom.gguf"
    # With neither set, the language default applies.
    assert worker._model_name(book({}, "ja")) == "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"

    assert worker._temperature_ladder(book({})) == [0.3, 0.15, 0.05]


def test_language_detection_uses_kana_ratio() -> None:
    assert detect_cjk_language("彼は静かに微笑んだ。今日はいい天気ですね。") == "ja"
    assert detect_cjk_language("他站在山门前，体内灵气翻涌，眼中闪过一丝精光。") == "zh"
    # A run of kana inside an otherwise Chinese text counts as Japanese.
    assert detect_cjk_language("第一章 " + "灵气" * 5 + "の" * 12) == "ja"
