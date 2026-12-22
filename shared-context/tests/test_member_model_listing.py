from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
from threading import Thread
from urllib.error import URLError

import pytest

from shared_context import member_settings


def test_codex_catalog_uses_visible_names_and_priority_without_exposing_prompts(tmp_path, monkeypatch):
    monkeypatch.setattr(member_settings, "codex_executable", lambda: "codex.exe")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "private-key")
    (tmp_path / "config.toml").write_text('model = "demo"\n', encoding="utf-8")
    catalog = {"models": [
        {"slug": "demo", "display_name": "默认", "priority": 2, "base_instructions": "private-prompt"},
        {"slug": "other", "display_name": "模型（第三方）", "priority": -1, "visibility": "list"},
        {"slug": "third", "priority": -1},
        {"slug": "demo", "display_name": "重复"},
        {"slug": "hidden", "visibility": "hide"},
        {"slug": "internal", "hidden": True},
        {"slug": "--flag"}, {"slug": "bad\nid"}, {"slug": None}, None,
    ]}

    def run(command, **kwargs):
        assert command == ["codex.exe", "debug", "models"]
        assert "SHARED_CONTEXT_PLUGIN_LLM_API_KEY" not in kwargs["env"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(command, 0, json.dumps(catalog, ensure_ascii=False).encode())

    monkeypatch.setattr(subprocess, "run", run)
    result = member_settings.list_member_models(tmp_path, {"api_protocol": "codex_cli"})
    assert result == {
        "status": "ok", "models": ["other", "third", "demo"],
        "display_names": ["模型（第三方）", "third", "默认"], "default_model": "demo",
        "count": 3, "truncated": False,
    }
    assert not (tmp_path / "member.env").exists()


@pytest.mark.parametrize("failure,reason", [
    (FileNotFoundError(), "codex_cli_missing"),
    (subprocess.TimeoutExpired("codex", 12), "model_list_timeout"),
    (subprocess.CompletedProcess([], 1, b"", b"private-error"), "codex_catalog_unavailable"),
    (subprocess.CompletedProcess([], 0, b"invalid-json"), "model_list_invalid_response"),
])
def test_cli_catalog_failure_keeps_saved_model(tmp_path, monkeypatch, failure, reason):
    path = tmp_path / "member.env"
    path.write_text("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL=codex_cli\nSHARED_CONTEXT_PLUGIN_LLM_CLI_MODEL=demo\n")
    before = path.read_bytes()
    monkeypatch.setattr(member_settings, "codex_executable", lambda: "codex.exe")

    def run(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(subprocess, "run", run)
    assert member_settings.list_member_models(tmp_path, {}) == {"status": "error", "reason": reason}
    assert path.read_bytes() == before


@pytest.fixture
def model_server():
    state = {
        "calls": [], "status": 200,
        "body": {"data": [{"id": "model-b"}, {"id": "model-a"}, {"id": "model-a"}]},
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            state["calls"].append({
                "path": self.path, "authorization": self.headers.get("Authorization"),
            })
            body = state["body"]
            encoded = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            if "location" in state:
                self.send_header("Location", state["location"])
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["endpoint"] = f"http://127.0.0.1:{server.server_port}/v1"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_settings_exposes_type_specific_defaults_without_persisting_or_requesting(tmp_path, monkeypatch):
    monkeypatch.setattr(member_settings.request, "build_opener", lambda *_: pytest.fail("must not request"))
    result = member_settings.member_settings_status(tmp_path / "not-created")
    assert result["endpoint_defaults"] == {
        "responses": "http://127.0.0.1:15721/v1",
        "chat_completions": "https://api.openai.com/v1",
    }
    assert not (tmp_path / "not-created").exists()


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("suffix", ["", "/responses", "/chat/completions", "/models"])
def test_fetches_models_with_unsaved_key_and_never_saves_edits(
    tmp_path, model_server, protocol, suffix
):
    home = tmp_path / "not-created"
    token = "unsaved-model-list-test-key"
    result = member_settings.list_member_models(home, {
        "api_protocol": protocol, "endpoint": model_server["endpoint"] + suffix, "api_key": token,
    })
    assert result == {"status": "ok", "models": ["model-a", "model-b"], "count": 2, "truncated": False}
    assert model_server["calls"] == [{"path": "/v1/models", "authorization": "Bearer " + token}]
    assert token not in json.dumps(result)
    assert not home.exists()


def test_fetch_uses_saved_credential_without_rewriting_it(tmp_path, model_server):
    member_settings.save_member_settings(tmp_path, {
        "api_key": "saved-model-list-test-key", "endpoint": model_server["endpoint"],
        "api_protocol": "responses", "model": "current-model",
    })
    path = tmp_path / "member.env"
    content, modified = path.read_bytes(), path.stat().st_mtime_ns
    result = member_settings.list_member_models(tmp_path, {"api_key": ""})
    assert result["models"] == ["model-a", "model-b"]
    assert model_server["calls"][0]["authorization"] == "Bearer saved-model-list-test-key"
    assert path.read_bytes() == content and path.stat().st_mtime_ns == modified


@pytest.mark.parametrize(("http_status", "reason"), [
    (401, "model_list_unauthorized"), (403, "model_list_unauthorized"),
    (404, "model_list_unsupported"), (405, "model_list_unsupported"),
    (500, "model_list_http_error"),
])
def test_model_list_errors_are_redacted_and_leave_manual_entry_available(
    tmp_path, model_server, http_status, reason
):
    token = "must-not-appear-in-result"
    model_server.update(status=http_status, body={"error": token})
    result = member_settings.list_member_models(tmp_path, {
        "endpoint": model_server["endpoint"], "api_key": token,
    })
    assert result["status"] == "error" and result["reason"] == reason
    assert token not in json.dumps(result)
    assert not (tmp_path / "member.env").exists()


def test_redirect_does_not_forward_access_token(tmp_path, model_server):
    model_server.update(status=302, location=model_server["endpoint"] + "/unexpected", body={})
    result = member_settings.list_member_models(tmp_path, {
        "endpoint": model_server["endpoint"], "api_key": "redirect-test-key",
    })
    assert result["reason"] == "model_list_redirect"
    assert len(model_server["calls"]) == 1


@pytest.mark.parametrize("body", [b"not JSON", {"models": []}, {"data": None}, []])
def test_unsupported_model_list_shape_returns_controlled_error(tmp_path, model_server, body):
    model_server["body"] = body
    result = member_settings.list_member_models(tmp_path, {
        "endpoint": model_server["endpoint"], "api_key": "shape-test-key",
    })
    assert result["reason"] == "model_list_invalid_response"


def test_model_ids_are_filtered_bounded_and_do_not_expose_credential(tmp_path, model_server):
    token = "private-listing-test-key"
    model_server["body"] = {"data": [
        {"id": "valid-model"}, {"id": token}, {"id": "invalid\nmodel"},
        {"id": ""}, {"id": "a" * 257}, {"other": "wrong"}, "wrong-item",
    ]}
    result = member_settings.list_member_models(tmp_path, {
        "endpoint": model_server["endpoint"], "api_key": token,
    })
    assert result["models"] == ["valid-model"]
    assert token not in json.dumps(result)


def test_missing_key_does_not_make_network_request(tmp_path, monkeypatch):
    monkeypatch.setattr(member_settings.request, "build_opener", lambda *_: pytest.fail("must not request"))
    result = member_settings.list_member_models(tmp_path, {"api_protocol": "responses"})
    assert result["reason"] == "model_list_api_key_required"
    assert not (tmp_path / "member.env").exists()


def test_saved_key_never_follows_a_new_model_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(member_settings.request, "build_opener", lambda *_: pytest.fail("must not request"))
    member_settings.save_member_settings(tmp_path, {"api_key": "original-key", "endpoint": "https://original.test"})
    draft = {"endpoint": "https://another.test", "api_key": ""}
    assert member_settings.list_member_models(tmp_path, draft)["reason"] == "model_list_api_key_required"
    with pytest.raises(ValueError, match="invalid_endpoint_key_required"):
        member_settings.save_member_settings(tmp_path, draft)


@pytest.mark.parametrize("error", [TimeoutError(), URLError(TimeoutError()), URLError("unavailable")])
def test_timeout_and_network_errors_do_not_echo_exception_details(tmp_path, monkeypatch, error):
    class Opener:
        def open(self, *_args, **_kwargs):
            raise error

    monkeypatch.setattr(member_settings.request, "build_opener", lambda *_: Opener())
    result = member_settings.list_member_models(tmp_path, {
        "api_protocol": "responses", "api_key": "timeout-test-key",
    })
    assert result["reason"] in {"model_list_timeout", "model_list_network_error"}
    assert "timeout-test-key" not in json.dumps(result)


def test_models_cli_reads_stdin_and_returns_only_model_ids(tmp_path, model_server, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "endpoint": model_server["endpoint"], "api_key": "cli-models-test-key",
    })))
    assert member_settings.main(["models", "--home", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert json.loads(output)["models"] == ["model-a", "model-b"]
    assert "cli-models-test-key" not in output
    assert not (tmp_path / "member.env").exists()


@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1:wrong/v1", "http://127.0.0.1:0/v1",
    "http://127.0.0.1:65536/v1", [], None,
])
def test_invalid_model_list_endpoint_is_rejected_before_network(tmp_path, endpoint, monkeypatch):
    monkeypatch.setattr(member_settings.request, "build_opener", lambda *_: pytest.fail("must not request"))
    with pytest.raises(ValueError, match="invalid_endpoint"):
        member_settings.list_member_models(tmp_path, {"endpoint": endpoint, "api_key": "test-key"})


