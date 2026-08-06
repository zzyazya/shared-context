from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping

import pytest

from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
)
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.composer import (
    AUTHORIZED_SOURCE_HANDLE_SCHEMA,
    CATALOG_SNAPSHOT_SCHEMA,
    COMPOSITION_REQUEST_SCHEMA,
    AllowedRange,
    ArtifactViewResolver,
    AuthorizedSourceHandle,
    CatalogSnapshot,
    CatalogValidationResult,
    ComposerContractError,
    CompositionRequest,
    CompositionSessionStore,
    CompositionStoreConflict,
    CurrentTurnAnchorResolver,
    DecisionAnswer,
    EvidenceGraphBuilder,
    ExistingProgressCatalogCompiler,
    ResolveContext,
    SourceReadResult,
    SourceResolutionError,
    SourceResolverRegistry,
    StructuredEvidenceFactExtractor,
    WorkCatalogComposerService,
    content_digest,
)
from shared_context.plugin.assist_runtime.composer.resolvers import (
    CallbackHandleSealVerifier,
)


PROJECT_ID = "project_demo"
WORKSPACE_ID = "workspace_demo"
PRINCIPAL = sha256_text("principal:user-maintainer:endpoint-a")
NOW = "2026-07-29T08:00:00+00:00"


def _catalog_selector(revision: int = 1) -> dict[str, Any]:
    return {
        "selector_version": PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
        "object_kind": "catalog",
        "project_id": PROJECT_ID,
        "governed_scope_ref": "scope:project-demo",
        "acl_version": 3,
        "lifecycle_epoch": 2,
        "catalog_revision": revision,
        "feature_id": "",
        "work_package_id": "",
        "note_canonical_resource_id": "",
        "note_revision": 0,
        "note_content_hash": "",
        "feature_progress_revision": 0,
        "input_note_revision_set_digest": "",
        "object_read_digest": sha256_text("catalog-read-material"),
        "query_view_generation": 7,
    }


def _target_selector(
    feature_id: str,
    work_package_id: str = "",
    *,
    revision: int = 1,
) -> dict[str, Any]:
    return {
        "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
        "project_id": PROJECT_ID,
        "governed_scope_ref": "scope:project-demo",
        "acl_version": 3,
        "lifecycle_epoch": 2,
        "catalog_revision": revision,
        "feature_id": feature_id,
        "work_package_id": work_package_id,
    }


def _snapshot(
    *,
    revision: int = 1,
    can_manage: bool = True,
    features: tuple[dict[str, Any], ...] = (),
    work_packages: tuple[dict[str, Any], ...] = (),
) -> CatalogSnapshot:
    targets: dict[str, dict[str, Any]] = {}
    for item in features:
        targets[str(item["feature_id"])] = _target_selector(
            str(item["feature_id"]), revision=revision
        )
    for item in work_packages:
        targets[str(item["work_package_id"])] = _target_selector(
            str(item["feature_id"]),
            str(item["work_package_id"]),
            revision=revision,
        )
    return CatalogSnapshot(
        snapshot_schema=CATALOG_SNAPSHOT_SCHEMA,
        project_id=PROJECT_ID,
        principal_fingerprint=PRINCIPAL,
        catalog_revision=revision,
        governed_scope_ref="scope:project-demo",
        acl_version=3,
        lifecycle_epoch=2,
        exact_catalog_selector=_catalog_selector(revision),
        can_manage_catalog=can_manage,
        workstreams=(),
        features=features,
        work_packages=work_packages,
        target_selectors=targets,
    )


def _fact(
    *,
    kind: str,
    object_kind: str,
    fields: Mapping[str, Any],
    target_ref: str = "",
    parent_ref: str = "",
    authority: str = "maintainer_explicit",
    actor: str = "user_maintainer",
    promotion_signals: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "fact_schema": "assist_work_fact.v1",
        "fact_id": "",
        "fact_kind": kind,
        "object_kind": object_kind,
        "target_ref": target_ref,
        "parent_ref": parent_ref,
        "fields": dict(fields),
        "authority_class": authority,
        "actor_user_id": actor,
        "evidence_range_refs": ["full"],
        "promotion_signals": list(promotion_signals or []),
        "contradicts_fact_ids": [],
        "confidence": "high",
    }


def _current_handle(
    handle_id: str,
    content: Mapping[str, Any],
    *,
    principal: str = PRINCIPAL,
    project: str = PROJECT_ID,
    attribution: str = "authenticated_user_message",
) -> dict[str, Any]:
    return {
        "handle_schema": AUTHORIZED_SOURCE_HANDLE_SCHEMA,
        "handle_kind": "current_turn_anchor",
        "handle_id": handle_id,
        "principal_fingerprint": principal,
        "project_binding": project,
        "authorization_basis": "host_attested_user_input",
        "actor_attribution_basis": attribution,
        "version_fence": {
            "request_ref": "request-host-a",
            "anchor_ref": "anchor-a",
            "host_event_nonce": "nonce-a",
            "turn_generation": 1,
        },
        "content_digest": content_digest(content),
        "allowed_ranges": [
            {
                "range_kind": "full",
                "range_ref": "full",
                "start": 0,
                "end": 0,
            }
        ],
        "created_at": NOW,
    }


