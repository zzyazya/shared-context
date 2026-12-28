from __future__ import annotations

import json

import pytest

from shared_context.central.steward_llm import (
    central_design_canonical_response_schema,
    central_rank_response_schema,
    central_steward_response_schema,
    central_user_knowledge_response_schema,
)
from shared_context.contracts.structured_outputs import (
    StructuredOutputError,
    StructuredOutputIncomplete,
    StructuredOutputRefusal,
    prepare_structured_body,
    strict_object,
    strict_response_format,
    string_schema,
    structured_api_url,
    structured_output_from_chat_completion,
    validate_strict_schema,
)
from shared_context.plugin.design_thinking.llm import (
    design_admission_response_schema,
    design_artifact_item_response_schema,
    design_note_response_schema,
)
from shared_context.plugin.playbooks.llm import (
    playbook_batch_distill_schema,
    playbook_distill_schema,
)
from shared_context.plugin.plugin_llm import (
    local_extraction_response_schema,
)


def test_response_format_is_json_schema_strict() -> None:
    schema = strict_object({"status": string_schema(enum=["ok"])})

    result = strict_response_format("test.output/v1", schema)

    assert result == {
        "type": "json_schema",
        "json_schema": {
            "name": "test_output_v1",
            "strict": True,
            "schema": schema,
        },
    }


@pytest.mark.parametrize(
    "schema",
    [
        local_extraction_response_schema(),
        design_admission_response_schema(),
        design_note_response_schema(),
        design_artifact_item_response_schema(),
        playbook_distill_schema(),
        playbook_batch_distill_schema(),
        central_steward_response_schema("classify_resource", {}),
        central_steward_response_schema(
            "classify_resources_batch",
            {"resources": [{"resource_id": "resource-a"}]},
        ),
        central_rank_response_schema([{"resource_id": "resource-a"}]),
        central_design_canonical_response_schema(
            {"current": None, "candidates": []}
        ),
        central_user_knowledge_response_schema(
            {"current": None, "candidates": []}
        ),
    ],
)
def test_all_llm_response_schemas_are_closed_and_strict(
    schema: dict,
) -> None:
    validate_strict_schema(schema)


def test_structured_output_parser_surfaces_refusal_and_truncation() -> None:
    with pytest.raises(StructuredOutputRefusal):
        structured_output_from_chat_completion(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "", "refusal": "no"},
                    }
                ]
            }
        )
    with pytest.raises(StructuredOutputIncomplete):
        structured_output_from_chat_completion(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "{}", "refusal": None},
                    }
                ]
            }
        )


def test_structured_output_parser_returns_exact_json_object() -> None:
    result = structured_output_from_chat_completion(
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps({"status": "ok"}),
                        "refusal": None,
                    },
                }
            ]
        }
    )

    assert result == {"status": "ok"}


def test_structured_output_recovers_deepseek_stray_closing_brace_only_when_schema_valid() -> None:
    schema = strict_object({"status": string_schema(enum=["ok"])})
    request_body = {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "test_fn",
                    "strict": True,
                    "parameters": schema,
                },
            }
        ]
    }
    recovered = structured_output_from_chat_completion(
        {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "test_fn",
                                    "arguments": '{"status":"ok"}}',
                                },
                            }
                        ]
                    },
                }
            ]
        },
        request_body=request_body,
    )
    assert recovered == {"status": "ok"}


def test_codemaker_hub_uses_json_object_with_schema_prompt_and_local_validation() -> None:
    schema = strict_object({"answer": string_schema()})
    raw_body = {
        "model": "deepseek-flash",
        "messages": [
            {"role": "system", "content": "You are a calculator."},
            {"role": "user", "content": "17+25"},
        ],
        "temperature": 0.0,
        "response_format": strict_response_format("calc", schema),
    }
    prepared = prepare_structured_body("http://127.0.0.1:15721/v1", raw_body, "codemaker_hub")
    assert structured_api_url("http://127.0.0.1:15721/v1", "codemaker_hub") == "http://127.0.0.1:15721/v1/chat/completions"
    assert prepared["response_format"] == {"type": "json_object"}
    assert "JSON Schema" in prepared["messages"][0]["content"]
    assert '"answer"' in prepared["messages"][0]["content"]

    parsed = structured_output_from_chat_completion(
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": "```json\n{\"answer\": \"42\"}\n```", "refusal": None},
                }
            ]
        },
        request_body=prepared,
        expected_schema=schema,
    )
    assert parsed == {"answer": "42"}

    # Missing required key fails strict local schema validation
    with pytest.raises(StructuredOutputError, match="structured_output_schema_invalid"):
        structured_output_from_chat_completion(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "{\"wrong\": \"42\"}", "refusal": None},
                    }
                ]
            },
            request_body=prepared,
            expected_schema=schema,
        )


@pytest.mark.parametrize(
    ("content", "expected_code"),
    [
        ("请在agent中使用", "provider_model_agent_only"),
        ("请使用流式调用", "provider_model_agent_only_or_streaming_required"),
    ],
)
def test_codemaker_hub_agent_only_messages_raise_explicit_error(
    content: str, expected_code: str
) -> None:
    schema = strict_object({"answer": string_schema()})
    with pytest.raises(StructuredOutputError, match=expected_code):
        structured_output_from_chat_completion(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": content, "refusal": None},
                    }
                ]
            },
            expected_schema=schema,
        )

