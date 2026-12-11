from __future__ import annotations

import json
from pathlib import Path

import pytest

from shared_context.central.artifact_registry import (
    CentralArtifactConflict,
    _artifact_search_query_terms,
)
from shared_context.central.broker import TeamBroker
from shared_context.central.registry import search_doc_matches_query
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceSource,
)
from shared_context.contracts.query import (
    SEARCH_QUERY_MAX_CHARS,
    SEARCH_QUERY_MAX_TERMS,
    validate_search_query,
)
from shared_context.mcp.server import tool_schemas
from shared_context.plugin.recommendation import RecommendationEngine
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.source_reader import LocalSourceReader


def _resource(*, title: str = "Project rules") -> ResourceManifest:
    return ResourceManifest(
        resource_id="aview_rules",
        resource_type="project_rule",
        title=title,
        owner_user_id="gz1270",
        space="workspace",
        visibility="private",
        source=ResourceSource(
            source_type="local_file",
            locator="Z:/definitely/missing/AGENTS.md",
            relative_path="AGENTS.md",
        ),
        content_strategy=ContentStrategy(mode="source_read"),
        access=AccessPolicy(
            discover=["user:gz1270"],
            read=["user:gz1270"],
        ),
        content_index=ContentIndex(
            summary="Rules for tests and formatting",
            tags=["rules"],
            intents=["project_norms"],
        ),
        workspace_id="workspace-a",
    )


def test_shared_query_contract_bounds_characters_terms_and_cjk_workset() -> None:
    cjk = validate_search_query("当前项目有哪些 Agent 规则、skill 和 workflow？")
    assert 0 < len(cjk.terms) <= SEARCH_QUERY_MAX_TERMS
    assert cjk.audit_fields() == {
        "query_hash": cjk.query_hash,
        "query_length": len(cjk.value),
        "term_count": len(cjk.terms),
    }
    with pytest.raises(ValueError, match="search_query_character_limit_exceeded"):
        validate_search_query("x" * (SEARCH_QUERY_MAX_CHARS + 1))
    with pytest.raises(ValueError, match="search_query_term_limit_exceeded"):
        validate_search_query(
            " ".join(f"term{index}" for index in range(SEARCH_QUERY_MAX_TERMS + 1))
        )
    with pytest.raises(ValueError, match="search_query_term_required"):
        validate_search_query("???")


def test_mcp_query_fields_publish_the_same_character_boundary() -> None:
    schemas = tool_schemas()
    assert schemas["recommend_context_resources_tool"]["properties"]["query"][
        "maxLength"
    ] == SEARCH_QUERY_MAX_CHARS
    assert schemas["read_context_resource_tool"]["properties"]["query"][
        "maxLength"
    ] == SEARCH_QUERY_MAX_CHARS
    assert schemas["read_user_handbook_card_tool"]["properties"]["query"][
        "maxLength"
    ] == SEARCH_QUERY_MAX_CHARS
    assert schemas["search_user_handbook_tool"]["properties"]["text"][
        "maxLength"
    ] == SEARCH_QUERY_MAX_CHARS
    assert schemas["search_user_handbook_tool"]["properties"]["terms"][
        "maxItems"
    ] == SEARCH_QUERY_MAX_TERMS


def test_sidecar_rejects_query_before_local_or_central_search(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("query boundary ran after search work")

    sidecar.recommender.recommend = unexpected  # type: ignore[method-assign]
    sidecar._central_search_resources = unexpected  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="search_query_character_limit_exceeded"):
        sidecar.recommend_context_resources(
            query="x" * (SEARCH_QUERY_MAX_CHARS + 1)
        )


def test_assist_recall_uses_fast_rerank_without_changing_public_recommendation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1270")
    observed: list[str] = []
    preferences: list[bool] = []

    def central(*_args, **kwargs):
        observed.append(str(kwargs["rerank"]))
        return (
            {"status": "ok", "resources": []},
            {"status": "refreshed"},
        )

    sidecar._central_search_resources = central  # type: ignore[method-assign]

    def merge(*_args, **kwargs):
        preferences.append(kwargs["prefer_canonical_artifacts"])
        return []

    monkeypatch.setattr("shared_context.plugin.sidecar.merge_candidate_payloads", merge)
    sidecar.recommend_context_resources_for_assist(query="项目设计边界")
    sidecar.recommend_context_resources(query="项目设计边界")

    assert observed == ["off", "auto"]
    assert preferences == [True, False]