def _artifact_handle(
    handle_id: str,
    content: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "handle_schema": AUTHORIZED_SOURCE_HANDLE_SCHEMA,
        "handle_kind": "artifact_view",
        "handle_id": handle_id,
        "principal_fingerprint": PRINCIPAL,
        "project_binding": PROJECT_ID,
        "authorization_basis": "artifact_exact_view_grant",
        "actor_attribution_basis": "maintainer_authored_material",
        "version_fence": {
            "local_artifact_id": "artifact-a",
            "artifact_view_id": "aview-a",
            "artifact_view_revision": 2,
            "record_revision": 3,
            "binding_id": "binding-a",
            "grant_id": "grant-a",
            "grant_revision": 4,
            "scope_ref": "scope:project-demo",
            "acl_version": 3,
            "lifecycle_epoch": 2,
            "canonical_resource_id": "resource-a",
            "canonical_view_id": "view-a",
            "canonical_view_revision": 2,
            "route_scope": "project_context",
            "governed_scope_ref": "scope:project-demo",
        },
        "content_digest": content_digest(content),
        "allowed_ranges": [
            {
                "range_kind": "full",
                "range_ref": "full",
                "start": 0,
                "end": 0,
            }
        ],
        "created_at": NOW,
    }


def _request(
    *,
    request_id: str,
    current: list[dict[str, Any]] | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    operation: str = "compose",
    session_id: str = "",
    revision: int = 0,
    answers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema": COMPOSITION_REQUEST_SCHEMA,
        "request_id": request_id,
        "operation": operation,
        "workspace_ref": {
            "workspace_id": WORKSPACE_ID,
            "project_id": PROJECT_ID,
        },
        "composition_session_id": session_id,
        "expected_composition_revision": revision,
        "current_turn_anchors": list(current or []),
        "conversation_slice_handles": [],
        "artifact_view_handles": list(artifacts or []),
        "central_resource_handles": [],
        "progress_item_handles": [],
        "decision_answers": list(answers or []),
        "limits": {"max_sources": 32, "max_evidence_chars": 64_000},
    }


class _CatalogContext:
    def __init__(
        self,
        snapshot: CatalogSnapshot,
        *,
        call_order: list[str] | None = None,
    ) -> None:
        self.snapshot = snapshot
        self.calls = 0
        self.authorized = True
        self.call_order = call_order

    def load_exact_catalog(self, **_: Any) -> CatalogSnapshot:
        self.calls += 1
        if self.call_order is not None:
            self.call_order.append("catalog")
        if not self.authorized:
            raise PermissionError("catalog_read_permission_denied")
        return self.snapshot


class _Compiler:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def compile_and_dry_run(
        self, *, business_args: Mapping[str, Any], **_: Any
    ) -> CatalogValidationResult:
        value = dict(business_args)
        self.calls.append(value)
        changes = sum(
            len(value[name])
            for name in (
                "workstream_creates",
                "workstream_updates",
                "feature_creates",
                "feature_updates",
                "work_package_creates",
                "work_package_updates",
            )
        )
        return CatalogValidationResult(
            True,
            "valid",
            "",
            changes,
            sha256_text("dry-run-receipt"),
        )


def _service(
    tmp_path: Path,
    contents: Mapping[str, Mapping[str, Any]],
    authorities: Mapping[str, str],
    *,
    snapshot: CatalogSnapshot | None = None,
    catalog_context: _CatalogContext | None = None,
    source_calls: list[str] | None = None,
    call_order: list[str] | None = None,
) -> tuple[WorkCatalogComposerService, _Compiler, CompositionSessionStore]:
    def read(
        handle: AuthorizedSourceHandle, _: ResolveContext
    ) -> SourceReadResult:
        if source_calls is not None:
            source_calls.append(handle.handle_id)
        if call_order is not None:
            call_order.append("source:" + handle.handle_id)
        content = contents[handle.handle_id]
        authority = authorities[handle.handle_id]
        return SourceReadResult(
            content=content,
            source_content_digest=content_digest(content),
            resolved_content_digest=content_digest(content),
            actual_version_fence=dict(handle.version_fence),
            actor_attribution_basis=handle.actor_attribution_basis,
            actor_user_id="user_maintainer",
            authority_class=authority,
            route_scope="project_context",
            observed_at=NOW,
            resolved_ranges=handle.allowed_ranges,
        )

    registry = SourceResolverRegistry(
        [CurrentTurnAnchorResolver(read), ArtifactViewResolver(read)],
        seal_verifiers=[
            CallbackHandleSealVerifier(
                "current_turn_anchor", lambda _handle, _context: None
            ),
            CallbackHandleSealVerifier(
                "artifact_view", lambda _handle, _context: None
            ),
        ],
        clock=lambda: NOW,
    )
    compiler = _Compiler()
    store = CompositionSessionStore(tmp_path / "composer.sqlite3")
    ids = iter(["composition_test"])
    service = WorkCatalogComposerService(
        store=store,
        source_resolvers=registry,
        evidence_graph_builder=EvidenceGraphBuilder(
            StructuredEvidenceFactExtractor()
        ),
        catalog_context=(
            catalog_context
            or _CatalogContext(snapshot or _snapshot(), call_order=call_order)
        ),
        catalog_compiler=compiler,
        clock=lambda: NOW,
        id_factory=lambda _: next(ids),
    )
    return service, compiler, store


def _session(store: CompositionSessionStore, result: Mapping[str, Any]) -> dict[str, Any]:
    """Read the private Composer session used for replay/refine assertions.

    Agent-facing results intentionally contain only ``catalog_delivery``;
    receipts, provenance and raw decision codes remain local session data.
    """

    return store.load(
        str(result["composition_session_id"]),
        principal_fingerprint=PRINCIPAL,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
    )


