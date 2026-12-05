from datetime import date

import pytest

from service_agent.config import load_settings


@pytest.fixture
def settings(tmp_path):
    """Offline, fast, deterministic: no LLM, no model download, no simulated latency or random timeouts."""
    return load_settings().with_overrides(
        llm_mode="off", llm_api_key=None, embedder="hashing", tool_latency_s=0.0, tool_timeout_rate=0.0,
        trace_dir=tmp_path / "traces", cache_dir=tmp_path / "cache", as_of=date(2026, 12, 5),
    )