@pytest.mark.skipif(
    not (Path(__file__).parents[1] / "dist/shared-context-client/shared-context-client.exe").is_file(),
    reason="build the member distribution first",
)
@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_native_member_lists_models_with_draft_or_saved_key(tmp_path, model_server, protocol):
    executable = Path(__file__).parents[1] / "dist/shared-context-client/shared-context-client.exe"
    home = tmp_path / "本机配置"
    token = "native-model-list-test-key"

    def run(action, settings):
        completed = subprocess.run(
            [str(executable), "settings", action, "--home", str(home)],
            input=json.dumps(settings), capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "SHARED_CONTEXT_AUTOLOAD_ENV_FILES": "0"}, timeout=15,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert token not in completed.stdout + completed.stderr
        return json.loads(completed.stdout)

    draft = {
        "api_protocol": protocol, "api_key": token, "endpoint": model_server["endpoint"],
    }
    result = run("models", draft)
    assert result["models"] == ["model-a", "model-b"]
    assert not home.exists()
    saved = run("set", {**draft, "model": "manual-model"})
    assert saved["endpoint_defaults"] == member_settings.ENDPOINT_DEFAULTS
    path = home / "member.env"
    content, modified = path.read_bytes(), path.stat().st_mtime_ns
    result = run("models", {"api_key": ""})
    assert result["models"] == ["model-a", "model-b"]
    assert path.read_bytes() == content and path.stat().st_mtime_ns == modified
