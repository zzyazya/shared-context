from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

import shared_context.mcp.server as mcp_server

from helpers import call_mcp_tool, list_mcp_tools, make_project
from shared_context.mcp.server import (
    MCP_SERVER_INSTRUCTIONS,
    build_mcp_server,
    make_mcp_tool,
    tool_annotation_hints,
    tool_descriptions,
    tool_discovery_descriptions,
    tool_discovery_schemas,
    tool_registry,
    tool_schemas,
)
from shared_context.mcp.surface import (
    CONSUMER_MCP_TOOL_NAMES,
    MCP_SURFACE_ALL,
    MCP_SURFACE_CONSUMER,
    MCP_SURFACE_ENV,
    resolve_mcp_surface,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.version import __version__


@pytest.fixture(autouse=True)
def install_mcp_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mcp_server._sidecar_for_runtime_roots.cache_clear()
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(tmp_path / "team"))
    monkeypatch.setenv(MCP_SURFACE_ENV, MCP_SURFACE_ALL)
    yield
    mcp_server._sidecar_for_runtime_roots.cache_clear()


def _checkpoint_call_shape() -> dict[str, Any]:
    prefix = "shown here is required. Copy this exact nesting and change values only: "
    suffix = ". Do not move consumption_request"
    encoded = mcp_server._ASSIST_CHECKPOINT_V6_CALL_SHAPE.split(prefix, 1)[1]
    encoded = encoded.split(suffix, 1)[0]
    return json.loads(encoded)


def test_mcp_tool_descriptions_use_single_formal_trigger() -> None:
    descriptions = tool_descriptions()
    schemas = tool_schemas()
    joined = "\n".join(descriptions.values())

    assert "@shared-context" in descriptions["route_shared_context_command_tool"]
    assert "@shared-context 共享当前项目" in descriptions["route_shared_context_command_tool"]
    assert "@shared-context 共享当前项目" in tool_discovery_descriptions()["route_shared_context_command_tool"]
    assert "prefix alone does not" in descriptions["route_shared_context_command_tool"]
    assert "self-contained" in descriptions["route_shared_context_command_tool"]
    assert "@user-shared-context" not in joined
    checkpoint_description = descriptions["assist_checkpoint_tool"]
    checkpoint_schema = schemas["assist_checkpoint_tool"]
    checkpoint_properties = checkpoint_schema["properties"]
    semantic_properties = checkpoint_properties["semantic_admission"][
        "properties"
    ]
    consumption_properties = checkpoint_properties["consumption_request"][
        "properties"
    ]
    request_id_description = checkpoint_properties["request_id"]["description"]
    trigger_source_description = semantic_properties["trigger_source"][
        "description"
    ]
    dependencies_description = semantic_properties["context_dependencies"][
        "description"
    ]
    capabilities_description = consumption_properties["capabilities"][
        "description"
    ]
    output_use_description = consumption_properties["output_use"]["description"]
    mode_commands_description = consumption_properties["mode_commands"][
        "description"
    ]
    team_method_focus_description = consumption_properties[
        "team_method_focus"
    ]["description"]
    required_subjects_description = consumption_properties[
        "required_subjects"
    ]["description"]
    reported_conflicts_description = checkpoint_properties[
        "reported_conflicts"
    ]["description"]
    assert checkpoint_description.startswith(
        mcp_server._ASSIST_SEMANTIC_ADMISSION_FIRST_GUIDANCE
    )
    call_shape_start = checkpoint_description.index(
        "CALL SHAPE — assist_checkpoint.v6"
    )
    assert "call only when shared facts may help" in (
        checkpoint_description[:call_shape_start]
    )
    assert "status, progress, dependency, blocker" in (
        checkpoint_description[:call_shape_start]
    )
    assert "verification, or completion" in (
        checkpoint_description[:call_shape_start]
    )
    assert "Skip unrelated local development" in (
        checkpoint_description[:call_shape_start]
    )
    assert "before drawing governed conclusions" in checkpoint_description[:call_shape_start]
    assert "before claiming governed context unavailable" in (
        checkpoint_description[:call_shape_start]
    )
    assert "Read-only/no-business-change allows this" in (
        checkpoint_description[:call_shape_start]
    )
    assert "local receipts are operational" in checkpoint_description[:call_shape_start]
    assert "shared-context/tool veto only" in checkpoint_description[:call_shape_start]
    subject_classification = checkpoint_description.index(
        "BEFORE COPYING THE JSON EXAMPLE"
    )
    example_start = checkpoint_description.index(
        '{"schema":"assist_checkpoint.v6"'
    )
    dependency_tokens = checkpoint_description.index(
        "CLOSED context_dependencies TOKENS"
    )
    route4_first_plan = checkpoint_description.index(
        "ROUTE 4 READ-ONLY FIRST PLAN"
    )
    assert dependency_tokens < route4_first_plan < subject_classification
    assert subject_classification < example_start
    assert 'context_dependencies=["work_state"]' in checkpoint_description
    assert "First agent_window plan" in checkpoint_description
    assert "work_focus_selectors MUST be []" in checkpoint_description
    assert "exact Work titles stay in task_understanding" in (
        checkpoint_description
    )
    assert "never selectors" in checkpoint_description
    assert "authoritative_work_state" in checkpoint_description
    assert "acceptance_boundaries" in checkpoint_description
    assert "classify Design identity" in checkpoint_description
    assert "the first Checkpoint MUST use subject_mode=named" in (
        checkpoint_description
    )
    assert "one assist_required_subject.v1 per explicitly named object" in (
        checkpoint_description
    )
    assert "copy each identity_value verbatim" in checkpoint_description
    assert "verbatim inside task_understanding.goal" in checkpoint_description
    assert "subject_mode=broad with required_subjects=[]" in (
        checkpoint_description
    )
    assert "Only when no Design domain" in checkpoint_description
    assert "only that no-Design case, not a default for Design" in (
        checkpoint_description
    )
    assert "Never send subject_mode=none first" in checkpoint_description
    assert "corrective second Checkpoint" in checkpoint_description
    assert "classify before the one Checkpoint call" in checkpoint_description
    assert "已分享的方法" in checkpoint_description
    assert "exact shared method/card title" in (
        checkpoint_description
    )
    assert '"workspace_ref"' in checkpoint_description
    assert '"consumption_request"' in checkpoint_description
    assert '"conversation_coverage"' in checkpoint_description
    assert "every key" in checkpoint_description
    assert "never guess another schema name" in checkpoint_description
    assert "fall back to direct Route search/read tools" in (
        checkpoint_description
    )
    assert "known_evidence accepts closed evidence objects" in (
        checkpoint_description
    )
    assert "explicit_context_vetoes accepts only no_shared_context" in (
        checkpoint_description
    )
    assert "request not to read local code/documents" in (
        checkpoint_description
    )
    assert "later output that only applies the active Lens" in mode_commands_description
    assert (
        "uses checkpoint_type=replan, capabilities=[] and mode_commands=[]"
        in mode_commands_description
    )
    assert "Pause or close copies the latest non-empty Ticket" in mode_commands_description
    assert "uses checkpoint_type=replan, capabilities=[]" in mode_commands_description
    assert "checkpoint_type=replan" in mode_commands_description
    assert "Without that Ticket and active Mode" in mode_commands_description
    assert "watch_delta is only for rechecking" in mode_commands_description
    assert "reported_conflicts=[]" in reported_conflicts_description
    assert "attached to that exact current Design claim" in (
        reported_conflicts_description
    )
    assert "evidence_binding_refs" in reported_conflicts_description
    assert "same claim's detail_ref into " in (
        reported_conflicts_description
    )
    assert "not user-facing evidence" in reported_conflicts_description
    assert "at most two distinct Design Binding values" in reported_conflicts_description
    assert "application_views" not in checkpoint_description
    assert "copy authoritative_claim exactly" in reported_conflicts_description
    assert "raw code, diffs" in reported_conflicts_description
    assert "hidden reasoning" in reported_conflicts_description
    handbook_description = descriptions["consume_user_handbook_tool"]
    assert "not an Agent task-consumption entry" in handbook_description
    assert "must use assist_checkpoint_tool" in handbook_description
    assert "Never call this before Assist or as fallback" in (
        handbook_description
    )
    assert "never the entry for ordinary task reasoning" in descriptions[
        "search_user_handbook_tool"
    ]
    assert "must never be used to build or repair a Professional Lens" in (
        descriptions["read_user_handbook_card_tool"]
    )
    assert "included by default" in handbook_description
    assert "explicitly requires owner-confirmed wording" in (
        handbook_description
    )
    progress_description = descriptions["get_public_project_work_context_tool"]
    assert "Feature summaries" in progress_description
    assert "no progress observed" in progress_description
    assert "dependency waiting" in progress_description
    assert "page size from 1 through 20" in progress_description
    assert "never probe with 50 or 100" in progress_description
    assert "not a mandatory preflight" in progress_description
    assert "use assist_checkpoint_tool" in progress_description
    assert "do not reconstruct it by paging the ordinary Catalog" in (
        progress_description
    )
    assert "explicit request for the full Catalog" in progress_description
    exact_work_description = descriptions["read_public_project_work_item_tool"]
    assert "Do not re-read the same selector" in exact_work_description
    assert "already contains its exact Work Brief" in exact_work_description
    assert "Primary semantic admission MUST come first" in (
        checkpoint_description
    )
    assert "even when the user did not mention shared-context" in (
        checkpoint_description
    )
    assert "do not first conclude that no evidence exists" in (
        checkpoint_description
    )
    assert "ask the user to supply documents" in checkpoint_description
    assert "unless the request is self-contained" in checkpoint_description
    assert "provided-material-only" in checkpoint_description
    assert "no accessible governed evidence was obtained" in (
        checkpoint_description
    )
    assert "task_id=''" in checkpoint_description
    assert "local-only" in checkpoint_description
    assert "explicit @shared-context mention" in checkpoint_description
    assert "never proof" in checkpoint_description
    assert "interaction_guidance" in checkpoint_description
    assert "sole cross-Route delivery contract" in checkpoint_description
    assert "never forward the raw result" in checkpoint_description
    assert "silent intent" in checkpoint_description
    assert "normal answer to the user" in checkpoint_description
    assert "no fixed Route renderer" in checkpoint_description
    assert "A-vs-B comparison between distinct alternatives" in capabilities_description
    assert "same Assist task rechecks an earlier bound object" in capabilities_description
    assert "one follow-up rather than persistent monitoring" in checkpoint_description
    assert "already delivered conclusion into a plan" in checkpoint_description
    assert "is not a semantic replan" in checkpoint_description
    assert "lossless derivation" in checkpoint_description
    assert "implementation strategy" in checkpoint_description
    assert "perform normal semantic admission" in checkpoint_description
    assert "do not call a checkpoint, search, read, or watch_delta" in (
        checkpoint_description
    )
    assert "do not reconstruct a global proof by paging" in checkpoint_description
    assert "do not substitute local workspace documents" in checkpoint_description
    assert "Truth Manifests" in checkpoint_description
    assert "do not submit another checkpoint for the same failure" in (
        checkpoint_description
    )
    assert "notification_decision.message is already incorporated" in (
        checkpoint_description
    )
    assert (
        "semantic_admission.explicit_context_vetoes"
        in checkpoint_description
    )
    assert "explicitly requires using local materials" in checkpoint_description
    assert "forbids shared or external context" in checkpoint_description
    assert "avoid inspecting local code or documents" in checkpoint_description
    assert "requiring governed shared-context evidence" in (
        checkpoint_description
    )
    assert "keep explicit_context_vetoes empty" in checkpoint_description
    assert "opaque identity string" in checkpoint_description
    assert "subject_mode is the mandatory closed identity mode" in (
        required_subjects_description
    )
    assert "verbatim as an opaque identity string" in checkpoint_description
    assert "named subject of a why, how, or what-changed question" in (
        checkpoint_description
    )
    assert "not a decision, property, rule, rationale" in (
        required_subjects_description
    )
    assert "A is the required Design subject" in required_subjects_description
    assert "Quotation marks are a strong identity boundary but are not required" in (
        required_subjects_description
    )
    assert "the grammatical subject of why, how, or what-changed" in (
        required_subjects_description
    )
    assert "uses design_history alone" in checkpoint_description
    assert "smallest sufficient set" in dependencies_description
    assert "Use explain with output_use=explanation for ordinary" in (
        capabilities_description
    )
    assert "With team_methods, explain only to describe the method" in (
        capabilities_description
    )
    assert "method shapes generation, reordering, rewriting, or restructuring" in (
        capabilities_description
    )
    assert "generate_from with output_use=generation" in capabilities_description
    assert "including chat-only output" in (
        capabilities_description
    )
    assert "team_methods-shaped generation" in (
        output_use_description
    )
    assert "non-transforming facts, status, or method description" in (
        output_use_description
    )
    assert "Use several direct domains only for independent needs" in (
        dependencies_description
    )
    assert "globally unique opaque request_id" in request_id_description
    assert "Never derive it only from a date, task name, turn number" in (
        request_id_description
    )
    assert "never submit an empty first plan as hook_directive" in (
        trigger_source_description
    )
    assert "trigger_source exists only at semantic_admission.trigger_source" in (
        trigger_source_description
    )
    assert "never send a top-level trigger_source field" in trigger_source_description
    assert "A Route 4 entry/root" in dependencies_description
    assert "uses work_state alone" in dependencies_description
    assert "add project_rules only for a separately operative norm" in (
        dependencies_description
    )
    assert "explicit task-scoped state" in mode_commands_description
    assert "choose exactly one of explain, apply, review_against, or generate_from" in (
        mode_commands_description
    )
    assert "all are valid with mode_commands=[]" in mode_commands_description
    assert "not self-contained evidence" in mode_commands_description
    assert "named focus copied verbatim into the goal" in mode_commands_description
    assert "supplied material is the only allowed source" in mode_commands_description
    assert "exactly one gz#### member" in mode_commands_description
    assert "activate_lens, one activate command" in mode_commands_description
    assert "已分享的方法" in team_method_focus_description
    assert "stay broad even when quoted unless the user explicitly declares" in (
        team_method_focus_description
    )
    assert "non-empty compact retrieval_query" in (
        team_method_focus_description
    )
    assert "Exclude the member id, the request to use shared methods" in (
        team_method_focus_description
    )
    assert "named requires that exact formal title" in (
        team_method_focus_description
    )
    goal_description = checkpoint_properties["task_understanding"]["properties"][
        "goal"
    ]["description"]
    assert "Route-specific broad retrieval text belongs in" in goal_description
    assert "team_method_focus.retrieval_query" in goal_description
    assert "one-shot use leaves mode_commands empty" in mode_commands_description
    assert "review_against" in mode_commands_description
    assert "Do not announce activation before success" in mode_commands_description
    assert "state its boundary and close phrase once" in mode_commands_description
    assert "Reuse the returned Ticket without another activation" in (
        mode_commands_description
    )
    assert "do not claim a transition succeeded" in mode_commands_description
    # Detailed call/reuse/authority/Design rules belong to the Checkpoint
    # description/schema, not the cross-tool server preamble.
    assert "already delivered conclusion into a plan" in checkpoint_description
    assert "is not a semantic replan" in checkpoint_description
    assert "do not substitute local workspace documents" in checkpoint_description
    assert "Truth Manifests" in checkpoint_description
    assert "named subject of a why, how, or what-changed question" in (
        checkpoint_description
    )
    assert "uses design_history alone" in checkpoint_description
    assert "assist_checkpoint_tool is the sole normal Route 1-4 consumption entry" in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert "Never present local findings as that member's shared method" in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert "broad focus for a topic and named only for an exact user-supplied card title" in (
        MCP_SERVER_INSTRUCTIONS
    )
    admission_prefix = MCP_SERVER_INSTRUCTIONS.encode("utf-8")[:512]
    assert b"assist_checkpoint_tool is the sole normal Route 1-4 consumption entry" in (
        admission_prefix
    )
    assert b"at most once per real semantic milestone" in (
        admission_prefix
    )
    assert b"Stay silent for self-contained/general/mechanical/local work" in (
        admission_prefix
    )
    assert b"Hook/tool/@shared-context is a signal, never proof" in (
        admission_prefix
    )
    assert len(MCP_SERVER_INSTRUCTIONS.encode("utf-8")) <= 6 * 1024
    assert "Read-only/no-business-change constraints allow Assist" in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert "not governed or external mutation" in MCP_SERVER_INSTRUCTIONS
    assert mcp_server._ASSIST_CHECKPOINT_V6_CALL_SHAPE not in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert mcp_server._ASSIST_REQUEST_ID_AGENT_GUIDANCE not in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert mcp_server._ASSIST_TRIGGER_SOURCE_AGENT_GUIDANCE not in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert mcp_server._ASSIST_MODE_AGENT_GUIDANCE not in MCP_SERVER_INSTRUCTIONS
    assert "fresh formal completion check has no Ticket" in MCP_SERVER_INSTRUCTIONS
    assert "plan with completion_claims=[]" in MCP_SERVER_INSTRUCTIONS
    assert "immediately verify with the returned Ticket" in MCP_SERVER_INSTRUCTIONS
    assert "without another activation or Handbook search" in mode_commands_description
    assert request_id_description == mcp_server._ASSIST_REQUEST_ID_AGENT_GUIDANCE
    assert "UUID is recommended" in request_id_description
    assert "exact transport retry with an identical payload" in (
        request_id_description
    )
    workspace_description = checkpoint_schema["properties"]["workspace_ref"][
        "properties"
    ]["workspace_path"]["description"]
    assert "Required non-empty absolute path" in workspace_description
    assert "even when the user forbids reading local code" in workspace_description
    users_description = checkpoint_schema["properties"]["task_understanding"][
        "properties"
    ]["users"]["description"]
    assert "gz####" in users_description
    assert "团队" in users_description
    dependencies_description = checkpoint_schema["properties"][
        "semantic_admission"
    ]["properties"]["context_dependencies"]["description"]
    trigger_source_description = checkpoint_schema["properties"][
        "semantic_admission"
    ]["properties"]["trigger_source"]["description"]
    assert trigger_source_description == mcp_server._ASSIST_TRIGGER_SOURCE_AGENT_GUIDANCE
    assert "non-empty task_id" in trigger_source_description
    assert "use trigger_source=agent_window" in trigger_source_description
    assert "semantic_admission.trigger_source=agent_window" in (
        trigger_source_description
    )
    assert "not a generic team decision" in dependencies_description
    assert "smallest sufficient set" in dependencies_description
    assert "design_history covers current/prior choices" in dependencies_description
    assert "rationale and abandoned directions" in dependencies_description
    assert "A Route 4 entry/root" in dependencies_description
    assert "uses work_state alone" in dependencies_description
    assert "add project_rules only for a separately operative norm" in (
        dependencies_description
    )
    mode_commands_description = checkpoint_schema["properties"][
        "consumption_request"
    ]["properties"]["mode_commands"]["description"]
    assert mode_commands_description == mcp_server._ASSIST_MODE_AGENT_GUIDANCE
    assert "exactly one activate command" in mode_commands_description
    assert "explicit_user_request" in mode_commands_description
    assert "Pause or close" in mode_commands_description
    assert "capability, task_phase, and output_use are independent" in (
        mode_commands_description
    )
    assert "Apply an active Lens only when output_use is in allowed_uses" in (
        mode_commands_description
    )
    assert "broad and none can never mutate a Lens" in mode_commands_description
    assert "active_modes contains currently applicable Modes" in (
        mode_commands_description
    )
    assert "mode_updates is the typed receipt" in mode_commands_description
    assert "activated_for_future_use" in mode_commands_description
    assert "pending_delivery" in mode_commands_description
    assert "Fresh activation without a Ticket uses plan" in (
        mode_commands_description
    )
    assert "later output that only applies the active Lens" in (
        mode_commands_description
    )
    assert "Pause or close copies the latest non-empty Ticket" in (
        mode_commands_description
    )
    assert "uses checkpoint_type=replan, capabilities=[]" in (
        mode_commands_description
    )
    modules_description = checkpoint_schema["properties"]["task_understanding"][
        "properties"
    ]["modules"]["description"]
    features_description = checkpoint_schema["properties"]["task_understanding"][
        "properties"
    ]["features"]["description"]
    assert "copy the complete name verbatim" in modules_description
    assert "subject of a why, how, or what-changed question" in (
        modules_description
    )
    assert "never omit" in modules_description
    assert "Copy user-supplied names and terms verbatim" in features_description
    handbook_schema = schemas["consume_user_handbook_tool"]
    inferred_description = handbook_schema["properties"]["include_inferred"][
        "description"
    ]
    assert "Keep true for ordinary shared-material questions" in (
        inferred_description
    )


