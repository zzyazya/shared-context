from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def default_home() -> Path:
    raw = os.environ.get("SHARED_CONTEXT_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".shared-context"


def default_team_home(local_home: Path | None = None) -> Path:
    raw = os.environ.get("SHARED_CONTEXT_TEAM_HOME")
    if raw:
        return Path(raw).expanduser()
    root = local_home or default_home()
    return root / "team-broker"


@dataclass
class ContextPaths:
    root: Path | None = None
    team_root: Path | None = None

    def __post_init__(self) -> None:
        self.root = (self.root or default_home()).expanduser().resolve()
        self.team_root = (self.team_root or default_team_home(self.root)).expanduser().resolve()

    @property
    def lock_path(self) -> Path:
        return self.root / ".lock"

    @property
    def identity(self) -> Path:
        return self.root / "identity.json"

    @property
    def device(self) -> Path:
        return self.root / "device.json"

    @property
    def workspaces(self) -> Path:
        return self.root / "workspaces.json"

    @property
    def policies(self) -> Path:
        return self.root / "policies.local.json"

    @property
    def config(self) -> Path:
        return self.root / "config.json"

    @property
    def resources(self) -> Path:
        return self.root / "resources.local.json"

    @property
    def owner_allowlist(self) -> Path:
        return self.root / "owner-allowlist.json"

    @property
    def runtime(self) -> Path:
        return self.root / "runtime"

    @property
    def runtime_detectors(self) -> Path:
        return self.runtime / "detectors.json"

    @property
    def runtime_policies(self) -> Path:
        return self.runtime / "policies.json"

    @property
    def runtime_abilities(self) -> Path:
        return self.runtime / "abilities.json"

    @property
    def runtime_pending_tasks(self) -> Path:
        return self.runtime / "pending_tasks.jsonl"

    @property
    def queue(self) -> Path:
        return self.root / "queue"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def cache(self) -> Path:
        return self.root / "cache"

    @property
    def central_search_cache(self) -> Path:
        return self.cache / "central-search"

    @property
    def central_search_results_cache(self) -> Path:
        return self.central_search_cache / "results"

    @property
    def central_search_candidates_cache(self) -> Path:
        return self.central_search_cache / "candidates"

    @property
    def local_search_cache(self) -> Path:
        return self.cache / "local-search"

    @property
    def requests_outbox(self) -> Path:
        return self.queue / "access-requests"

    @property
    def local_generated_resources(self) -> Path:
        return self.root / "resources"

    @property
    def local_design_resources(self) -> Path:
        return self.local_generated_resources / "design-thinking"

    @property
    def runtime_design_thinking(self) -> Path:
        return self.runtime / "design-thinking"

    @property
    def queue_design_thinking(self) -> Path:
        return self.queue / "routes" / "design_thinking"

    @property
    def queue_design_publish(self) -> Path:
        return self.queue / "central-publish" / "design_thinking.jsonl"

    @property
    def conversation_inbox(self) -> Path:
        return self.queue / "conversation-inbox"

    @property
    def conversation_inbox_index(self) -> Path:
        return self.runtime / "conversation-inbox" / "index.json"

    @property
    def artifact_inbox(self) -> Path:
        return self.queue / "artifact-inbox"

    @property
    def artifact_inbox_index(self) -> Path:
        return self.runtime / "artifact-inbox" / "index.json"

    @property
    def artifact_inbox_journal(self) -> Path:
        return self.artifact_inbox / "observations.jsonl"

    @property
    def team_overview_root(self) -> Path:
        return self.team_root / "overview"

    @property
    def team_resources(self) -> Path:
        return self.team_root / "resources"

    @property
    def team_projects(self) -> Path:
        return self.team_root / "projects"

    @property
    def team_users(self) -> Path:
        return self.team_root / "users"

    @property
    def team_admins(self) -> Path:
        return self.team_users / "admins.json"

    @property
    def team_capabilities(self) -> Path:
        return self.team_root / "capabilities"

    @property
    def team_timeline_root(self) -> Path:
        return self.team_root / "timeline"

    @property
    def team_steward_actions(self) -> Path:
        return self.team_timeline_root / "steward_actions"

    @property
    def team_maintenance_jobs(self) -> Path:
        return self.team_timeline_root / "maintenance_jobs"

    @property
    def team_authorized_summaries(self) -> Path:
        return self.team_resources / "authorized_summaries"

    @property
    def team_generated_resources(self) -> Path:
        return self.team_resources / "generated"

    @property
    def team_design_proposals(self) -> Path:
        return self.team_root / "proposals" / "design-thinking"

    @property
    def team_indexes_root(self) -> Path:
        return self.team_root / "indexes"

    @property
    def team_search_index(self) -> Path:
        return self.team_indexes_root / "search"

    @property
    def team_search_current(self) -> Path:
        return self.team_search_index / "current.json"

    @property
    def team_search_generations(self) -> Path:
        return self.team_search_index / "generations"

    @property
    def team_search_docs(self) -> Path:
        return self.team_search_index / "docs"

    @property
    def team_search_by_question_type(self) -> Path:
        return self.team_search_index / "by_question_type"

    @property
    def team_search_by_design_object(self) -> Path:
        return self.team_search_index / "by_design_object"

    @property
    def team_search_by_artifact_member(self) -> Path:
        return self.team_search_index / "by_artifact_member"

    @property
    def team_search_lexical(self) -> Path:
        return self.team_search_index / "lexical"

    @property
    def team_search_terms(self) -> Path:
        return self.team_search_lexical / "terms"

    @property
    def team_search_entities(self) -> Path:
        return self.team_search_lexical / "entities"

    @property
    def team_search_lexical_stats(self) -> Path:
        return self.team_search_lexical / "stats.json"

    @property
    def team_index_by_project(self) -> Path:
        return self.team_search_index / "by_project"

    @property
    def team_index_by_user(self) -> Path:
        return self.team_search_index / "by_user"

    @property
    def team_index_by_tag(self) -> Path:
        return self.team_search_index / "by_tag"

    @property
    def team_index_by_intent(self) -> Path:
        return self.team_search_index / "by_intent"

    @property
    def team_index_by_type(self) -> Path:
        return self.team_search_index / "by_type"

    @property
    def team_index_by_asset_key(self) -> Path:
        return self.team_indexes_root / "by_asset_key"

    @property
    def team_audit(self) -> Path:
        return self.team_root / "audit.jsonl"

    @property
    def owner_endpoints(self) -> Path:
        return self.team_users / "owner-endpoints.json"

    def ensure(self) -> None:
        for path in [
            self.root,
            self.team_root,
            self.runtime,
            self.queue,
            self.logs,
            self.cache / "summaries",
            self.cache / "indexes",
            self.cache / "hashes",
            self.cache / "features",
            self.central_search_results_cache,
            self.central_search_candidates_cache,
            self.local_search_cache,
            self.requests_outbox,
            self.local_generated_resources,
            self.local_design_resources,
            self.runtime_design_thinking,
            self.queue_design_thinking,
            self.conversation_inbox,
            self.conversation_inbox_index.parent,
            self.artifact_inbox,
            self.artifact_inbox_index.parent,
            self.team_overview_root,
            self.team_resources,
            self.team_projects,
            self.team_users,
            self.team_capabilities,
            self.team_timeline_root,
            self.team_steward_actions,
            self.team_maintenance_jobs,
            self.team_authorized_summaries,
            self.team_generated_resources,
            self.team_design_proposals,
            self.team_indexes_root,
            self.team_search_index,
            self.team_search_generations,
            self.team_search_docs,
            self.team_index_by_project,
            self.team_index_by_user,
            self.team_index_by_tag,
            self.team_index_by_intent,
            self.team_index_by_type,
            self.team_search_by_question_type,
            self.team_search_by_design_object,
            self.team_search_by_artifact_member,
            self.team_search_lexical,
            self.team_search_terms,
            self.team_search_entities,
            self.team_index_by_asset_key,
            self.team_index_by_asset_key / "project",
            self.team_index_by_asset_key / "owner",
            self.team_index_by_asset_key / "resource",
            self.team_index_by_asset_key / "conflicts",
        ]:
            path.mkdir(parents=True, exist_ok=True)