def test_authorized_source_handle_is_closed_and_rejects_bare_paths() -> None:
    content = {"work_facts": []}
    handle = _current_handle("source-a", content)
    handle["workspace_path"] = "src/private.txt"
    with pytest.raises(
        ComposerContractError, match="authorized_source_handle_fields_invalid"
    ):
        AuthorizedSourceHandle.from_dict(handle)

    request = _request(
        request_id="compose-path-a",
        current=[_current_handle("source-a", content)],
    )
    request["file_paths"] = ["src/private.txt"]
    with pytest.raises(
        ComposerContractError,
        match="assist_work_catalog_composition_fields_invalid",
    ):
        CompositionRequest.from_dict(request)


def test_composition_rejects_same_semantic_source_under_another_handle_id() -> None:
    content = {"work_facts": []}
    first = _current_handle("source-semantic-a", content)
    repeated = _current_handle("source-semantic-b", content)
    request = _request(
        request_id="compose-semantic-duplicate-a",
        current=[first, repeated],
    )

    with pytest.raises(
        ComposerContractError,
        match="assist_composition_source_semantic_duplicate",
    ):
        CompositionRequest.from_dict(request)


def test_source_registry_fails_closed_for_project_principal_digest_and_stale() -> None:
    content = {"work_facts": []}

    def read(
        handle: AuthorizedSourceHandle, _: ResolveContext
    ) -> SourceReadResult:
        return SourceReadResult(
            content=content,
            source_content_digest=sha256_text("wrong"),
            resolved_content_digest=content_digest(content),
            actual_version_fence=dict(handle.version_fence),
            actor_attribution_basis=handle.actor_attribution_basis,
            actor_user_id="user_maintainer",
            authority_class="maintainer_explicit",
            route_scope="project_context",
            observed_at=NOW,
            resolved_ranges=handle.allowed_ranges,
        )

    registry = SourceResolverRegistry(
        [CurrentTurnAnchorResolver(read)],
        seal_verifiers=[
            CallbackHandleSealVerifier(
                "current_turn_anchor", lambda _handle, _context: None
            )
        ],
    )
    handle = AuthorizedSourceHandle.from_dict(_current_handle("source-a", content))
    context = ResolveContext(
        PRINCIPAL, WORKSPACE_ID, PROJECT_ID, "resolve-a"
    )
    with pytest.raises(SourceResolutionError, match="digest_mismatch"):
        registry.resolve_one(handle, context)

    wrong_project = ResolveContext(
        PRINCIPAL, WORKSPACE_ID, "project-other", "resolve-b"
    )
    with pytest.raises(SourceResolutionError, match="project_mismatch"):
        registry.resolve_one(handle, wrong_project)

    wrong_principal = ResolveContext(
        sha256_text("other-principal"),
        WORKSPACE_ID,
        PROJECT_ID,
        "resolve-c",
    )
    with pytest.raises(SourceResolutionError, match="principal_mismatch"):
        registry.resolve_one(handle, wrong_principal)


def test_source_registry_requires_exact_verifier_coverage_before_reader() -> None:
    content = {"work_facts": []}
    calls: list[str] = []

    def read(
        handle: AuthorizedSourceHandle, _: ResolveContext
    ) -> SourceReadResult:
        calls.append("reader")
        return SourceReadResult(
            content=content,
            source_content_digest=handle.content_digest,
            resolved_content_digest=content_digest(content),
            actual_version_fence=dict(handle.version_fence),
            actor_attribution_basis=handle.actor_attribution_basis,
            actor_user_id="user_maintainer",
            authority_class="maintainer_explicit",
            route_scope="project_context",
            observed_at=NOW,
            resolved_ranges=handle.allowed_ranges,
        )

    resolver = CurrentTurnAnchorResolver(read)
    with pytest.raises(ValueError, match="coverage_mismatch"):
        SourceResolverRegistry([resolver], seal_verifiers=[])
    with pytest.raises(ValueError, match="coverage_mismatch"):
        SourceResolverRegistry(
            [resolver],
            seal_verifiers=[
                CallbackHandleSealVerifier(
                    "artifact_view", lambda _handle, _context: None
                )
            ],
        )

    registry = SourceResolverRegistry(
        [resolver],
        seal_verifiers=[
            CallbackHandleSealVerifier(
                "current_turn_anchor",
                lambda _handle, _context: calls.append("verifier"),
            )
        ],
    )
    handle = AuthorizedSourceHandle.from_dict(_current_handle("source-order", content))
    registry.resolve_one(
        handle,
        ResolveContext(
            PRINCIPAL, WORKSPACE_ID, PROJECT_ID, "resolve-order"
        ),
    )
    assert calls == ["verifier", "reader"]


