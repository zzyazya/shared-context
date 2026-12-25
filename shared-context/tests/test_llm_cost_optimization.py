from __future__ import annotations

import json
import os
from pathlib import Path
import types
from typing import Any

import pytest

from shared_context.central.artifact_registry import CentralArtifactRegistry
from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.central.design_canonical import (
    CentralDesignCanonicalDecider,
    apply_design_section_patches,
)
from shared_context.central.design_strategy import DesignGeneratedRouteStrategy
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedProposalEngine,
)
from shared_context.central.http_server import apply_design_search_judgment
from shared_context.central.registry import (
    rerank_search_results,
    should_use_search_rerank,
)
from shared_context.central import steward_llm
from shared_context.central.user_knowledge import UserKnowledgeGeneratedStrategy
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
)
from shared_context.contracts.llm_transport import (
    INTERNAL_LLM_CALL_ENV,
    INTERNAL_LLM_PROMPT_MARKER,
    build_codex_cli_command,
    extract_usage_metrics,
    invoke_codex_cli_structured_json,
    llm_usage_scope,
    record_llm_usage,
    resolve_central_model,
    resolve_plugin_model,
)
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    LocalPolicies,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.structured_outputs import (
    strict_object,
    string_schema,
    validate_strict_schema,
)
from shared_context.contracts.utils import sha256_text
from shared_context.hook_adapter import dispatch_hook
from shared_context.plugin.conversation_sources import (
    CodexHistoryResolver,
    is_runtime_injected_message,
)
from shared_context.plugin.design_thinking.llm import DesignThinkingLLM
from shared_context.plugin.extraction.materials import WorkspaceMaterialBuilder
from shared_context.plugin.extraction.models import SourceRef
from shared_context.plugin.generated_assets import proposal_payload_hash
from shared_context.plugin.plugin_llm import (
    local_extraction_batch_response_schema,
    load_plugin_llm_config,
)
from shared_context.plugin.state import LocalState
from shared_context.plugin.unified_history_triage import (
    DEFAULT_UNIFIED_TRIAGE_CACHE,
    classify_trivial_history_window,
    triage_multi_route_history_windows,
    unified_history_triage_schema,
)
from shared_context.plugin.user_distillation.llm import UserDistillationLLM


def test_hourly_usage_survives_restart_with_private_data_excluded(tmp_path, monkeypatch):
    import io
    import subprocess
    import sys
    from urllib.error import HTTPError
    from shared_context.contracts import llm_transport, llm_usage
    from shared_context.contracts.structured_outputs import StructuredOutputError

    monkeypatch.setattr(llm_usage, "_home", tmp_path)
    private_text = "project-input-should-not-be-stored"
    response = {"usage": {"prompt_tokens": 128, "completion_tokens": 16,
                          "prompt_cache_hit_tokens": 96, "prompt_cache_miss_tokens": 32},
                "choices": [], "secret": private_text}
    monkeypatch.setattr(llm_transport.request, "urlopen",
                        lambda *args, **kwargs: io.BytesIO(json.dumps(response).encode()))
    with pytest.raises(StructuredOutputError):
        llm_transport.request_structured_json(
            "https://provider.test", {}, 1, task="central_verify", tier="main", model="demo", side="central"
        )

    def rate_limited(*args, **kwargs):
        raise HTTPError("https://provider.test", 429, private_text, None, None)

    monkeypatch.setattr(llm_transport.request, "urlopen", rate_limited)
    with pytest.raises(HTTPError):
        llm_transport.request_structured_json(
            "https://provider.test", {}, 1, task="sample", tier="fast", model="demo"
        )
    record_llm_usage(task="sample", side="plugin", tier="fast", model="demo",
                     transport="codex_cli", error=private_text)
    assert llm_usage.usage_summary(tmp_path)["calls"] == 1
    value = subprocess.check_output([
        sys.executable, "-c",
        "import sys,json; from pathlib import Path; from shared_context.contracts.llm_usage import usage_summary; "
        "print(json.dumps(usage_summary(Path(sys.argv[1]),include_plugin=True)))",
        str(tmp_path),
    ])
    totals = json.loads(value)
    assert totals["calls"] == 3 and totals["error_calls"] == 2
    assert totals["total_tokens"] == 144 and totals["unknown_usage_calls"] == 2
    assert totals["cache_hit_ratio"] == 0.75
    assert sum(hour["calls"] for hour in totals["hours"].values()) == 3
    assert private_text.encode() not in (tmp_path / "runtime/llm-usage.sqlite3").read_bytes()


