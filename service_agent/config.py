"""Settings, read once from environment variables (and a .env file found by walking up)."""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    prompts_dir: Path
    cache_dir: Path
    trace_dir: Path
    as_of: date
    llm_mode: str                 # "live" or "off" (deterministic only)
    llm_base_url: str
    llm_api_key: str | None
    primary_model: str
    fallback_model: str | None
    llm_rpm: int
    llm_timeout_s: float
    reasoning_effort: str | None           # primary model
    fallback_reasoning_effort: str | None  # fallback model (some models reject the setting)
    embedder: str                 # "fastembed" or "hashing"
    tool_latency_s: float
    tool_timeout_rate: float
    prompt_versions: tuple[tuple[str, str], ...] = (("router", "v1"), ("composer", "v1"))

    def with_overrides(self, **changes) -> "Settings":
        return replace(self, **changes)


def load_settings() -> Settings:
    # usecwd=True: search from the current folder upward, so a key kept in a parent folder is found.
    load_dotenv(find_dotenv(usecwd=True))
    env = os.environ.get
    as_of_raw = (env("AS_OF_DATE") or "").strip()
    return Settings(
        data_dir=REPO_ROOT / "data",
        prompts_dir=REPO_ROOT / "prompts",
        cache_dir=REPO_ROOT / ".cache",
        trace_dir=REPO_ROOT / "traces",
        as_of=date.fromisoformat(as_of_raw) if as_of_raw else date.today(),
        llm_mode=(env("LLM_MODE") or "live").strip().lower(),
        llm_base_url=env("LLM_BASE_URL") or "https://generativelanguage.googleapis.com/v1beta/openai/",
        llm_api_key=env("GEMINI_API_KEY") or env("LLM_API_KEY"),
        primary_model=env("LLM_PRIMARY_MODEL") or "gemini-3.5-flash-lite",
        fallback_model=env("LLM_FALLBACK_MODEL") or "gemini-4-hydrogen",
        llm_rpm=int(env("LLM_RPM") or 12),
        llm_timeout_s=float(env("LLM_TIMEOUT_S") or 30),
        reasoning_effort=(env("LLM_REASONING_EFFORT") or "minimal").strip() or None,
        fallback_reasoning_effort=(env("LLM_FALLBACK_REASONING_EFFORT") or "").strip() or None,
        embedder=(env("EMBEDDER") or "fastembed").strip().lower(),
        tool_latency_s=float(env("TOOL_LATENCY_S") or 0.4),
        tool_timeout_rate=float(env("TOOL_TIMEOUT_RATE") or 1 / 12),
    )
