from __future__ import annotations

import json
import re
from typing import Any, Mapping


class StructuredOutputError(ValueError):
    """The provider returned no usable strict structured output."""


class StructuredOutputRefusal(StructuredOutputError):
    """The model explicitly refused a strict structured-output request."""


class StructuredOutputIncomplete(StructuredOutputError):
    """The model stopped before a complete strict response was produced."""


def strict_object(
    properties: Mapping[str, Mapping[str, Any]],
    *,
    required: list[str] | None = None,
) -> dict[str, Any]:
    """Build an OpenAI Structured Outputs compatible closed object."""

    values = {str(key): dict(value) for key, value in properties.items()}
    required_fields = list(values) if required is None else list(required)
    if set(required_fields) != set(values):
        raise ValueError("strict_schema_all_object_fields_must_be_required")
    return {
        "type": "object",
        "properties": values,
        "required": required_fields,
        "additionalProperties": False,
    }


def string_schema(*, enum: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    if enum is not None:
        values = list(dict.fromkeys(str(item) for item in enum))
        if not values:
            raise ValueError("strict_string_enum_must_not_be_empty")
        schema["enum"] = values
    return schema


def string_array_schema() -> dict[str, Any]:
    return {"type": "array", "items": string_schema()}


def array_schema(items: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": dict(items)}


def strict_response_format(
    name: str,
    schema: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the Chat Completions json_schema + strict response contract."""

    normalized = re.sub(r"[^A-Za-z0-9_-]+", "_", str(name)).strip("_")
    if not normalized:
        normalized = "shared_context_output"
    normalized = normalized[:64]
    value = dict(schema)
    validate_strict_schema(value)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": normalized,
            "strict": True,
            "schema": value,
        },
    }


def validate_strict_schema(schema: Mapping[str, Any], path: str = "$") -> None:
    """Fail locally if an object would be rejected by strict mode."""

    schema_type = schema.get("type")
    if schema_type == "object":
        properties = schema.get("properties")
        required = schema.get("required")
        if not isinstance(properties, Mapping):
            raise ValueError(f"strict_schema_properties_required:{path}")
        if schema.get("additionalProperties") is not False:
            raise ValueError(f"strict_schema_additional_properties_false_required:{path}")
        if not isinstance(required, list) or set(required) != set(properties):
            raise ValueError(f"strict_schema_all_fields_required:{path}")
        for key, child in properties.items():
            if not isinstance(child, Mapping):
                raise ValueError(f"strict_schema_child_required:{path}.{key}")
            validate_strict_schema(child, f"{path}.{key}")
    elif schema_type == "array":
        items = schema.get("items")
        if not isinstance(items, Mapping):
            raise ValueError(f"strict_schema_array_items_required:{path}")
        validate_strict_schema(items, f"{path}[]")
    elif "anyOf" in schema:
        options = schema.get("anyOf")
        if not isinstance(options, list) or not options:
            raise ValueError(f"strict_schema_any_of_required:{path}")
        for index, child in enumerate(options):
            if not isinstance(child, Mapping):
                raise ValueError(f"strict_schema_any_of_child_required:{path}[{index}]")
            validate_strict_schema(child, f"{path}[{index}]")
    elif schema_type not in {"string", "number", "integer", "boolean", "null"}:
        raise ValueError(f"strict_schema_type_invalid:{path}")


def structured_output_from_chat_completion(data: Mapping[str, Any]) -> dict[str, Any]:
    """Extract one strict JSON object and surface refusal/truncation explicitly."""

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise StructuredOutputError("chat_completion_choice_required")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, Mapping):
        raise StructuredOutputError("chat_completion_message_required")
    refusal = message.get("refusal")
    if isinstance(refusal, str) and refusal.strip():
        raise StructuredOutputRefusal("structured_output_refused")
    finish_reason = str(choice.get("finish_reason", "") or "")
    if finish_reason in {"length", "content_filter"}:
        raise StructuredOutputIncomplete(
            f"structured_output_incomplete:{finish_reason}"
        )
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise StructuredOutputError("structured_output_content_required")
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise StructuredOutputError("structured_output_json_invalid") from exc
    if not isinstance(parsed, dict):
        raise StructuredOutputError("structured_output_object_required")
    return parsed
