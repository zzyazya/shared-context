from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from shared_context.contracts.assist_public_work import WORK_VIEW_TOKEN_SCHEMA

from ._validation import (
    AssistDomainError,
    nonnegative_int,
    positive_int,
    public_project_id,
    require_exact_fields,
    require_mapping,
    sha256_digest,
)


@dataclass(frozen=True)
class WorkViewToken:
    project_id: str
    principal_fingerprint: str
    scope_lifecycle_epoch: int
    acl_version: int
    catalog_revision: int
    source_generation: int
    query_view_generation: int
    focus_digest: str
    visible_object_digest: str

    def __post_init__(self) -> None:
        public_project_id(self.project_id)
        sha256_digest(self.principal_fingerprint, "principal_fingerprint")
        positive_int(self.scope_lifecycle_epoch, "scope_lifecycle_epoch")
        positive_int(self.acl_version, "acl_version")
        nonnegative_int(self.catalog_revision, "catalog_revision")
        nonnegative_int(self.source_generation, "source_generation")
        nonnegative_int(self.query_view_generation, "query_view_generation")
        sha256_digest(self.focus_digest, "focus_digest")
        sha256_digest(self.visible_object_digest, "visible_object_digest")
        if self.query_view_generation > self.source_generation:
            raise AssistDomainError("work_view_generation_ahead_of_source")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": WORK_VIEW_TOKEN_SCHEMA,
            "project_id": self.project_id,
            "principal_fingerprint": self.principal_fingerprint,
            "scope_lifecycle_epoch": self.scope_lifecycle_epoch,
            "acl_version": self.acl_version,
            "catalog_revision": self.catalog_revision,
            "source_generation": self.source_generation,
            "query_view_generation": self.query_view_generation,
            "focus_digest": self.focus_digest,
            "visible_object_digest": self.visible_object_digest,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkViewToken":
        data = require_mapping(value, "work_view_token")
        require_exact_fields(
            data,
            {
                "schema",
                "project_id",
                "principal_fingerprint",
                "scope_lifecycle_epoch",
                "acl_version",
                "catalog_revision",
                "source_generation",
                "query_view_generation",
                "focus_digest",
                "visible_object_digest",
            },
            "work_view_token",
        )
        if data["schema"] != WORK_VIEW_TOKEN_SCHEMA:
            raise AssistDomainError("work_view_token_schema_invalid")
        return cls(
            project_id=public_project_id(data["project_id"]),
            principal_fingerprint=sha256_digest(
                data["principal_fingerprint"], "principal_fingerprint"
            ),
            scope_lifecycle_epoch=positive_int(
                data["scope_lifecycle_epoch"], "scope_lifecycle_epoch"
            ),
            acl_version=positive_int(data["acl_version"], "acl_version"),
            catalog_revision=nonnegative_int(
                data["catalog_revision"], "catalog_revision"
            ),
            source_generation=nonnegative_int(
                data["source_generation"], "source_generation"
            ),
            query_view_generation=nonnegative_int(
                data["query_view_generation"], "query_view_generation"
            ),
            focus_digest=sha256_digest(data["focus_digest"], "focus_digest"),
            visible_object_digest=sha256_digest(
                data["visible_object_digest"], "visible_object_digest"
            ),
        )


__all__ = ["WORK_VIEW_TOKEN_SCHEMA", "WorkViewToken"]