def test_mixed_triage_batches_reuse_only_equivalent_windows(monkeypatch):
    from shared_context.plugin.sidecar_maintenance import resolve_claimed_history_triage
    from shared_context.plugin.unified_history_triage import UnifiedHistoryTriageCache

    calls = []
    def classify(payload):
        calls.append(len(payload["windows"]))
        return {"results": [
            {"binding_id": item["binding_id"], "preview_digest": item["preview_digest"],
             "reason": "screened", "design_thinking": "relevant", "user_distillation": "uncertain"}
            for item in payload["windows"]
        ]}

    monkeypatch.setattr("shared_context.plugin.unified_history_triage.request_unified_history_triage_json", classify)
    cache = UnifiedHistoryTriageCache()
    def window(name, kind, count):
        return {"binding_id": kind + name, "preview_digest": kind + "-digest-" + name, "lease_token": "leased",
                "source_generation": 1, "preview": {
                    "source_ref_id": name, "triage_kind": kind, "role_counts": {"user": count},
                    "first_turns": [{"cursor": 1, "role": "user", "text": "变更设计边界"}]}}

    design = [window("small", "design_evolution", 1), window("long", "design_evolution", 15)]
    owner = [window("small", "owner_work_knowledge", 1), window("long", "owner_work_knowledge", 15)]
    first, leftover = resolve_claimed_history_triage("design_thinking", design, cache=cache)
    assert len(first) == 2 and not leftover
    second, leftover = resolve_claimed_history_triage("user_distillation", owner, cache=cache)
    assert calls == [2] and leftover == [owner[1]]
    assert second[owner[0]["binding_id"]]["preview_digest"] == owner[0]["preview_digest"]
    assert second[owner[0]["binding_id"]]["decision"] == "uncertain"


def test_canonical_prompt_keeps_one_current_body_and_stable_prefix():
    current = {"canonical_resource_id": "one", "content": "stable current"}
    other = {"canonical_resource_id": "two", "content": "another"}
    payload = {"proposal": {"id": "dynamic"}, "current": current, "candidates": [current, other]}
    ordered = steward_llm._canonical_prompt_payload(payload)
    assert ordered["candidates"] == [other] and ordered["current"] == current
    assert list(ordered)[-1] == "proposal"
    assert len(payload["candidates"]) == 2


def test_usage_metrics_and_model_tiering(monkeypatch: pytest.MonkeyPatch) -> None:
    ds_usage = extract_usage_metrics(
        {
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "prompt_cache_hit_tokens": 800,
                "prompt_cache_miss_tokens": 200,
                "total_tokens": 1200,
            }
        }
    )
    assert ds_usage["prompt_cache_hit_tokens"] == 800
    assert ds_usage["prompt_cache_miss_tokens"] == 200

    oai_usage = extract_usage_metrics(
        {
            "usage": {
                "input_tokens": 600,
                "output_tokens": 100,
                "input_tokens_details": {"cached_tokens": 450},
            }
        }
    )
    assert oai_usage["prompt_cache_hit_tokens"] == 450
    assert oai_usage["prompt_cache_miss_tokens"] == 150

    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_FAST_MODEL", "deepseek-chat")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_FAST_MODEL", "deepseek-chat")
    assert resolve_plugin_model("deepseek-v4-pro", tier="fast") == "deepseek-chat"
    assert resolve_plugin_model("deepseek-v4-pro", tier="main") == "deepseek-v4-pro"
    assert resolve_central_model("deepseek-v4-pro", tier="fast") == "deepseek-chat"
    assert resolve_central_model("deepseek-v4-pro", tier="main") == "deepseek-v4-pro"

    with llm_usage_scope() as collector:
        record_llm_usage(
            task="unit_test",
            side="plugin",
            tier="fast",
            model="deepseek-chat",
            transport="chat_completions",
            response_data={"usage": ds_usage},
            latency_ms=120,
        )
    summary = collector.summary()
    assert summary["calls"] == 1
    assert summary["cache_hit_ratio"] == 0.8
    assert summary["effective_input_units"] == 280.0


@pytest.mark.parametrize("model", ["", "override-model"])
def test_codex_cli_inherits_only_configured_provider_and_model(tmp_path, monkeypatch, model):
    from shared_context.contracts.llm_transport import codex_provider

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_CLI_SANDBOX_DIR", str(tmp_path / "sandbox"))
    monkeypatch.setenv("SHARED_CONTEXT_CODEX_CLI_BIN", "codex")
    (tmp_path / "config.toml").write_text(
        'model_provider = "local-demo"\nmodel = "demo-model"\n'
        'notify = ["do-not-run"]\n[mcp_servers.private]\ncommand = "do-not-run"\n'
        '[model_providers.local-demo]\nbase_url = "http://127.0.0.1:12345/v1"\n'
        'wire_api = "responses"\nexperimental_bearer_token = "unit-test-token"\n',
        encoding="utf-8",
    )
    assert "unit-test-token" not in repr(codex_provider())

    def run(command, **kwargs):
        assert "--ignore-user-config" in command and "mcp_servers={}" in command
        assert command[command.index("--model") + 1] == (model or "demo-model")
        assert 'model_provider="local-demo"' in command
        assert 'model_providers.local-demo.base_url="http://127.0.0.1:12345/v1"' in command
        assert "unit-test-token" not in str(command) + kwargs["input"]
        assert "do-not-run" not in str(command)
        assert kwargs["env"]["SC_CODEX_PROVIDER_TOKEN"] == "unit-test-token"
        return types.SimpleNamespace(returncode=0, stdout='{"answer":"42"}', stderr="")

    assert invoke_codex_cli_structured_json(
        task="demo", messages=[], schema=strict_object({"answer": string_schema()}), model=model, runner=run
    ) == {"answer": "42"}