def test_http_search_rejects_query_before_any_search_plane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared_context.central.http_server import make_broker_server

    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("HTTP query boundary called a search plane")

    monkeypatch.setattr(TeamBroker, "search_resources", unexpected)
    payload = {
        "_authenticated_principal": {
            "user_id": "gz1270",
            "endpoint_id": "endpoint-a",
            "team_id": "team-a",
            "roles": [],
        },
        "identity": {},
        "workspace": None,
        "query": "x" * (SEARCH_QUERY_MAX_CHARS + 1),
        "scope": "all",
        "limit": 10,
        "rerank": "off",
    }
    try:
        with pytest.raises(
            ValueError,
            match="search_query_character_limit_exceeded",
        ):
            server.route_post("/resources/search", payload)  # type: ignore[attr-defined]
    finally:
        server.server_close()


def test_nonempty_unrelated_query_never_browses_all_local_rules() -> None:
    identity = Identity("gz1270", "endpoint-a")
    resource = _resource()
    result = RecommendationEngine().recommend(
        [resource],
        identity,
        None,
        query="completely_unrelated_token",
    )
    assert result == []
    assert not search_doc_matches_query(
        {
            "title": resource.title,
            "summary_short": resource.content_index.summary,
            "resource_type": resource.resource_type,
            "tags": resource.content_index.tags,
            "intents": resource.content_index.intents,
            "question_types": ["general_context"],
        },
        {
            "terms": ["completely_unrelated_token"],
            "type_hints": [],
            "question_types": ["general_context"],
            "project_hints": [],
            "user_hints": [],
        },
    )


def test_progressive_reader_rejects_query_before_touching_source() -> None:
    result = LocalSourceReader(LocalPolicies()).read_source_resource_slice(
        _resource(),
        None,
        operation="search",
        query="x" * (SEARCH_QUERY_MAX_CHARS + 1),
    )
    assert result["status"] == "forbidden"
    assert result["reason"] == "resource_read_query_character_limit_exceeded"
    assert result["source_boundary"] == "query_validation"


def test_artifact_search_uses_shared_character_and_term_contract() -> None:
    with pytest.raises(
        CentralArtifactConflict,
        match="artifact_search_query_character_limit_exceeded",
    ):
        _artifact_search_query_terms("x" * (SEARCH_QUERY_MAX_CHARS + 1))
    with pytest.raises(
        CentralArtifactConflict,
        match="artifact_search_query_term_limit_exceeded",
    ):
        _artifact_search_query_terms(
            " ".join(f"term{index}" for index in range(SEARCH_QUERY_MAX_TERMS + 1))
        )


def test_search_audits_store_only_query_fingerprint(
    tmp_path: Path,
) -> None:
    query = "secret_query_that_must_not_enter_audit"
    broker = TeamBroker(tmp_path / "team")
    broker.search_resources(
        Identity("gz1270", "endpoint-a"),
        query=query,
        rerank="off",
    )
    central_audit = broker.paths.team_audit.read_text(encoding="utf-8")
    central_payload = json.loads(central_audit.splitlines()[-1])["payload"]
    assert query not in central_audit
    assert set(central_payload).issuperset(
        {"query_hash", "query_length", "term_count"}
    )
    assert "query" not in central_payload

    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "local-team")
    sidecar.state.register_identity("gz1270")
    sidecar._central_search_resources = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: (
            {"status": "central_not_configured", "resources": []},
            {"status": "disabled"},
        )
    )
    sidecar.recommend_context_resources(query=query)
    local_audit = sidecar.paths.logs.joinpath("audit.jsonl").read_text(
        encoding="utf-8"
    )
    local_payload = json.loads(local_audit.splitlines()[-1])["payload"]
    assert query not in local_audit
    assert set(local_payload).issuperset(
        {"query_hash", "query_length", "term_count"}
    )
    assert "query" not in local_payload
