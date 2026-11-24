from __future__ import annotations

from copy import deepcopy
import json

import pytest

from shared_context.contracts.structured_outputs import (
    StructuredOutputError,
    StructuredOutputIncomplete,
    prepare_structured_chat_body,
    strict_object,
    strict_response_format,
    string_schema,
    structured_chat_completions_url,
    structured_output_from_chat_completion,
)


def request_body() -> dict:
    return {
        "model": "deepseek-v4-pro",
        "messages": [{"role": "user", "content": "Return the status."}],
        "max_completion_tokens": 1200,
        "response_format": strict_response_format(
            "status_probe",
            strict_object({"status": string_schema(enum=["ok"])}),
        ),
    }


def response_body(arguments: str = '{"status":"ok"}') -> dict:
    return {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {
                                "name": "status_probe",
                                "arguments": arguments,
                            },
                        }
                    ],
                },
            }
        ]
    }


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
        "https://api.deepseek.com/beta",
        "https://api.deepseek.com/beta/chat/completions",
    ],
)
def test_deepseek_uses_official_strict_function_endpoint(endpoint: str) -> None:
    assert structured_chat_completions_url(endpoint) == (
        "https://api.deepseek.com/beta/chat/completions"
    )


def test_deepseek_keeps_closed_schema_and_explicit_completion_cap() -> None:
    original = request_body()
    before = deepcopy(original)
    body = prepare_structured_chat_body("https://api.deepseek.com", original)

    assert original == before
    assert "response_format" not in body
    assert "max_completion_tokens" not in body
    assert body["max_tokens"] == 1200
    assert body["thinking"] == {"type": "disabled"}
    assert body["tool_choice"]["function"]["name"] == "status_probe"
    assert body["tools"][0]["function"] == {
        "name": "status_probe",
        "description": "Return the requested structured result.",
        "strict": True,
        "parameters": original["response_format"]["json_schema"]["schema"],
    }
    assert structured_output_from_chat_completion(
        response_body(),
        request_body=body,
    ) == {"status": "ok"}


@pytest.mark.parametrize(
    "arguments",
    [
        '{"status":"unexpected"}',
        '{"status":"ok","extra":"not allowed"}',
        "{}",
        "[]",
        "invalid JSON",
    ],
)
def test_deepseek_result_is_validated_against_requested_schema(arguments: str) -> None:
    body = prepare_structured_chat_body("https://api.deepseek.com", request_body())
    with pytest.raises(StructuredOutputError):
        structured_output_from_chat_completion(
            response_body(arguments),
            request_body=body,
        )


@pytest.mark.parametrize("mutation", ["missing", "multiple", "wrong_name", "text_only"])
def test_deepseek_rejects_unbound_or_ambiguous_output(mutation: str) -> None:
    body = prepare_structured_chat_body("https://api.deepseek.com", request_body())
    response = response_body()
    choice = response["choices"][0]
    message = choice["message"]
    if mutation == "missing":
        message["tool_calls"] = []
    elif mutation == "multiple":
        message["tool_calls"] *= 2
    elif mutation == "wrong_name":
        message["tool_calls"][0]["function"]["name"] = "unrequested_function"
    else:
        choice["finish_reason"] = "stop"
        message["tool_calls"] = []
        message["content"] = json.dumps({"status": "ok"})
    with pytest.raises(StructuredOutputError):
        structured_output_from_chat_completion(response, request_body=body)


def test_deepseek_truncation_cannot_be_accepted_as_success() -> None:
    body = prepare_structured_chat_body("https://api.deepseek.com", request_body())
    response = response_body()
    response["choices"][0]["finish_reason"] = "length"
    with pytest.raises(StructuredOutputIncomplete):
        structured_output_from_chat_completion(response, request_body=body)


def test_other_providers_keep_their_declared_structured_output_protocol() -> None:
    original = request_body()
    endpoint = "https://example.com/v1"
    assert prepare_structured_chat_body(endpoint, original) == original
    assert structured_chat_completions_url(endpoint) == (
        "https://example.com/v1/chat/completions"
    )


def test_deepseek_requires_https() -> None:
    with pytest.raises(ValueError, match="deepseek_https_endpoint_required"):
        structured_chat_completions_url("http://api.deepseek.com")
