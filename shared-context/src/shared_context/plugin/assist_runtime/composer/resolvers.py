from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

from ....contracts.utils import now_iso, sha256_text
from .contracts import (
    HANDLE_KINDS,
    AuthorizedSourceHandle,
    ComposerContractError,
    ResolveContext,
    ResolvedSourceEvidence,
    SourceReadResult,
    SourceReceipt,
    canonical_json,
)


class SourceResolverPort(Protocol):
    @property
    def handle_kind(self) -> str: ...

    def resolve(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> SourceReadResult: ...


class HandleSealVerifier(Protocol):
    """Mandatory pre-reader verification of one issued handle kind."""

    @property
    def handle_kind(self) -> str: ...

    def verify(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None: ...


class SourceResolutionError(RuntimeError):
    def __init__(
        self,
        reason: str,
        *,
        category: str = "unavailable",
        handle_id: str = "",
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.category = category
        self.handle_id = handle_id


@dataclass(frozen=True)
class SourceResolutionFailure:
    handle_id: str
    handle_kind: str
    category: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "handle_id": self.handle_id,
            "handle_kind": self.handle_kind,
            "category": self.category,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ResolutionBatch:
    resolved: tuple[ResolvedSourceEvidence, ...]
    failures: tuple[SourceResolutionFailure, ...]


class CallbackHandleSealVerifier:
    """Typed verifier adapter; unlike a resolver it never reads content."""

    def __init__(
        self,
        handle_kind: str,
        verifier: Callable[
            [AuthorizedSourceHandle, ResolveContext], None
        ],
    ) -> None:
        if handle_kind not in HANDLE_KINDS:
            raise ValueError("handle_seal_verifier_kind_invalid")
        if not callable(verifier):
            raise ValueError("handle_seal_verifier_callback_required")
        self._handle_kind = handle_kind
        self._verifier = verifier

    @property
    def handle_kind(self) -> str:
        return self._handle_kind

    def verify(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> None:
        if handle.handle_kind != self._handle_kind:
            raise SourceResolutionError(
                "handle_seal_verifier_kind_mismatch",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )
        try:
            result = self._verifier(handle, context)
        except SourceResolutionError:
            raise
        except PermissionError as exc:
            raise SourceResolutionError(
                "handle_seal_permission_denied",
                category="permission_denied",
                handle_id=handle.handle_id,
            ) from exc
        except (ValueError, ComposerContractError) as exc:
            raise SourceResolutionError(
                _safe_reason(str(exc), fallback="handle_seal_invalid"),
                category=_classify_failure(str(exc)),
                handle_id=handle.handle_id,
            ) from exc
        except Exception as exc:
            raise SourceResolutionError(
                _safe_reason(str(exc), fallback="handle_seal_unavailable"),
                category="unavailable",
                handle_id=handle.handle_id,
            ) from exc
        if result is not None:
            raise SourceResolutionError(
                "handle_seal_verifier_result_invalid",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )


class CallbackSourceResolver:
    """Typed adapter around one existing exact-read authority.

    The callback remains owned by the source subsystem (Host adapter,
    Conversation Runtime, Artifact Registry, central exact reader, or Progress
    Application Query).  This adapter never receives a filesystem path or a
    locator and cannot bypass that subsystem's permission checks.
    """

    def __init__(
        self,
        handle_kind: str,
        reader: Callable[[AuthorizedSourceHandle, ResolveContext], SourceReadResult],
    ) -> None:
        if handle_kind not in HANDLE_KINDS:
            raise ValueError("source_resolver_handle_kind_invalid")
        self._handle_kind = handle_kind
        self._reader = reader

    @property
    def handle_kind(self) -> str:
        return self._handle_kind

    def resolve(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> SourceReadResult:
        if handle.handle_kind != self._handle_kind:
            raise SourceResolutionError(
                "source_resolver_handle_kind_mismatch",
                category="invalid_handle",
                handle_id=handle.handle_id,
            )
        try:
            return self._reader(handle, context)
        except SourceResolutionError:
            raise
        except PermissionError as exc:
            raise SourceResolutionError(
                "source_permission_denied",
                category="permission_denied",
                handle_id=handle.handle_id,
            ) from exc
        except FileNotFoundError as exc:
            raise SourceResolutionError(
                "source_not_found",
                category="stale",
                handle_id=handle.handle_id,
            ) from exc
        except (ValueError, ComposerContractError) as exc:
            raise SourceResolutionError(
                _safe_reason(str(exc), fallback="source_read_invalid"),
                category=_classify_failure(str(exc)),
                handle_id=handle.handle_id,
            ) from exc
        except Exception as exc:
            raise SourceResolutionError(
                _safe_reason(str(exc), fallback="source_read_failed"),
                category="unavailable",
                handle_id=handle.handle_id,
            ) from exc


class CurrentTurnAnchorResolver(CallbackSourceResolver):
    def __init__(
        self,
        reader: Callable[[AuthorizedSourceHandle, ResolveContext], SourceReadResult],
    ) -> None:
        super().__init__("current_turn_anchor", reader)


class ConversationSliceResolver(CallbackSourceResolver):
    def __init__(
        self,
        reader: Callable[[AuthorizedSourceHandle, ResolveContext], SourceReadResult],
    ) -> None:
        super().__init__("conversation_slice", reader)


class ArtifactViewResolver(CallbackSourceResolver):
    def __init__(
        self,
        reader: Callable[[AuthorizedSourceHandle, ResolveContext], SourceReadResult],
    ) -> None:
        super().__init__("artifact_view", reader)


class CentralExactResourceResolver(CallbackSourceResolver):
    def __init__(
        self,
        reader: Callable[[AuthorizedSourceHandle, ResolveContext], SourceReadResult],
    ) -> None:
        super().__init__("central_exact_resource", reader)


class PublicWorkItemResolver(CallbackSourceResolver):
    def __init__(
        self,
        reader: Callable[[AuthorizedSourceHandle, ResolveContext], SourceReadResult],
    ) -> None:
        super().__init__("public_work_item", reader)


class SourceResolverRegistry:
    def __init__(
        self,
        resolvers: tuple[SourceResolverPort, ...] | list[SourceResolverPort],
        *,
        seal_verifiers: (
            tuple[HandleSealVerifier, ...] | list[HandleSealVerifier]
        ),
        clock: Callable[[], str] = now_iso,
    ) -> None:
        self._resolvers: dict[str, SourceResolverPort] = {}
        self._seal_verifiers: dict[str, HandleSealVerifier] = {}
        self._clock = clock
        for resolver in resolvers:
            kind = str(resolver.handle_kind)
            if kind not in HANDLE_KINDS:
                raise ValueError("source_resolver_handle_kind_invalid")
            if kind in self._resolvers:
                raise ValueError("source_resolver_handle_kind_duplicate:" + kind)
            self._resolvers[kind] = resolver
        for verifier in seal_verifiers:
            kind = str(verifier.handle_kind)
            if kind not in HANDLE_KINDS:
                raise ValueError("handle_seal_verifier_kind_invalid")
            if kind in self._seal_verifiers:
                raise ValueError("handle_seal_verifier_kind_duplicate:" + kind)
            self._seal_verifiers[kind] = verifier
        if set(self._seal_verifiers) != set(self._resolvers):
            raise ValueError("handle_seal_verifier_coverage_mismatch")

    @property
    def registered_kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._resolvers))

    @property
    def seal_verifier_kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._seal_verifiers))

    def resolve_one(
        self,
        handle: AuthorizedSourceHandle,
        context: ResolveContext,
    ) -> ResolvedSourceEvidence:
        if handle.project_binding != context.project_id:
            raise SourceResolutionError(
                "authorized_source_project_mismatch",
                category="project_mismatch",
                handle_id=handle.handle_id,
            )
        if handle.principal_fingerprint != context.principal_fingerprint:
            raise SourceResolutionError(
                "authorized_source_principal_mismatch",
                category="permission_denied",
                handle_id=handle.handle_id,
            )
        resolver = self._resolvers.get(handle.handle_kind)
        if resolver is None:
            raise SourceResolutionError(
                "source_resolver_not_registered",
                category="unsupported_source",
                handle_id=handle.handle_id,
            )
        self._seal_verifiers[handle.handle_kind].verify(handle, context)
        result = resolver.resolve(handle, context)
        self._validate_result(handle, result)
        receipt = SourceReceipt.create(
            handle,
            result,
            project_id=context.project_id,
            resolved_at=self._clock(),
        )
        return ResolvedSourceEvidence(handle=handle, receipt=receipt, content=result.content)

    def resolve_many(
        self,
        handles: tuple[AuthorizedSourceHandle, ...],
        context: ResolveContext,
        *,
        max_evidence_chars: int,
    ) -> ResolutionBatch:
        resolved: list[ResolvedSourceEvidence] = []
        failures: list[SourceResolutionFailure] = []
        evidence_chars = 0
        for handle in handles:
            try:
                evidence = self.resolve_one(handle, context)
                current_chars = len(canonical_json(evidence.content))
                evidence_chars += current_chars
                if evidence_chars > max_evidence_chars:
                    evidence_chars -= current_chars
                    raise SourceResolutionError(
                        "composition_evidence_budget_exceeded",
                        category="budget_exceeded",
                        handle_id=handle.handle_id,
                    )
                resolved.append(evidence)
            except SourceResolutionError as exc:
                failures.append(
                    SourceResolutionFailure(
                        handle.handle_id,
                        handle.handle_kind,
                        exc.category,
                        _safe_reason(
                            exc.reason,
                            fallback="source_resolution_failed",
                        ),
                    )
                )
        return ResolutionBatch(tuple(resolved), tuple(failures))

    @staticmethod
    def _validate_result(
        handle: AuthorizedSourceHandle,
        result: SourceReadResult,
    ) -> None:
        if result.source_content_digest != handle.content_digest:
            raise SourceResolutionError(
                "authorized_source_digest_mismatch",
                category="digest_mismatch",
                handle_id=handle.handle_id,
            )
        if canonical_json(result.actual_version_fence) != canonical_json(
            handle.version_fence
        ):
            raise SourceResolutionError(
                "authorized_source_version_fence_stale",
                category="stale",
                handle_id=handle.handle_id,
            )
        if result.actor_attribution_basis != handle.actor_attribution_basis:
            raise SourceResolutionError(
                "authorized_source_actor_attribution_mismatch",
                category="attribution_mismatch",
                handle_id=handle.handle_id,
            )
        expected_route = str(handle.version_fence.get("route_scope", ""))
        if expected_route and result.route_scope != expected_route:
            raise SourceResolutionError(
                "authorized_source_route_scope_mismatch",
                category="stale",
                handle_id=handle.handle_id,
            )
        allowed = {canonical_json(item.to_dict()) for item in handle.allowed_ranges}
        resolved = {canonical_json(item.to_dict()) for item in result.resolved_ranges}
        if not resolved or not resolved.issubset(allowed):
            raise SourceResolutionError(
                "authorized_source_range_expansion_forbidden",
                category="permission_denied",
                handle_id=handle.handle_id,
            )


def _classify_failure(reason: str) -> str:
    lowered = reason.casefold()
    if "permission" in lowered or "grant" in lowered or "principal" in lowered:
        return "permission_denied"
    if "project" in lowered and "mismatch" in lowered:
        return "project_mismatch"
    if "digest" in lowered:
        return "digest_mismatch"
    if "stale" in lowered or "revision" in lowered or "generation" in lowered:
        return "stale"
    return "invalid_handle"


def _safe_reason(reason: str, *, fallback: str) -> str:
    value = str(reason or "").strip()
    if (
        value
        and len(value) <= 192
        and all(
            character.islower()
            or character.isdigit()
            or character in "_:.-,"
            for character in value
        )
    ):
        return value
    if not value:
        return fallback
    return fallback + ":" + sha256_text(value).removeprefix("sha256:")[:16]


__all__ = [
    "ArtifactViewResolver",
    "CallbackHandleSealVerifier",
    "CallbackSourceResolver",
    "CentralExactResourceResolver",
    "ConversationSliceResolver",
    "CurrentTurnAnchorResolver",
    "HandleSealVerifier",
    "PublicWorkItemResolver",
    "ResolutionBatch",
    "SourceResolutionError",
    "SourceResolutionFailure",
    "SourceResolverPort",
    "SourceResolverRegistry",
]
