from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

from ....contracts.utils import make_id, now_iso, sha256_text
from .alignment import CatalogAligner, CatalogProposal
from .delivery import project_composition_result
from .contracts import (
    AuthorizedSourceHandle,
    CatalogSnapshot,
    ComposerContractError,
    CompositionRequest,
    ResolveContext,
    canonical_json,
)
from .decisions import (
    DecisionCompressor,
    DecisionItem,
    ResolutionDirectives,
    decision_queue_from_dicts,
)
from .evidence_graph import EvidenceGraphBuilder
from .resolvers import SourceResolverRegistry
from .store import (
    CompositionCommitResult,
    CompositionReplayCandidate,
    CompositionSessionStore,
    CompositionStoreConflict,
)


COMPOSITION_SESSION_SCHEMA = "assist_catalog_composition_session.v1"


class CatalogContextPort(Protocol):
    def load_exact_catalog(
        self,
        *,
        workspace_id: str,
        project_id: str,
        principal_fingerprint: str,
    ) -> CatalogSnapshot: ...


@dataclass(frozen=True)
class CatalogValidationResult:
    valid: bool
    status: str
    reason: str
    compiled_change_count: int
    dry_run_receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "status": self.status,
            "reason": self.reason,
            "compiled_change_count": self.compiled_change_count,
            "dry_run_receipt_digest": self.dry_run_receipt_digest,
        }


class CatalogCompilerPort(Protocol):
    def compile_and_dry_run(
        self,
        *,
        workspace_id: str,
        project_id: str,
        principal_fingerprint: str,
        business_args: Mapping[str, Any],
    ) -> CatalogValidationResult: ...


class ExistingProgressCatalogCompiler:
    """Adapter for the existing Progress compiler and dry-run command path.

    ``compile_business_request`` should be the same compiler used by
    ``apply_public_project_work_catalog_tool``.  ``dry_run_business_request``
    must call that existing application boundary with ``dry_run=True``; this
    adapter intentionally exposes no commit callback.
    """

    def __init__(
        self,
        *,
        compile_business_request: Callable[..., Mapping[str, Any]],
        dry_run_business_request: Callable[..., Mapping[str, Any]],
    ) -> None:
        self._compile = compile_business_request
        self._dry_run = dry_run_business_request

    def compile_and_dry_run(
        self,
        *,
        workspace_id: str,
        project_id: str,
        principal_fingerprint: str,
        business_args: Mapping[str, Any],
    ) -> CatalogValidationResult:
        try:
            compiled = self._compile(
                workspace_id=workspace_id,
                project_id=project_id,
                principal_fingerprint=principal_fingerprint,
                business_args=dict(business_args),
            )
            changes = compiled.get("changes")
            if not isinstance(changes, list) or not changes:
                return CatalogValidationResult(
                    False,
                    "invalid",
                    "catalog_compiler_change_required",
                    0,
                    "",
                )
            preview = self._dry_run(
                workspace_id=workspace_id,
                project_id=project_id,
                principal_fingerprint=principal_fingerprint,
                business_args=dict(business_args),
            )
        except (ValueError, RuntimeError) as exc:
            return CatalogValidationResult(
                False, "invalid", str(exc), 0, ""
            )
        status = str(preview.get("status", ""))
        business_result = preview.get("normalized_business_result", {})
        dry_run = (
            business_result.get("dry_run")
            if isinstance(business_result, Mapping)
            else None
        )
        if dry_run is None:
            dry_run = preview.get("dry_run")
        valid = bool(
            status in {"ok", "accepted", "valid", "preview", "no_op"}
            and dry_run is True
        )
        reason = "" if valid else str(
            preview.get("reason") or "catalog_dry_run_rejected"
        )
        return CatalogValidationResult(
            valid,
            "valid" if valid else "invalid",
            reason,
            len(changes),
            sha256_text(canonical_json(preview)),
        )


