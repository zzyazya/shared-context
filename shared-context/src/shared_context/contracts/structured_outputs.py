from __future__ import annotations

import json
import re
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError


class StructuredOutputError(ValueError):
    """The provider returned no usable strict structured output."""


class StructuredOutputRefusal(StructuredOutputError):
    """The model explicitly refused a strict structured-output request."""


class StructuredOutputIncomplete(StructuredOutputError):
    """The model stopped before a complete strict response was produced."""


LLM_API_PROTOCOLS = frozenset({"chat_completions", "responses", "codex_cli"})
HTTP_LLM_API_PROTOCOLS = frozenset({"chat_completions", "responses"})


def structured_api_url(endpoint: str, protocol: str = "chat_completions") -> str:
    if protocol not in LLM_API_PROTOCOLS:
        raise ValueError("invalid_api_protocol")
    if protocol == "codex_cli":
        return "codex://exec"
    normalized = endpoint.rstrip("/")
    for suffix in ("/chat/completions", "/responses"):
        if normalized.endswith(suffix):
            normalized = normalized[:-len(suffix)]
            break
    if protocol == "responses":
        return f"{normalized}/responses"
    return structured_chat_completions_url(normalized)


def prepare_structured_body(
    endpoint: str,
    body: Mapping[str, Any],
    protocol: str = "chat_completions",
) -> dict[str, Any]:
    if protocol not in LLM_API_PROTOCOLS:
        raise ValueError("invalid_api_protocol")
    if protocol == "codex_cli":
        definition = body["response_format"]["json_schema"]
        validate_strict_schema(definition["schema"])
        return dict(body)
    if protocol == "chat_completions":
        return prepare_structured_chat_body(endpoint, body)
    definition = body["response_format"]["json_schema"]
    validate_strict_schema(definition["schema"])
    prepared = {
        key: value for key, value in body.items()
        if key not in {"messages", "response_format", "temperature", "max_completion_tokens"}
    }
    prepared["input"] = body["messages"]
    prepared["text"] = {"format": {"type": "json_schema", **definition}}
    prepared["store"] = False
    if "max_completion_tokens" in body:
        prepared["max_output_tokens"] = body["max_completion_tokens"]
    return prepared


def structured_output_from_response(
    data: Mapping[str, Any],
    *,
    request_body: Mapping[str, Any],
) -> dict[str, Any]:
    if "input" not in request_body:
        return structured_output_from_chat_completion(data, request_body=request_body)
    if data.get("status") == "incomplete":
        raise StructuredOutputIncomplete("structured_response_incomplete")
    if data.get("status") != "completed" or data.get("error"):
        raise StructuredOutputError("structured_response_not_completed")
    output = data.get("output")
    if not isinstance(output, list):
        raise StructuredOutputError("structured_response_output_required")
    messages = []
    for item in output:
        if not isinstance(item, Mapping):
            raise StructuredOutputError("structured_response_item_invalid")
        if item.get("type") == "reasoning":
            continue
        if item.get("type") != "message" or item.get("role") != "assistant":
            raise StructuredOutputError("structured_response_unexpected_item")
        messages.append(item)
    if len(messages) != 1 or messages[0].get("status", "completed") != "completed":
        raise StructuredOutputError("structured_response_single_message_required")
    content = messages[0].get("content")
    if not isinstance(content, list) or not content:
        raise StructuredOutputError("structured_output_content_required")
    texts = []
    for part in content:
        if not isinstance(part, Mapping):
            raise StructuredOutputError("structured_response_content_invalid")
        if part.get("type") == "refusal":
            raise StructuredOutputRefusal("structured_output_refused")
        if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
            raise StructuredOutputError("structured_response_content_invalid")
        texts.append(part["text"])
    try:
        parsed = json.loads("".join(texts))
    except ValueError as exc:
        raise StructuredOutputError("structured_output_json_invalid") from exc
    if not isinstance(parsed, dict):
        raise StructuredOutputError("structured_output_object_required")
    try:
        Draft202012Validator(request_body["text"]["format"]["schema"]).validate(parsed)
    except ValidationError as exc:
        raise StructuredOutputError("structured_output_schema_invalid") from exc
    return parsed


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