def test_codex_cli_cannot_silently_fall_back_to_default_provider(tmp_path, monkeypatch):
    from shared_context.contracts.llm_transport import codex_provider

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    config = tmp_path / "config.toml"
    config.write_text('model_provider = "missing"\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="codex_cli_provider_invalid"):
        codex_provider()
    config.write_text(
        'model_provider = "demo"\n[model_providers.demo]\nbase_url = "https://model.test/v1"\n'
        'env_key = "DEMO_PROVIDER_TEST_KEY"\n', encoding="utf-8",
    )
    monkeypatch.delenv("DEMO_PROVIDER_TEST_KEY", raising=False)
    with pytest.raises(RuntimeError, match="codex_cli_provider_key_missing"):
        codex_provider()
    monkeypatch.setenv("DEMO_PROVIDER_TEST_KEY", "unit-test-token")
    assert codex_provider().token == "unit-test-token"


@pytest.mark.skipif(os.name != "nt", reason="Windows AppX discovery")
def test_codex_executable_has_windows_appx_fallback(tmp_path, monkeypatch):
    from shared_context.contracts import llm_transport

    app_root = tmp_path / "WindowsApps" / "OpenAI.Codex_fake" / "app" / "resources"
    app_root.mkdir(parents=True)
    executable = app_root / "codex.exe"
    executable.write_bytes(b"codex")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(llm_transport, "_desktop_codex", lambda: "")
    monkeypatch.setenv("PATH", "")
    assert llm_transport.codex_executable().casefold() == str(executable).casefold()


def test_desktop_cli_reprobes_after_transient_miss_and_update(tmp_path, monkeypatch):
    from shared_context.contracts import llm_transport

    first = tmp_path / "v1" / "codex.exe"
    second = tmp_path / "v2" / "codex.exe"
    for executable in (first, second):
        executable.parent.mkdir()
        executable.touch()
    probes = iter(["", str(first), str(second)])
    monkeypatch.setattr(llm_transport, "_desktop_codex_path", "")
    monkeypatch.setattr(llm_transport, "_desktop_codex_retry_at", 0.0)
    monkeypatch.setattr(llm_transport, "_probe_desktop_codex", lambda: next(probes))
    monkeypatch.setattr(llm_transport, "time", types.SimpleNamespace(monotonic=lambda: 100.0))
    assert llm_transport._desktop_codex() == ""
    assert llm_transport._desktop_codex() == ""
    monkeypatch.setattr(llm_transport.time, "monotonic", lambda: 130.0)
    assert llm_transport._desktop_codex() == str(first)
    assert llm_transport._desktop_codex() == str(first)
    first.unlink()
    assert llm_transport._desktop_codex() == str(second)


@pytest.mark.skipif(os.name != "nt", reason="Windows executable lookup")
def test_sidecar_recovers_stale_hint_but_keeps_explicit_cli(tmp_path, monkeypatch):
    from shared_context.contracts.llm_transport import codex_executable

    monkeypatch.setattr("shared_context.contracts.llm_transport._desktop_codex", lambda: "")
    current = tmp_path / "codex.exe"
    current.touch()
    hint = tmp_path / "old" / "codex.exe"
    env = {"SHARED_CONTEXT_CODEX_CLI_HINT": str(hint), "PATH": str(tmp_path), "ProgramFiles": str(tmp_path)}
    assert codex_executable(env) == str(current)
    env["SHARED_CONTEXT_CODEX_CLI_BIN"] = str(hint)
    assert codex_executable(env) == str(hint)


@pytest.mark.skipif(os.name != "nt", reason="Windows executable lookup")
def test_desktop_codex_precedes_path_and_npm_without_overriding_service_hint(tmp_path, monkeypatch):
    from shared_context.contracts import llm_transport

    desktop = tmp_path / "app/resources/codex.exe"
    npm = tmp_path / "npm/node_modules/@openai/codex/vendor/x86_64-pc-windows-msvc/codex/codex.exe"
    on_path = tmp_path / "bin/codex.exe"
    for executable in (desktop, npm, on_path):
        executable.parent.mkdir(parents=True)
        executable.touch()
    env = {"PATH": str(on_path.parent), "APPDATA": str(tmp_path), "ProgramFiles": str(tmp_path)}
    monkeypatch.setattr(llm_transport, "_desktop_codex", lambda: str(desktop))
    assert llm_transport.codex_executable(env) == str(desktop)
    assert llm_transport.codex_executable({**env, "SHARED_CONTEXT_CODEX_CLI_HINT": str(npm)}) == str(npm)
    assert llm_transport.codex_executable({**env, "SHARED_CONTEXT_CODEX_CLI_BIN": str(on_path)}) == str(on_path)
    monkeypatch.setattr(llm_transport, "_desktop_codex", lambda: "")
    assert llm_transport.codex_executable(env) == str(on_path)
    assert llm_transport.codex_executable({**env, "PATH": ""}) == str(npm)


@pytest.mark.skipif(os.name != "nt", reason="Windows CLI diagnostics")
def test_cli_status_reports_interactive_strategy_separately_from_exec(tmp_path, monkeypatch):
    from shared_context.contracts import llm_transport

    executable = tmp_path / "app/resources/codex.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    monkeypatch.setenv("SHARED_CONTEXT_CODEX_CLI_BIN", str(executable))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))

    def run(command, **kwargs):
        results = {
            ("exec", "--help"): b"--output-schema --ephemeral --no-subagents --ignore-user-config",
            ("login", "status"): b"",
            ("--help",): b"--no-daemon",
            ("--version",): b"codex-cli 0.180.0-alpha.5.1\n",
        }
        return types.SimpleNamespace(returncode=0, stdout=results[tuple(command[1:])])

    monkeypatch.setattr(llm_transport.subprocess, "run", run)
    status = llm_transport.codex_cli_status()
    assert status["status"] == "ok"
    assert status["cli_source"] == "desktop"
    assert status["cli_version"] == "0.180.0-alpha.5.1"
    assert status["supports_no_daemon"] is True


def test_codex_flag_probe_retries_timeouts_and_refreshes_on_update(tmp_path, monkeypatch):
    from shared_context.contracts import llm_transport

    executable = tmp_path / "codex.exe"
    executable.touch()
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert command == [str(executable), "--help"]
        assert kwargs["check"] and kwargs["timeout"] > 0
        if len(calls) == 1:
            raise llm_transport.subprocess.TimeoutExpired(command, 1)
        help_text = b"  --no-daemon\n" if len(calls) == 2 else b"  --no-daemon-other\n"
        return types.SimpleNamespace(stdout=help_text)

    monkeypatch.setattr(llm_transport.subprocess, "run", run)
    assert llm_transport.codex_no_daemon_support(str(executable)) is None
    assert llm_transport.codex_no_daemon_support(str(executable)) is True
    assert llm_transport.codex_no_daemon_support(str(executable)) is True
    executable.write_bytes(b"replacement")
    assert llm_transport.codex_no_daemon_support(str(executable)) is False
    assert len(calls) == 3


def test_codex_cli_adapter_and_four_layer_anti_loop_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sandbox = tmp_path / "home" / "runtime" / "cli-sandbox"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("SHARED_CONTEXT_CLI_SANDBOX_DIR", str(sandbox))
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", "codex_cli")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "private-central")
    monkeypatch.setenv("OPENAI_API_KEY", "private-api")
    monkeypatch.setenv("SHARED_CONTEXT_CODEX_CLI_EPHEMERAL", "0")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", raising=False)

    assert load_plugin_llm_config().should_try is True

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_text(json.dumps({"status": "ok"}), encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    schema = strict_object({"status": string_schema(enum=["ok"])})
    with llm_usage_scope() as collector:
        parsed = invoke_codex_cli_structured_json(
            task="unit_codex_cli",
            messages=[
                {"role": "system", "content": "Return JSON"},
                {"role": "user", "content": '{"ping":true}'},
            ],
            schema=schema,
            model="gpt-5-codex",
            timeout_seconds=30.0,
            runner=fake_run,
        )
    assert parsed == {"status": "ok"}
    assert "--ephemeral" in captured["cmd"]
    assert "--no-daemon" not in captured["cmd"]
    assert "--ignore-user-config" in captured["cmd"]
    assert "--model" in captured["cmd"] and "gpt-5-codex" in captured["cmd"]
    assert "SHARED_CONTEXT_CENTRAL_LLM_API_KEY" not in captured["kwargs"]["env"]
    assert "OPENAI_API_KEY" not in captured["kwargs"]["env"]
    assert "--sandbox" in captured["cmd"]
    assert "read-only" in captured["cmd"]
    assert "mcp_servers={}" in captured["cmd"]
    working_dir = Path(captured["cmd"][captured["cmd"].index("-C") + 1])
    assert working_dir.parent == sandbox.resolve()
    assert not working_dir.exists()
    assert "shell_tool" in captured["cmd"] and "hooks" in captured["cmd"]
    assert "--no-subagents" in captured["cmd"]
    assert captured["kwargs"]["env"][INTERNAL_LLM_CALL_ENV] == "1"
    assert captured["kwargs"]["input"].startswith(INTERNAL_LLM_PROMPT_MARKER)
    assert collector.summary()["calls"] == 1

    # Layer 3: hook_adapter suppresses immediately when INTERNAL_LLM_CALL_ENV=1.
    monkeypatch.setenv(INTERNAL_LLM_CALL_ENV, "1")
    hook_res = dispatch_hook(
        agent_name="codex",
        native_hook_event="UserPromptSubmit",
        native_payload={"prompt": "test", "cwd": str(tmp_path)},
        workspace_path=str(tmp_path),
        home=str(tmp_path / "home"),
    )
    assert hook_res["admission_reason"] == "internal_llm_call_suppressed"
    assert hook_res["endpoint_source"] == "not_contacted"

    # Layer 4: CodexHistoryResolver ignores cli-sandbox cwd & internal marker.
    project = tmp_path / "project"
    project.mkdir()
    sessions = tmp_path / "codex-sessions"
    sessions.mkdir()
    ws = WorkspaceRecord(workspace_id="ws1", root_path=str(project), display_name="p")
    resolver = CodexHistoryResolver(sessions)

    sandbox_session = sessions / "sandbox.jsonl"
    sandbox_session.write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": str(sandbox)}}) + "\n",
        encoding="utf-8",
    )
    assert resolver.binding_evidence(sandbox_session, ws) == []

    marked_session = sessions / "marked.jsonl"
    marked_session.write_text(
        json.dumps({"type": "session_meta", "payload": {"cwd": str(project)}})
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": INTERNAL_LLM_PROMPT_MARKER + "\ntask=x"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert resolver.binding_evidence(marked_session, ws) == []
    assert is_runtime_injected_message("user", INTERNAL_LLM_PROMPT_MARKER + "\nhello") is True


def test_route1_batch_enrichment_reduces_calls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    validate_strict_schema(local_extraction_batch_response_schema())
    project = tmp_path / "project"
    rules_dir = project / ".cursor" / "rules"
    rules_dir.mkdir(parents=True)
    refs: list[SourceRef] = []
    for idx in range(4):
        file_path = rules_dir / f"rule_{idx}.mdc"
        file_path.write_text(f"# Rule {idx}\nAlways validate contract {idx}.\n", encoding="utf-8")
        refs.append(
            SourceRef(
                source_type="workspace_file",
                uri=str(file_path),
                owner_user_id="gz1270",
                source_display=f".cursor/rules/rule_{idx}.mdc",
                metadata={"resource_type": "cursor_rule"},
            )
        )

    batch_calls: list[int] = []

    def fake_batch(items: list[dict[str, Any]], timeout: float | None = None) -> dict[str, Any]:
        del timeout
        batch_calls.append(len(items))
        return {
            "results": [
                {
                    "item_id": item["item_id"],
                    "summary": f"Summary for {item['title']}",
                    "tags": ["rule", item["item_id"]],
                    "intents": ["校验规则"],
                    "examples": ["编码前检查"],
                    "project_context_role": "project_rule",
                    "project_binding_evidence": [f"path:{item['source_display']}"],
                }
                for item in items
            ]
        }

    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "test-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "true")
    monkeypatch.setattr(
        "shared_context.plugin.plugin_llm.plugin_extraction_batch_json",
        fake_batch,
    )

    state = LocalState(tmp_path / "home", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace = state.enable_workspace(project)
    builder = WorkspaceMaterialBuilder(LocalPolicies(), state)
    bundle = builder.build(
        "index_workspace",
        refs,
        workspace,
        identity,
        source_event="index_workspace",
    )

    assert batch_calls == [4]
    assert bundle.extraction_llm_attempts == 1
    assert all(
        mat.metadata["local_extraction_hints"].status == "plugin_llm_applied"
        for mat in bundle.materials
    )


def test_unified_history_triage_and_cheap_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    validate_strict_schema(unified_history_triage_schema())
    DEFAULT_UNIFIED_TRIAGE_CACHE.clear()

    trivial, reason = classify_trivial_history_window(
        {"head_messages": [{"role": "user", "text": "继续"}]}
    )
    assert trivial is True
    assert "trivial_window_prefilter" in reason
    actual = {"role_counts": {"user": 1}, "first_turns": [{"role": "user", "text": "继续"}]}
    assert classify_trivial_history_window(actual)[0]
    assert not classify_trivial_history_window({**actual, "role_counts": {"user": 15}})[0]
    assert not classify_trivial_history_window({**actual, "role_counts_complete": False})[0]
    assert not classify_trivial_history_window({"head_messages": [{"role": "user", "text": "取消自动保存"}]})[0]

    windows = [
        {
            "binding_id": "b_trivial",
            "preview_digest": "sha256:trivial",
            "preview": {"head_messages": [{"role": "user", "text": "ok"}]},
        },
        {
            "binding_id": "b_design",
            "preview_digest": "sha256:design",
            "preview": {
                "head_messages": [
                    {
                        "role": "user",
                        "text": "我们来评审登录协议架构边界和跨模块状态同步方案的长期取舍",
                    }
                ]
            },
        },
    ]
    llm_calls: list[int] = []

    def fake_unified(payload: dict[str, Any]) -> dict[str, Any]:
        llm_calls.append(len(payload["windows"]))
        return {
            "results": [
                {
                    "binding_id": "b_design",
                    "preview_digest": "sha256:design",
                    "design_thinking": "relevant",
                    "user_distillation": "rejected",
                    "public_project_work_progress": "rejected",
                    "reason": "架构方案取舍属于 Design Route",
                }
            ]
        }

    unified = triage_multi_route_history_windows(windows, caller=fake_unified)
    assert llm_calls == [1]  # trivial skipped, only 1 window sent across all 3 routes
    assert [r["decision"] for r in unified["design_thinking"]] == ["rejected", "relevant"]
    assert [r["decision"] for r in unified["user_distillation"]] == ["rejected", "rejected"]

    # Now route LLMs consume cached results with ZERO extra LLM calls!
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("route-specific triage LLM should not run when cached")

    monkeypatch.setattr(
        "shared_context.plugin.design_thinking.llm.design_history_triage_json",
        fail_if_called,
    )
    monkeypatch.setattr(
        "shared_context.plugin.user_distillation.llm.user_distillation_json",
        fail_if_called,
    )
    design_res = DesignThinkingLLM().triage_history_windows(windows)
    user_res = UserDistillationLLM().triage_history_windows(windows)
    assert [r["decision"] for r in design_res] == ["rejected", "relevant"]
    assert [r["decision"] for r in user_res] == ["rejected", "rejected"]
    DEFAULT_UNIFIED_TRIAGE_CACHE.clear()


def test_online_search_rerank_policy_and_caching(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    steward_llm.clear_search_rerank_cache()
    calls = 0

    def fake_rerank(query: str, query_plan: dict, candidates: list, timeout: float = 6.0) -> dict:
        nonlocal calls
        del query, query_plan, timeout
        calls += 1
        return {
            "resource_ids": [c["resource_id"] for c in reversed(candidates)],
            "reason": "cached test order",
        }

    monkeypatch.setattr(steward_llm, "central_search_rerank_json", fake_rerank)
    cards = [
        {"candidate_ref_id": "c1", "title": "方法A", "summary": "用于评审"},
        {"candidate_ref_id": "c2", "title": "方法B", "summary": "用于排查"},
    ]
    first = steward_llm.central_handbook_rerank({"text": "怎样评审"}, cards)
    second = steward_llm.central_handbook_rerank({"text": "怎样评审"}, cards)
    assert first["resource_ids"] == ["c2", "c1"]
    assert second["resource_ids"] == ["c2", "c1"]
    assert calls == 1  # second call served from TTL cache

    # Policy switch off disables handbook, generic, and design rerank cleanly.
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_SEARCH_RERANK_MODE", "off")
    off_res = steward_llm.central_handbook_rerank({"text": "新查询"}, cards)
    assert off_res["deterministic_fallback"] is True
    assert off_res["reason"] == "handbook_rerank_disabled_by_policy"
    assert calls == 1

    dummy = ResourceManifest(
        resource_id="r1",
        resource_type="project_rule",
        title="Rule",
        owner_user_id="gz1001",
        space="team",
        workspace_id="ws1",
        visibility="team",
        source=ResourceSource(source_type="local_artifact", locator="", relative_path="a.md"),
        content_strategy=ContentStrategy(mode="source_read"),
        access=AccessPolicy(discover=["team:t1"], read=["team:t1"]),
        content_index=ContentIndex(summary="s"),
    )
    scored = [(0.9, {}, dummy), (0.85, {}, dummy), (0.8, {}, dummy), (0.78, {}, dummy)]
    assert should_use_search_rerank(scored, "auto") is False

    ranked, judgment = apply_design_search_judgment(
        query="为什么改协议",
        query_plan={"terms": ["协议", "为什么"], "question_types": ["design_rationale"]},
        resources=[
            {"resource_id": "d1", "resource_type": "design_evolution", "title": "A", "score": 5.0, "source": {"metadata": {}}},
            {"resource_id": "d2", "resource_type": "design_evolution", "title": "B", "score": 4.9, "source": {"metadata": {}}},
        ],
        rerank="auto",
        permission_version="p1",
        cache_root=tmp_path,
        cache_store=object(),
    )
    assert len(ranked) == 2
    assert judgment["reason"] == "llm_rerank_disabled_by_policy"


def test_design_incremental_patch_and_zero_candidate_fast_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base_doc = (
        "# 架构方案\n\n"
        "## 当前摘要\n\n"
        "旧摘要内容。\n\n"
        "## 演进过程\n\n"
        "### 传输层\n\n"
        "- 请求协议｜仅 HTTP｜初始实现\n"
    )
    merged = apply_design_section_patches(
        base_doc,
        new_summary="支持 HTTP 与 Codex CLI 隔离传输。",
        section_patches=[
            {
                "topic": "传输层",
                "action": "append",
                "entries": ["本地抽取｜纯 HTTP → 可选 Codex CLI｜降低 API Key 成本"],
            },
            {
                "topic": "缓存层",
                "action": "append",
                "entries": ["- Prompt 前缀｜动态在前 → 静态规则在前｜提高 KV Cache 命中"],
            },
        ],
    )
    assert merged is not None
    assert "支持 HTTP 与 Codex CLI 隔离传输。" in merged
    assert "- 请求协议｜仅 HTTP｜初始实现" in merged
    assert "- 本地抽取｜纯 HTTP → 可选 Codex CLI｜降低 API Key 成本" in merged
    assert "### 缓存层" in merged

    # Zero-candidate fast path skips Central LLM on first revision.
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_DESIGN_ZERO_CANDIDATE_FAST_PATH", "1")

    def fail_llm(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("fast path should skip central design LLM")

    monkeypatch.setattr(
        "shared_context.central.design_canonical.central_design_canonical_json",
        fail_llm,
    )
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repo = CentralGeneratedAssetRepository(paths)
    strategy = DesignGeneratedRouteStrategy(CentralDesignCanonicalDecider(repo))
    engine = GeneratedProposalEngine(repo, {"design_thinking": strategy})
    owner = AuthenticatedPrincipal("gz1001", "ep1", "team1")
    content = "# 支付网关\n\n## 当前摘要\n\n统一网关。\n\n## 演进过程\n\n### 路由\n\n- 网关｜新增 → 统一入口｜减少重复鉴权\n"
    content_hash = sha256_text(content)
    scope_ref = "owner:gz1001"
    prop = {
        "proposal_id": "p-fast-1",
        "proposal_payload_hash": "",
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "owner_user_id": "gz1001",
        "origin_endpoint_id": "ep1",
        "local_resource_id": "local-gw",
        "local_revision": 1,
        "local_content_hash": content_hash,
        "canonical_resource_id": "",
        "base_canonical_revision": 0,
        "base_canonical_content_hash": "",
        "governed_scope_ref": scope_ref,
        "expected_acl_version": 1,
        "observed_scope_lifecycle_epoch": 1,
        "proposed_content_body": content,
        "route_payload": {
            "change_kind": "create",
            "design_object": {
                "design_domain": "technology",
                "object_kind": "system",
                "object_level": "system",
                "standalone_value": "high",
                "parent_object_key": "",
                "design_object_key": "payment-gateway",
                "canonical_name": "支付网关",
                "governed_scope_type": "owner_private_professional",
                "governed_scope_id": "gz1001",
                "governed_scope_ref": scope_ref,
                "scope_acl_version": 1,
                "scope_lifecycle_epoch": 1,
                "binding_evidence_hashes": [sha256_text("ev")],
            },
            "manifest": {
                "manifest_kind": "generated_route_asset",
                "identity_kind": "local_generated_asset",
                "route_scope": "design_thinking",
                "resource_type": "design_evolution",
                "resource_ref": "local-gw",
                "owner_user_id": "gz1001",
                "title": "支付网关",
                "description": "统一网关。",
                "summary": "统一网关。",
                "tags": ["gateway"],
                "intents": ["current_solution"],
                "governed_scope_type": "owner_private_professional",
                "governed_scope_id": "gz1001",
                "governed_scope_ref": scope_ref,
                "scope_acl_version": 1,
                "scope_lifecycle_epoch": 1,
                "design_domain": "technology",
                "object_kind": "system",
                "object_level": "system",
                "standalone_value": "high",
                "parent_object_key": "",
                "design_object_key": "payment-gateway",
                "canonical_name": "支付网关",
                "object_aliases": [],
                "binding_evidence_hashes": [sha256_text("ev")],
                "source_workspace_ids": [],
                "source_refs": [],
                "source_episode_refs": [],
                "artifact_refs": [],
                "artifact_members": [],
                "module_terms": ["gateway"],
                "evolution_excerpt": "新增统一入口",
                "revision_ref": {"local_revision": 1, "local_content_hash": content_hash},
                "allowed_load_modes": ["summary", "search", "line_range", "full_text"],
                "discover_principals": ["user:gz1001"],
                "read_principals": ["user:gz1001"],
            },
        },
        "source_fingerprints": [],
        "governance_run_id": "p-fast-1",
        "submitted_at": "2026-12-22T10:00:00+08:00",
    }
    prop["proposal_payload_hash"] = proposal_payload_hash(prop)
    engine.submit(owner, prop)
    claimed = engine.claim("design_thinking", "worker")
    receipt = engine.process(
        owner,
        "p-fast-1",
        route_scope="design_thinking",
        lease_token=claimed[0]["status"]["lease_token"],
    )
    assert receipt["route_decision_code"] == "new"
    assert receipt["accepted_canonical_revision"] == 1


def test_artifact_steward_batching_and_fast_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from shared_context.central.artifact_registry import (
        AuthenticatedArtifactPrincipal,
        command_payload_hash,
    )
    from shared_context.plugin.artifact_registry import artifact_route_view_id

    scope_ref = "workspace:w-cost"
    actor = AuthenticatedArtifactPrincipal(
        user_id="gz1001",
        endpoint_id="ep1",
        scope_grants=frozenset({scope_ref, "owner:gz1001"}),
        maintainer_scopes=frozenset({scope_ref}),
        scope_acl_versions={scope_ref: 1, "owner:gz1001": 1},
        scope_lifecycle_epochs={scope_ref: 1, "owner:gz1001": 1},
    )

    def publish_n(reg: CentralArtifactRegistry, prefix: str, count: int) -> list[str]:
        view_ids: list[str] = []
        for idx in range(count):
            digest = sha256_text(f"{prefix}-{idx}")
            local_id = f"lart_{prefix}_{idx}"
            view_id = artifact_route_view_id(
                local_id,
                "project_context_assets",
                scope_ref,
            )
            payload = {
                "operation": "publish_manifest",
                "local_artifact_id": local_id,
                "local_binding_id": f"lbind_{prefix}_{idx}",
                "local_record_revision": 1,
                "full_content_digest": digest,
                "bytes_hashed": 128,
                "file_size": 128,
                "canonical_resource_id": "",
                "base_canonical_record_revision": 0,
                "base_canonical_content_digest": "",
                "principal_user_id": "gz1001",
                "principal_endpoint_id": "ep1",
                "visibility": "project",
                "scope_ref": scope_ref,
                "canonical_key": f"{prefix}-{idx}",
                "artifact_view_id": view_id,
                "artifact_view_revision": 1,
                "route_scope": "project_context_assets",
                "view_scope_ref": scope_ref,
                "manifest": {
                    "schema_version": "artifact_manifest.v1",
                    "route_scope": "project_context_assets",
                    "resource_type": "project_rule",
                    "title": f"Rule {prefix} {idx}",
                    "description": f"项目规范 {prefix} {idx}",
                    "content_index": {
                        "summary": f"项目规范 {prefix} {idx}",
                        "tags": [f"tag-{idx}"],
                        "intents": ["遵循规范"],
                        "examples": [],
                    },
                    "project_context_role": "project_rule",
                },
                "read_operations": ["summary", "search", "full_text"],
                "read_principals": ["gz1001"],
                "read_scopes": [scope_ref],
                "acl_version": 1,
                "scope_lifecycle_epoch": 1,
            }
            cmd_id = f"cmd_{prefix}_{idx}"
            reg.submit_command(
                cmd_id,
                command_payload_hash(payload),
                "publish_manifest",
                payload,
                actor,
            )
            receipt = reg.process_submitted_command(cmd_id, actor)
            view_ids.append(str(receipt["canonical_view_id"]))
        return view_ids

    # 1) Batch mode: 3 jobs processed in ONE classify_resources_batch LLM call!
    registry = CentralArtifactRegistry(tmp_path / "team")
    publish_n(registry, "batch", 3)
    steward_calls: list[tuple[str, int]] = []

    def fake_steward(task: str, payload: dict[str, Any]) -> dict[str, Any]:
        resources = payload.get("resources", [])
        steward_calls.append((task, len(resources)))
        return {
            "schema_version": "central_steward.v2",
            "decisions": [
                {
                    "resource_id": r["resource_id"],
                    "schema_version": "central_steward.v2",
                    "summary": r["title"],
                    "tags": ["rule"],
                    "intents": ["遵循规范"],
                    "examples": ["编码前检查"],
                    "view_route": "projects",
                    "reason": "batched classification",
                    "recommend_reason": "项目规范",
                    "applicability": ["当前项目"],
                    "anti_applicability": [],
                    "risk_flags": [],
                    "confidence": 0.9,
                    "maintenance_actions": [],
                    "duplicate_hint": {"resource_ids": [], "confidence": 0.0, "reason": ""},
                }
                for r in resources
            ],
        }

    monkeypatch.setattr(
        "shared_context.central.artifact_registry.central_steward_json",
        fake_steward,
    )
    claimed = registry.claim_steward_jobs("w1", limit=8)
    assert len(claimed) == 3
    done = registry.process_steward_job_batch(
        [row["job_id"] for row in claimed],
        "w1",
    )
    assert len(done) == 3
    assert all(row["state"] == "completed" for row in done)
    assert steward_calls == [("classify_resources_batch", 3)]

    # 2) Deterministic fast path on fresh registry (zero candidates): 0 LLM calls!
    reg2 = CentralArtifactRegistry(tmp_path / "team2")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_ARTIFACT_FAST_PATH", "1")

    def fail_steward(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("fast path should skip steward LLM")

    monkeypatch.setattr(
        "shared_context.central.artifact_registry.central_steward_json",
        fail_steward,
    )
    publish_n(reg2, "fast", 1)
    claimed2 = reg2.claim_steward_jobs("w2", limit=8)
    assert len(claimed2) == 1
    done2 = reg2.process_steward_job(claimed2[0]["job_id"], "w2")
    assert done2["state"] == "completed"
    assert done2["projection"]["source"] == "deterministic_fast_path"

    publish_n(reg2, "next", 4)
    ready = reg2.claim_steward_jobs("w3", limit=2, fill_remote_batch=True)
    assert len(ready) == 4
    local = reg2.process_steward_job_batch([row["job_id"] for row in ready], "w3", batch_limit=2)
    assert all(item["projection"]["source"] == "deterministic_fast_path" for item in local)
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_ARTIFACT_FAST_PATH", "0")
    publish_n(reg2, "timeout", 5)
    retry = reg2.claim_steward_jobs("w4", limit=8, fill_remote_batch=True)
    requests = []

    def fail_service(task, payload):
        requests.append(payload)
        raise steward_llm.CentralStewardLLMUnavailable("network")

    monkeypatch.setattr("shared_context.central.artifact_registry.central_steward_json", fail_service)
    failures = reg2.process_steward_job_batch([row["job_id"] for row in retry], "w4")
    assert len(requests) == 1 and len(failures) == 5
    assert all(item["state"] == "retryable" for item in failures)
    for resource in requests[0]["resources"]:
        assert not ({"title", "content_index", "resource_type", "route_scope"} & resource["manifest"].keys())