def test_assist_checkpoint_prompt_contract_is_bounded_and_single_sourced() -> None:
    checkpoint_description = tool_descriptions()["assist_checkpoint_tool"]
    checkpoint_schema = tool_schemas()["assist_checkpoint_tool"]
    encoded_schema = json.dumps(
        checkpoint_schema,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    assert len(checkpoint_description.encode("utf-8")) <= 13_000
    assert len(encoded_schema.encode("utf-8")) <= 33_000
    assert encoded_schema.count(mcp_server._ASSIST_REQUIRED_SUBJECT_GUIDANCE) == 1

    consumption_properties = checkpoint_schema["properties"][
        "consumption_request"
    ]["properties"]
    assert consumption_properties["required_subjects"]["description"] == (
        mcp_server._ASSIST_REQUIRED_SUBJECT_GUIDANCE
    )
    assert "description" not in consumption_properties["required_subjects"][
        "items"
    ]
    assert consumption_properties["subject_mode"]["description"] != (
        mcp_server._ASSIST_REQUIRED_SUBJECT_GUIDANCE
    )


def test_checkpoint_schema_error_names_every_missing_required_field() -> None:
    with pytest.raises(ValueError) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            {
                "request_id": "missing-shape",
                "checkpoint_type": "plan",
                "task_id": "",
                "task_generation": 0,
                "expected_task_revision": 0,
                "directive_nonce": "",
            },
        )

    message = str(captured.value)
    assert message.startswith(
        "mcp_tool_arguments_schema_invalid:assist_checkpoint_tool:"
        "root:required:missing="
    )
    missing = set(message.rsplit("missing=", 1)[1].split(","))
    assert missing == {
        "schema",
        "workspace_ref",
        "task_understanding",
        "planned_actions",
        "uncertainties",
        "known_evidence",
        "reported_conflicts",
        "context_needs",
        "semantic_admission",
        "consumption_request",
        "conversation_coverage",
        "completion_claims",
    }
    assert "missing-shape" not in message


@pytest.mark.parametrize(
    "arguments",
    (
        {"checkpoint_type": "plan"},
        {
            "checkpoint_type": "plan",
            "task": "private task text",
            "constraints": ["private constraint"],
        },
        {
            "checkpoint_type": "plan",
            "generate_from": "private source text",
            "output_use": "generation",
        },
    ),
)
def test_checkpoint_schema_gives_static_correction_for_shorthand_calls(
    arguments: dict[str, Any],
) -> None:
    with pytest.raises(ValueError) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    message = str(captured.value)
    assert "retry_with_complete_assist_checkpoint.v6_nested_input" in message
    assert "do_not_send_shorthand_or_tool_root_fields" in message
    assert "private task text" not in message
    assert "private constraint" not in message
    assert "private source text" not in message


def test_checkpoint_description_call_shape_is_a_valid_v6_request() -> None:
    arguments = _checkpoint_call_shape()

    mcp_server.validate_mcp_tool_arguments(
        "assist_checkpoint_tool",
        arguments,
    )
    assert arguments["schema"] == "assist_checkpoint.v6"
    assert arguments["consumption_request"]["subject_mode"] == "none"
    assert arguments["consumption_request"]["required_subjects"] == []
    assert set(arguments) == set(
        tool_schemas()["assist_checkpoint_tool"]["required"]
    )