def structured_output_mode(endpoint: str) -> str:
    if urlsplit(endpoint).hostname == "api.deepseek.com":
        return "strict_function_call_required"
    return "json_schema_strict_required"


def structured_chat_completions_url(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    if parsed.hostname == "api.deepseek.com":
        if parsed.scheme != "https":
            raise ValueError("deepseek_https_endpoint_required")
        return urlunsplit(
            parsed._replace(path="/beta/chat/completions", query="", fragment="")
        )
    normalized = endpoint.rstrip("/")
    return normalized if normalized.endswith("/chat/completions") else f"{normalized}/chat/completions"


def prepare_structured_chat_body(
    endpoint: str,
    body: Mapping[str, Any],
) -> dict[str, Any]:
    prepared = dict(body)
    if structured_output_mode(endpoint) != "strict_function_call_required":
        return prepared
    definition = prepared.pop("response_format")["json_schema"]
    validate_strict_schema(definition["schema"])
    prepared["tools"] = [
        {
            "type": "function",
            "function": {
                "name": definition["name"],
                "description": "Return the requested structured result.",
                "strict": True,
                "parameters": definition["schema"],
            },
        }
    ]
    prepared["tool_choice"] = {
        "type": "function",
        "function": {"name": definition["name"]},
    }
    prepared["thinking"] = {"type": "disabled"}
    if "max_completion_tokens" in prepared:
        prepared["max_tokens"] = prepared.pop("max_completion_tokens")
    return prepared


def structured_output_from_chat_completion(
    data: Mapping[str, Any],
    *,
    request_body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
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
    function_schema = None
    if request_body is not None and "tools" in request_body:
        tool_calls = message.get("tool_calls")
        if (
            finish_reason != "tool_calls"
            or not isinstance(tool_calls, list)
            or len(tool_calls) != 1
        ):
            raise StructuredOutputError("structured_output_single_tool_call_required")
        tool_call = tool_calls[0]
        expected_function = request_body["tools"][0]["function"]
        if not isinstance(tool_call, Mapping) or tool_call.get("type") != "function":
            raise StructuredOutputError("structured_output_function_call_required")
        function = tool_call.get("function")
        if (
            not isinstance(function, Mapping)
            or function.get("name") != expected_function["name"]
        ):
            raise StructuredOutputError("structured_output_function_name_mismatch")
        content = function.get("arguments")
        function_schema = expected_function["parameters"]
    else:
        content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise StructuredOutputError("structured_output_content_required")
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        # DeepSeek beta strict function calling occasionally emits a stray
        # trailing closing brace (e.g. "{...}}") or a duplicate JSON object
        # back-to-back ("{...}{...}"). When we have a closed function_schema,
        # recover the first object only if it is a dict, passes strict schema
        # validation, and trailing bytes are purely stray braces or a second
        # JSON object.
        parsed = None
        if function_schema is not None and exc.msg == "Extra data":
            stripped = content.lstrip()
            try:
                candidate, end_pos = json.JSONDecoder().raw_decode(stripped)
                trailing = stripped[end_pos:].strip()
                is_stray_brace = bool(trailing) and len(trailing) <= 2 and set(trailing) <= {"}", "]"}
                if isinstance(candidate, dict) and (
                    is_stray_brace or trailing.startswith("{")
                ):
                    Draft202012Validator(function_schema).validate(candidate)
                    parsed = candidate
            except (json.JSONDecodeError, ValidationError):
                parsed = None
        if parsed is None:
            raise StructuredOutputError("structured_output_json_invalid") from exc
    if not isinstance(parsed, dict):
        raise StructuredOutputError("structured_output_object_required")
    if function_schema is not None:
        try:
            Draft202012Validator(function_schema).validate(parsed)
        except ValidationError as exc:
            raise StructuredOutputError("structured_output_schema_invalid") from exc
    return parsed