def test_compose_two_authorized_source_kinds_produces_closed_non_authoritative_args(
    tmp_path: Path,
) -> None:
    feature_content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature_login",
                fields={
                    "title": "登录可靠性",
                    "goal_and_boundary": "登录接口具备有界安全重试。",
                },
            )
        ]
    }
    package_content = {
        "work_facts": [
            _fact(
                kind="work_package",
                object_kind="work_package",
                target_ref="wp_retry",
                parent_ref="feature_login",
                fields={
                    "title": "实现幂等重试",
                    "goal_and_boundary": "增加请求标识并覆盖重试测试。",
                    "primary_owner_user_id": "user_maintainer",
                },
                authority="maintainer_authored_material",
                promotion_signals=[
                    "independent_delivery_boundary",
                    "independent_acceptance",
                ],
            )
        ]
    }
    service, compiler, store = _service(
        tmp_path,
        {"turn-source": feature_content, "artifact-source": package_content},
        {
            "turn-source": "maintainer_explicit",
            "artifact-source": "maintainer_authored_material",
        },
    )
    result = service.compose(
        _request(
            request_id="compose-ready-a",
            current=[_current_handle("turn-source", feature_content)],
            artifacts=[_artifact_handle("artifact-source", package_content)],
        ),
        principal_fingerprint=PRINCIPAL,
    )

    assert result["status"] == "ready_for_confirmation"
    session = _session(store, result)
    assert len(session["source_receipts"]) == 2
    delivery = result["catalog_delivery"]
    assert delivery["proposal_overview"]["change_count"] == 2
    assert [
        item["title"]
        for item in delivery["proposal_overview"]["features"]
    ] == ["登录可靠性"]
    assert [
        item["title"]
        for item in delivery["proposal_overview"]["work_packages"]
    ] == ["实现幂等重试"]
    assert delivery["decision_queue"] == []
    assert delivery["validation"]["ready_for_confirmation"] is True
    assert delivery["source_coverage"] == {
        "provided": 2,
        "resolved": 2,
        "unresolved": 0,
        "failure_events": 0,
    }
    delivered_json = json.dumps(delivery, ensure_ascii=False)
    for hidden in (
        "source_receipts",
        "proposal_digest",
        "operation_provenance",
        "application_business_args",
        "submission_target_selector",
        "client_ref",
    ):
        assert hidden not in delivered_json
    args = result["application_business_args"]
    assert args is not None
    assert len(args["feature_creates"]) == 1
    assert len(args["work_package_creates"]) == 1
    assert (
        args["work_package_creates"][0]["parent_feature_ref"]
        == args["feature_creates"][0]["client_ref"]
    )
    assert "confirmed_by_user" not in args
    assert "dry_run" not in args
    assert len(compiler.calls) == 1
    assert result["boundaries"] == [
        "方案只在本机生成，当前不会修改公共工作目录。",
        "只有用户明确确认整体方案后，才可执行一次原子提交。",
        "建议、执行计划和验证提示不是正式 Catalog 事实或 Verification Attestation。",
    ]

    assert session["application_business_args"] == args
    serialized = json.dumps(session, ensure_ascii=False)
    assert "locator" not in serialized
    assert "workspace_path" not in serialized


