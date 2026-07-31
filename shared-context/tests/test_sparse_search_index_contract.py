from __future__ import annotations

import sqlite3
from pathlib import Path

from shared_context.central.generated_assets import (
    _generated_search_sqlite_bytes,
)
from shared_context.central.artifact_registry import (
    _artifact_search_recall_fields,
)
from shared_context.central.registry import acl_search_sqlite_bytes
from shared_context.central.user_handbook import (
    _handbook_document_id,
    _handbook_search_sqlite_bytes,
)
from shared_context.contracts.query import (
    SEARCH_DOCUMENT_MAX_TERMS,
    SEARCH_DOCUMENT_MAX_TERMS_PER_FIELD,
    sparse_search_document_terms,
)
from shared_context.contracts.utils import sha256_text


def _open_serialized_index(tmp_path: Path, name: str, content: bytes):
    path = tmp_path / name
    path.write_bytes(content)
    return sqlite3.connect(path)


def test_sparse_terms_are_bounded_semantic_anchors_not_arbitrary_substrings() -> None:
    terms = sparse_search_document_terms(
        [
            "当前方案设计说明",
            ["项目规则", "工作流"],
            ["release-workflow", "Use this before bind after launch"],
            ["or to user wants something thinking", "工作 任务 目录"],
            " ".join(f"summarynoise{index}" for index in range(500)),
        ]
    )

    assert len(terms) <= SEARCH_DOCUMENT_MAX_TERMS
    assert "方案" in terms
    assert "规则" in terms
    assert "工作流" in terms
    assert "release-workflow" in terms
    assert not {"before", "bind", "after"}.intersection(terms)
    assert not {
        "or",
        "to",
        "user",
        "wants",
        "something",
        "thinking",
        "工作",
        "任务",
        "目录",
    }.intersection(terms)
    assert "release" not in terms
    assert "workflow" not in terms
    assert all(
        len(term) != 1
        for term in terms
        if all("\u4e00" <= char <= "\u9fff" for char in term)
    )
    assert len(
        sparse_search_document_terms(
            " ".join(f"fieldterm{index}" for index in range(200)),
            max_terms=SEARCH_DOCUMENT_MAX_TERMS,
        )
    ) <= SEARCH_DOCUMENT_MAX_TERMS_PER_FIELD


def test_artifact_recall_covers_bounded_governed_and_producer_fields() -> None:
    projection = {
        "title": "AINPC 回复质量诊断",
        "resource_type": "codex_skill",
        "content_index": {
            "tags": ["AINPC", "回复质量"],
            "intents": ["诊断回复策略"],
            "summary": "summarynoiseunique",
            "examples": ["examplenoiseunique"],
        },
        "description": "descriptionnoiseunique",
        "central_directory_class": "capabilities",
        "central_recommend_reason": "recommendnoiseunique",
        "central_applicability": ["applicabilitynoiseunique"],
        "central_anti_applicability": ["antiapplicabilitynoiseunique"],
        "central_risk_flags": ["riskflagnoiseunique"],
    }
    manifest = {
        "canonical_name": "AINPC Review",
        "binding_display": "ainpc-review/skill.md",
        "route_scope": "project_context_assets",
        "project_context_role": "project_skill",
        "module_terms": ["ainpc"],
        "content_index": {
            "tags": ["YAML"],
            "intents": ["生成配置建议"],
            "summary": "sourcesummarynoiseunique",
            "examples": ["sourceexamplenoiseunique"],
        },
    }

    terms = sparse_search_document_terms(
        _artifact_search_recall_fields(projection, manifest)
    )

    assert "ainpc" in terms
    assert "回复质量" in terms
    assert "诊断回复策略" in terms
    assert "yaml" in terms
    assert {
        "summarynoiseunique",
        "examplenoiseunique",
        "recommendnoiseunique",
        "applicabilitynoiseunique",
        "antiapplicabilitynoiseunique",
        "riskflagnoiseunique",
        "sourcesummarynoiseunique",
        "sourceexamplenoiseunique",
    }.issubset(terms)
    assert "descriptionnoiseunique" not in terms
    assert len(terms) <= SEARCH_DOCUMENT_MAX_TERMS