@pytest.mark.parametrize(
    "dependency", ["shared_resources", "cross_window_history", "acceptance_boundary"]
)
def test_modifier_only_checkpoint_reports_actionable_error_before_sidecar(
    monkeypatch: pytest.MonkeyPatch, dependency: str
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["context_dependencies"] = [dependency]
    arguments["task_understanding"]["goal"] = "PRIVATE_USER_QUERY_MUST_NOT_LEAK"
    monkeypatch.setattr(
        mcp_server, "sidecar",
        lambda: pytest.fail("invalid semantic declaration must not reach Sidecar"),
    )

    with pytest.raises(ValueError, match="direct_domain_required") as captured:
        call_mcp_tool("assist_checkpoint_tool", arguments)

    assert "rules_skills_workflows_usage_guides_use_project_rules" in str(captured.value)
    assert "correct_once_with_new_request_id" in str(captured.value)
    assert "do_not_ask_user_to_choose_protocol_fields" in str(captured.value)
    assert arguments["task_understanding"]["goal"] not in str(captured.value)


@pytest.mark.parametrize("checkpoint_type", ("plan", "replan"))
def test_checkpoint_schema_requires_verify_for_completion_claims(
    checkpoint_type: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["checkpoint_type"] = checkpoint_type
    arguments["completion_claims"] = ["Implementation and tests are complete."]
    if checkpoint_type == "replan":
        arguments.update(
            {
                "task_id": "task_completion_1",
                "task_generation": 1,
                "expected_task_revision": 2,
                "directive_nonce": "nonce_completion_1",
            }
        )

    with pytest.raises(ValueError) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    message = str(captured.value)
    assert "completion_claims_require_checkpoint_type=verify" in message
    assert "Implementation and tests are complete" not in message


def test_checkpoint_schema_rejects_verify_without_completion_claims() -> None:
    arguments = _checkpoint_call_shape()
    arguments.update(
        {
            "checkpoint_type": "verify",
            "task_id": "task_verify_requires_claim",
            "task_generation": 1,
            "expected_task_revision": 2,
            "directive_nonce": "nonce_verify_requires_claim",
            "completion_claims": [],
        }
    )
    arguments["consumption_request"]["capabilities"] = ["verify_against"]
    arguments["consumption_request"]["output_use"] = "verification"

    with pytest.raises(
        ValueError,
        match="mcp_tool_arguments_schema_invalid:assist_checkpoint_tool",
    ):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    discovery_schema = tool_schemas(
        include_cross_field_conditions=True
    )["assist_checkpoint_tool"]
    verify_branch = next(
        branch
        for branch in discovery_schema["anyOf"]
        if branch["properties"]["checkpoint_type"].get("const") == "verify"
    )
    assert verify_branch["properties"]["completion_claims"]["minItems"] == 1


@pytest.mark.parametrize("checkpoint_type", ("plan", "replan"))
def test_checkpoint_schema_rejects_verify_capability_outside_verify(
    checkpoint_type: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["checkpoint_type"] = checkpoint_type
    arguments["consumption_request"]["capabilities"] = ["verify_against"]
    if checkpoint_type == "replan":
        arguments.update(
            {
                "task_id": "task_non_verify_capability",
                "task_generation": 1,
                "expected_task_revision": 2,
                "directive_nonce": "nonce_non_verify_capability",
            }
        )

    with pytest.raises(
        ValueError,
        match="mcp_tool_arguments_schema_invalid:assist_checkpoint_tool",
    ):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    non_verify_branch = next(
        branch
        for branch in tool_schemas(include_cross_field_conditions=True)[
            "assist_checkpoint_tool"
        ]["anyOf"]
        if "enum" in branch["properties"]["checkpoint_type"]
    )
    capability_gate = non_verify_branch["properties"]["consumption_request"][
        "properties"
    ]["capabilities"]
    assert capability_gate == {
        "not": {"contains": {"const": "verify_against"}}
    }


@pytest.mark.parametrize("users", ([], ["团队"], ["gz0777", "同事"]))
def test_team_methods_requires_concrete_member_id_and_rejects_collective_labels(
    users: list[str],
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["context_dependencies"] = ["team_methods"]
    arguments["task_understanding"]["users"] = users

    with pytest.raises(ValueError) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    message = str(captured.value)
    assert mcp_server._ASSIST_TEAM_METHODS_MEMBER_HINT in message
    # Validation diagnostics must not echo user-authored labels or request text.
    assert "团队" not in message
    assert "同事" not in message


def test_team_methods_accepts_concrete_member_id() -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["context_dependencies"] = ["team_methods"]
    arguments["task_understanding"]["users"] = ["gz0777"]
    arguments["consumption_request"]["team_method_focus"] = {
        "schema": "assist_team_method_focus.v3",
        "focus_mode": "broad",
        "identity_value": "",
        "retrieval_query": "Review checklist goal evidence fallback task scope",
    }

    mcp_server.validate_mcp_tool_arguments(
        "assist_checkpoint_tool",
        arguments,
    )


@pytest.mark.parametrize(
    "focus",
    (
        {
            "schema": "assist_team_method_focus.v2",
            "focus_mode": "broad",
            "identity_value": "",
            "retrieval_query": "Review checklist",
        },
        {
            "schema": "assist_team_method_focus.v3",
            "focus_mode": "broad",
            "identity_value": "",
            "retrieval_query": "",
        },
        {
            "schema": "assist_team_method_focus.v3",
            "focus_mode": "none",
            "identity_value": "",
            "retrieval_query": "Review checklist",
        },
        {
            "schema": "assist_team_method_focus.v3",
            "focus_mode": "named",
            "identity_value": "Prompt Boundary Review",
            "retrieval_query": "Review checklist",
        },
    ),
)
def test_team_method_focus_v3_rejects_ambiguous_retrieval_shapes(
    focus: dict[str, str],
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["context_dependencies"] = ["team_methods"]
    arguments["task_understanding"].update(
        {
            "goal": "Use Prompt Boundary Review with gz0777",
            "users": ["gz0777"],
        }
    )
    arguments["consumption_request"]["team_method_focus"] = focus

    with pytest.raises(ValueError, match="mcp_tool_arguments_schema_invalid"):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )


def test_assist_user_schema_declares_gz_member_id_pattern() -> None:
    users_schema = tool_schemas()["assist_checkpoint_tool"]["properties"][
        "task_understanding"
    ]["properties"]["users"]

    assert users_schema["items"]["pattern"] == mcp_server._ASSIST_MEMBER_ID_PATTERN


@pytest.mark.parametrize(
    ("checkpoint_type", "ticketed", "trigger_source"),
    (
        ("plan", False, "agent_window"),
        ("plan", True, "hook_directive"),
        ("replan", True, "agent_window"),
    ),
)
def test_checkpoint_schema_accepts_closed_plan_ticket_trigger_shapes(
    checkpoint_type: str,
    ticketed: bool,
    trigger_source: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["checkpoint_type"] = checkpoint_type
    arguments["semantic_admission"]["trigger_source"] = trigger_source
    if ticketed:
        arguments.update(
            {
                "task_id": "task_ticket_1",
                "task_generation": 1,
                "expected_task_revision": 2,
                "directive_nonce": "nonce_ticket_1",
            }
        )

    mcp_server.validate_mcp_tool_arguments(
        "assist_checkpoint_tool",
        arguments,
    )


@pytest.mark.parametrize(
    "dependency",
    ("authoritative_work_state", "acceptance_boundaries"),
)
def test_checkpoint_schema_rejects_context_dependency_synonyms(
    dependency: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["context_dependencies"] = [dependency]

    with pytest.raises(ValueError, match="mcp_tool_arguments_schema_invalid"):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )


def test_checkpoint_schema_rejects_string_work_focus_selector() -> None:
    arguments = _checkpoint_call_shape()
    arguments.update(
        {
            "checkpoint_type": "replan",
            "task_id": "task_work_focus_1",
            "task_generation": 1,
            "expected_task_revision": 2,
            "directive_nonce": "nonce_work_focus_1",
        }
    )
    arguments["consumption_request"]["work_focus_selectors"] = [
        "工作目录对象与生命周期模型"
    ]

    with pytest.raises(ValueError, match="mcp_tool_arguments_schema_invalid"):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )


def test_agent_window_first_plan_requires_empty_work_focus_selectors() -> None:
    focus = {
        "object_kind": "work_package",
        "object_id": "wp_5575bc865fcc385139eb",
    }
    arguments = _checkpoint_call_shape()
    arguments["consumption_request"]["work_focus_selectors"] = [focus]

    with pytest.raises(ValueError, match="mcp_tool_arguments_schema_invalid"):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    arguments.update(
        {
            "checkpoint_type": "replan",
            "task_id": "task_work_focus_2",
            "task_generation": 1,
            "expected_task_revision": 2,
            "directive_nonce": "nonce_work_focus_2",
        }
    )
    mcp_server.validate_mcp_tool_arguments(
        "assist_checkpoint_tool",
        arguments,
    )


@pytest.mark.parametrize(
    ("ticketed", "trigger_source"),
    (
        (True, "agent_window"),
        (False, "hook_directive"),
    ),
)
def test_checkpoint_schema_rejects_open_plan_ticket_trigger_shapes(
    ticketed: bool,
    trigger_source: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["trigger_source"] = trigger_source
    if ticketed:
        arguments.update(
            {
                "task_id": "task_ticket_1",
                "task_generation": 1,
                "expected_task_revision": 2,
                "directive_nonce": "nonce_ticket_1",
            }
        )

    with pytest.raises(ValueError, match="mcp_tool_arguments_schema_invalid"):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )


def test_checkpoint_schema_error_reports_all_safe_corrections_at_once() -> None:
    arguments = _checkpoint_call_shape()
    arguments["known_evidence"] = ["private free-text evidence"]
    arguments["semantic_admission"]["explicit_context_vetoes"] = [
        "private free-text constraint"
    ]

    with pytest.raises(ValueError) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    message = str(captured.value)
    assert "known_evidence.0:type:expected=object" in message
    assert (
        "semantic_admission.explicit_context_vetoes.0:enum:allowed="
        in message
    )
    assert "no_shared_context" in message
    assert "provided_material_only" in message
    assert "without_typed_evidence_use_known_evidence=[]" in message
    assert "do_not_invent_selectors_or_digests" in message
    assert "correct_once_do_not_repeat_unchanged_request" in message
    assert "private free-text" not in message


def test_checkpoint_runtime_rejects_string_evidence_before_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["known_evidence"] = [
        "private free-text evidence one",
        "private free-text evidence two",
    ]
    calls: list[dict[str, Any]] = []

    class RecordingSidecar:
        def assist_checkpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append(payload)
            return {"status": "ok"}

    monkeypatch.setattr(mcp_server, "sidecar", RecordingSidecar)
    server = build_mcp_server()

    rejected = asyncio.run(server.call_tool("assist_checkpoint_tool", arguments))
    assert rejected.is_error
    message = rejected.content[0].text
    assert "known_evidence.0:type:expected=object" in message
    assert "known_evidence.1:type:expected=object" in message
    assert "without_typed_evidence_use_known_evidence=[]" in message
    assert "private free-text" not in message
    assert calls == []
    assert len(arguments["known_evidence"]) == 2

    corrected = {**arguments, "known_evidence": []}
    result = asyncio.run(server.call_tool("assist_checkpoint_tool", corrected))
    assert json.loads(result.content[0].text)["status"] == "ok"
    assert len(calls) == 1
    assert calls[0]["known_evidence"] == []


def test_checkpoint_schema_rejects_removed_user_constraints_field() -> None:
    arguments = _checkpoint_call_shape()
    admission = arguments["semantic_admission"]
    admission["user_constraints"] = admission.pop("explicit_context_vetoes")

    with pytest.raises(ValueError, match="mcp_tool_arguments_schema_invalid"):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )


def _professional_lens_command(operation: str) -> dict[str, Any]:
    activating = operation == "activate"
    return {
        "operation": operation,
        "mode_kind": "professional_lens",
        "subject_user_id": "gz0777",
        "allowed_uses": ["review"] if activating else [],
        "activation_source": "explicit_user_request" if activating else "",
        "activation_evidence_ref": "turn:review" if activating else "",
    }


def _ticketed_checkpoint(arguments: dict[str, Any]) -> dict[str, Any]:
    arguments.update(
        {
            "checkpoint_type": "replan",
            "task_id": "task_lens_1",
            "task_generation": 1,
            "expected_task_revision": 2,
            "directive_nonce": "nonce_lens_1",
        }
    )
    arguments["semantic_admission"]["trigger_source"] = "hook_directive"
    return arguments


@pytest.mark.parametrize(
    "shape",
    (
        "one_shot",
        "fresh_activation",
        "ticket_activation",
        "active_reuse",
        "pause",
        "close",
    ),
)
def test_checkpoint_schema_accepts_only_closed_professional_lens_shapes(
    shape: str,
) -> None:
    arguments = _checkpoint_call_shape()
    if shape == "one_shot":
        arguments["semantic_admission"]["context_dependencies"] = [
            "team_methods"
        ]
        arguments["task_understanding"].update(
            {
                "goal": "Use the best method already shared by gz0777",
                "users": ["gz0777"],
            }
        )
        arguments["consumption_request"]["team_method_focus"] = {
            "schema": "assist_team_method_focus.v3",
            "focus_mode": "broad",
            "identity_value": "",
            "retrieval_query": "best method for a Review checklist",
        }
    elif shape == "fresh_activation":
        arguments["consumption_request"].update(
            {
                "capabilities": ["activate_lens"],
                "output_use": "review",
                "mode_commands": [_professional_lens_command("activate")],
            }
        )
    elif shape == "ticket_activation":
        _ticketed_checkpoint(arguments)
        arguments["consumption_request"].update(
            {
                "capabilities": ["activate_lens"],
                "output_use": "review",
                "mode_commands": [_professional_lens_command("activate")],
            }
        )
    elif shape == "active_reuse":
        _ticketed_checkpoint(arguments)
        arguments["consumption_request"].update(
            {
                "capabilities": [],
                "output_use": "review",
                "mode_commands": [],
            }
        )
    else:
        _ticketed_checkpoint(arguments)
        arguments["consumption_request"].update(
            {
                "capabilities": [],
                "output_use": "review",
                "mode_commands": [_professional_lens_command(shape)],
            }
        )

    if shape in {"fresh_activation", "ticket_activation", "pause", "close"}:
        arguments["task_understanding"].update(
            {
                "goal": "Use Prompt Boundary Review with gz0777",
                "users": ["gz0777"],
            }
        )
        arguments["consumption_request"]["team_method_focus"] = {
            "schema": "assist_team_method_focus.v3",
            "focus_mode": "named",
            "identity_value": "Prompt Boundary Review",
            "retrieval_query": "",
        }
    if shape in {"fresh_activation", "ticket_activation"}:
        arguments["semantic_admission"]["context_dependencies"] = [
            "team_methods"
        ]

    mcp_server.validate_mcp_tool_arguments(
        "assist_checkpoint_tool",
        arguments,
    )


@pytest.mark.parametrize(
    ("identity_value", "expected_validator"),
    (
        (" Prompt Boundary Review", "pattern"),
        ("Prompt Boundary Review ", "pattern"),
        ("Method\n", "runtimeLexical"),
        ("M\u0085X", "runtimeLexical"),
        ("M\u200bX", "runtimeLexical"),
    ),
)
def test_checkpoint_validator_rejects_runtime_invalid_named_focus_identity(
    identity_value: str,
    expected_validator: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["context_dependencies"] = [
        "team_methods"
    ]
    arguments["task_understanding"].update(
        {
            "goal": f"Use {identity_value} with gz0777",
            "users": ["gz0777"],
        }
    )
    arguments["consumption_request"].update(
        {
            "capabilities": ["activate_lens"],
            "output_use": "review",
            "mode_commands": [_professional_lens_command("activate")],
            "team_method_focus": {
                "schema": "assist_team_method_focus.v3",
                "focus_mode": "named",
                "identity_value": identity_value,
                "retrieval_query": "",
            },
        }
    )

    with pytest.raises(
        ValueError,
        match="mcp_tool_arguments_schema_invalid",
    ) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    message = str(captured.value)
    assert expected_validator in message
    assert identity_value not in message


@pytest.mark.parametrize(
    "identity_value",
    (
        "Prompt Boundary Review",
        "提示词优化三段法",
        "Method A / 评审 🧭",
    ),
)
def test_checkpoint_validator_accepts_runtime_valid_named_focus_identity(
    identity_value: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["semantic_admission"]["context_dependencies"] = [
        "team_methods"
    ]
    arguments["task_understanding"].update(
        {
            "goal": f"Use {identity_value} with gz0777",
            "users": ["gz0777"],
        }
    )
    arguments["consumption_request"].update(
        {
            "capabilities": ["activate_lens"],
            "output_use": "review",
            "mode_commands": [_professional_lens_command("activate")],
            "team_method_focus": {
                "schema": "assist_team_method_focus.v3",
                "focus_mode": "named",
                "identity_value": identity_value,
                "retrieval_query": "",
            },
        }
    )

    mcp_server.validate_mcp_tool_arguments(
        "assist_checkpoint_tool",
        arguments,
    )


@pytest.mark.parametrize(
    "shape",
    (
        "activate_without_command",
        "command_without_activate",
        "mixed_activation_capabilities",
        "transition_with_capability",
        "fresh_transition",
        "plan_transition_with_ticket",
        "invalid_subject",
    ),
)
def test_checkpoint_schema_rejects_ambiguous_professional_lens_shapes(
    shape: str,
) -> None:
    arguments = _checkpoint_call_shape()
    arguments["consumption_request"]["output_use"] = "review"
    if shape == "activate_without_command":
        arguments["consumption_request"]["capabilities"] = ["activate_lens"]
    elif shape == "command_without_activate":
        arguments["consumption_request"].update(
            {
                "capabilities": [],
                "mode_commands": [_professional_lens_command("activate")],
            }
        )
    elif shape == "mixed_activation_capabilities":
        arguments["consumption_request"].update(
            {
                "capabilities": ["activate_lens", "review_against"],
                "mode_commands": [_professional_lens_command("activate")],
            }
        )
    elif shape == "transition_with_capability":
        _ticketed_checkpoint(arguments)
        arguments["consumption_request"].update(
            {
                "capabilities": ["watch_delta"],
                "mode_commands": [_professional_lens_command("close")],
            }
        )
    elif shape == "fresh_transition":
        arguments["consumption_request"].update(
            {
                "capabilities": [],
                "mode_commands": [_professional_lens_command("close")],
            }
        )
    elif shape == "plan_transition_with_ticket":
        _ticketed_checkpoint(arguments)
        arguments["checkpoint_type"] = "plan"
        arguments["consumption_request"].update(
            {
                "capabilities": [],
                "mode_commands": [_professional_lens_command("pause")],
            }
        )
    else:
        arguments["consumption_request"].update(
            {
                "capabilities": ["activate_lens"],
                "mode_commands": [
                    {
                        **_professional_lens_command("activate"),
                        "subject_user_id": "private-member-value",
                    }
                ],
            }
        )

    with pytest.raises(ValueError, match="mcp_tool_arguments_schema_invalid"):
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )


def test_checkpoint_schema_error_safely_identifies_unexpected_fields() -> None:
    arguments = _checkpoint_call_shape()
    arguments["mode_commands"] = []
    arguments["semantic_admission"]["output_use"] = "private-output-value"
    arguments["task_understanding"]["context_needs"] = ["private-need"]
    malicious_key = "客户-secret-field"
    arguments[malicious_key] = "private-field-value"

    with pytest.raises(ValueError) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    message = str(captured.value)
    assert "root:additionalProperties:unexpected=" in message
    assert "mode_commands" in message
    assert "semantic_admission:additionalProperties:unexpected=output_use" in message
    assert "task_understanding:additionalProperties:unexpected=context_needs" in message
    assert "unexpected#" in message
    assert malicious_key not in message
    assert "private-output-value" not in message
    assert "private-need" not in message
    assert "private-field-value" not in message


def test_checkpoint_schema_error_reports_remaining_error_count() -> None:
    arguments = _checkpoint_call_shape()
    arguments["known_evidence"] = [{} for _ in range(20)]

    with pytest.raises(ValueError) as captured:
        mcp_server.validate_mcp_tool_arguments(
            "assist_checkpoint_tool",
            arguments,
        )

    assert "remaining_error_count=4" in str(captured.value)


def test_mcp_main_has_one_mcp_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[str] = []

    class RecordingMCPServer:
        def run(self) -> None:
            runs.append("stdio")

    monkeypatch.setattr(
        mcp_server,
        "build_mcp_server",
        lambda: RecordingMCPServer(),
    )

    mcp_server.main()

    assert runs == ["stdio"]
    assert not hasattr(mcp_server, "handle_json_rpc")
    assert not hasattr(mcp_server, "serve_json_rpc")


def test_mcp_exposes_cross_tool_semantic_admission_instructions() -> None:
    server = build_mcp_server()

    assert server.instructions == MCP_SERVER_INSTRUCTIONS
    first_screen = MCP_SERVER_INSTRUCTIONS[:512]
    assert "sole normal Route 1-4 consumption entry" in first_screen
    assert "at most once per real semantic milestone" in first_screen
    assert "self-contained/general/mechanical/local work" in first_screen
    assert "signal, never proof" in first_screen
    assert "provided-material-only" in first_screen
    assert "vetoes Assist" in first_screen
    assert "Read-only/no-business-change constraints allow Assist" in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert "not governed or external mutation" in MCP_SERVER_INSTRUCTIONS
    assert "Assist is the first tool/action" in MCP_SERVER_INSTRUCTIONS
    assert "generate_from + generation" in MCP_SERVER_INSTRUCTIONS
    assert "explain + explanation" in MCP_SERVER_INSTRUCTIONS
    assert "smallest sufficient independent domains" in MCP_SERVER_INSTRUCTIONS
    assert "opaque identity" in MCP_SERVER_INSTRUCTIONS
    assert "Route 4 dependency root, entry Work Package" in MCP_SERVER_INSTRUCTIONS
    assert "uses work_state only" in MCP_SERVER_INSTRUCTIONS
    assert "do not add project_rules" in MCP_SERVER_INSTRUCTIONS
    assert "no_progress_observed means only" in MCP_SERVER_INSTRUCTIONS
    assert "waiting_on_dependency is not a reported_blocker" in MCP_SERVER_INSTRUCTIONS
    assert "plan with completion_claims=[]" in MCP_SERVER_INSTRUCTIONS
    assert "immediately verify with the returned Ticket" in MCP_SERVER_INSTRUCTIONS
    assert "documented bootstrap is not a retry loop" in MCP_SERVER_INSTRUCTIONS
    assert "read-only answer or unexecuted plan is not verification" in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert "human conclusion, supporting facts, impact, and next step" in (
        MCP_SERVER_INSTRUCTIONS
    )
    assert "never forward raw payloads" in MCP_SERVER_INSTRUCTIONS
    assert "Silent suppresses only an extra context notice" in MCP_SERVER_INSTRUCTIONS
    assert "never the normal answer" in MCP_SERVER_INSTRUCTIONS
    assert "explicit task-scoped state" in MCP_SERVER_INSTRUCTIONS
    assert "never apply or auto-resume" in MCP_SERVER_INSTRUCTIONS
    assert "One-shot use creates no Mode" in MCP_SERVER_INSTRUCTIONS


def test_mcp_lists_and_calls_tools(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    listed = list_mcp_tools()
    called = call_mcp_tool(
        "ensure_workspace_ready_tool",
        {"workspace_path": str(project)},
    )
    tool_names = {item.name for item in listed}

    assert "setup_workspace_tool" in tool_names
    assert "setup_identity_tool" in tool_names
    assert "get_context_pack_tool" in tool_names
    assert "read_context_resource_tool" in tool_names
    assert "inspect_user_context_tool" in tool_names
    assert "run_context_trigger_tool" in tool_names
    assert listed
    assert called["status"] == "identity_required"
    flow = called["agent_setup_flow"]
    assert flow["mode"] == "agent_chat"
    assert flow["next_mcp_call"]["tool_name"] == "setup_workspace_tool"
    assert flow["next_mcp_call"]["arguments"]["user_id"] == "$USER_ID_FROM_CHAT"
    assert "命令行" in flow["purpose"] or "弹窗" in flow["fallback_only"]


def test_assist_checkpoint_wire_has_one_compact_text_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.server.mcpserver import Context
    from mcp.types import CallToolResult, TextContent

    expected = {
        "schema": "assist_checkpoint_result.v5",
        "status": "ok",
        "message": "紧凑结果",
        "items": [{"value": 1}],
    }

    def fixed_logged_tool_call(
        name: str,
        callback: Any,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        del callback, kwargs
        return {**expected, "tool_name": name}

    monkeypatch.setattr(
        mcp_server,
        "logged_tool_call",
        fixed_logged_tool_call,
    )
    server = build_mcp_server()
    listed = {item.name: item for item in list_mcp_tools(server=server)}
    arguments = _checkpoint_call_shape()
    arguments["request_id"] = "assist-wire-result"

    raw = asyncio.run(
        server._tool_manager.call_tool(  # noqa: SLF001
            "assist_checkpoint_tool",
            arguments,
            Context(mcp_server=server),
            convert_result=False,
        )
    )
    wire = asyncio.run(
        server.call_tool(
            "assist_checkpoint_tool",
            arguments,
        )
    )

    assert listed["assist_checkpoint_tool"].output_schema is None
    assert isinstance(wire, CallToolResult)
    assert wire.structured_content is None
    assert len(wire.content) == 1
    assert isinstance(wire.content[0], TextContent)
    assert json.loads(wire.content[0].text) == raw
    assert wire.content[0].text == json.dumps(
        raw,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    other_wire = asyncio.run(
        server.call_tool(
            "ensure_workspace_ready_tool",
            {"workspace_path": "C:/wire-test/project"},
        )
    )
    assert listed["ensure_workspace_ready_tool"].output_schema is not None
    assert isinstance(other_wire, CallToolResult)
    assert json.loads(other_wire.content[0].text) == other_wire.structured_content


def test_mcp_uses_package_version_and_explicit_tool_schemas() -> None:
    registry = tool_registry()
    server = build_mcp_server()
    schemas = {
        item.name: item.input_schema
        for item in list_mcp_tools(server=server)
    }

    assert server.version == __version__
    assert schemas["setup_workspace_tool"]["additionalProperties"] is False
    assert schemas["setup_identity_tool"]["additionalProperties"] is False
    assert schemas["setup_identity_tool"]["required"] == ["user_id"]
    assert "workspace_path" not in schemas["setup_identity_tool"]["properties"]
    assert "workspace_path" in schemas["setup_workspace_tool"]["properties"]
    assert schemas["get_context_pack_tool"]["additionalProperties"] is False
    assert schemas["get_context_pack_tool"]["properties"]["resource_ids"]["type"] == "array"
    assert schemas["read_context_resource_tool"]["additionalProperties"] is False
    assert "operation" in schemas["read_context_resource_tool"]["properties"]
    assert schemas["inspect_user_context_tool"]["required"] == ["target_user_id"]
    assert schemas["inspect_user_context_tool"]["properties"]["target_user_id"]["pattern"] == r"^gz[0-9]{4,5}$"
    assert "check_llm" in schemas["doctor_context_tool"]["properties"]
    assert "run_central_maintenance_tool" not in schemas
    assert "set_personal_permissions_tool" in schemas
    assert schemas["set_personal_permissions_tool"]["properties"]["preset"]["enum"] == [
        "unchanged",
        "default",
        "local_only",
        "strict_private",
        "team_sharing_off",
        "team_sharing_on",
    ]
    assert "confirmed_by_user" in schemas["set_personal_permissions_tool"]["properties"]
    assert schemas["run_context_trigger_tool"]["properties"]["event"]["enum"] == [
        "explicit_refresh",
        "service_reconcile",
    ]
    attention_fields = [
        "schema",
        "request_id",
        "task_id",
        "task_generation",
        "expected_task_revision",
        "directive_nonce",
        "operation",
        "delivery_mode",
        "allowed_notice_kinds",
        "notice_key",
        "control_source",
        "control_evidence_ref",
    ]
    attention_schema = schemas["assist_control_task_attention_tool"]
    assert attention_schema["additionalProperties"] is False
    assert list(attention_schema["properties"]) == attention_fields
    assert attention_schema["required"] == attention_fields
    assert list(
        inspect.signature(
            registry["assist_control_task_attention_tool"]
        ).parameters
    ) == attention_fields
    assert attention_schema["properties"]["schema"]["const"] == (
        "assist_task_attention_command.v1"
    )
    assert attention_schema["properties"]["control_source"]["enum"] == [
        "explicit_user_request"
    ]
    assert attention_schema["properties"]["operation"]["enum"] == [
        "dismiss_notice",
        "reset",
        "restore_notice",
        "set_policy",
    ]
    assert attention_schema["properties"]["delivery_mode"]["enum"] == [
        "",
        "allowlist",
        "critical_only",
        "standard",
    ]
    assert attention_schema["properties"]["allowed_notice_kinds"][
        "items"
    ]["enum"] == [
        "design_delta",
        "general_context_suggestion",
        "professional_lens",
        "project_context_delta",
        "work_delta",
    ]
    checkpoint_schema = schemas["assist_checkpoint_tool"]
    assert checkpoint_schema["properties"]["schema"]["const"] == (
        "assist_checkpoint.v6"
    )
    assert "allOf" not in checkpoint_schema
    assert "anyOf" not in checkpoint_schema
    full_checkpoint_schema = tool_schemas(
        include_cross_field_conditions=True
    )["assist_checkpoint_tool"]
    assert "allOf" in full_checkpoint_schema
    assert len(full_checkpoint_schema["anyOf"]) == 2
    checkpoint_id_pattern = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$"
    empty_or_checkpoint_id_pattern = (
        r"^(?:|[A-Za-z0-9][A-Za-z0-9._:-]{0,191})$"
    )
    assert checkpoint_schema["properties"]["request_id"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 192,
        "pattern": checkpoint_id_pattern,
        "description": (
            "Fresh global UUID for every changed request; reuse only for an "
            "identical transport retry."
        ),
    }
    for field in ("task_id", "directive_nonce"):
        assert checkpoint_schema["properties"][field]["maxLength"] == 192
        assert checkpoint_schema["properties"][field]["pattern"] == (
            empty_or_checkpoint_id_pattern
        )
    assert "reported_conflicts" in checkpoint_schema["required"]
    assert "semantic_admission" in checkpoint_schema["required"]
    semantic_admission = checkpoint_schema["properties"][
        "semantic_admission"
    ]
    assert semantic_admission["additionalProperties"] is False
    assert semantic_admission["required"] == [
        "trigger_source",
        "context_dependencies",
        "explicit_context_vetoes",
    ]
    assert semantic_admission["properties"]["trigger_source"]["enum"] == [
        "agent_window",
        "hook_directive",
    ]
    dependencies = semantic_admission["properties"]["context_dependencies"]
    assert dependencies["items"]["enum"] == [
        "design_history",
        "project_rules",
        "team_methods",
        "work_state",
    ]
    assert dependencies["description"] == (
        "Smallest independent enum set: project_rules, design_history, "
        "work_state, or team_methods."
    )
    assert "trigger_source" not in checkpoint_schema["properties"]
    assert semantic_admission["properties"]["explicit_context_vetoes"][
        "uniqueItems"
    ] is True
    constraint_description = semantic_admission["properties"][
        "explicit_context_vetoes"
    ]["description"]
    assert "Only explicit no_shared_context" in constraint_description
    assert "ordinary constraints are not vetoes" in constraint_description
    consumption_request = checkpoint_schema["properties"][
        "consumption_request"
    ]
    team_method_focus = consumption_request["properties"]["team_method_focus"]
    assert team_method_focus["properties"]["schema"]["const"] == (
        "assist_team_method_focus.v3"
    )
    assert "retrieval_query" in team_method_focus["required"]
    assert team_method_focus["properties"]["retrieval_query"]["maxLength"] == 512
    assert "subject_mode" in consumption_request["required"]
    assert consumption_request["properties"]["subject_mode"]["enum"] == [
        "none",
        "named",
        "broad",
    ]
    subject_mode_description = consumption_request["properties"][
        "subject_mode"
    ]["description"]
    assert subject_mode_description == (
        "none without Design, broad for Design discovery, named for explicit "
        "governed Design objects."
    )
    required_subjects = consumption_request["properties"]["required_subjects"]
    assert required_subjects["description"] == (
        "Every explicitly named governed Design object, preserved verbatim; [] "
        "for broad/none."
    )
    assert "description" not in required_subjects["items"]
    assert "output_use" in consumption_request["required"]
    output_use = consumption_request["properties"]["output_use"]
    assert output_use["enum"] == [
        "collaboration",
        "debug",
        "decision_support",
        "explanation",
        "generation",
        "implementation",
        "plan",
        "question_ordering",
        "review",
        "testing",
        "verification",
    ]
    assert "teammate-shaped artifact/checklist generation uses generation" in (
        output_use["description"]
    )
    mode_command = full_checkpoint_schema["properties"]["consumption_request"][
        "properties"
    ]["mode_commands"]["items"]
    assert mode_command["properties"]["mode_kind"]["enum"] == [
        "professional_lens"
    ]
    lens_subject = mode_command["allOf"][0]["then"]["properties"]
    assert lens_subject["subject_user_id"]["pattern"] == r"^gz[0-9]{4,5}$"
    lens_activate = mode_command["allOf"][1]["then"]["properties"]
    assert lens_activate["allowed_uses"]["items"]["enum"] == [
        "collaboration",
        "debug",
        "decision_support",
        "explanation",
        "generation",
        "implementation",
        "plan",
        "question_ordering",
        "review",
        "testing",
    ]
    assert lens_activate["allowed_uses"]["minItems"] == 1
    assert lens_activate["allowed_uses"]["uniqueItems"] is True
    assert lens_activate["activation_source"] == {
        "const": "explicit_user_request"
    }
    lens_transition = mode_command["allOf"][2]["then"]["properties"]
    assert lens_transition["allowed_uses"]["maxItems"] == 0
    assert lens_transition["activation_source"] == {"const": ""}
    assert lens_transition["activation_evidence_ref"] == {"const": ""}
    checkpoint_output_use_gate = full_checkpoint_schema["allOf"][0]
    assert checkpoint_output_use_gate["if"]["properties"][
        "checkpoint_type"
    ] == {"const": "verify"}
    assert checkpoint_output_use_gate["then"]["properties"][
        "consumption_request"
    ]["properties"]["output_use"] == {"const": "verification"}
    assert checkpoint_output_use_gate["then"]["properties"][
        "completion_claims"
    ] == {"minItems": 1}
    assert checkpoint_output_use_gate["else"]["properties"][
        "consumption_request"
    ]["properties"]["output_use"] == {
        "not": {"const": "verification"}
    }
    first_agent_window_plan_gate = full_checkpoint_schema["allOf"][1]
    assert first_agent_window_plan_gate["if"]["allOf"][0]["properties"][
        "checkpoint_type"
    ] == {"const": "plan"}
    assert first_agent_window_plan_gate["if"]["allOf"][1]["properties"][
        "semantic_admission"
    ]["properties"]["trigger_source"] == {"const": "agent_window"}
    first_plan_then = first_agent_window_plan_gate["then"]
    assert first_plan_then["properties"]["consumption_request"][
        "properties"
    ]["work_focus_selectors"] == {"const": []}
    assert "result_extent" in consumption_request["required"]
    result_extent = consumption_request["properties"]["result_extent"]
    assert result_extent["enum"] == ["bounded", "exhaustive"]
    assert result_extent["description"] == (
        "bounded unless every separate authorized matching object must be enumerated."
    )
    work_focus = consumption_request["properties"][
        "work_focus_selectors"
    ]
    assert "First Route 4 plan uses []" in work_focus["description"]
    assert "description" not in work_focus["items"]
    assert consumption_request["properties"]["capabilities"]["items"][
        "enum"
    ] == [
        "activate_lens",
        "apply",
        "compare",
        "explain",
        "generate_from",
        "review_against",
        "verify_against",
        "watch_delta",
    ]
    capabilities_description = consumption_request["properties"]["capabilities"][
        "description"
    ]
    assert "Minimal capability set" in capabilities_description
    assert "verify_against only with checkpoint_type=verify" in (
        capabilities_description
    )
    assert "limits" not in checkpoint_schema["properties"]
    assert "limits" not in checkpoint_schema["required"]
    reported_conflicts = checkpoint_schema["properties"][
        "reported_conflicts"
    ]
    assert reported_conflicts["type"] == "array"
    assert reported_conflicts["maxItems"] == 16
    assert "never code, diffs, chat, or hidden reasoning" in reported_conflicts[
        "description"
    ]
    assert reported_conflicts["items"]["additionalProperties"] is False
    assert reported_conflicts["items"]["properties"]["conflict_type"] == {
        "const": "code_vs_official_design"
    }
    assert reported_conflicts["items"]["properties"]["current_fact"][
        "additionalProperties"
    ] is False
    assert "description" not in schemas["create_public_project_view_tool"][
        "properties"
    ]["workspace_path"]
    assert "kwargs" not in schemas["create_public_project_view_tool"]["properties"]
    for name, callback in registry.items():
        parameters = inspect.signature(callback).parameters
        assert "ctx_home" not in parameters, name
        assert "team_home" not in parameters, name
    for name, schema in schemas.items():
        object_schemas = [schema] if "properties" in schema else schema["oneOf"]
        for object_schema in object_schemas:
            assert "ctx_home" not in object_schema["properties"], name
            assert "team_home" not in object_schema["properties"], name


def test_mcp_uses_the_authoritative_closed_input_schemas_and_validates_raw_arguments() -> None:
    async def inspect_runtime() -> None:
        server = build_mcp_server()
        runtime_schemas = {
            tool.name: tool.input_schema for tool in await server.list_tools()
        }
        assert runtime_schemas == tool_discovery_schemas()
        assert "allOf" not in runtime_schemas["assist_checkpoint_tool"]

        progress_names = {
            "get_public_project_work_context_tool",
            "read_public_project_work_item_tool",
            "apply_public_project_work_catalog_tool",
            "submit_public_project_work_contribution_tool",
            "submit_public_project_work_verification_tool",
            "set_public_project_work_participation_tool",
        }

        def assert_portable_progress_schema(
            node: dict[str, Any], path: str
        ) -> None:
            for keyword in ("oneOf", "allOf", "anyOf", "if", "then"):
                assert keyword not in node, (path, keyword)
            if node.get("type") == "object":
                assert isinstance(node.get("properties"), dict), path
                assert node.get("additionalProperties") is False, path
            if node.get("type") == "array":
                item_schema = node.get("items")
                assert isinstance(item_schema, dict), path
                assert "type" in item_schema, path
            for key, value in node.items():
                if isinstance(value, dict):
                    assert_portable_progress_schema(value, f"{path}.{key}")
                elif isinstance(value, list):
                    for index, item in enumerate(value):
                        if isinstance(item, dict):
                            assert_portable_progress_schema(
                                item, f"{path}.{key}[{index}]"
                            )

        for name in progress_names:
            assert_portable_progress_schema(runtime_schemas[name], name)

        component_schema = runtime_schemas[
            "resolve_user_handbook_step_components_tool"
        ]
        assert len(component_schema["oneOf"]) == 5
        assert all(
            branch["additionalProperties"] is False
            for branch in component_schema["oneOf"]
        )
        line_branch = next(
            branch
            for branch in component_schema["oneOf"]
            if branch["properties"]["operation"]["const"] == "line_range"
        )
        assert line_branch["properties"]["line_count"]["maximum"] == 500

        manage_schema = runtime_schemas["manage_user_knowledge_tool"]
        draft_schema = manage_schema["properties"]["draft_card"]
        assert draft_schema["additionalProperties"] is False
        assert draft_schema["properties"]["method_components"]["items"][
            "additionalProperties"
        ] is False
        assert all(
            branch["additionalProperties"] is False
            for branch in manage_schema["properties"]["component_control"][
                "oneOf"
            ]
        )

        resolver = server._tool_manager.get_tool(  # noqa: SLF001
            "resolve_user_handbook_step_components_tool"
        )
        assert resolver is not None
        common = {
            "canonical_resource_id": "generated_user_card",
            "exact_revision": 1,
            "expected_content_hash": "sha256:" + "0" * 64,
            "step_key": "learn",
        }
        invalid_resolver_arguments = [
            {**common, "operation": "summary", "query": "cross-field"},
            {
                **common,
                "operation": "line_range",
                "start_line": 1,
                "line_count": 501,
            },
        ]
        for arguments in invalid_resolver_arguments:
            with pytest.raises(
                ValueError,
                match="mcp_tool_arguments_schema_invalid",
            ):
                await resolver.run(arguments)

        owner_control = server._tool_manager.get_tool(  # noqa: SLF001
            "manage_user_knowledge_tool"
        )
        assert owner_control is not None
        invalid_owner_arguments = [
            {
                "command_id": "closed-draft",
                "operation": "teach",
                "draft_card": {"unexpected": "must-not-pass"},
            },
            {
                "command_id": "closed-method-component",
                "operation": "teach",
                "draft_card": {
                    "method_components": [
                        {
                            "step_key": "learn",
                            "component_slot_key": "workflow",
                            "component_role": "execution_workflow",
                            "component_kind": "workflow",
                            "requiredness": "required",
                            "purpose": "execute",
                            "input_contract": "plan",
                            "output_contract": "notes",
                            "quality_contract": "verified",
                            "substitution_contract": "stop",
                            "content_strategy": "local_only",
                            "unexpected": "must-not-pass",
                        }
                    ]
                },
            },
            {
                "command_id": "closed-component-control",
                "operation": "bind_component",
                "component_control": {
                    "component_ref_id": "component-a",
                    "local_artifact_id": "local-a",
                    "local_binding_id": "binding-a",
                    "expected_local_artifact_record_revision": 1,
                    "expected_component_contract_hash": "sha256:" + "1" * 64,
                    "expected_full_content_digest": "sha256:" + "2" * 64,
                    "content_strategy": "owner_read_through",
                    "unexpected": "must-not-pass",
                },
            },
        ]
        for arguments in invalid_owner_arguments:
            with pytest.raises(
                ValueError,
                match="mcp_tool_arguments_schema_invalid",
            ):
                await owner_control.run(arguments)

        attention_control = server._tool_manager.get_tool(  # noqa: SLF001
            "assist_control_task_attention_tool"
        )
        assert attention_control is not None
        attention_arguments = {
            "schema": "assist_task_attention_command.v1",
            "request_id": "attention_request_1",
            "task_id": "task_1",
            "task_generation": 1,
            "expected_task_revision": 3,
            "directive_nonce": "attention_nonce_1",
            "operation": "set_policy",
            "delivery_mode": "critical_only",
            "allowed_notice_kinds": [],
            "notice_key": "",
            "control_source": "explicit_user_request",
            "control_evidence_ref": "message:user-turn-7",
        }
        with pytest.raises(
            ValueError,
            match="mcp_tool_arguments_schema_invalid",
        ):
            await attention_control.run(
                {**attention_arguments, "legacy_mute": True}
            )
        with pytest.raises(
            ValueError,
            match="mcp_tool_arguments_schema_invalid",
        ):
            await attention_control.run(
                {**attention_arguments, "control_source": "agent_inference"}
            )

    asyncio.run(inspect_runtime())


def test_mcp_long_context_trigger_does_not_block_other_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_trigger(
        event: str = "explicit_refresh",
        workspace_path: str = ".",
        all_workspaces: bool = False,
        min_interval_seconds: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        del event, workspace_path, all_workspaces, min_interval_seconds, force
        started.set()
        release.wait(timeout=2)
        return {"status": "ok"}

    def quick_doctor(
        workspace_path: str = ".",
        check_llm: bool = False,
    ) -> dict[str, Any]:
        del workspace_path, check_llm
        return {"status": "ok", "checks": []}

    monkeypatch.setattr(mcp_server, "run_context_trigger", slow_trigger)
    monkeypatch.setattr(mcp_server, "doctor_context", quick_doctor)

    async def exercise() -> None:
        server = build_mcp_server()
        trigger = server._tool_manager.get_tool(  # noqa: SLF001
            "run_context_trigger_tool"
        )
        doctor = server._tool_manager.get_tool(  # noqa: SLF001
            "doctor_context_tool"
        )
        assert trigger is not None
        assert doctor is not None
        trigger_task = asyncio.create_task(
            trigger.run(
                {
                    "event": "explicit_refresh",
                    "workspace_path": ".",
                    "all_workspaces": False,
                    "force": True,
                }
            )
        )
        try:
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.005)
            assert started.is_set()
            doctor_started = time.monotonic()
            doctor_result = await asyncio.wait_for(
                doctor.run({"workspace_path": ".", "check_llm": False}),
                timeout=0.25,
            )
            assert doctor_result["status"] == "ok"
            assert time.monotonic() - doctor_started < 0.25
            trigger_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await trigger_task
        finally:
            release.set()

    asyncio.run(exercise())


def test_all_mcp_tools_have_actionable_descriptions_and_parameter_guidance() -> None:
    registry = tool_registry()
    descriptions = tool_discovery_descriptions()
    schemas = {
        item.name: item.input_schema for item in list_mcp_tools()
    }

    assert len(registry) == 47
    assert set(descriptions) == set(registry)
    assert set(schemas) == set(registry)
    for name, description in descriptions.items():
        assert len(description) > 100, name
        assert len(description) <= 4_500, name
    for name, schema in schemas.items():
        object_schemas = [schema] if "properties" in schema else schema["oneOf"]
        for object_schema in object_schemas:
            assert object_schema["additionalProperties"] is False
            assert "kwargs" not in object_schema["properties"]
    assert schemas["read_context_resource_tool"]["properties"]["operation"]["enum"] == ["summary", "search", "line_range", "full_text"]
    assert schemas["get_context_pack_tool"]["properties"]["load_mode"]["enum"] == ["summary", "full_text"]
    assert schemas["submit_context_resource_tool"]["properties"]["visibility"]["enum"] == ["team", "project"]
    assert schemas["set_personal_permissions_tool"]["properties"]["preset"]["enum"]
    assert schemas["run_context_trigger_tool"]["properties"]["event"]["enum"]
    attention_description = descriptions[
        "assist_control_task_attention_tool"
    ]
    for phrase in (
        "这个任务先别主动提示",
        "critical_only",
        "只在设计变化时告诉我",
        "allowlist",
        "design_delta",
        "恢复正常提示",
        "standard",
        "reset",
        "忽略这条建议",
        "dismiss_notice",
        "exact notice_key",
    ):
        assert phrase in attention_description
    progress_names = {
        "get_public_project_work_context_tool",
        "read_public_project_work_item_tool",
        "apply_public_project_work_catalog_tool",
        "submit_public_project_work_contribution_tool",
        "submit_public_project_work_verification_tool",
        "set_public_project_work_participation_tool",
    }
    assert progress_names.issubset(schemas)
    progress_context = schemas["get_public_project_work_context_tool"]
    assert progress_context["properties"]["limit"]["maximum"] == 20
    checkpoint_schema = schemas["assist_checkpoint_tool"]
    output_target = checkpoint_schema["properties"]["consumption_request"][
        "properties"
    ]["output_target"]
    assert output_target["maxLength"] == 256
    assert "delivery objective" in output_target["description"]
    assert progress_context["properties"][
        "include_composer_source_handles"
    ]["default"] is False
    assert progress_context["properties"]["cursor"]["required"] == [
        "schema",
        "query_digest",
        "query_view_generation",
        "next_offset",
        "page_size",
        "seal",
    ]
    assert progress_context["properties"]["cursor"]["properties"][
        "page_size"
    ]["maximum"] == 20
    assert "submit_public_project_work_observation_tool" not in schemas
    assert "progress_participation" not in schemas[
        "set_personal_permissions_tool"
    ]["properties"]
    for name in progress_names:
        assert schemas[name]["type"] == "object"
        assert schemas[name]["additionalProperties"] is False
        serialized = json.dumps(schemas[name], ensure_ascii=False)
        for keyword in ('"oneOf"', '"allOf"', '"anyOf"', '"if"', '"then"'):
            assert keyword not in serialized, (name, keyword)
    catalog_schema = schemas["apply_public_project_work_catalog_tool"]
    assert catalog_schema["properties"]["feature_creates"]["items"][
        "required"
    ] == ["client_ref", "title", "goal_and_boundary"]
    assert catalog_schema["properties"]["work_package_creates"]["items"][
        "required"
    ] == [
        "client_ref",
        "parent_feature_ref",
        "title",
        "goal_and_boundary",
        "primary_owner_user_id",
    ]
    assert schemas["confirm_background_recovery_tool"]["required"] == [
        "workspace_path",
        "reason",
        "expected_generation",
    ]
    assert schemas["confirm_background_recovery_tool"]["properties"][
        "guard_kind"
    ]["enum"] == ["", "operation_liveness_unknown"]
    assert schemas["get_background_recovery_status_tool"]["required"] == [
        "recovery_id"
    ]
    assert schemas["search_user_handbook_tool"]["required"] == []
    assert schemas["read_user_handbook_card_tool"]["required"] == [
        "handbook_read_selector"
    ]
    assert "requester" not in schemas["search_user_handbook_tool"]["properties"]
    assert "requester" not in schemas["read_user_handbook_card_tool"]["properties"]
    component_schema = schemas["resolve_user_handbook_step_components_tool"]
    assert len(component_schema["oneOf"]) == 5
    assert {
        branch["properties"]["operation"]["const"]
        for branch in component_schema["oneOf"]
    } == {"availability", "summary", "search", "line_range", "full_text"}
    assert all("operation" in branch["required"] for branch in component_schema["oneOf"])
    assert all("load_content" not in branch["properties"] for branch in component_schema["oneOf"])
    design_member_schema = schemas["resolve_design_artifact_member_tool"]
    assert design_member_schema["required"] == [
        "parent_exact_selector",
        "member_canonical_view_id",
        "operation",
    ]
    assert design_member_schema["properties"]["operation"]["enum"] == [
        "availability",
        "summary",
        "search",
        "line_range",
        "full_text",
    ]
    assert design_member_schema["properties"]["parent_exact_selector"][
        "properties"
    ]["plane"]["enum"] == ["generated"]
    assert "not" in descriptions["set_personal_permissions_tool"] or "never" in descriptions["set_personal_permissions_tool"]
    assert schemas["manage_artifact_commands_tool"]["properties"]["action"]["enum"] == [
        "list_pending",
        "list_reviews",
        "accept_review",
        "reject_review",
        "withdraw",
        "cancel",
    ]
    assert schemas["manage_artifact_commands_tool"]["required"] == ["action"]
    assert "explicit shared-context trigger" in descriptions["run_context_trigger_tool"]
    assert "business workspace" in descriptions["route_shared_context_command_tool"]


def test_discovery_metadata_is_shape_equivalent_and_bounded_for_codex() -> None:
    full_descriptions = tool_descriptions()
    full_schemas = tool_schemas()
    discovery_descriptions = tool_discovery_descriptions()
    discovery_schemas = tool_discovery_schemas()
    enabled = CONSUMER_MCP_TOOL_NAMES

    def without_descriptions(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: without_descriptions(item)
                for key, item in value.items()
                if key != "description"
            }
        if isinstance(value, list):
            return [without_descriptions(item) for item in value]
        return value

    def encoded_size(value: Any) -> int:
        rendered = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        )
        return len(rendered.encode("utf-8"))

    assert set(discovery_descriptions) == set(full_descriptions)
    assert set(discovery_schemas) == set(full_schemas)
    for name in full_schemas:
        assert without_descriptions(discovery_schemas[name]) == (
            without_descriptions(full_schemas[name])
        ), name

    full_schema_bytes = sum(encoded_size(value) for value in full_schemas.values())
    discovery_schema_bytes = sum(
        encoded_size(value) for value in discovery_schemas.values()
    )
    full_description_bytes = sum(
        encoded_size(value) for value in full_descriptions.values()
    )
    discovery_description_bytes = sum(
        encoded_size(value) for value in discovery_descriptions.values()
    )
    consumer_surface_bytes = encoded_size(MCP_SERVER_INSTRUCTIONS) + sum(
        encoded_size(discovery_descriptions[name])
        + encoded_size(discovery_schemas[name])
        for name in enabled
    )
    full_reference_bytes = encoded_size(MCP_SERVER_INSTRUCTIONS) + (
        full_schema_bytes + full_description_bytes
    )

    assert len(full_schemas) == 47
    assert len(enabled) == 31
    assert full_schema_bytes >= 165_000
    assert discovery_schema_bytes <= 105_000
    assert discovery_description_bytes < full_description_bytes
    assert len(MCP_SERVER_INSTRUCTIONS.encode("utf-8")) <= 4_500
    assert consumer_surface_bytes <= 108_000
    assert consumer_surface_bytes * 2 < full_reference_bytes


def test_consumer_tool_surface_is_complete_for_product_consumption() -> None:
    registry = set(tool_registry())
    enabled = set(CONSUMER_MCP_TOOL_NAMES)

    assert len(enabled) == len(CONSUMER_MCP_TOOL_NAMES) == 31
    assert enabled <= registry
    assert {
        "route_shared_context_command_tool",
        "assist_checkpoint_tool",
        "assist_control_task_attention_tool",
        "recommend_context_resources_tool",
        "read_context_resource_tool",
        "resolve_design_artifact_member_tool",
        "search_user_handbook_tool",
        "create_work_intent_tool",
        "handoff_work_intent_tool",
        "read_work_intent_tool",
        "list_work_intents_tool",
        "manage_user_knowledge_tool",
        "assist_collect_work_catalog_sources_tool",
        "assist_compose_work_catalog_tool",
        "get_public_project_work_context_tool",
        "read_public_project_work_item_tool",
        "apply_public_project_work_catalog_tool",
        "submit_public_project_work_contribution_tool",
        "submit_public_project_work_verification_tool",
        "set_public_project_work_participation_tool",
    } <= enabled
    assert {
        "consume_user_handbook_tool",
        "run_context_trigger_tool",
        "confirm_background_recovery_tool",
        "set_project_maintainers_tool",
        "set_project_members_tool",
        "set_project_access_tool",
    }.isdisjoint(enabled)


def test_server_surface_defaults_to_consumer_and_requires_explicit_all_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MCP_SURFACE_ENV, raising=False)

    assert resolve_mcp_surface() == MCP_SURFACE_CONSUMER
    consumer_tools = list_mcp_tools(server=build_mcp_server())
    assert [tool.name for tool in consumer_tools] == list(CONSUMER_MCP_TOOL_NAMES)
    descriptions = tool_discovery_descriptions()
    schemas = tool_discovery_schemas()
    annotations = tool_annotation_hints()
    for tool in consumer_tools:
        assert tool.description == descriptions[tool.name]
        assert tool.input_schema == schemas[tool.name]
        if annotations[tool.name]:
            assert tool.annotations is not None
        else:
            assert tool.annotations is None

    all_tools = list_mcp_tools(
        server=build_mcp_server(surface=MCP_SURFACE_ALL)
    )
    assert len(all_tools) == len(tool_registry()) == 47
    assert "set_project_maintainers_tool" in {tool.name for tool in all_tools}

    monkeypatch.setenv(MCP_SURFACE_ENV, "legacy-default")
    with pytest.raises(ValueError, match="invalid_mcp_surface:legacy-default"):
        build_mcp_server()


def test_discovery_metadata_keeps_admission_delivery_verify_and_lens_rules() -> None:
    description = tool_discovery_descriptions()["assist_checkpoint_tool"]
    schema = tool_discovery_schemas()["assist_checkpoint_tool"]
    semantic = schema["properties"]["semantic_admission"]["properties"]
    consumption = schema["properties"]["consumption_request"]["properties"]

    assert "at most once per real semantic milestone" in description
    assert "Skip self-contained/general/mechanical/local work" in description
    assert "Never fall back to direct Route tools" in description
    assert "plan and completion_claims=[]" in description
    assert "immediately verifies with that Ticket" in description
    assert "do not loop" in description
    assert "Professional Lens transition requires an explicit user request" in description
    assert "never auto-resume or impersonate" in description
    assert "human conclusion, supporting facts, impact, and next step" in description
    assert "never dump raw payloads" in description
    assert "never the user's answer" in description
    assert "Keep known_evidence=[]" in description
    assert "correct the reported fields once" in description
    assert "never repeat the unchanged invalid call" in description
    assert "On assist_workspace_not_enabled, stop repeating" in description
    assert "never auto-enable it" in description
    evidence = schema["properties"]["known_evidence"]
    assert evidence["items"]["type"] == "object"
    assert "never strings" in evidence["description"]
    for field in evidence["items"]["required"]:
        assert field in evidence["description"]
    assert "Smallest independent enum set" in semantic[
        "context_dependencies"
    ]["description"]
    assert "ordinary constraints are not vetoes" in semantic[
        "explicit_context_vetoes"
    ]["description"]
    assert "Empty for one-shot use" in consumption["mode_commands"]["description"]
    assert "Fresh check without Ticket" in schema["properties"][
        "completion_claims"
    ]["description"]


def test_assist_descriptions_preserve_normal_development_when_shared_context_fails() -> None:
    descriptions = (
        MCP_SERVER_INSTRUCTIONS,
        tool_descriptions()["assist_checkpoint_tool"],
        tool_discovery_descriptions()["assist_checkpoint_tool"],
    )
    for description in descriptions:
        assert "Shared context is not a development approval gate" in description
        assert "no match, error, timeout or workspace-not-enabled" in description
        assert (
            "continue already-authorized local reading, coding and testing without asking again"
            in description
        )
        assert "never invent missing shared facts or formal completion" in description.lower()
        assert "before any shell command, local workspace read, or Git action" not in description
    assert "Ordinary local development does not require an Assist completion check" in (
        MCP_SERVER_INSTRUCTIONS
    )


def test_tool_annotations_are_conservative_complete_and_advertised() -> None:
    registry = tool_registry()
    hints = tool_annotation_hints()
    listed = {item.name: item for item in list_mcp_tools()}

    assert set(hints) == set(registry) == set(listed)
    assert hints["ensure_workspace_ready_tool"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
    }
    assert listed["ensure_workspace_ready_tool"].annotations.read_only_hint is True
    assert listed["read_context_resource_tool"].annotations.read_only_hint is True
    assert hints["assist_checkpoint_tool"] == {}
    assert listed["assist_checkpoint_tool"].annotations is None
    assert hints["assist_compose_work_catalog_tool"] == {}
    assert listed["assist_compose_work_catalog_tool"].annotations is None
    assert hints["manage_user_knowledge_tool"] == {}
    assert listed["manage_user_knowledge_tool"].annotations is None
    assert hints["revoke_context_resource_tool"] == {
        "readOnlyHint": False,
        "destructiveHint": True,
    }
    assert listed["revoke_context_resource_tool"].annotations.destructive_hint is True


def test_artifact_command_control_rejects_unknown_or_ambiguous_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context.mcp.server import manage_artifact_commands

    def must_not_construct_sidecar():
        raise AssertionError("invalid control input reached sidecar")

    monkeypatch.setattr(
        "shared_context.mcp.server.sidecar",
        must_not_construct_sidecar,
    )

    assert manage_artifact_commands("typo_cancel") == {
        "status": "invalid_request",
        "reason": "artifact_command_control_action_invalid",
    }
    assert manage_artifact_commands(
        "list_reviews",
        command_id="cmd-must-not-be-used",
    ) == {
        "status": "invalid_request",
        "reason": "artifact_command_list_mutation_fields_forbidden",
    }
    assert manage_artifact_commands(
        "cancel",
        command_id="cmd-a",
        expected_status_cursor=3,
        cursor=1,
    ) == {
        "status": "invalid_request",
        "reason": "artifact_command_mutation_pagination_fields_forbidden",
    }


def test_mcp_process_reuses_one_sidecar_composition_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[object] = []

    class FakeSidecar:
        def refresh_identity_binding(self) -> None:
            return None

    def build_sidecar(*_args: object) -> FakeSidecar:
        time.sleep(0.02)
        instance = FakeSidecar()
        created.append(instance)
        return instance

    mcp_server._sidecar_for_runtime_roots.cache_clear()
    monkeypatch.setattr(mcp_server, "LocalSidecar", build_sidecar)
    barrier = threading.Barrier(8)
    resolved: list[FakeSidecar] = []

    def resolve_sidecar() -> None:
        barrier.wait()
        resolved.append(mcp_server.sidecar())

    threads = [threading.Thread(target=resolve_sidecar) for _ in range(8)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        first = resolved[0]
        second = mcp_server.sidecar()
    finally:
        mcp_server._sidecar_for_runtime_roots.cache_clear()

    assert all(not thread.is_alive() for thread in threads)
    assert len(resolved) == 8
    assert all(instance is first for instance in resolved)
    assert first is second
    assert created == [first]


def test_explicit_checkpoint_uses_enabled_workspace_record_as_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enabled_path = "D:/enabled/project"

    class Workspace:
        workspace_id = "workspace-authoritative"
        root_path = enabled_path

    class Identity:
        user_id = "gz1270"
        local_device_id = "device-authoritative"
        team_id = "team-authoritative"

    class State:
        def find_enabled_hook_workspace(self, workspace_path: str) -> Any:
            return Workspace() if workspace_path == enabled_path else None

        def get_identity(self) -> Any:
            return Identity()

    class Scope:
        subject_id = "project-authoritative"

    class ScopeDirectory:
        def resolve_workspace_project_scope(
            self, principal: Any, workspace_id: str
        ) -> Any:
            assert principal.user_id == "gz1270"
            assert workspace_id == "workspace-authoritative"
            return Scope()

    recorded: list[dict[str, Any]] = []

    class Orchestrator:
        def checkpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
            recorded.append(payload)
            return {
                "schema": "assist_checkpoint_result.v5",
                "status": "ok",
            }

    local_sidecar = object.__new__(LocalSidecar)
    local_sidecar.state = State()
    local_sidecar.scope_directory = ScopeDirectory()
    local_sidecar.assist_orchestrator = Orchestrator()
    monkeypatch.setattr(mcp_server, "sidecar", lambda: local_sidecar)

    arguments = {
        "schema": "assist_checkpoint.v6",
        "request_id": "explicit-authority-1",
        "checkpoint_type": "plan",
        "task_id": "",
        "task_generation": 0,
        "expected_task_revision": 0,
        "directive_nonce": "",
        "workspace_ref": {
            "workspace_id": "",
            "project_id": "",
            "workspace_path": enabled_path,
        },
        "task_understanding": {
            "goal": "Plan one explicit task",
            "task_phase": "plan",
            "files": [],
            "modules": [],
            "features": [],
            "users": [],
        },
        "planned_actions": [],
        "uncertainties": [],
        "known_evidence": [],
        "reported_conflicts": [],
        "context_needs": [],
        "semantic_admission": {
            "trigger_source": "agent_window",
            "context_dependencies": ["project_rules"],
            "explicit_context_vetoes": [],
        },
        "consumption_request": {
            "capabilities": [],
            "output_target": "implementation_plan",
            "output_use": "plan",
            "result_extent": "bounded",
            "mode_commands": [],
            "work_focus_selectors": [],
            "team_method_focus": {
                "schema": "assist_team_method_focus.v3",
                "focus_mode": "none",
                "identity_value": "",
                "retrieval_query": "",
            },
            "subject_mode": "none",
            "required_subjects": [],
        },
        "conversation_coverage": {
            "window_ref": "",
            "compaction_generation": 0,
            "memory_status": "active",
        },
        "completion_claims": [],
    }

    invalid_ids = (
        ("request_id", ""),
        ("request_id", "contains space"),
        ("request_id", "r" * 193),
        ("task_id", "contains/slash"),
        ("directive_nonce", "contains slash"),
    )
    for field, invalid_value in invalid_ids:
        with pytest.raises(
            ValueError,
            match="mcp_tool_arguments_schema_invalid",
        ):
            call_mcp_tool(
                "assist_checkpoint_tool",
                {**arguments, field: invalid_value},
            )

    for checkpoint_type, output_use in (
        ("verify", "review"),
        ("plan", "verification"),
    ):
        with pytest.raises(
            ValueError,
            match="mcp_tool_arguments_schema_invalid",
        ):
            call_mcp_tool(
                "assist_checkpoint_tool",
                {
                    **arguments,
                    "checkpoint_type": checkpoint_type,
                    "consumption_request": {
                        **arguments["consumption_request"],
                        "output_use": output_use,
                    },
                },
            )

    with pytest.raises(
        ValueError,
        match=r"mcp_tool_arguments_schema_invalid:assist_checkpoint_tool:root:additionalProperties",
    ):
        call_mcp_tool(
            "assist_checkpoint_tool",
            {
                **arguments,
                "request_id": "misplaced-trigger-source",
                "trigger_source": "agent_window",
            },
        )

    accepted = call_mcp_tool("assist_checkpoint_tool", arguments)
    assert accepted["status"] == "ok"
    assert recorded[0]["workspace_ref"] == {
        "workspace_id": "workspace-authoritative",
        "project_id": "project-authoritative",
        "workspace_path": enabled_path,
    }
    assert recorded[0]["limits"] == {
        "max_candidates": 8,
        "max_context_tokens": 6000,
    }

    mismatch = call_mcp_tool(
        "assist_checkpoint_tool",
        {
            **arguments,
            "request_id": "explicit-authority-2",
            "workspace_ref": {
                **arguments["workspace_ref"],
                "workspace_id": "workspace-forged",
            },
        },
    )
    assert mismatch["status"] == "invalid_request"
    assert mismatch["reason"] == "assist_workspace_id_mismatch"

    project_mismatch = call_mcp_tool(
        "assist_checkpoint_tool",
        {
            **arguments,
            "request_id": "explicit-authority-project-mismatch",
            "workspace_ref": {
                **arguments["workspace_ref"],
                "project_id": "project-forged",
            },
        },
    )
    assert project_mismatch["status"] == "invalid_request"
    assert project_mismatch["reason"] == "assist_project_id_mismatch"

    not_enabled = call_mcp_tool(
        "assist_checkpoint_tool",
        {
            **arguments,
            "request_id": "explicit-authority-3",
            "workspace_ref": {
                **arguments["workspace_ref"],
                "workspace_path": "D:/not-enabled/project",
            },
        },
    )
    assert not_enabled["status"] == "invalid_request"
    assert not_enabled["reason"] == "assist_workspace_not_enabled"
    direction = not_enabled["interaction_guidance"]["recommended_direction"]
    assert "不要对同一工作区重复" in direction
    assert "不要自动启用" in direction
    for rejected in (mismatch, project_mismatch, not_enabled):
        assert rejected["schema"] == "assist_checkpoint_result.v5"
        assert rejected["interaction_guidance"]["schema"] == (
            "assist_interaction_guidance.v1"
        )
        assert rejected["interaction_guidance"]["delivery_intent"] == "silent"
        assert "agent_instruction" not in rejected
    assert len(recorded) == 1


def test_content_request_is_deferred_to_agent_before_identity_or_workspace(
    tmp_path: Path,
) -> None:
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command("@shared-context 有没有做 demo 的工作流", workspace_path=str(private_project))

    assert result["status"] == "agent_semantic_admission"
    assert result["reason"] == "shared_context_control_intent_not_detected"
    assert result["central_query_skipped"] is True
    assert result["resources"] == []
    assert result["allowed_next_actions"] == [
        "answer_without_shared_context",
        "assist_checkpoint_tool",
    ]


@pytest.mark.parametrize(
    "command_text",
    (
        "@shared-context 17 × 23 等于多少？只回答结果。",
        "@shared-context 把 ABC 转成小写，只回答结果。",
        "@shared-context 这个项目为什么保留兼容层？",
    ),
)
def test_non_control_content_never_uses_command_router_as_search(
    tmp_path: Path,
    command_text: str,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command(
        command_text,
        workspace_path=str(tmp_path / "private_project"),
    )

    assert result["status"] == "agent_semantic_admission"
    assert result["trigger_intent"] == "content_request"
    assert result["central_query_skipped"] is True
    assert result["resources"] == []


def test_user_project_query_routes_to_identity_or_user_inspect(tmp_path: Path) -> None:
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    missing_identity = sidecar.route_shared_context_command("@shared-context 帮我查一下 gz1188 这个用户有什么项目", workspace_path=str(private_project))
    sidecar.setup_identity("gz1270")
    routed = sidecar.route_shared_context_command("@shared-context 帮我查一下 gz1188 这个用户有什么项目", workspace_path=str(private_project))

    assert missing_identity["status"] == "identity_required"
    assert missing_identity["next_mcp_call"]["tool_name"] == "setup_identity_tool"
    assert routed["target_user_id"] == "gz1188"


def test_setup_identity_does_not_enable_workspace(tmp_path: Path) -> None:
    private_project = tmp_path / "private_project"
    private_project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.setup_identity("gz1270")

    assert result["status"] == "ready"
    assert result["workspace"]["enabled"] is False
    assert sidecar.state.find_workspace(workspace_path=private_project, exact=True) is None


def test_assist_attention_control_delegates_through_sidecar_and_mcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "schema": "assist_task_attention_command.v1",
        "request_id": "attention_request_1",
        "task_id": "task_1",
        "task_generation": 1,
        "expected_task_revision": 3,
        "directive_nonce": "attention_nonce_1",
        "operation": "set_policy",
        "delivery_mode": "allowlist",
        "allowed_notice_kinds": ["design_delta"],
        "notice_key": "",
        "control_source": "explicit_user_request",
        "control_evidence_ref": "message:user-turn-7",
    }
    expected = {
        "schema": "assist_task_attention_result.v1",
        "status": "ok",
    }
    local_sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar_payloads: list[dict[str, Any]] = []

    def control_attention(value: dict[str, Any]) -> dict[str, Any]:
        sidecar_payloads.append(value)
        return expected

    monkeypatch.setattr(
        local_sidecar.assist_orchestrator,
        "control_attention",
        control_attention,
    )
    assert local_sidecar.assist_control_task_attention(payload) is expected
    assert sidecar_payloads == [payload]

    class RecordingSidecar:
        def __init__(self) -> None:
            self.payloads: list[dict[str, Any]] = []

        def assist_control_task_attention(
            self,
            value: dict[str, Any],
        ) -> dict[str, Any]:
            self.payloads.append(value)
            return expected

    recording_sidecar = RecordingSidecar()
    monkeypatch.setattr(mcp_server, "sidecar", lambda: recording_sidecar)
    called = call_mcp_tool(
        "assist_control_task_attention_tool",
        payload,
    )

    assert called == expected
    assert recording_sidecar.payloads == [payload]

    with pytest.raises(ValueError, match="additionalProperties"):
        call_mcp_tool(
            "assist_control_task_attention_tool",
            {**payload, "legacy_mute": True},
        )
    assert recording_sidecar.payloads == [payload]


def test_mcp_wrapper_preserves_explicit_function_signatures_for_cursor() -> None:
    from mcp.server.mcpserver.tools import Tool
    registry = tool_registry()
    descriptions = tool_descriptions()

    tools = {}
    for name, callback in registry.items():
        wrapped = make_mcp_tool(name, callback, descriptions[name])
        tools[name] = Tool.from_function(wrapped, name=name, description=descriptions[name])

    for name, tool in tools.items():
        assert "kwargs" not in tool.parameters["properties"], name
        assert "ctx_home" not in tool.parameters["properties"], name
        assert "team_home" not in tool.parameters["properties"], name
        assert tool.description == descriptions[name]
    tool = tools["create_public_project_view_tool"]
    assert "workspace_path" in tool.parameters["properties"]
    assert "confirmed_by_user" in tool.parameters["properties"]
    assert "query" in tools["recommend_context_resources_tool"].parameters["properties"]
    assert "scope" in tools["recommend_context_resources_tool"].parameters["properties"]
    assert "preset" in tools["set_personal_permissions_tool"].parameters["properties"]
    assert "confirmed_by_user" in tools["set_personal_permissions_tool"].parameters["properties"]
    assert "event" in tools["run_context_trigger_tool"].parameters["properties"]
    assert "business project" in tool.description


def test_run_context_trigger_tool_refreshes_enabled_workspace(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    home = tmp_path / "home"
    team = tmp_path / "team"
    LocalSidecar(home, team).setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = call_mcp_tool(
        "run_context_trigger_tool",
        {
            "event": "explicit_refresh",
            "workspace_path": str(project),
        },
    )

    assert result["status"] == "ok"
    assert result["trigger_name"] == "explicit_refresh"
    assert result["routes_executed"] == 3
    assert result["results"][0]["event_name"] == "explicit_refresh"
    assert result["results"][0]["dispatch_result"]["event"]["action"] == "explicit_refresh"
    route_results = result["results"][0]["dispatch_result"]["route_results"]
    by_scope = {item["route_scope"]: item for item in route_results}
    assert by_scope["project_context_assets"]["route_action"] == "refresh_project_context_assets"
    assert by_scope["design_thinking"]["route_scope"] == "design_thinking"
    assert by_scope["public_project_work_progress"]["status"] == "ok"


def test_personal_permissions_tool_previews_and_updates_only_local_policy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"

    preview = call_mcp_tool(
        "set_personal_permissions_tool",
        {"preset": "local_only"},
    )
    unchanged = LocalSidecar(home, team).state.get_policies()

    updated = call_mcp_tool(
        "set_personal_permissions_tool",
        {
            "preset": "local_only",
            "append_personal_asset_roots": [str(tmp_path / "notes")],
            "confirmed_by_user": True,
        },
    )
    policies = LocalSidecar(home, team).state.get_policies()

    assert preview["status"] == "confirmation_required"
    assert preview["requires_user_confirmation"] is True
    assert preview["updated"] is False
    assert preview["not_team_permission"] is True
    assert unchanged.team_broker_enabled is True
    assert updated["status"] == "ok"
    assert updated["updated"] is True
    assert updated["does_not_modify_project_maintainers"] is True
    assert policies.team_broker_enabled is False
    assert policies.upload_enabled is False
    assert policies.share_enabled is False
    assert policies.owner_read_through_enabled is False
    assert str((tmp_path / "notes").resolve()) in policies.allowed_personal_asset_roots


def test_personal_permissions_tool_dry_run_does_not_write(tmp_path: Path) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"

    result = call_mcp_tool(
        "set_personal_permissions_tool",
        {"route_enabled": False, "dry_run": True},
    )
    policies = LocalSidecar(home, team).state.get_policies()

    assert result["status"] == "preview"
    assert result["changed_fields"]["route_enabled"]["after"] is False
    assert policies.route_enabled is True


def test_shared_context_router_recognizes_personal_permission_intent_before_setup(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command("@shared-context 关闭团队分享，只保留本机推荐", str(project))

    assert result["status"] == "personal_permission_change_suggested"
    assert result["requires_user_confirmation"] is True
    assert result["preset"] == "local_only"
    assert result["next_mcp_call"]["tool_name"] == "set_personal_permissions_tool"
    assert result["next_mcp_call"]["arguments"] == {"preset": "local_only", "confirmed_by_user": True}


def test_shared_context_router_can_read_personal_permissions_without_confirmation(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command("@shared-context 查看当前权限", str(project))

    assert result["status"] == "personal_permissions_current"
    assert result["requires_user_confirmation"] is False
    assert result["updated"] is False
    assert "next_mcp_call" not in result


def test_agent_chat_setup_flow_can_complete_workspace_setup(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    ready = call_mcp_tool(
        "route_shared_context_command_tool",
        {
            "command_text": "@shared-context 当前项目规则",
            "workspace_path": str(project),
        },
    )
    setup_args = dict(ready["agent_setup_flow"]["next_mcp_call"]["arguments"])
    setup_args.update({
        "user_id": "gz10001",
        "display_name": "项目甲",
        "user_display_name": "张三",
        "job_title": "策划",
    })

    setup = call_mcp_tool("setup_workspace_tool", setup_args)

    assert ready["status"] == "identity_required"
    assert ready["agent_setup_flow"]["mode"] == "agent_chat"
    assert setup["status"] == "ready"
    assert setup["identity"]["user_id"] == "gz10001"
    assert setup["identity"]["display_name"] == "张三"
    assert setup["identity"]["job_title"] == "策划"
    assert setup["workspace"]["display_name"] == "项目甲"
    assert setup["workspace"]["root_path"] == str(project.resolve())


@pytest.mark.parametrize("phrase", ["共享当前项目", "请共享当前项目。", "启用当前项目"])
def test_share_current_project_phrase_routes_to_workspace_setup(tmp_path: Path, phrase: str) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    result = sidecar.route_shared_context_command(f"@shared-context {phrase}", str(project))

    assert result["status"] == "identity_required"
    assert result["trigger_intent"] == "enable_current_workspace"
    assert "agent_setup_flow" in result
    assert result["agent_setup_flow"]["next_mcp_call"]["tool_name"] == "setup_workspace_tool"
    assert "共享当前项目" in result["ai_message"]
    assert "按现有权限" in result["agent_setup_flow"]["agent_prompt"]


def test_share_current_project_phrase_returns_ready_when_workspace_already_enabled(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.setup_workspace(str(project), user_id="gz1270", confirmed_by_user=True)

    result = sidecar.route_shared_context_command("@shared-context 共享当前项目", str(project))

    assert result["status"] == "ready"
    assert result["trigger_intent"] == "enable_current_workspace"
    assert result["workspace"]["workspace_root"] == str(project.resolve())
    assert "已接入" in result["ai_message"]
    assert "resources" not in result

    negative = sidecar.route_shared_context_command("@shared-context 暂不共享当前项目", str(project))
    assert negative.get("trigger_intent") != "enable_current_workspace"


def test_route_requires_exact_shared_context_trigger(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    ignored = sidecar.route_shared_context_command("shared-context 状态", str(project))

    assert ignored["status"] == "ignored"
