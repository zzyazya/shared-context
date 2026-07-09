from __future__ import annotations

from pathlib import Path
from typing import Any

from ..contracts.audit import AuditLog
from ..contracts.models import ReadResult
from .source_reader import LocalSourceReader
from .state import LocalState

class OwnerLocalSidecar:
    def __init__(self, ctx_home: Path, team_home: Path | None = None):
        self.state = LocalState(ctx_home, team_home)
        self.paths = self.state.paths

    def describe_resource(self, resource_id: str) -> dict[str, Any]:
        resource = self.state.find_resource(resource_id)
        if resource is None:
            return {"status": "not_found", "resource_id": resource_id}
        return {
            "status": "ok",
            "resource_id": resource_id,
            "title": resource.title,
            "summary": resource.content_index.summary,
            "last_known_hash": resource.source.last_known_hash,
            "owner_user_id": resource.owner_user_id,
        }

    def read_resource_content(self, resource_id: str, requester_user_id: str, load_mode: str = "full_text", nonce: str = "") -> ReadResult:
        policies = self.state.get_policies()
        if not policies.owner_read_through_enabled:
            self._audit("owner_read", requester_user_id, resource_id, "deny", "owner_read_through_disabled", {"nonce": nonce})
            return ReadResult("forbidden", resource_id, reason="owner_read_through_disabled", loaded_mode=load_mode)
        if resource_id not in self.state.owner_allowlist():
            self._audit("owner_read", requester_user_id, resource_id, "deny", "resource_not_in_owner_allowlist", {"nonce": nonce})
            return ReadResult("forbidden", resource_id, reason="resource_not_in_owner_allowlist", loaded_mode=load_mode)
        identity = self.state.get_identity()
        resource = self.state.find_resource(resource_id)
        if identity is None or resource is None:
            self._audit("owner_read", requester_user_id, resource_id, "deny", "missing_owner_state", {"nonce": nonce})
            return ReadResult("missing", resource_id, reason="missing_owner_state", loaded_mode=load_mode)
        if resource.owner_user_id != identity.user_id:
            self._audit("owner_read", requester_user_id, resource_id, "deny", "owner_mismatch", {"nonce": nonce})
            return ReadResult("forbidden", resource_id, reason="owner_mismatch", loaded_mode=load_mode)
        workspace = self.state.find_workspace(resource.workspace_id) if resource.workspace_id else None
        reader = LocalSourceReader(policies)
        result = reader.read_source_resource(resource, workspace, load_mode=load_mode)
        result.source_boundary = "owner_side_read_through"
        self._audit(
            "owner_read",
            requester_user_id,
            resource_id,
            "allow" if result.status == "readable_now" else "deny",
            result.reason or result.status,
            {"nonce": nonce, "loaded_mode": result.loaded_mode},
        )
        return result

    def read_resource_slice(
        self,
        resource_id: str,
        requester_user_id: str,
        operation: str = "summary",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
        nonce: str = "",
    ) -> dict[str, Any]:
        policies = self.state.get_policies()
        if not policies.owner_read_through_enabled:
            self._audit("owner_read_slice", requester_user_id, resource_id, "deny", "owner_read_through_disabled", {"nonce": nonce})
            return {"status": "forbidden", "resource_id": resource_id, "reason": "owner_read_through_disabled"}
        if resource_id not in self.state.owner_allowlist():
            self._audit("owner_read_slice", requester_user_id, resource_id, "deny", "resource_not_in_owner_allowlist", {"nonce": nonce})
            return {"status": "forbidden", "resource_id": resource_id, "reason": "resource_not_in_owner_allowlist"}
        identity = self.state.get_identity()
        resource = self.state.find_resource(resource_id)
        if identity is None or resource is None:
            self._audit("owner_read_slice", requester_user_id, resource_id, "deny", "missing_owner_state", {"nonce": nonce})
            return {"status": "missing", "resource_id": resource_id, "reason": "missing_owner_state"}
        if resource.owner_user_id != identity.user_id:
            self._audit("owner_read_slice", requester_user_id, resource_id, "deny", "owner_mismatch", {"nonce": nonce})
            return {"status": "forbidden", "resource_id": resource_id, "reason": "owner_mismatch"}
        workspace = self.state.find_workspace(resource.workspace_id) if resource.workspace_id else None
        result = LocalSourceReader(policies).read_source_resource_slice(
            resource,
            workspace,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
        )
        result["source_boundary"] = "owner_side_read_through"
        self._audit(
            "owner_read_slice",
            requester_user_id,
            resource_id,
            "allow" if result.get("status") == "readable_now" else "deny",
            str(result.get("reason") or result.get("status") or ""),
            {"nonce": nonce, "operation": operation, "loaded_mode": result.get("loaded_mode", "")},
        )
        return result

    def get_resource_hash(self, resource_id: str) -> dict[str, Any]:
        resource = self.state.find_resource(resource_id)
        if resource is None:
            return {"status": "not_found", "resource_id": resource_id}
        return {"status": "ok", "resource_id": resource_id, "content_hash": resource.source.last_known_hash}

    def _audit(self, action: str, actor: str, resource_id: str, decision: str, reason: str, payload: dict[str, Any] | None = None) -> None:
        AuditLog(self.paths).record(
            "owner_sidecar",
            actor_user_id=actor,
            action=action,
            decision=decision,
            reason=reason,
            resource_id=resource_id,
            payload=payload or {},
        )


