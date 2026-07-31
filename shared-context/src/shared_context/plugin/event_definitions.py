from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


class EventDefinitionError(ValueError):
    pass


@dataclass(frozen=True)
class EventDefinition:
    name: str
    category: str
    producer: str
    default_min_interval_seconds: int = 0
    schema_version: str = ""
    required_payload_fields: frozenset[str] = field(default_factory=frozenset)
    raw_text_allowed: bool = False
    execution_authority_owner: str = ""
    execution_authority_kind: str = ""

    def __post_init__(self) -> None:
        if not self.schema_version:
            object.__setattr__(self, "schema_version", f"{self.name}.v1")
        if bool(self.execution_authority_owner) != bool(
            self.execution_authority_kind
        ):
            raise EventDefinitionError(
                f"execution_authority_owner_and_kind_required_together:{self.name}"
            )

    @property
    def producer_execution_authority_required(self) -> bool:
        return bool(self.execution_authority_owner)


class EventDefinitionRegistry:
    """Single code-level catalog for events that may enter ContextEventDispatcher."""

    forbidden_route_payload_fields = frozenset(
        {
            "route_scope",
            "route_action",
            "route_rule",
            "ability_key",
            "effect_type",
            "central_view_route",
        }
    )

    def __init__(self, definitions: Iterable[EventDefinition] = ()):
        self._definitions: dict[str, EventDefinition] = {}
        for definition in definitions:
            self.register(definition)

    def register(self, definition: EventDefinition) -> None:
        name = normalize_event_name(definition.name)
        if not name:
            raise EventDefinitionError("event_name_required")
        if name in self._definitions:
            raise EventDefinitionError(f"duplicate_event_definition:{name}")
        self._definitions[name] = definition

    def get(self, event_name: str) -> EventDefinition | None:
        return self._definitions.get(normalize_event_name(event_name))

    def require(self, event_name: str) -> EventDefinition:
        definition = self.get(event_name)
        if definition is None:
            raise EventDefinitionError(f"unknown_context_event:{normalize_event_name(event_name)}")
        return definition

    def names(self) -> list[str]:
        return sorted(self._definitions)

    def definitions(self) -> list[EventDefinition]:
        return [self._definitions[name] for name in self.names()]

    def default_interval(self, event_name: str) -> int:
        return int(self.require(event_name).default_min_interval_seconds)

    def prepare_payload(self, event_name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        definition = self.require(event_name)
        result = dict(payload or {})
        forbidden = sorted(self.forbidden_route_payload_fields.intersection(result))
        if forbidden:
            raise EventDefinitionError(f"route_fields_forbidden_in_event_payload:{','.join(forbidden)}")
        schema_version = str(result.get("schema_version") or definition.schema_version)
        if schema_version != definition.schema_version:
            raise EventDefinitionError(
                f"event_schema_version_mismatch:{definition.name}:{schema_version}:{definition.schema_version}"
            )
        result["schema_version"] = definition.schema_version
        if not definition.raw_text_allowed:
            if result.get("raw_text_included") is True:
                raise EventDefinitionError(f"raw_text_forbidden:{definition.name}")
            result["raw_text_included"] = False
        missing = sorted(field_name for field_name in definition.required_payload_fields if field_name not in result)
        if missing:
            raise EventDefinitionError(f"event_payload_fields_missing:{definition.name}:{','.join(missing)}")
        return result


def normalize_event_name(value: str) -> str:
    return (value or "").strip().lower().replace("-", "_")


def event_definition(
    name: str,
    category: str,
    producer: str,
    interval: int = 0,
    required: Iterable[str] = (),
    schema_version: str = "",
    execution_authority_owner: str = "",
    execution_authority_kind: str = "",
) -> EventDefinition:
    return EventDefinition(
        name=name,
        category=category,
        producer=producer,
        default_min_interval_seconds=interval,
        schema_version=schema_version,
        required_payload_fields=frozenset(required),
        execution_authority_owner=execution_authority_owner,
        execution_authority_kind=execution_authority_kind,
    )


DEFAULT_EVENT_DEFINITIONS = [
    event_definition("workspace_enabled", "workspace", "local_sidecar"),
    event_definition("index_workspace", "workspace", "cli_or_generic_emit"),
    event_definition("explicit_refresh", "trigger", "mcp_cli_http"),
    event_definition("service_reconcile", "trigger", "sidecar_startup_or_manual", 3600),
    event_definition(
        "agent_window_long_silence_observed",
        "observation",
        "sidecar_window_activity_tracker",
        schema_version="agent_window_long_silence_observed.v4",
        execution_authority_owner="sidecar_window_activity_tracker",
        execution_authority_kind="durable_producer_lease",
        required=(
            "workspace_id",
            "window_episode_id",
            "window_id_hash",
            "window_identity_reliable",
            "inbox_ref_id",
            "inbox_high_watermark",
            "conversation_slice_available",
            "silence_seconds",
            "threshold_seconds",
            "repeat_interval_seconds",
            "silence_period_id_hash",
            "repeat_index",
            "active_operation_count",
            "activity_generation",
        ),
    ),
    event_definition("agent_setup_observed", "agent_lifecycle", "agent_hook", 1800),
    event_definition("agent_user_input_observed", "agent_interaction", "agent_hook", 1800),
    event_definition("agent_prompt_expansion_observed", "agent_interaction", "agent_hook", 1800),
    event_definition("agent_session_started", "agent_lifecycle", "agent_hook", 1800),
    event_definition("agent_session_ended", "agent_lifecycle", "agent_hook", 1800),
    event_definition("agent_turn_completed", "agent_lifecycle", "agent_hook", 900),
    event_definition("agent_conversation_compacting", "agent_lifecycle", "agent_hook", 1800),
    event_definition("agent_conversation_compacted", "agent_lifecycle", "agent_hook", 1800),
    event_definition("agent_response_observed", "agent_interaction", "agent_hook", 900),
    event_definition("agent_thought_observed", "agent_interaction", "agent_hook", 1800),
    event_definition("agent_subagent_started", "agent_collaboration", "agent_hook", 900),
    event_definition("agent_subagent_completed", "agent_collaboration", "agent_hook", 900),
    event_definition("agent_task_created", "agent_task", "agent_hook", 900),
    event_definition("agent_task_completed", "agent_task", "agent_hook", 900),
    event_definition("agent_tool_use_observed", "agent_tool", "agent_hook", 600),
    event_definition("agent_tool_failure_observed", "agent_tool", "agent_hook", 300),
    event_definition("agent_permission_denied_observed", "agent_tool", "agent_hook", 300),
    event_definition("agent_notification_observed", "agent_interaction", "agent_hook", 900),
    event_definition("agent_shell_command_observed", "agent_tool", "agent_hook", 600),
    event_definition("agent_mcp_tool_observed", "agent_tool", "agent_hook", 600),
    event_definition("agent_file_read_observed", "workspace_file", "agent_hook", 1800),
    event_definition("agent_file_edit_observed", "workspace_file", "agent_hook", 300),
    event_definition("agent_document_candidate_changed", "workspace_file", "agent_hook_derived", 300),
    event_definition("workspace_opened", "workspace", "agent_hook", 1800),
    event_definition("agent_cwd_changed", "workspace", "agent_hook", 1800),
    event_definition("agent_instructions_loaded", "agent_lifecycle", "agent_hook", 1800),
    event_definition("agent_config_change_observed", "agent_lifecycle", "agent_hook", 900),
    event_definition("agent_teammate_idle_observed", "agent_collaboration", "agent_hook", 1800),
    event_definition("agent_worktree_removed", "workspace", "agent_hook", 900),
    event_definition("agent_elicitation_observed", "agent_interaction", "agent_hook", 900),
    event_definition("agent_elicitation_result_observed", "agent_interaction", "agent_hook", 900),
    event_definition("workspace_file_change_hint", "workspace_file", "agent_hook", 900),
]


EVENT_DEFINITIONS = EventDefinitionRegistry(DEFAULT_EVENT_DEFINITIONS)


def prepare_event_payload(event_name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return EVENT_DEFINITIONS.prepare_payload(event_name, payload)


def event_default_interval(event_name: str) -> int:
    return EVENT_DEFINITIONS.default_interval(event_name)


def hook_event_intervals() -> dict[str, int]:
    return {
        definition.name: definition.default_min_interval_seconds
        for definition in EVENT_DEFINITIONS.definitions()
        if definition.producer.startswith("agent_hook")
    }


def is_hook_observation_event(event_name: str) -> bool:
    definition = EVENT_DEFINITIONS.get(event_name)
    return bool(
        definition is not None
        and definition.producer.startswith("agent_hook")
    )