class WorkCatalogComposerService:
    def __init__(
        self,
        *,
        store: CompositionSessionStore,
        source_resolvers: SourceResolverRegistry,
        evidence_graph_builder: EvidenceGraphBuilder,
        catalog_context: CatalogContextPort,
        catalog_compiler: CatalogCompilerPort,
        catalog_aligner: CatalogAligner | None = None,
        decision_compressor: DecisionCompressor | None = None,
        clock: Callable[[], str] = now_iso,
        id_factory: Callable[[str], str] = make_id,
    ) -> None:
        self._store = store
        self._source_resolvers = source_resolvers
        self._graph_builder = evidence_graph_builder
        self._catalog_context = catalog_context
        self._catalog_compiler = catalog_compiler
        self._aligner = catalog_aligner or CatalogAligner()
        self._decisions = decision_compressor or DecisionCompressor()
        self._clock = clock
        self._id_factory = id_factory

    def compose(
        self,
        payload: Mapping[str, Any],
        *,
        principal_fingerprint: str,
    ) -> dict[str, Any]:
        request = CompositionRequest.from_dict(payload)
        resolve_context = ResolveContext(
            principal_fingerprint=principal_fingerprint,
            workspace_id=request.workspace_id,
            project_id=request.project_id,
            request_id=request.request_id,
        )
        replay = self._store.find_replay_candidate(
            request.request_id,
            request.payload_hash,
            principal_fingerprint=principal_fingerprint,
        )
        if replay is not None:
            return self._authorize_replay(
                replay,
                request=request,
                resolve_context=resolve_context,
            )
        if request.operation == "discard":
            return self._discard(
                request,
                principal_fingerprint,
                resolve_context,
            )

        previous: dict[str, Any] | None = None
        resolutions = ResolutionDirectives()
        handles = list(request.handles)
        created_at = self._clock()
        if request.operation == "refine":
            previous = self._store.load(
                request.composition_session_id,
                principal_fingerprint=principal_fingerprint,
                workspace_id=request.workspace_id,
                project_id=request.project_id,
            )
            if (
                int(previous["composition_revision"])
                != request.expected_composition_revision
            ):
                raise CompositionStoreConflict(
                    "composition_revision_stale:"
                    + str(int(previous["composition_revision"]))
                )
            previous_queue = decision_queue_from_dicts(
                list(previous["decision_queue"])
            )
            resolutions = self._decisions.interpret_answers(
                previous_queue, request.decision_answers
            )
            existing_handles = [
                AuthorizedSourceHandle.from_dict(item)
                for item in previous["source_handles"]
            ]
            handles = _merge_handles(existing_handles, handles)
            handles = [
                item
                for item in handles
                if item.handle_id not in resolutions.excluded_handle_ids
            ]
            if len(handles) > request.limits.max_sources:
                raise ComposerContractError(
                    "assist_composition_source_limit_exceeded"
                )
            created_at = str(previous["created_at"])

        # The Catalog exact-read boundary is also the live workspace/project
        # authority check.  It must complete before any source handle is read.
        snapshot = self._load_authorized_catalog(
            workspace_id=request.workspace_id,
            project_id=request.project_id,
            principal_fingerprint=principal_fingerprint,
        )
        batch = self._source_resolvers.resolve_many(
            tuple(handles),
            resolve_context,
            max_evidence_chars=request.limits.max_evidence_chars,
        )
        graph = self._graph_builder.build(
            batch.resolved,
            project_id=request.project_id,
        )
        failures = tuple(
            item.to_dict() for item in batch.failures
        ) + graph.extraction_failures
        proposal = self._aligner.align(
            graph,
            snapshot,
            source_failures=failures,
            fact_selections=resolutions.fact_selections,
            target_selections=resolutions.target_selections,
        )
        patched_business_args = self._decisions.apply_business_resolutions(
            proposal.candidate_business_args,
            resolutions,
        )
        queue = self._decisions.compress(
            proposal.issues,
            resolutions=resolutions,
        )
        blocking = [item for item in queue if item.blocking]
        business_change_count = _business_change_count(patched_business_args)

        validation = CatalogValidationResult(
            False,
            "not_run",
            (
                "blocking_decisions_remain"
                if blocking
                else "catalog_change_required"
            ),
            0,
            "",
        )
        application_business_args: dict[str, Any] | None = None
        if not blocking and business_change_count:
            validation = self._catalog_compiler.compile_and_dry_run(
                workspace_id=request.workspace_id,
                project_id=request.project_id,
                principal_fingerprint=principal_fingerprint,
                business_args=patched_business_args,
            )
            if validation.valid:
                application_business_args = patched_business_args

        if blocking:
            status = "decision_required"
        elif business_change_count == 0:
            status = "no_catalog_changes"
        elif application_business_args is None:
            status = "invalid"
        else:
            status = "ready_for_confirmation"

        session_id = (
            self._id_factory("composition")
            if previous is None
            else str(previous["composition_session_id"])
        )
        revision = 1 if previous is None else int(previous["composition_revision"]) + 1
        updated_at = self._clock()
        validation_summary = {
            **validation.to_dict(),
            "source_count": len(handles),
            "resolved_source_count": len(batch.resolved),
            "source_failure_count": len(failures),
            "evidence_fact_count": len(graph.iter_facts()),
            "excluded_fact_count": len(graph.excluded_facts),
            "blocking_decision_count": len(blocking),
            "decision_count": len(queue),
            "business_change_count": business_change_count,
            "answered_decision_ids": sorted(
                resolutions.answered_decision_ids
            ),
        }
        proposal_wire = proposal.to_dict()
        proposal_wire["candidate_business_args"] = patched_business_args
        proposal_wire["proposal_digest"] = sha256_text(
            canonical_json(
                {
                    **proposal_wire,
                    "proposal_digest": "",
                }
            )
        )
        receipts = [item.receipt.to_dict() for item in batch.resolved]
        result = _result(
            session_id=session_id,
            revision=revision,
            status=status,
            source_receipts=receipts,
            source_failures=list(failures),
            proposal=proposal_wire,
            decision_queue=queue,
            validation_summary=validation_summary,
            application_business_args=application_business_args,
            snapshot=snapshot,
        )
        session = {
            "session_schema": COMPOSITION_SESSION_SCHEMA,
            "composition_session_id": session_id,
            "composition_revision": revision,
            "principal_fingerprint": principal_fingerprint,
            "workspace_id": request.workspace_id,
            "project_id": request.project_id,
            "status": status,
            "source_handles": [item.to_dict() for item in handles],
            "source_receipts": receipts,
            "source_failures": list(failures),
            "evidence_graph": graph.to_dict(),
            "catalog_pointer": _catalog_pointer(snapshot),
            "proposal": proposal_wire,
            "decision_queue": [item.to_dict() for item in queue],
            "validation_summary": validation_summary,
            "application_business_args": application_business_args,
            "created_at": created_at,
            "updated_at": updated_at,
        }
        if previous is None:
            committed = self._store.create(
                request_id=request.request_id,
                payload_hash=request.payload_hash,
                session=session,
                result=result,
            )
        else:
            committed = self._store.compare_and_swap(
                request_id=request.request_id,
                payload_hash=request.payload_hash,
                expected_revision=request.expected_composition_revision,
                session=session,
                result=result,
            )
        return self._return_commit(
            committed,
            request=request,
            resolve_context=resolve_context,
            authorized_snapshot=snapshot,
            preflight_handles=(
                tuple(handles) if not batch.failures else None
            ),
        )

    def _discard(
        self,
        request: CompositionRequest,
        principal_fingerprint: str,
        resolve_context: ResolveContext,
    ) -> dict[str, Any]:
        previous = self._store.load(
            request.composition_session_id,
            principal_fingerprint=principal_fingerprint,
            workspace_id=request.workspace_id,
            project_id=request.project_id,
        )
        if (
            int(previous["composition_revision"])
            != request.expected_composition_revision
        ):
            raise CompositionStoreConflict(
                "composition_revision_stale:"
                + str(int(previous["composition_revision"]))
            )
        revision = request.expected_composition_revision + 1
        updated_at = self._clock()
        discard_validation_summary = {
            "valid": False,
            "status": "discarded",
            "reason": "composition_discarded_by_request",
            "compiled_change_count": 0,
            "dry_run_receipt_digest": "",
            "source_count": 0,
            "resolved_source_count": 0,
            "source_failure_count": 0,
            "evidence_fact_count": 0,
            "excluded_fact_count": 0,
            "blocking_decision_count": 0,
            "decision_count": 0,
            "business_change_count": 0,
            "answered_decision_ids": [],
        }
        result = _result(
            session_id=request.composition_session_id,
            revision=revision,
            status="discarded",
            source_receipts=[],
            source_failures=[],
            proposal={},
            decision_queue=(),
            validation_summary=discard_validation_summary,
            application_business_args=None,
            snapshot=None,
        )
        session = {
            "session_schema": COMPOSITION_SESSION_SCHEMA,
            "composition_session_id": request.composition_session_id,
            "composition_revision": revision,
            "principal_fingerprint": principal_fingerprint,
            "workspace_id": request.workspace_id,
            "project_id": request.project_id,
            "status": "discarded",
            "source_handles": [],
            "source_receipts": [],
            "source_failures": [],
            "evidence_graph": {},
            "catalog_pointer": {},
            "proposal": {},
            "decision_queue": [],
            "validation_summary": discard_validation_summary,
            "application_business_args": None,
            "created_at": str(previous["created_at"]),
            "updated_at": updated_at,
        }
        committed = self._store.compare_and_swap(
            request_id=request.request_id,
            payload_hash=request.payload_hash,
            expected_revision=request.expected_composition_revision,
            session=session,
            result=result,
        )
        return self._return_commit(
            committed,
            request=request,
            resolve_context=resolve_context,
        )

    def _return_commit(
        self,
        committed: CompositionCommitResult,
        *,
        request: CompositionRequest,
        resolve_context: ResolveContext,
        authorized_snapshot: CatalogSnapshot | None = None,
        preflight_handles: tuple[AuthorizedSourceHandle, ...] | None = None,
    ) -> dict[str, Any]:
        candidate = committed.replay_candidate
        if candidate is None:
            return dict(committed.result)
        return self._authorize_replay(
            candidate,
            request=request,
            resolve_context=resolve_context,
            authorized_snapshot=authorized_snapshot,
            preflight_handles=preflight_handles,
        )

    def _authorize_replay(
        self,
        candidate: CompositionReplayCandidate,
        *,
        request: CompositionRequest,
        resolve_context: ResolveContext,
        authorized_snapshot: CatalogSnapshot | None = None,
        preflight_handles: tuple[AuthorizedSourceHandle, ...] | None = None,
    ) -> dict[str, Any]:
        if candidate.workspace_id != request.workspace_id:
            raise CompositionStoreConflict(
                "composition_request_workspace_mismatch"
            )
        if candidate.project_id != request.project_id:
            raise CompositionStoreConflict(
                "composition_request_project_mismatch"
            )
        if (
            candidate.composition_session_id
            != str(candidate.result.get("composition_session_id", ""))
            or candidate.composition_revision
            != int(candidate.result.get("composition_revision", -1))
        ):
            raise CompositionStoreConflict(
                "composition_request_result_binding_mismatch"
            )

        snapshot = authorized_snapshot or self._load_authorized_catalog(
            workspace_id=request.workspace_id,
            project_id=request.project_id,
            principal_fingerprint=resolve_context.principal_fingerprint,
        )
        if (
            candidate.result.get("status") == "ready_for_confirmation"
            and not snapshot.can_manage_catalog
        ):
            raise PermissionError("catalog_manage_permission_denied")
        if (
            candidate.result.get("status") != "discarded"
            and candidate.catalog_pointer != _catalog_pointer(snapshot)
        ):
            raise CompositionStoreConflict(
                "composition_catalog_fence_changed_new_request_required"
            )

        handles = tuple(
            AuthorizedSourceHandle.from_dict(item)
            for item in candidate.source_handles
        )
        already_preflighted = bool(
            preflight_handles is not None
            and [item.to_dict() for item in preflight_handles]
            == [item.to_dict() for item in handles]
        )
        if not already_preflighted:
            # Replay is all-or-nothing: unlike a new composition, a revoked,
            # stale, malformed, digest-mismatched, misattributed, or
            # range-expanded handle cannot return an older proposal.
            for handle in handles:
                self._source_resolvers.resolve_one(handle, resolve_context)
        return dict(candidate.result)

    def _load_authorized_catalog(
        self,
        *,
        workspace_id: str,
        project_id: str,
        principal_fingerprint: str,
    ) -> CatalogSnapshot:
        snapshot = self._catalog_context.load_exact_catalog(
            workspace_id=workspace_id,
            project_id=project_id,
            principal_fingerprint=principal_fingerprint,
        )
        if snapshot.principal_fingerprint != principal_fingerprint:
            raise ComposerContractError("catalog_context_principal_mismatch")
        if snapshot.project_id != project_id:
            raise ComposerContractError("catalog_context_project_mismatch")
        return snapshot


