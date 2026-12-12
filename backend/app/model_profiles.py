"""Model profiles: one JSON file per language in ``app/profiles/``.

A profile describes which GGUF to load, the context ladder to fall back
through, sampling defaults, and which pipeline roles may use it. Books select
profiles in ``books.settings_json``::

    {"profile": "zh_default", "profiles": {"critic": "zh_critic"}}

Resolution order for the translate role:
1. ``settings["profiles"][role]`` (explicit per-role choice)
2. ``settings["profile"]`` (book-wide choice)
3. the profile whose ``source_lang`` matches the book
4. no profile -> legacy behaviour (``settings["model_name"]`` or first local GGUF)

Profiles are static configuration: the directory is read once per process.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

PROFILES_DIR = Path(__file__).resolve().parent / "profiles"

ROLES = ("translate", "critic", "polish", "classify")
SOURCE_LANGS = ("zh", "ja", "any")


class ProfileError(ValueError):
    """A profile file or selection is invalid."""


@dataclass(frozen=True)
class ModelProfile:
    name: str
    label: str
    source_lang: str
    model_file: str
    ctx_ladder: tuple[int, ...]
    n_gpu_layers: int
    temperature: float
    retry_temperatures: tuple[float, ...]
    max_output_tokens: int | None
    roles: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "source_lang": self.source_lang,
            "model_file": self.model_file,
            "ctx_ladder": list(self.ctx_ladder),
            "n_gpu_layers": self.n_gpu_layers,
            "temperature": self.temperature,
            "retry_temperatures": list(self.retry_temperatures),
            "max_output_tokens": self.max_output_tokens,
            "roles": list(self.roles),
        }


def _require(condition: bool, path: Path, message: str) -> None:
    if not condition:
        raise ProfileError(f"{path.name}: {message}")


def _parse_profile(raw: dict[str, Any], path: Path) -> ModelProfile:
    for key in ("name", "label", "source_lang", "model_file"):
        _require(isinstance(raw.get(key), str) and bool(raw.get(key)), path, f"missing '{key}'")

    source_lang = raw["source_lang"]
    _require(source_lang in SOURCE_LANGS, path, f"source_lang must be one of {SOURCE_LANGS}")

    ladder_raw = raw.get("ctx_ladder", [8192])
    _require(isinstance(ladder_raw, list) and ladder_raw, path, "ctx_ladder must be a non-empty list")
    ladder: list[int] = []
    for value in ladder_raw:
        _require(isinstance(value, int) and 512 <= value <= 131072, path, "ctx_ladder values must be ints")
        ladder.append(value)
    _require(ladder == sorted(ladder, reverse=True), path, "ctx_ladder must be descending")

    roles_raw = raw.get("roles", ["translate"])
    _require(isinstance(roles_raw, list) and roles_raw, path, "roles must be a non-empty list")
    for role in roles_raw:
        _require(role in ROLES, path, f"unknown role {role!r}")

    temperature = float(raw.get("temperature", 0.3))
    _require(0.0 <= temperature <= 1.5, path, "temperature out of range")
    retries_raw = raw.get("retry_temperatures", [0.15, 0.05])
    retries = tuple(float(x) for x in retries_raw)
    _require(all(0.0 <= x <= 1.5 for x in retries), path, "retry_temperatures out of range")

    max_out = raw.get("max_output_tokens")
    if max_out is not None:
        _require(isinstance(max_out, int) and max_out >= 128, path, "max_output_tokens must be >= 128")

    return ModelProfile(
        name=str(raw["name"]),
        label=str(raw["label"]),
        source_lang=str(source_lang),
        model_file=str(raw["model_file"]),
        ctx_ladder=tuple(ladder),
        n_gpu_layers=int(raw.get("n_gpu_layers", 99)),
        temperature=temperature,
        retry_temperatures=retries,
        max_output_tokens=max_out,
        roles=tuple(roles_raw),
    )


@lru_cache(maxsize=1)
def load_profiles() -> dict[str, ModelProfile]:
    """Load and validate every profile file. Cached for the process lifetime."""
    profiles: dict[str, ModelProfile] = {}
    if not PROFILES_DIR.exists():
        return profiles
    for path in sorted(PROFILES_DIR.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ProfileError(f"{path.name}: invalid JSON: {exc}") from exc
        profile = _parse_profile(raw, path)
        if profile.name in profiles:
            raise ProfileError(f"{path.name}: duplicate profile name {profile.name!r}")
        profiles[profile.name] = profile
    return profiles


def clear_profile_cache() -> None:
    load_profiles.cache_clear()


def get_profile(name: str) -> ModelProfile:
    profiles = load_profiles()
    if name not in profiles:
        known = ", ".join(sorted(profiles)) or "none"
        raise ProfileError(f"Unknown model profile {name!r} (known: {known})")
    return profiles[name]


def resolve_profile(
    settings: dict[str, Any],
    source_lang: str,
    role: str = "translate",
    use_language_default: bool = True,
) -> ModelProfile | None:
    """Pick the profile for a role, or None for legacy single-model behaviour."""
    profiles = load_profiles()
    if not profiles:
        return None

    by_role = settings.get("profiles")
    explicit = None
    if isinstance(by_role, dict):
        explicit = by_role.get(role)
    if not explicit:
        explicit = settings.get("profile")
    if explicit:
        profile = get_profile(str(explicit))
        if role not in profile.roles:
            raise ProfileError(
                f"Profile {profile.name!r} does not support the {role!r} role "
                f"(supports: {', '.join(profile.roles)})"
            )
        return profile

    if not use_language_default:
        return None

    for profile in profiles.values():
        if profile.source_lang == source_lang and role in profile.roles:
            return profile
    for profile in profiles.values():
        if profile.source_lang == "any" and role in profile.roles:
            return profile
    return None
