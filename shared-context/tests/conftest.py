from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolate_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_AUTOLOAD_ENV_FILES", "0")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "1")
    for key in [
        "CHAT_API_KEY",
        "CHAT_ENDPOINT",
        "CHAT_MODEL",
        "SHARED_CONTEXT_TEAM_ENV_FILE",
        "SHARED_CONTEXT_ENV_FILE",
        "SHARED_CONTEXT_CENTRAL_LLM_API_KEY",
        "SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV",
        "SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT",
        "SHARED_CONTEXT_CENTRAL_LLM_MODEL",
        "SHARED_CONTEXT_PLUGIN_LLM_API_KEY",
        "SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV",
        "SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT",
        "SHARED_CONTEXT_PLUGIN_LLM_MODEL",
    ]:
        monkeypatch.delenv(key, raising=False)
