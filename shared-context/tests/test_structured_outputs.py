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
    StructuredOutputIncomplete,
    StructuredOutputRefusal,
    strict_object,
    strict_response_format,
    string_schema,
    structured_output_from_chat_completion,
    validate_strict_schema,
)
from shared_context.plugin.design_thinking.llm import (
    design_admission_response_schema,
    design_artifact_item_response_schema,
    design_note_response_schema,
)
from shared_context.plugin.plugin_llm import (
    local_extraction_response_schema,
)
from shared_context.plugin.user_distillation.llm import (
    admission_schema,
    deep_schema,
    owner_draft_schema,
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
        admission_schema(),
        deep_schema(),
        owner_draft_schema(),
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
