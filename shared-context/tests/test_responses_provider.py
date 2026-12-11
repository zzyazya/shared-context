from __future__ import annotations

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import pytest

from shared_context.contracts.structured_outputs import (
    StructuredOutputError,
    StructuredOutputIncomplete,
    StructuredOutputRefusal,
    prepare_structured_body,
    strict_object,
    strict_response_format,
    string_schema,
    structured_api_url,
    structured_output_from_response,
)


def chat_body():
    return {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "Return structured output."},
            {"role": "user", "content": "Return status ok."},
        ],
        "temperature": 0.1,
        "max_completion_tokens": 731,
        "response_format": strict_response_format(
            "status_probe", strict_object({"status": string_schema(enum=["ok"])})
        ),
    }


def completed_response(content='{"status":"ok"}'):
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning", "summary": []},
            {
                "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": content}],
            },
        ],
    }


@pytest.mark.parametrize("suffix", ["", "/", "/responses", "/chat/completions"])
def test_protocol_urls_accept_base_or_full_endpoint_without_duplicate_suffix(suffix):
    endpoint = "http://127.0.0.1:15721/v1" + suffix
    assert structured_api_url(endpoint, "responses") == "http://127.0.0.1:15721/v1/responses"
    assert structured_api_url(endpoint, "chat_completions") == "http://127.0.0.1:15721/v1/chat/completions"


def test_responses_preserves_prompts_strict_schema_and_reserved_output_limit():
    original = chat_body()
    before = deepcopy(original)
    prepared = prepare_structured_body("https://example.test/v1", original, "responses")
    assert original == before
    assert prepared["model"] == original["model"]
    assert prepared["input"] == original["messages"]
    assert prepared["store"] is False
    assert prepared["max_output_tokens"] == 731
    assert prepared["text"]["format"] == {
        "type": "json_schema", **original["response_format"]["json_schema"],
    }
    assert not {"messages", "response_format", "temperature", "max_completion_tokens"} & prepared.keys()
    assert structured_output_from_response(
        completed_response(), request_body=prepared,
    ) == {"status": "ok"}


@pytest.mark.parametrize("protocol", ["auto", "proxy", "token", "unknown"])
def test_unknown_protocol_fails_without_silent_fallback(protocol):
    with pytest.raises(ValueError, match="invalid_api_protocol"):
        prepare_structured_body("https://example.test/v1", chat_body(), protocol)
    with pytest.raises(ValueError, match="invalid_api_protocol"):
        structured_api_url("https://example.test/v1", protocol)


@pytest.mark.parametrize("content", [
    "not json", "[]", "{}", '{"status":"wrong"}', '{"status":"ok","extra":true}',
])
def test_responses_rejects_invalid_json_and_schema_violations(content):
    body = prepare_structured_body("https://example.test/v1", chat_body(), "responses")
    with pytest.raises(StructuredOutputError):
        structured_output_from_response(completed_response(content), request_body=body)


@pytest.mark.parametrize("mutation", [
    "incomplete", "failed", "missing_status", "refusal", "multiple_messages",
    "function_call", "message_incomplete", "missing_output",
])
def test_responses_never_accepts_refusal_truncation_or_ambiguous_output(mutation):
    body = prepare_structured_body("https://example.test/v1", chat_body(), "responses")
    response = completed_response()
    expected = StructuredOutputError
    if mutation in {"incomplete", "failed"}:
        response["status"] = mutation
        if mutation == "incomplete":
            expected = StructuredOutputIncomplete
    elif mutation == "missing_status":
        response.pop("status")
    elif mutation == "refusal":
        response["output"][1]["content"] = [{"type": "refusal", "refusal": "no"}]
        expected = StructuredOutputRefusal
    elif mutation == "multiple_messages":
        response["output"].append(deepcopy(response["output"][1]))
    elif mutation == "function_call":
        response["output"].append({"type": "function_call", "name": "unrequested"})
    elif mutation == "message_incomplete":
        response["output"][1]["status"] = "incomplete"
    else:
        response.pop("output")
    with pytest.raises(expected):
        structured_output_from_response(response, request_body=body)


@pytest.fixture
def provider(monkeypatch):
    state = {"calls": [], "force_incomplete": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append({
                "path": self.path, "body": body,
                "authorization": self.headers.get("Authorization"),
                "idempotency_key": self.headers.get("Idempotency-Key"),
            })
            protocol = "responses" if self.path.endswith("/responses") else "chat_completions"
            schema = (
                body["text"]["format"]["schema"] if protocol == "responses"
                else body["response_format"]["json_schema"]["schema"]
            )
            if "summary" in schema["properties"]:
                value = {
                    "summary": "Test rule", "tags": ["test"], "intents": ["read test"],
                    "examples": [], "project_context_role": "project_rule",
                    "project_binding_evidence": ["test only"],
                }
            else:
                value = {"status": "ok"}
            text = json.dumps(value)
            response = completed_response(text) if protocol == "responses" else {
                "choices": [{"finish_reason": "stop", "message": {"content": text}}],
            }
            if state["force_incomplete"]:
                response["status"] = "incomplete"
            encoded = json.dumps(response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "test-provider-token")
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def run_plugin_flow(flow):
    from shared_context.plugin.design_thinking.llm import request_design_json
    from shared_context.plugin.plugin_llm import plugin_extraction_json
    from shared_context.plugin.public_project_work_progress.llm import request_progress_json
    from shared_context.plugin.user_distillation.llm import user_distillation_json

    schema = strict_object({"status": string_schema(enum=["ok"])})
    payload = {"operation_id": "test-request-identity"}
    if flow == "extraction":
        return plugin_extraction_json("test-only", payload)
    if flow == "design":
        return request_design_json(
            system="Test", task="test-only", schema=schema, rules={}, payload=payload,
        )
    if flow == "distillation":
        return user_distillation_json("test-only", payload, schema, max_completion_tokens=731)
    return request_progress_json(
        system="Test", task="test-only", schema=schema, rules={},
        payload=payload, max_completion_tokens=731,
    )


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("flow", ["extraction", "design", "distillation", "progress"])
def test_every_plugin_flow_supports_both_http_protocols(provider, monkeypatch, protocol, flow):
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", protocol)
    result = run_plugin_flow(flow)
    assert result.get("status") == "ok" or result.get("summary") == "Test rule"
    assert len(provider["calls"]) == 1
    call = provider["calls"][0]
    assert call["authorization"] == "Bearer test-provider-token"
    assert call["path"] == "/v1/" + ("responses" if protocol == "responses" else "chat/completions")
    if flow == "distillation":
        assert call["idempotency_key"] == "test-request-identity"
    if protocol == "responses":
        assert call["body"]["text"]["format"]["strict"] is True
        assert call["body"]["store"] is False
        assert "messages" not in call["body"]
        if flow in {"distillation", "progress"}:
            assert call["body"]["max_output_tokens"] == 731
    else:
        assert call["body"]["response_format"]["json_schema"]["strict"] is True
        assert "input" not in call["body"]


@pytest.mark.parametrize("flow", ["extraction", "design", "distillation", "progress"])
def test_plugin_flows_surface_incomplete_responses_without_replaying(provider, monkeypatch, flow):
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", "responses")
    provider["force_incomplete"] = True
    with pytest.raises(RuntimeError, match="structured_response_incomplete"):
        run_plugin_flow(flow)
    assert len(provider["calls"]) == 1