def _result(
    *,
    session_id: str,
    revision: int,
    status: str,
    source_receipts: list[dict[str, Any]],
    source_failures: list[dict[str, Any]],
    proposal: dict[str, Any],
    decision_queue: tuple[DecisionItem, ...] | list[DecisionItem],
    validation_summary: dict[str, Any],
    application_business_args: dict[str, Any] | None,
    snapshot: CatalogSnapshot | None,
) -> dict[str, Any]:
    return project_composition_result(
        status=status,
        session_id=session_id,
        revision=revision,
        proposal=proposal,
        decisions=tuple(decision_queue),
        validation_summary=validation_summary,
        application_business_args=application_business_args,
        source_count=int(validation_summary.get("source_count", len(source_receipts))),
        resolved_source_count=int(
            validation_summary.get("resolved_source_count", len(source_receipts))
        ),
        source_failure_count=int(
            validation_summary.get("source_failure_count", len(source_failures))
        ),
        snapshot=snapshot,
    )


def _merge_handles(
    existing: list[AuthorizedSourceHandle],
    incoming: list[AuthorizedSourceHandle],
) -> list[AuthorizedSourceHandle]:
    merged: dict[str, AuthorizedSourceHandle] = {}
    semantic_handles: dict[str, AuthorizedSourceHandle] = {}
    for handle in [*existing, *incoming]:
        current = merged.get(handle.handle_id)
        if current is not None and current.to_dict() != handle.to_dict():
            raise ComposerContractError("composition_source_handle_id_conflict")
        semantic_current = semantic_handles.get(handle.semantic_identity)
        if semantic_current is not None:
            # Preserve the session's first concrete handle.  Source-removal
            # decisions refer to that stable id, so a freshly issued alias of
            # the same exact source cannot bypass the decision on refine.
            continue
        merged[handle.handle_id] = handle
        semantic_handles[handle.semantic_identity] = handle
    return [merged[key] for key in sorted(merged)]


def _catalog_pointer(snapshot: CatalogSnapshot) -> dict[str, Any]:
    """Return the complete authority fence used to compile a proposal."""

    return {
        "catalog_revision": snapshot.catalog_revision,
        "exact_catalog_selector_digest": sha256_text(
            canonical_json(snapshot.exact_catalog_selector)
        ),
        "governed_scope_ref": snapshot.governed_scope_ref,
        "acl_version": snapshot.acl_version,
        "lifecycle_epoch": snapshot.lifecycle_epoch,
    }


def _business_change_count(business_args: Mapping[str, Any]) -> int:
    return sum(
        len(business_args[name])
        for name in (
            "workstream_creates",
            "workstream_updates",
            "feature_creates",
            "feature_updates",
            "work_package_creates",
            "work_package_updates",
            "proposal_acceptances",
            "proposal_rejections",
        )
    )


__all__ = [
    "COMPOSITION_SESSION_SCHEMA",
    "CatalogCompilerPort",
    "CatalogContextPort",
    "CatalogValidationResult",
    "ExistingProgressCatalogCompiler",
    "WorkCatalogComposerService",
]