def test_complementary_equal_authority_facts_merge_with_both_provenance_refs(
    tmp_path: Path,
) -> None:
    boundary = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature_shared",
                fields={
                    "title": "共享 Feature",
                    "goal_and_boundary": "明确的交付边界",
                },
            )
        ]
    }
    ownership = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature_shared",
                fields={"primary_owner_user_id": "user_maintainer"},
            )
        ]
    }
    service, _, store = _service(
        tmp_path,
        {"source-boundary": boundary, "source-owner": ownership},
        {
            "source-boundary": "maintainer_explicit",
            "source-owner": "maintainer_explicit",
        },
    )
    result = service.compose(
        _request(
            request_id="compose-complementary-a",
            current=[
                _current_handle("source-boundary", boundary),
                _current_handle("source-owner", ownership),
            ],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert result["status"] == "ready_for_confirmation"
    created = result["application_business_args"]["feature_creates"]
    assert len(created) == 1
    assert created[0]["primary_owner_user_id"] == "user_maintainer"
    session = _session(store, result)
    provenance_groups = list(session["proposal"]["operation_provenance"].values())
    assert len(provenance_groups) == 1
    assert {
        item["source_handle_id"] for item in provenance_groups[0]
    } == {"source-boundary", "source-owner"}


def test_equal_authority_conflict_requires_stable_choice_before_compilation(
    tmp_path: Path,
) -> None:
    first_content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature_conflict",
                fields={
                    "title": "冲突 Feature",
                    "goal_and_boundary": "边界 A",
                },
            )
        ]
    }
    second_content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature_conflict",
                fields={
                    "title": "冲突 Feature",
                    "goal_and_boundary": "边界 B",
                },
            )
        ]
    }
    service, compiler, store = _service(
        tmp_path,
        {"source-a": first_content, "source-b": second_content},
        {
            "source-a": "maintainer_explicit",
            "source-b": "maintainer_explicit",
        },
    )
    first = service.compose(
        _request(
            request_id="compose-conflict-a",
            current=[
                _current_handle("source-a", first_content),
                _current_handle("source-b", second_content),
            ],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert first["status"] == "decision_required"
    assert compiler.calls == []
    decision = first["catalog_delivery"]["decision_queue"][0]
    selected = decision["options"][0]
    refined = service.compose(
        _request(
            request_id="compose-conflict-refine-a",
            operation="refine",
            session_id=first["composition_session_id"],
            revision=first["composition_revision"],
            answers=[
                {
                    "decision_id": decision["decision_ref"],
                    "answer_kind": "select_options",
                    "selected_option_ids": [selected["option_ref"]],
                    "value": "",
                }
            ],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert refined["status"] == "ready_for_confirmation"
    assert refined["catalog_delivery"]["decision_queue"] == []
    assert refined["application_business_args"]["feature_creates"][0][
        "goal_and_boundary"
    ] in {"边界 A", "边界 B"}
    assert len(compiler.calls) == 1


def test_decision_compression_and_refine_fill_multiple_owner_facts_once(
    tmp_path: Path,
) -> None:
    existing_feature = {
        "feature_id": "feature_existing",
        "workstream_id": "",
        "title": "现有 Feature",
        "aliases": [],
        "goal_and_boundary": "现有边界",
    }
    content = {
        "work_facts": [
            _fact(
                kind="work_package",
                object_kind="work_package",
                target_ref=f"wp_{index}",
                parent_ref="feature_existing",
                fields={
                    "title": f"工作包 {index}",
                    "goal_and_boundary": f"独立交付 {index}",
                },
                promotion_signals=[
                    "independent_delivery_boundary",
                    "independent_acceptance",
                ],
            )
            for index in (1, 2)
        ]
    }
    service, compiler, store = _service(
        tmp_path,
        {"turn-source": content},
        {"turn-source": "maintainer_explicit"},
        snapshot=_snapshot(features=(existing_feature,)),
    )
    first = service.compose(
        _request(
            request_id="compose-decision-a",
            current=[_current_handle("turn-source", content)],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert first["status"] == "decision_required"
    assert first["application_business_args"] is None
    assert len(first["catalog_delivery"]["decision_queue"]) == 1
    decision = _session(store, first)["decision_queue"][0]
    assert decision["code"] == "catalog_required_fact_missing"
    assert len(decision["resolution_paths"]) == 2

    refined = service.compose(
        _request(
            request_id="compose-decision-refine-a",
            operation="refine",
            session_id=first["composition_session_id"],
            revision=first["composition_revision"],
            answers=[
                DecisionAnswer(
                    decision["decision_id"],
                    "provide_value",
                    (),
                    "user_owner_a",
                ).to_dict()
            ],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert refined["status"] == "ready_for_confirmation"
    assert refined["catalog_delivery"]["decision_queue"] == []
    owners = {
        item["primary_owner_user_id"]
        for item in refined["application_business_args"][
            "work_package_creates"
        ]
    }
    assert owners == {"user_owner_a"}
    assert len(compiler.calls) == 1


def test_handbook_and_development_evidence_cannot_create_public_tasks(
    tmp_path: Path,
) -> None:
    content = {
        "work_facts": [
            _fact(
                kind="work_package",
                object_kind="work_package",
                target_ref="wp-forbidden",
                parent_ref="feature-a",
                fields={
                    "title": "根据个人方法分配任务",
                    "goal_and_boundary": "不应进入 Catalog",
                    "primary_owner_user_id": "user_a",
                },
                authority="development_evidence",
                promotion_signals=[
                    "independent_delivery_boundary",
                    "cross_person_responsibility",
                ],
            )
        ]
    }
    service, compiler, store = _service(
        tmp_path,
        {"turn-source": content},
        {"turn-source": "development_evidence"},
    )
    result = service.compose(
        _request(
            request_id="compose-forbidden-a",
            current=[_current_handle("turn-source", content)],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert result["status"] == "no_catalog_changes"
    assert result["application_business_args"] is None
    assert _session(store, result)["proposal"]["ignored"][0]["reason"] == (
        "non_authoritative_source_cannot_create_or_update_catalog"
    )
    assert compiler.calls == []


def test_failed_source_can_be_removed_without_losing_independent_valid_source(
    tmp_path: Path,
) -> None:
    valid_content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature-valid",
                fields={
                    "title": "有效来源 Feature",
                    "goal_and_boundary": "仅由仍可复核的来源支持。",
                },
            )
        ]
    }
    missing_content = {"work_facts": []}
    service, compiler, store = _service(
        tmp_path,
        {"valid-source": valid_content},
        {"valid-source": "maintainer_explicit"},
    )
    first = service.compose(
        _request(
            request_id="compose-partial-a",
            current=[_current_handle("valid-source", valid_content)],
            artifacts=[_artifact_handle("missing-source", missing_content)],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert first["status"] == "decision_required"
    first_session = _session(store, first)
    assert len(first_session["source_receipts"]) == 1
    assert first_session["source_failures"][0]["handle_id"] == "missing-source"
    decision = next(
        item
        for item in first_session["decision_queue"]
        if item["code"] == "source_resolution_failed"
    )
    remove_option = next(
        item for item in decision["options"] if item["value"] == "remove"
    )
    refined = service.compose(
        _request(
            request_id="compose-partial-refine-a",
            operation="refine",
            session_id=first["composition_session_id"],
            revision=first["composition_revision"],
            answers=[
                {
                    "decision_id": decision["decision_id"],
                    "answer_kind": "select_options",
                    "selected_option_ids": [remove_option["option_id"]],
                    "value": "",
                }
            ],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert refined["status"] == "ready_for_confirmation"
    refined_session = _session(store, refined)
    assert refined_session["source_failures"] == []
    assert len(refined_session["source_receipts"]) == 1
    assert len(refined["application_business_args"]["feature_creates"]) == 1
    assert len(compiler.calls) == 1


def test_existing_catalog_object_is_updated_only_with_exact_target_selector(
    tmp_path: Path,
) -> None:
    existing = {
        "feature_id": "feature_existing",
        "workstream_id": "",
        "title": "旧标题",
        "aliases": [],
        "goal_and_boundary": "稳定边界",
        "participant_user_ids": [],
    }
    content = {
        "work_facts": [
            _fact(
                kind="catalog_update",
                object_kind="feature",
                target_ref="feature_existing",
                fields={"title": "新标题", "goal_and_boundary": "稳定边界"},
            )
        ]
    }
    service, _, _ = _service(
        tmp_path,
        {"turn-source": content},
        {"turn-source": "maintainer_explicit"},
        snapshot=_snapshot(features=(existing,)),
    )
    result = service.compose(
        _request(
            request_id="compose-update-a",
            current=[_current_handle("turn-source", content)],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert result["status"] == "ready_for_confirmation"
    args = result["application_business_args"]
    assert args["feature_creates"] == []
    assert args["feature_updates"] == [
        {
            "submission_target_selector": _target_selector("feature_existing"),
            "title": "新标题",
        }
    ]


def test_idempotent_receipt_is_bound_to_authenticated_principal(
    tmp_path: Path,
) -> None:
    content = {"work_facts": []}
    service, _, _ = _service(
        tmp_path,
        {"turn-source": content},
        {"turn-source": "maintainer_explicit"},
    )
    request = _request(
        request_id="compose-principal-a",
        current=[_current_handle("turn-source", content)],
    )
    service.compose(request, principal_fingerprint=PRINCIPAL)
    with pytest.raises(
        CompositionStoreConflict, match="request_principal_mismatch"
    ):
        service.compose(
            request,
            principal_fingerprint=sha256_text("another-principal"),
        )


def test_replay_reauthorizes_catalog_and_preflights_every_source_handle(
    tmp_path: Path,
) -> None:
    content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature-secure-replay",
                fields={
                    "title": "安全重放",
                    "goal_and_boundary": "旧提案返回前重新复核权限与来源。",
                },
            )
        ]
    }
    contents: dict[str, Mapping[str, Any]] = {"turn-source": content}
    call_order: list[str] = []
    source_calls: list[str] = []
    catalog_context = _CatalogContext(_snapshot(), call_order=call_order)
    service, compiler, _ = _service(
        tmp_path,
        contents,
        {"turn-source": "maintainer_explicit"},
        catalog_context=catalog_context,
        source_calls=source_calls,
        call_order=call_order,
    )
    request = _request(
        request_id="compose-secure-replay-a",
        current=[_current_handle("turn-source", content)],
    )

    first = service.compose(request, principal_fingerprint=PRINCIPAL)
    assert call_order == ["catalog", "source:turn-source"]
    call_order.clear()

    replay = service.compose(request, principal_fingerprint=PRINCIPAL)
    assert replay == first
    assert call_order == ["catalog", "source:turn-source"]
    assert catalog_context.calls == 2
    assert source_calls == ["turn-source", "turn-source"]
    assert len(compiler.calls) == 1

    catalog_context.authorized = False
    call_order.clear()
    with pytest.raises(PermissionError, match="catalog_read_permission_denied"):
        service.compose(request, principal_fingerprint=PRINCIPAL)
    assert call_order == ["catalog"]

    catalog_context.authorized = True
    contents["turn-source"] = {"work_facts": []}
    call_order.clear()
    with pytest.raises(SourceResolutionError, match="digest_mismatch"):
        service.compose(request, principal_fingerprint=PRINCIPAL)
    assert call_order == ["catalog", "source:turn-source"]
    assert len(compiler.calls) == 1


def test_replay_rejects_proposal_when_catalog_authority_fence_changed(
    tmp_path: Path,
) -> None:
    content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature-fenced-replay",
                fields={
                    "title": "Fenced replay",
                    "goal_and_boundary": "Replay must use the original Catalog fence.",
                },
            )
        ]
    }
    catalog_context = _CatalogContext(_snapshot(revision=1))
    service, compiler, _ = _service(
        tmp_path,
        {"turn-source": content},
        {"turn-source": "maintainer_explicit"},
        catalog_context=catalog_context,
    )
    request = _request(
        request_id="compose-fenced-replay-a",
        current=[_current_handle("turn-source", content)],
    )

    first = service.compose(request, principal_fingerprint=PRINCIPAL)
    assert first["status"] == "ready_for_confirmation"
    catalog_context.snapshot = _snapshot(revision=2)

    with pytest.raises(
        CompositionStoreConflict,
        match="catalog_fence_changed_new_request_required",
    ):
        service.compose(request, principal_fingerprint=PRINCIPAL)
    assert len(compiler.calls) == 1


def test_refine_enforces_source_limit_over_full_session_handle_set(
    tmp_path: Path,
) -> None:
    initial_content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature-source-limit",
                fields={"goal_and_boundary": "Bound every refine."},
            )
        ]
    }
    added_content = {"work_facts": []}
    service, _, store = _service(
        tmp_path,
        {
            "turn-source": initial_content,
            "turn-source-added": added_content,
        },
        {
            "turn-source": "maintainer_explicit",
            "turn-source-added": "maintainer_explicit",
        },
    )
    first = service.compose(
        _request(
            request_id="compose-source-limit-a",
            current=[_current_handle("turn-source", initial_content)],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    decision = _session(store, first)["decision_queue"][0]
    refine = _request(
        request_id="compose-source-limit-refine-a",
        operation="refine",
        session_id=first["composition_session_id"],
        revision=first["composition_revision"],
        current=[
            _current_handle("turn-source-added", added_content)
        ],
        answers=[
            DecisionAnswer(
                decision["decision_id"],
                "provide_value",
                (),
                "Bounded Feature",
            ).to_dict()
        ],
    )
    refine["limits"]["max_sources"] = 1

    with pytest.raises(
        ComposerContractError,
        match="assist_composition_source_limit_exceeded",
    ):
        service.compose(refine, principal_fingerprint=PRINCIPAL)


def test_refine_and_discard_receipts_replay_after_session_has_advanced(
    tmp_path: Path,
) -> None:
    existing_feature = {
        "feature_id": "feature_existing",
        "workstream_id": "",
        "title": "现有 Feature",
        "aliases": [],
        "goal_and_boundary": "现有边界",
    }
    content = {
        "work_facts": [
            _fact(
                kind="work_package",
                object_kind="work_package",
                target_ref="wp_replay",
                parent_ref="feature_existing",
                fields={
                    "title": "可重放工作包",
                    "goal_and_boundary": "补齐负责人后形成提案。",
                },
                promotion_signals=[
                    "independent_delivery_boundary",
                    "independent_acceptance",
                ],
            )
        ]
    }
    catalog_context = _CatalogContext(
        _snapshot(features=(existing_feature,))
    )
    source_calls: list[str] = []
    service, compiler, store = _service(
        tmp_path,
        {"turn-source": content},
        {"turn-source": "maintainer_explicit"},
        catalog_context=catalog_context,
        source_calls=source_calls,
    )
    first = service.compose(
        _request(
            request_id="compose-replay-chain-a",
            current=[_current_handle("turn-source", content)],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    decision = _session(store, first)["decision_queue"][0]
    refine_request = _request(
        request_id="compose-replay-chain-refine-a",
        operation="refine",
        session_id=first["composition_session_id"],
        revision=first["composition_revision"],
        answers=[
            DecisionAnswer(
                decision["decision_id"],
                "provide_value",
                (),
                "user_owner_a",
            ).to_dict()
        ],
    )
    refined = service.compose(
        refine_request,
        principal_fingerprint=PRINCIPAL,
    )
    assert refined["status"] == "ready_for_confirmation"
    assert catalog_context.calls == 2
    assert source_calls == ["turn-source", "turn-source"]

    discard_request = _request(
        request_id="compose-replay-chain-discard-a",
        operation="discard",
        session_id=refined["composition_session_id"],
        revision=refined["composition_revision"],
    )
    discarded = service.compose(
        discard_request,
        principal_fingerprint=PRINCIPAL,
    )
    assert discarded["status"] == "discarded"
    assert catalog_context.calls == 2
    assert source_calls == ["turn-source", "turn-source"]
    refine_candidate = store.find_replay_candidate(
        refine_request["request_id"],
        CompositionRequest.from_dict(refine_request).payload_hash,
        principal_fingerprint=PRINCIPAL,
    )
    discard_candidate = store.find_replay_candidate(
        discard_request["request_id"],
        CompositionRequest.from_dict(discard_request).payload_hash,
        principal_fingerprint=PRINCIPAL,
    )
    assert refine_candidate is not None
    assert len(refine_candidate.source_handles) == 1
    assert discard_candidate is not None
    assert discard_candidate.source_handles == ()

    assert service.compose(
        refine_request,
        principal_fingerprint=PRINCIPAL,
    ) == refined
    assert service.compose(
        discard_request,
        principal_fingerprint=PRINCIPAL,
    ) == discarded
    assert len(compiler.calls) == 1
    assert catalog_context.calls == 4
    assert source_calls == [
        "turn-source",
        "turn-source",
        "turn-source",
    ]


def test_idempotency_cas_and_discard_are_atomic(tmp_path: Path) -> None:
    content = {
        "work_facts": [
            _fact(
                kind="feature",
                object_kind="feature",
                target_ref="feature-a",
                fields={"title": "Feature A", "goal_and_boundary": "A"},
            )
        ]
    }
    service, compiler, store = _service(
        tmp_path,
        {"turn-source": content},
        {"turn-source": "maintainer_explicit"},
    )
    request = _request(
        request_id="compose-idempotent-a",
        current=[_current_handle("turn-source", content)],
    )
    first = service.compose(request, principal_fingerprint=PRINCIPAL)
    replay = service.compose(request, principal_fingerprint=PRINCIPAL)
    assert replay == first
    assert len(compiler.calls) == 1

    stale = _request(
        request_id="compose-stale-a",
        operation="refine",
        session_id=first["composition_session_id"],
        revision=first["composition_revision"] + 1,
        answers=[
            {
                "decision_id": "decision-not-used",
                "answer_kind": "provide_value",
                "selected_option_ids": [],
                "value": "x",
            }
        ],
    )
    with pytest.raises(CompositionStoreConflict, match="revision_stale"):
        service.compose(stale, principal_fingerprint=PRINCIPAL)

    discarded = service.compose(
        _request(
            request_id="compose-discard-a",
            operation="discard",
            session_id=first["composition_session_id"],
            revision=first["composition_revision"],
        ),
        principal_fingerprint=PRINCIPAL,
    )
    assert discarded["status"] == "discarded"
    assert discarded["catalog_delivery"]["proposal_overview"]["change_count"] == 0
    session = store.load(
        first["composition_session_id"],
        principal_fingerprint=PRINCIPAL,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
    )
    assert session["status"] == "discarded"
    assert session["source_handles"] == []
    assert session["application_business_args"] is None


def test_store_prune_is_bounded_and_preserves_open_session_cas(
    tmp_path: Path,
) -> None:
    current_time = "2026-07-29T10:00:00+00:00"
    old_time = "2026-07-29T08:00:00+00:00"
    fresh_time = "2026-07-29T09:59:30+00:00"
    store = CompositionSessionStore(
        tmp_path / "prune.sqlite3",
        retention_seconds=60 * 60,
        clock=lambda: current_time,
    )

    def create_session(
        session_id: str,
        request_id: str,
        *,
        status: str,
        timestamp: str,
    ) -> None:
        session = {
            "composition_session_id": session_id,
            "composition_revision": 1,
            "principal_fingerprint": PRINCIPAL,
            "workspace_id": WORKSPACE_ID,
            "project_id": PROJECT_ID,
            "status": status,
            "created_at": timestamp,
            "updated_at": timestamp,
            "source_handles": [],
            "source_receipts": [],
            "source_failures": [],
            "evidence_graph": {},
            "catalog_pointer": {},
            "proposal": {},
            "decision_queue": [],
            "validation_summary": {},
            "application_business_args": None,
        }
        result = {
            "composition_session_id": session_id,
            "composition_revision": 1,
            "status": status,
        }
        store.create(
            request_id=request_id,
            payload_hash=sha256_text(request_id),
            session=session,
            result=result,
        )

    create_session(
        "composition-active-old",
        "request-active-old",
        status="decision_required",
        timestamp=old_time,
    )
    create_session(
        "composition-closed-old",
        "request-closed-old",
        status="closed",
        timestamp=old_time,
    )
    create_session(
        "composition-closed-fresh",
        "request-closed-fresh",
        status="closed",
        timestamp=fresh_time,
    )

    first_prune = store.prune(max_rows=2)
    assert first_prune == {
        "request_receipts_deleted": 2,
        "sessions_deleted": 0,
    }
    second_prune = store.prune(max_rows=2)
    assert second_prune == {
        "request_receipts_deleted": 0,
        "sessions_deleted": 1,
    }
    assert store.find_replay_candidate(
        "request-active-old",
        sha256_text("request-active-old"),
        principal_fingerprint=PRINCIPAL,
    ) is None

    active = store.load(
        "composition-active-old",
        principal_fingerprint=PRINCIPAL,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
    )
    with pytest.raises(
        CompositionStoreConflict,
        match="composition_session_not_found",
    ):
        store.load(
            "composition-closed-old",
            principal_fingerprint=PRINCIPAL,
            workspace_id=WORKSPACE_ID,
            project_id=PROJECT_ID,
        )
    store.load(
        "composition-closed-fresh",
        principal_fingerprint=PRINCIPAL,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
    )

    active["composition_revision"] = 2
    active["updated_at"] = current_time
    active["status"] = "ready_for_confirmation"
    cas = store.compare_and_swap(
        request_id="request-active-cas",
        payload_hash=sha256_text("request-active-cas"),
        expected_revision=1,
        session=active,
        result={
            "composition_session_id": "composition-active-old",
            "composition_revision": 2,
            "status": "ready_for_confirmation",
        },
    )
    assert cas.result["composition_revision"] == 2


def test_existing_progress_compiler_adapter_only_runs_compile_and_dry_run() -> None:
    calls: list[str] = []

    def compile_business_request(**_: Any) -> dict[str, Any]:
        calls.append("compile")
        return {"changes": [{"change": "closed"}]}

    def dry_run_business_request(**kwargs: Any) -> dict[str, Any]:
        calls.append("dry_run")
        assert "confirmed_by_user" not in kwargs
        return {
            "status": "no_op",
            "normalized_business_result": {
                "dry_run": True,
                "catalog_changed": True,
            },
            "business_writes": 0,
        }

    adapter = ExistingProgressCatalogCompiler(
        compile_business_request=compile_business_request,
        dry_run_business_request=dry_run_business_request,
    )
    result = adapter.compile_and_dry_run(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        principal_fingerprint=PRINCIPAL,
        business_args={"feature_creates": [{"client_ref": "feature-a"}]},
    )
    assert result.valid is True
    assert result.compiled_change_count == 1
    assert calls == ["compile", "dry_run"]


def test_store_persists_no_source_locator_or_original_content(tmp_path: Path) -> None:
    db = CompositionSessionStore(tmp_path / "store.sqlite3")
    session = {
        "composition_session_id": "composition-a",
        "composition_revision": 1,
        "principal_fingerprint": PRINCIPAL,
        "workspace_id": WORKSPACE_ID,
        "project_id": PROJECT_ID,
        "status": "no_catalog_changes",
        "created_at": NOW,
        "updated_at": NOW,
        "source_handles": [],
        "source_receipts": [],
        "source_failures": [],
        "evidence_graph": {},
        "catalog_pointer": {},
        "proposal": {},
        "decision_queue": [],
        "validation_summary": {},
        "application_business_args": None,
    }
    result = {"status": "no_catalog_changes"}
    db.create(
        request_id="store-request-a",
        payload_hash=sha256_text("payload"),
        session=session,
        result=result,
    )
    with sqlite3.connect(tmp_path / "store.sqlite3") as connection:
        stored = connection.execute(
            "SELECT session_json FROM composition_sessions"
        ).fetchone()[0]
    assert "locator" not in stored
    assert "raw_chat" not in stored
    assert "full_document" not in stored