def test_generic_index_does_not_copy_signals_for_each_acl_partition(
    tmp_path: Path,
) -> None:
    content = acl_search_sqlite_bytes(
        generation_id="generation_sparse",
        docs=[
            {
                "resource_id": "resource-a",
                "owner_user_id": "owner-a",
                "discover_principals": ["team:demo", "user:reader-a"],
                "project_ids": [],
                "resource_type": "workflow",
                "tags": ["workflow"],
                "intents": [],
                "question_types": [],
                "entities": ["workflow"],
                "terms": ["workflow"],
                "quality": 0.8,
                "updated_at": "2026-07-16T00:00:00+08:00",
            }
        ],
    )
    with _open_serialized_index(tmp_path, "generic.sqlite3", content) as db:
        partition_count = db.execute(
            "SELECT COUNT(*) FROM search_resource_partitions"
        ).fetchone()[0]
        workflow_postings = db.execute(
            "SELECT COUNT(*) FROM search_postings "
            "WHERE signal_kind='term' AND signal_key='workflow'"
        ).fetchone()[0]

    assert partition_count == 3
    assert workflow_postings == 1


def test_generated_index_does_not_copy_terms_for_each_acl_partition(
    tmp_path: Path,
) -> None:
    content = _generated_search_sqlite_bytes(
        route_scope="design_thinking",
        generation_id="generation_sparse",
        documents=[
            {
                "canonical_resource_id": "canonical_shared",
                "route_scope": "design_thinking",
                "subject": "Workflow architecture",
                "summary": "summarynoiseunique",
                "tags": ["async-governance"],
                "acl_partition": {
                    "kind": "project",
                    "scope_ref": "scope-a",
                },
                "publication_grants": {
                    "grant-a": {
                        "scope_ref": "scope-a",
                        "acl_version": 1,
                        "scope_lifecycle_epoch": 1,
                        "state": "active",
                        "access_principals": [
                            "user:member-a",
                            "user:member-b",
                        ],
                    }
                },
            }
        ],
    )
    with _open_serialized_index(tmp_path, "generated.sqlite3", content) as db:
        partition_count = db.execute(
            "SELECT COUNT(*) FROM resource_partitions"
        ).fetchone()[0]
        workflow_postings = db.execute(
            "SELECT COUNT(*) FROM postings WHERE term='workflow'"
        ).fetchone()[0]
        summary_postings = db.execute(
            "SELECT COUNT(*) FROM postings WHERE term='summarynoiseunique'"
        ).fetchone()[0]
        tag_postings = db.execute(
            "SELECT COUNT(*) FROM postings WHERE term='async-governance'"
        ).fetchone()[0]

    assert partition_count > 1
    assert workflow_postings == 1
    assert summary_postings == 0
    assert tag_postings == 1


def test_handbook_index_does_not_copy_terms_for_each_acl_partition(
    tmp_path: Path,
) -> None:
    resource_id = "user-card-a"
    content_hash = sha256_text(resource_id)
    content = _handbook_search_sqlite_bytes(
        generation_id="handbook_" + "a" * 32,
        documents=[
            {
                "document_id": _handbook_document_id(resource_id, 1),
                "canonical_resource_id": resource_id,
                "owner_user_id": "owner-a",
                "resource_type": "user_lexicon_entry",
                "indexed_revision": 1,
                "indexed_content_hash": content_hash,
                "partition_keys": ["owner:owner-a", "shared-scope:scope-a"],
                "revision": {
                    "canonical_revision": 1,
                    "canonical_content_hash": content_hash,
                    "title": "“硬切”与“阅读心流”",
                    "summary": "summarynoiseunique",
                    "surface_terms": [
                        "硬切指仅按结构边界机械拆分材料却没有重新设计连贯的阅读路径"
                        "阅读心流要求在不丢失原设计的前提下重新编排内容"
                    ],
                    "domain_tags": ["product"],
                    "question_types": ["interpret_expression"],
                    "lexical_terms": ["阅读心流"],
                },
            }
        ],
    )
    with _open_serialized_index(tmp_path, "handbook.sqlite3", content) as db:
        partition_count = db.execute(
            "SELECT COUNT(*) FROM document_partitions"
        ).fetchone()[0]
        flow_postings = db.execute(
            "SELECT COUNT(*) FROM postings WHERE term='心流'"
        ).fetchone()[0]
        summary_postings = db.execute(
            "SELECT COUNT(*) FROM postings WHERE term='summarynoiseunique'"
        ).fetchone()[0]

    assert partition_count == 2
    assert flow_postings == 1
    assert summary_postings == 0
